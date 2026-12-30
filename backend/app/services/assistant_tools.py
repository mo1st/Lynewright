"""Thin MCP adapters over the production-line and review services."""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from app.services.core_tools import CoreToolRuntime
from app.services.credential_access import acts_for_server_admin
from app.services.json_edits import EDITS_SCHEMA
from app.services.line_engine import ProductionLineEngine
from app.services.platform_capabilities import PERMISSION_LOCATION, CapabilityActor, allowed_capabilities, missing_permissions, require_capability
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore, PlatformValidationError
from app.services.tenant_schema import DEFAULT_TENANT_ID
from app.services.tenancy import default_project_for_tenant, list_tenant_projects, note_default_project, require_project_in_tenant
from app.services.tool_models import CoreToolDefinition
from app.services.mcp_human_approval import current_human_approval
from app.services.tool_replies import (
    MAX_PART_BYTES, line_head, line_reply, plan_reply, preflight_reply, redact_value, run_reply, wanted, wants_part,
)

RUN_STATUSES = ("queued", "running", "waiting", "done", "done_with_errors", "failed", "rejected", "cancelled")


def _project(actor: CapabilityActor, requested: str = "") -> tuple[str, str]:
    tenant_id = str(actor.tenant_id or DEFAULT_TENANT_ID)
    allowed = set(actor.project_ids)
    selected = str(requested or "").strip()
    if not selected and len(allowed) == 1:
        selected = next(iter(allowed))
    elif not selected and allowed:
        # Match the dashboard's default, intersected with this assistant's
        # existing grant. Never infer access to another project.
        try:
            selected = default_project_for_tenant(tenant_id, allowed=allowed)
        except ValueError:
            selected = ""
    if not selected or selected not in allowed:
        raise PlatformNotFoundError("Project was not found in this assistant's authorized scope.")
    try:
        project = require_project_in_tenant(tenant_id=tenant_id, project_id=selected)
    except ValueError as exc:
        raise PlatformNotFoundError("Project was not found in this assistant's authorized scope.") from exc
    if not str(requested or "").strip():
        note_default_project(project)
    return tenant_id, selected


def _utc_text(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _actor_label(actor: CapabilityActor) -> str:
    behalf = actor.on_behalf_of.strip() or "authorized user"
    return f"mcp_client:{actor.name} on behalf of {behalf}"


def _engine(actor: CapabilityActor) -> ProductionLineEngine:
    return ProductionLineEngine(tenant_id=actor.tenant_id or DEFAULT_TENANT_ID)


def _line_for_project(engine: ProductionLineEngine, line_id: str, project_id: str) -> dict[str, Any]:
    line = engine.db.get_line(line_id)
    if line["project_id"] not in {"", project_id}:
        raise PlatformNotFoundError("Production line was not found in this assistant's authorized project.")
    return line


def _line_fingerprint(line: dict[str, Any]) -> str:
    value = {
        "id": str(line.get("id") or ""),
        "project_id": str(line.get("project_id") or ""),
        "name": str(line.get("name") or ""),
        "version": int(line.get("version") or 0),
        "definition": line.get("definition") if isinstance(line.get("definition"), dict) else {},
    }
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _run_for_project(engine: ProductionLineEngine, run_id: str, project_id: str) -> dict[str, Any]:
    run = engine.get_run(run_id)
    if run["project_id"] != project_id:
        raise PlatformNotFoundError("Production run was not found in this assistant's authorized project.")
    return run


def _run_summary(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": run["id"], "line_id": run["line_id"], "project_id": run["project_id"],
        "status": run["status"], "current_stage": run["current_stage"],
        "held": run["held"], "held_at": run["held_at"], "held_by": run["held_by"],
        "hold_reason": run["hold_reason"], "hold_source": run["hold_source"],
        "created_at": run["created_at"], "updated_at": run["updated_at"],
        "stages": run["stages"], "timeline": run["timeline"],
    }


def _run_started(run: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """The immediate answer to runs.start: which job, whether it is under way, and how to follow it."""
    if run["held"]:
        accepted, next_step = True, "The line is on hold: this run waits until runs.release or lines.release."
    elif run["status"] in {"failed", "cancelled"}:
        accepted, next_step = False, "The run could not start. Read the stage error here or call runs.diagnose."
    elif run["status"] in {"done", "done_with_errors"}:
        accepted, next_step = True, "The run is already finished. Call runs.artifacts for its files."
    elif run["status"] == "waiting":
        accepted, next_step = True, "The run waits for a person's decision. Call reviews.get to read what is asked."
    else:
        accepted, next_step = True, (
            "The server is working on it. Do not wait and do not start it again: "
            "call runs.get with this job_id when the user wants progress, and runs.artifacts for the files.")
    note = {"approval_note": run["approval_note"]} if run.get("approval_note") else {}
    return {"job_id": run["id"], "accepted": accepted, "next_step": next_step, **note, **_run_view(run, args)}


def _run_list_item(run: dict[str, Any]) -> dict[str, Any]:
    from app.services.run_diagnostics import compact_run

    item = compact_run(run, events=1)
    item.pop("verbose_hint")
    return item


def _run_view(run: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """Compact by default (MCP clients overflow on full outputs); verbose=true gives everything."""
    if args.get("verbose") is True:
        return _run_summary(run)
    from app.services.run_diagnostics import compact_run

    return compact_run(run)


def _review_stage(stage: dict[str, Any]) -> dict[str, Any]:
    """The review step without the template of its items; the items themselves are in the answer."""
    left_out = [key for key, value in stage.items() if key in {"items_template", "args_template"}
                or len(json.dumps(value, ensure_ascii=False, default=str)) > 2000]
    return {key: value for key, value in stage.items() if key not in left_out} | {"left_out": left_out}


def _review_item_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Return the review text and expiring media links, never arbitrary payloads."""
    fields = ("id", "label", "title", "name", "summary", "text", "description", "caption")
    summary = {key: item[key] for key in fields if isinstance(item.get(key), (str, int, float, bool))}
    previews = item.get("media_previews")
    if isinstance(previews, list):
        summary["media_previews"] = [
            {key: value for key, value in media.items() if key in {"media_id", "name", "content_type", "kind", "url"}}
            for media in previews if isinstance(media, dict)
        ]
    return summary


def _items_for_review(engine: ProductionLineEngine, run: dict[str, Any], actor: CapabilityActor) -> list[dict[str, Any]]:
    from app.routers.production_lines import operation_review_items

    context = {
        "tenant_id": actor.tenant_id or DEFAULT_TENANT_ID,
        "project_id": run["project_id"], "user_id": _actor_label(actor),
        "role": "editor", "synthetic": False,
    }
    stage_run = next((item for item in run["stages"] if item["stage_id"] == run["current_stage"]), {})
    output = stage_run.get("output") if isinstance(stage_run, dict) else {}
    waiting = output.get("waiting", {}) if isinstance(output, dict) else {}
    if isinstance(waiting, dict) and waiting.get("kind") == "review":
        try:
            return operation_review_items(str(run["id"]), context=context)["items"]
        except Exception as exc:
            detail = getattr(exc, "detail", "Review items could not be loaded.")
            raise PlatformOperationError(str(detail)) from exc

    stage = engine._stage(str(run["id"]), str(run["current_stage"]))
    raw_items = output.get("items", []) if stage.get("kind") == "gate:review" and isinstance(output, dict) else waiting.get("items", []) if isinstance(waiting, dict) else []
    if not isinstance(raw_items, list):
        return []
    from app.services.review_media import attach_review_media

    attached = attach_review_media(
        raw_items, tenant_id=context["tenant_id"], project_id=run["project_id"],
        actor=context, run_id=str(run["id"]),
    )
    return [_review_item_summary(item) for item in attached]


def _tool(
    runtime: CoreToolRuntime, name: str, capability: str, description: str,
    handler: Any, schema: dict[str, Any], *, read_only: bool = False,
    destructive: bool = False,
) -> None:
    runtime.register_tool(CoreToolDefinition(
        name=name, capability=capability, description=description,
        handler=handler, input_schema=schema, read_only=read_only,
        destructive=destructive, risk_class="READ_ONLY" if read_only else "SAFE_OPERATION",
    ))


def register_assistant_tools(runtime: CoreToolRuntime, *, include_automation: bool = False) -> None:
    """Register tool names as transport wrappers; engine/review services own behavior."""
    def environments_create(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.mcp_environments import create_environment
        return create_environment(runtime.store, actor, name=args["name"])

    obj = {"type": "object", "additionalProperties": False}
    project_schema = obj | {"properties": {"project_id": {
        "type": "string",
        "description": "Optional. Leave out for your default project; assistant.context lists yours.",
    }}}

    def assistant_context(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.config import get_settings
        from app.services.assistant_readiness import workspace_readiness
        from app.services.health_watch import health_line
        tenant_id = str(actor.tenant_id or DEFAULT_TENANT_ID)
        allowed = set(actor.project_ids)
        projects = [
            {"project_id": str(project["project_id"]), "name": str(project["name"])}
            for project in list_tenant_projects(tenant_id)
            if str(project["project_id"]) in allowed
        ]
        oauth = getattr(runtime, "oauth_service", None)
        sign_in = oauth.sign_in_status(actor) if oauth is not None else None
        return {
            "tenant_id": tenant_id,
            "projects": projects,
            "default_project_id": default_project_for_tenant(tenant_id, allowed=allowed) if projects else None,
            "health": health_line(tenant_id, actor.project_ids, store=runtime.store),
            "capabilities": sorted(allowed_capabilities(actor)),
            "missing_permissions": missing_permissions(actor, runtime.definitions()),
            "missing_permissions_note": (
                "These tools exist but this connection may not use them. If one is needed, tell the user its label and that an "
                f"administrator can add it in the Lynewright dashboard, {PERMISSION_LOCATION}. You cannot add it yourself."
            ),
            "sign_in": {key: _utc_text(value) for key, value in sign_in.items()} | {
                "note": "Regular use keeps this connection signed in until reconnect_by at the latest.",
            } if sign_in else None,
            "readiness": workspace_readiness(tenant_id, [item['project_id'] for item in projects]),
            "guidance": [
                "Omit project_id to use the default authorized project, or select a listed project by name and pass its ID.",
                f"For media over 8,000,000 bytes, use media.upload_begin with transport='https'; the per-file ceiling is {get_settings().media_upload_https_max_bytes:,} bytes.",
                "For a workflow request, inspect installed operations first. If something is missing, search public repositories and inspect a candidate at a pinned commit. Use the setup drafts for supported OpenAPI or already-running MCP services. Do not ask the user to name internal tool IDs or prescribe a tool sequence.",
                "For supported single-package npm MCP projects, inspect retained source and dependencies, discover fresh deployments.workers capabilities, then use source_builds for a separately approved offline build and source_runtimes for separately approved private hosting. The worker must advertise readiness; arbitrary host commands, repository Dockerfiles and other package managers are unsupported. Source acquisition alone is not installation.",
                "For a retained GitHub source archive, use source_workspaces.create with a ready deployments.workers identity, then list/read/search files and propose expected-hash text patches. Each patch creates an immutable derived draft and invalidates its old dependency bundle; reinspect and reacquire dependencies before preparing a build. Package scripts run only after the exact source_builds.approve decision, inside the enrolled offline worker recipe.",
                "A probe can contact an external service, so use the exact human approval request before probing. Enabling an integration needs its own approval and grants tenant-wide network access plus only the named credential references.",
                "Approved MCP and native operations explicitly marked read-only and non-destructive are discoverable through operations.search when this connection has mcp:client:use and the operation's declared capability. Use operations.read to invoke one using its operation card schema. Missing permission is not missing software; inspect assistant.context before recommending another installation.",
                "For an installed managed adapter with a failed deployment and revoked runner credentials, deployments.prepare_replacement prepares the exact signed inputs for fresh deployments.approve human approval. Do not restage an already-installed package, revive revoked credentials, or bypass a retained deployment reservation.",
                "For an operational failure, use repairs.inspect when this connection has system:diagnostics. It returns scoped component health and, with runs:read, bounded redacted evidence for one authorized run.",
                "For a failed project job or workflow stage, stale resource-attention records, or a source revision change, use repairs.prepare. If policy requires approval, call repairs.approve directly; Lynewright moves the exact proposed plan to approval-pending before showing it to the human. Otherwise use repairs.apply. Follow the same durable plan with repairs.get or repairs.list until verified or escalated. Supported persisted actions are failed job/stage retries, resource reconciliation, source promotion/rollback, and eligible workflow recovery; global operator settings and global worker recovery are not project repair actions.",
                "For a managed deployment replacement, use deployments.prepare_replacement and deployments.approve, which retain their separate exact human approval. Do not claim a line, plan, installation, or run exists until a tool returns it, or claim a repair succeeded before its verifier reports success.",
                "MCP connection alone does not provide shell access. Report missing setup capabilities instead of claiming terminal commands were executed.",
                "For plan authorization, integration deployment and eligible run reviews, use Lynewright's human approval prompt. Never supply the assistant's own decision as approval. If the MCP client cannot display a prompt, ask the linked Telegram reviewer and resume the same action after their response.",
                "Enabling a production line requires its own approval for the exact line revision. Enabling only makes it eligible for a later run; it never starts the run.",
            ],
        }

    def lines_list(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        items = engine.db.list_line_summaries(project_id=project_id)
        known = {item["id"] for item in items}
        items.extend(item for item in engine.db.list_line_summaries(project_id="") if item["id"] not in known)
        return {"project_id": project_id, "items": items}

    def lines_get(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        return line_reply(_line_for_project(engine, str(args.get("line_id") or ""), project_id), args)

    def lines_delete(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        line = _line_for_project(engine, str(args.get("line_id") or ""), project_id)
        if line["project_id"] != project_id:
            raise PlatformNotFoundError("Only project-owned production lines can be deleted through this connection.")
        subject = {"line_id":line["id"],"project_id":project_id,"line_fingerprint":_line_fingerprint(line)}
        if approval.get("approval_subject") != subject or approval.get("approval_project_id") != project_id:
            raise PlatformConflictError("The approval does not match this exact line revision. Read it again and request approval.")
        engine.db.delete_line(line["id"],actor_id=str(approval.get("approved_by") or _actor_label(actor)),expected_version=int(line["version"]))
        return {"status":"deleted","line_id":line["id"],"project_id":project_id,"run_history_preserved":True,"media_preserved":True}

    def automation_activate(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        line = _line_for_project(engine, str(args.get("line_id") or ""), project_id)
        if line["project_id"] != project_id:
            raise PlatformNotFoundError("Only project-owned production lines can be activated through this connection.")
        expected_subject = {
            "line_id": line["id"], "project_id": project_id,
            "line_fingerprint": _line_fingerprint(line),
        }
        if approval.get("approval_subject") != expected_subject or approval.get("approval_project_id") != project_id:
            raise PlatformConflictError("The approval does not match this exact line revision. Read the line and request approval again.")
        if line["enabled"]:
            return {"status": "already_enabled", "line": line_head(line), "run_started": False}
        updated = engine.db.set_line_enabled(
            line["id"], enabled=True, expected_version=int(line["version"]),
            actor_id=str(approval.get("approved_by") or _actor_label(actor)),
        )
        return {"status": "enabled", "line": line_head(updated), "run_started": False}

    def runs_list(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        line_id = str(args.get("line_id") or "") or None
        if line_id:
            _line_for_project(engine, line_id, project_id)
        status = str(args.get("status") or "")
        if status and status not in RUN_STATUSES:
            raise PlatformValidationError(f"status must be one of: {', '.join(RUN_STATUSES)}.")
        limit = max(1, min(int(args.get("limit") or 50), 100))
        run_ids = engine.list_run_ids(line_id=line_id, project_id=project_id, status=status or None, limit=limit)
        # One run at a time: stage outputs and event history of 50 runs together are tens of megabytes.
        return {"items": [_run_list_item(engine.get_run(run_id)) for run_id in run_ids]}

    def runs_get(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        run = _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        if args.get("verbose") is not True or wants_part(args):
            return run_reply(run, args)
        with_vars = "vars" in wanted(args, "vars", "outputs", "timeline")
        return _run_summary(run) | ({"vars": redact_value(run["context"].get("vars") or {})} if with_vars else {})

    def runs_diagnose(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.run_diagnostics import diagnose

        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        run = _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        return diagnose(engine, str(run["id"]))

    def repairs_inspect(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        from app.services.operator_diagnostics import default_component_registry, explain_system, summarize_components
        from app.services.resource_reconciliation import ResourceReconciliationService

        diagnostics = explain_system(default_component_registry(
            runtime.store, tenant_id=tenant_id, project_id=project_id,
        ))
        component_id = str(args.get("component_id") or "").strip()
        if component_id:
            selected = [item for item in diagnostics["components"] if item["component_id"] == component_id]
            if not selected:
                raise PlatformNotFoundError("System component was not found.")
            diagnostics = summarize_components(selected)

        result: dict[str, Any] = {"project_id": project_id, "diagnostics": diagnostics}
        attention_offset = max(0, min(int(args.get("attention_offset") or 0), 10_000))
        attention = ResourceReconciliationService(runtime.store, tenant_id=tenant_id).list_open(
            project_id=project_id, limit=32, offset=attention_offset,
        )
        result["resource_attention"] = {
            "items": [{
                "id": item["id"], "kind": item["kind"], "severity": item["severity"],
                "code": item["code"], "message": item["message"], "updated_at": item["updated_at"],
                "evidence_ref": {"attention_id": item["id"], **({"binding_id": item["binding_id"]} if item.get("binding_id") else {}), **({"outbox_id": item["outbox_id"]} if item.get("outbox_id") else {})},
            } for item in attention],
            "next_offset": attention_offset + len(attention) if len(attention) == 32 else None,
        }
        run_id = str(args.get("run_id") or "").strip()
        if run_id:
            from app.services.platform_capabilities import require_capability
            require_capability(actor, "runs:read")
            run = _run_for_project(ProductionLineEngine(runtime.store, tenant_id=tenant_id), run_id, project_id)
            from app.services.integration_errors import redact_diagnostic
            from app.services.integration_file import IntegrationFileService

            failed = [stage for stage in run["stages"] if stage["status"] == "failed"]
            page_size = max(1, min(int(args.get("page_size") or 32), 32))
            offset = max(0, min(int(args.get("stage_offset") or 0), len(failed)))
            failed_stages = []
            for stage in failed[offset:offset + page_size]:
                message = IntegrationFileService.redact_untrusted_text(str(stage.get("error") or ""))
                failed_stages.append({
                    "stage_id": stage["stage_id"], "attempts": stage["attempts"],
                    "evidence_ref": {"run_id": run_id, "stage_id": stage["stage_id"]},
                    "error": redact_diagnostic(message)[:1_000],
                    "error_is_untrusted": True,
                })
            result["run"] = {
                "run_id": run_id, "status": run["status"], "current_stage": run["current_stage"],
                "failed_stages": failed_stages, "failed_stage_count": len(failed),
                "next_stage_offset": offset + len(failed_stages) if offset + len(failed_stages) < len(failed) else None,
            }
        return result

    def repairs_prepare(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.operator_remediation import OperatorRemediationService
        from app.services.platform_capabilities import require_capability
        from app.services.platform_services import JobService
        from app.services.resource_reconciliation import ResourceReconciliationService
        from app.services.integration_operations import build_tenant_operation_catalog
        from app.services.source_runtimes import SourceRuntimes

        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        action = str(args.get("action_name") or "")
        target_fields = {
            "runs.retry_stage": {"run_id", "stage_id"},
            "jobs.retry_failed": {"job_id"},
            "resources.reconcile_attention": set(),
            "source_runtimes.promote": {"runtime_id", "integration_id", "connection_id", "verification_id"},
            "source_runtimes.rollback": {"integration_id", "connection_id", "deployment_id"},
            "runs.resume_after_source_promotion": {"promotion_id", "promotion_plan_id", "run_id", "stage_id"},
        }
        if action not in target_fields:
            raise PlatformValidationError("Unsupported repair action.")
        allowed_fields = target_fields[action]
        if any(key in args and args[key] not in (None, "") for key in set().union(*target_fields.values()) - allowed_fields):
            raise PlatformValidationError("Repair arguments do not match the selected action.")
        service = OperatorRemediationService(runtime.store, tenant_id=tenant_id)
        descriptor = service.policy.registry.get(action)
        if descriptor is None:
            raise PlatformValidationError("Repair action is not registered by policy.")
        require_capability(actor, descriptor.required_capability)
        evidence: dict[str, Any]
        payload: dict[str, Any]
        correlation: str
        if action == "runs.retry_stage":
            run_id, stage_id = str(args.get("run_id") or ""), str(args.get("stage_id") or "")
            run = _run_for_project(ProductionLineEngine(runtime.store, tenant_id=tenant_id), run_id, project_id)
            stage = next((item for item in run["stages"] if item["stage_id"] == stage_id), None)
            if stage is None or stage["status"] != "failed":
                raise PlatformConflictError("Only an authorized failed stage can be prepared for retry.")
            payload = {"run_id": run_id, "stage_id": stage_id, "expected_attempts": int(stage["attempts"]), "actor_id": _actor_label(actor)}
            evidence = {"run_id": run_id, "stage_id": stage_id, "stage_status": "failed", "attempts": int(stage["attempts"])}
            correlation = f"run-stage:{run_id}:{stage_id}"
            problem = "Resume the authorized failed workflow stage with its existing idempotency contract."
            expected_effect, rollback, verification = "The failed stage completes successfully.", "No automatic rollback; preserve the failed-stage evidence and escalate on a terminal failure.", "Observe this exact stage's functional outcome."
        elif action == "jobs.retry_failed":
            job = JobService(runtime.store, tenant_id=tenant_id).get(str(args.get("job_id") or ""))
            if job.get("project_id") != project_id or job["status"] not in {"failed", "cancelled"}:
                raise PlatformConflictError("Only a failed or cancelled job in this project can be prepared for retry.")
            payload = {"job_id": job["id"], "expected_attempts": int(job.get("attempts") or 0)}
            evidence = {"job_id": job["id"], "job_status": job["status"], "attempts": payload["expected_attempts"], "error_code": job.get("error_code", "")}
            correlation = f"job:{job['id']}"
            problem = "Retry one failed project job through the existing durable job service."
            expected_effect, rollback, verification = "The retried job completes successfully.", "No automatic rollback; preserve the job result and escalate on failure.", "Observe this exact job's terminal result."
        elif action == "source_runtimes.promote":
            snapshot = SourceRuntimes(runtime.store, tenant_id=tenant_id).promotion_snapshot(
                str(args.get("runtime_id") or ""), integration_id=str(args.get("integration_id") or ""),
                connection_id=str(args.get("connection_id") or ""), verification_id=str(args.get("verification_id") or ""),
                project_id=project_id, client_id=actor.client_id,
            )
            payload = dict(snapshot)
            evidence = {key: snapshot[key] for key in (
                "integration_id", "connection_id", "expected_active_revision", "expected_active_fingerprint",
                "previous_runtime_id", "runtime_id", "candidate_build_id", "candidate_intent_hash", "candidate_image_id",
                "verification_id", "verification_fingerprint", "contract_fingerprint", "configuration_sha256",
                "grants_sha256", "deployment_plan_fingerprint",
            )}
            correlation = f"source-revision:{snapshot['connection_id']}:{snapshot['expected_active_revision']}"
            problem = "Promote one read-only compatible managed source MCP candidate after retained functional verification."
            expected_effect = "The exact approved candidate becomes active while the prior runtime remains running for explicit rollback."
            rollback = "Prepare and separately approve source_runtimes.rollback against the exact resulting revision."
            verification = "Confirm the durable source revision transition references this repair plan and exact active runtime."
        elif action == "source_runtimes.rollback":
            snapshot = SourceRuntimes(runtime.store, tenant_id=tenant_id).rollback_snapshot(
                str(args.get("deployment_id") or ""), integration_id=str(args.get("integration_id") or ""),
                connection_id=str(args.get("connection_id") or ""), project_id=project_id, client_id=actor.client_id,
            )
            payload = dict(snapshot)
            evidence = dict(snapshot)
            correlation = f"source-rollback:{snapshot['connection_id']}:{snapshot['expected_active_revision']}"
            problem = "Restore the retained known-good managed source MCP runtime after an exact rollback approval."
            expected_effect = "The connection atomically returns to the previous approved runtime; both runtimes remain retained."
            rollback = "No automatic reverse promotion; inspect the durable transition and prepare a fresh approved promotion if needed."
            verification = "Confirm the durable rollback transition references this plan and target runtime."
        elif action == "runs.resume_after_source_promotion":
            source = SourceRuntimes(runtime.store, tenant_id=tenant_id)
            promotion_plan_id = str(args.get("promotion_plan_id") or "")
            promotion_id = str(args.get("promotion_id") or "")
            promotion_plan = service.get_plan(promotion_plan_id)
            transition = source.transition_for_plan(
                promotion_plan_id, project_id=project_id, client_id=actor.client_id,
            )
            if (promotion_plan.get("project_id") != project_id or promotion_plan.get("owner_client_id") != actor.client_id
                    or promotion_plan.get("status") != "verified" or transition is None
                    or transition["action"] != "promote" or transition["id"] != promotion_id):
                raise PlatformConflictError("A verified promotion owned by this client is required before workflow resumption.")
            deployment = source.deployment_status(
                integration_id=str(transition["integration_id"]), connection_id=str(transition["connection_id"]),
                project_id=project_id, client_id=actor.client_id,
            )
            if (deployment["active_runtime_id"] != transition["to_runtime_id"]
                    or int(deployment["active_revision"]) != int(transition["resulting_revision"])):
                raise PlatformConflictError("The approved promoted revision is no longer active; inspect current deployment status.")
            run_id, stage_id = str(args.get("run_id") or ""), str(args.get("stage_id") or "")
            engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
            retry = engine.retry_snapshot(run_id, stage_id)
            run, stage = retry["run"], retry["stage"]
            if (run["project_id"] != project_id or run["owner_client_id"] != actor.client_id
                    or run["status"] != "failed" or not retry["line_enabled"]
                    or not run["line_version"] or run["line_version"] != retry["line_version"]
                    or retry["stage_status"] != "failed" or retry["runner_phase"] != "start" or not retry["runner_key"]
                    or not isinstance(stage, dict) or stage.get("kind") != "operation"):
                raise PlatformConflictError("Only this client's failed, unchanged, single-operation workflow stage can resume.")
            operation_id = str(stage.get("operation_id") or "")
            if not operation_id:
                raise PlatformConflictError("The failed workflow stage has no pinned operation ID.")
            operation_actor = engine._operation_actor(
                str(stage.get("contract") or ""), str(stage.get("operation") or ""), run_id,
                project_id=project_id, operation_id=operation_id,
            )
            resolved = build_tenant_operation_catalog(tenant_id).resolve_operation(
                operation_actor, project_id=project_id, operation_id=operation_id,
                contract=str(stage.get("contract") or ""), operation=str(stage.get("operation") or ""),
            )
            operation_descriptor, entry = resolved["descriptor"], resolved["entry"]
            connection = entry.get("connection") or {}
            if (entry.get("transport") != "mcp_read" or operation_descriptor.get("read_only") is not True
                    or operation_descriptor.get("integration_id") != transition["integration_id"]
                    or operation_descriptor.get("connection_id") != transition["connection_id"]
                    or connection.get("endpoint_url") != "managed-source://" + transition["to_runtime_id"]
                    or int(connection.get("revision") or 0) != int(transition["resulting_revision"])):
                raise PlatformConflictError("The failed step is not the promoted read-only MCP operation at its exact revision.")
            payload = {
                "promotion_id": promotion_id, "promotion_plan_id": promotion_plan_id,
                "run_id": run_id, "stage_id": stage_id, "expected_attempts": retry["attempts"],
                "line_version": run["line_version"], "runner_key": retry["runner_key"],
                "operation_id": operation_id, "operation_revision": operation_descriptor["revision"],
                "integration_id": transition["integration_id"], "connection_id": transition["connection_id"],
                "runtime_id": transition["to_runtime_id"], "connection_revision": transition["resulting_revision"],
                "actor_id": _actor_label(actor),
            }
            evidence = {key: payload[key] for key in (
                "promotion_id", "promotion_plan_id", "run_id", "stage_id", "expected_attempts",
                "line_version", "runner_key", "operation_id", "operation_revision",
                "integration_id", "connection_id", "runtime_id", "connection_revision",
            )}
            correlation = f"run-stage-promotion:{run_id}:{stage_id}:{promotion_id}"
            problem = "Resume the exact failed workflow stage against the currently active approved source revision."
            expected_effect = "The same read-only operation is dispatched once using the pinned promoted runtime and workflow revisions."
            rollback = "No replay on uncertain dispatch; inspect repair and stage status before any new plan."
            verification = "Mark recovery only after this stage has a later attempt and status done; report downstream run status separately."
        else:
            attention = ResourceReconciliationService(runtime.store, tenant_id=tenant_id).list_open(project_id=project_id, limit=1_000)
            if len(attention) == 1_000:
                raise PlatformConflictError("Too many open resource attention records to prepare one bounded reconciliation.")
            if not attention:
                raise PlatformConflictError("This project has no open resource attention to reconcile.")
            snapshot = hashlib.sha256(json.dumps(sorted((item["id"], item["updated_at"]) for item in attention), separators=(",", ":")).encode()).hexdigest()
            payload = {"project_id": project_id, "snapshot": snapshot}
            evidence = {"attention_count": len(attention), "evidence_refs": [{"attention_id": item["id"]} for item in attention[:32]], "snapshot": snapshot}
            correlation = f"resource-attention:{project_id}:{snapshot[:32]}"
            problem = "Reconcile this project's resource attention against the current canonical binding and outbox state."
            expected_effect, rollback, verification = "Obsolete resource attention is resolved and current drift remains visible.", "No external resource mutation; canonical state is unchanged.", "Compare open attention to a complete canonical project reconciliation."
        return service.propose_plan(
            project_id=project_id, owner_client_id=actor.client_id, correlation_id=correlation,
            problem=problem, action_name=action, risk_class=descriptor.risk_class,
            evidence=evidence, payload=payload, expected_effect=expected_effect,
            rollback_strategy=rollback, verification_strategy=verification,
        )

    def repairs_get(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.operator_remediation import OperatorRemediationService
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        service = OperatorRemediationService(runtime.store, tenant_id=tenant_id)
        plan = service.get_plan(str(args.get("plan_id") or ""))
        if plan.get("project_id") != project_id or plan.get("owner_client_id") != actor.client_id:
            raise PlatformNotFoundError("Repair plan was not found in this assistant's project.")
        service.mark_stale_execution_uncertain(plan["id"])
        service.reconcile_uncertain(plan["id"])
        return service.verify_pending(plan["id"])

    def repairs_list(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.operator_remediation import OperatorRemediationService
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        service = OperatorRemediationService(runtime.store, tenant_id=tenant_id)
        return {"project_id": project_id, "items": service.list_plans(
            project_id=project_id, owner_client_id=actor.client_id,
            status=str(args.get("status") or "") or None,
            limit=max(1, min(int(args.get("limit") or 50), 100)),
        )}

    def repairs_apply(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.operator_remediation import OperatorRemediationService
        from app.services.platform_capabilities import allowed_capabilities
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        service = OperatorRemediationService(runtime.store, tenant_id=tenant_id)
        plan = service.get_plan(str(args.get("plan_id") or ""))
        if plan.get("project_id") != project_id or plan.get("owner_client_id") != actor.client_id:
            raise PlatformNotFoundError("Repair plan was not found in this assistant's project.")
        return service.execute_plan(plan["id"], actor_capabilities=set(allowed_capabilities(actor)), operation_actor=actor)

    def repairs_approve(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.operator_remediation import OperatorRemediationService, change_plan_fingerprint
        from app.services.platform_capabilities import allowed_capabilities
        approval = current_human_approval() or {}
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        service = OperatorRemediationService(runtime.store, tenant_id=tenant_id)
        plan = service.get_plan(str(args.get("plan_id") or ""))
        if plan.get("project_id") != project_id or plan.get("owner_client_id") != actor.client_id:
            raise PlatformNotFoundError("Repair plan was not found in this assistant's project.")
        subject = {"plan_id": plan["id"], "fingerprint": change_plan_fingerprint(plan)}
        if (approval.get("decision") != "approve" or approval.get("approval_subject") != subject
                or approval.get("approval_project_id") != project_id or plan["status"] != "awaiting_approval"):
            raise PlatformOperationError("A human approval for this exact repair plan is required.")
        service.resolve_approval(plan["id"], approve=True, decided_by=str(approval.get("approved_by") or _actor_label(actor)))
        return service.execute_plan(plan["id"], actor_capabilities=set(allowed_capabilities(actor)), operation_actor=actor)

    def runs_artifacts(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.platform_capabilities import require_capability
        from app.services.review_media import review_media_descriptors
        require_capability(actor, 'runs:read')
        tenant_id, project_id = _project(actor, args.get('project_id', ''))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        run = _run_for_project(engine, str(args['run_id']), project_id)
        stage_id = str(args.get('stage_id') or '')
        stages = [stage for stage in run['stages'] if not stage_id or stage['stage_id']==stage_id]
        if stage_id and not stages:
            raise PlatformNotFoundError('Stage was not found in this run.')
        def descriptors(stage):
            output = stage.get('output') or {}
            refs = [{'media_id':ref['artifact_id']} for ref in output.get('artifacts', [])
                    if isinstance(ref,dict) and ref.get('artifact_id')]
            return review_media_descriptors({'media_refs':refs,'output':output},
                tenant_id=tenant_id, project_id=project_id, actor=actor, run_id=run['id'], store=runtime.store)
        return {'run_id':run['id'], 'project_id':project_id, 'stages':[
            {'stage_id':stage['stage_id'], 'artifacts':descriptors(stage)} for stage in stages]}

    def runs_start(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        line = _line_for_project(engine, str(args.get("line_id") or ""), project_id)
        from app.services.line_inputs import check_inputs, missing_inputs_message, rule_inputs

        given = {} if args.get("vars") is None else args["vars"]
        if not isinstance(given, dict):
            raise PlatformValidationError("Run vars must be an object.")
        variables, extra = given, {}
        if args.get("automation_id"):
            from app.services.platform_capabilities import require_capability

            require_capability(actor, "automation:read")
            rule, from_rule = rule_inputs(runtime.store, tenant_id=tenant_id, project_id=project_id,
                                          automation_id=str(args["automation_id"]), given=given)
            variables = {**from_rule, **given}
            extra["inputs_from_rule"] = {"automation_id": rule["id"], "name": rule["name"], "vars": sorted(from_rule)}
        label = _actor_label(actor)
        continue_from = None
        if args.get("continue_from_run_id"):
            _run_for_project(engine, str(args["continue_from_run_id"]), project_id)
            continue_from = {"run_id": str(args["continue_from_run_id"]), "stage_id": str(args.get("continue_from_stage") or "")}
        if line["enabled"]:  # The engine itself refuses a disabled line.
            known, carried = variables, []
            if continue_from is not None:
                context, carried, _ = engine._continuation(line, project_id, variables, continue_from)
                known = context["vars"]
            missing, warnings = check_inputs(line["definition"], known, skip=carried, given=given)
            if missing and args.get("allow_missing") is not True:
                raise PlatformValidationError(missing_inputs_message(missing))
            if missing:
                warnings.insert(0, f"Started without: {', '.join(name for name, _ in missing[:20])}. The stages that read them fail.")
            if warnings:
                extra["warnings"] = warnings
        run = engine.start(line["id"], variables=variables, project_id=project_id,
                           actor={"user_id": label, "name": label, "client_id": actor.client_id},
                           continue_from=continue_from)
        return _run_started(run, args) | extra

    def runs_cancel(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        return _run_view(engine.cancel(str(args["run_id"]), actor_id=_actor_label(actor)), args)

    def runs_retry(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        return _run_view(engine.retry_stage(
            str(args["run_id"]), stage_id=str(args.get("stage_id") or ""),
            actor=actor, actor_id=_actor_label(actor),
            new_attempt=args.get("new_attempt",False),
        ), args)

    def runs_hold(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        return _run_view(engine.hold_run(
            str(args["run_id"]), reason=str(args.get("reason") or ""), actor_id=_actor_label(actor)), args)

    def runs_release(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        return _run_view(engine.release_run(str(args["run_id"]), actor_id=_actor_label(actor)), args)

    def _held_line_for_project(actor: CapabilityActor, args: dict[str, Any]) -> tuple[ProductionLineEngine, str]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        line = _line_for_project(engine, str(args.get("line_id") or ""), project_id)
        if line["project_id"] != project_id:
            # A shared line also runs for projects this connection may not see.
            raise PlatformNotFoundError("Only project-owned production lines can be held or released through this connection.")
        return engine, str(line["id"])

    def _line_hold_view(line: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in line.items() if key not in {"definition", "tenant_id"}}

    def lines_hold(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        engine, line_id = _held_line_for_project(actor, args)
        return _line_hold_view(engine.hold_line(
            line_id, reason=str(args.get("reason") or ""), actor_id=_actor_label(actor),
            include_active=args.get("include_active") is True))

    def lines_release(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        engine, line_id = _held_line_for_project(actor, args)
        return _line_hold_view(engine.release_line(
            line_id, release_runs=args.get("release_runs", True) is not False, actor_id=_actor_label(actor)))

    def reviews_list(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        pending = []
        lines: dict[str, tuple[str, dict[str, dict[str, Any]]]] = {}  # name, and per stage only its kind and label
        for run_id in engine.list_run_ids(project_id=project_id, status="waiting", limit=500):
            run = engine.get_run(run_id)  # One at a time: all of them together are tens of megabytes.
            if not run["current_stage"]:
                continue
            if run["line_id"] not in lines:
                line = engine.db.get_line(run["line_id"])
                lines[run["line_id"]] = (line["name"], {
                    str(item["id"]): {"kind": item.get("kind"), "label": item.get("label")} for item in line["definition"]["stages"]})
            line_name, line_stages = lines[run["line_id"]]
            stage = line_stages.get(run["current_stage"], {})
            stage_run = next((item for item in run["stages"] if item["stage_id"] == run["current_stage"]), {})
            output = stage_run.get("output", {}) if isinstance(stage_run, dict) else {}
            waiting = output.get("waiting", {}) if isinstance(output, dict) else {}
            if stage.get("kind") == "gate:review" or (isinstance(waiting, dict) and waiting.get("kind") == "review"):
                raw_items = (
                    waiting.get("items", output.get("items", []))
                    if isinstance(waiting, dict) and isinstance(output, dict)
                    else output.get("items", []) if isinstance(output, dict) else []
                )
                item_count = len(raw_items) if isinstance(raw_items, list) else 0
                pending.append({
                    "run_id": run["id"], "line_id": run["line_id"], "line_name": line_name,
                    "stage_id": run["current_stage"], "waiting_since": run["updated_at"],
                    "summary": waiting.get("summary") or waiting.get("title") or stage.get("label") or "Review needed",
                    "item_count": item_count,
                })
        return {"items": pending}

    def reviews_get(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        run = _run_for_project(engine, str(args.get("run_id") or ""), project_id)
        if run["status"] != "waiting" or not run["current_stage"]:
            raise PlatformConflictError("This run is not waiting for a review decision.")
        if args.get("stage_id") and str(args["stage_id"]) != run["current_stage"]:
            raise PlatformNotFoundError("Review stage was not found.")
        stage = engine._stage(run["id"], run["current_stage"])
        from app.services.run_diagnostics import compact_run

        return {
            "run": compact_run(run, events=3) | {"verbose_hint": "runs.get reads the outputs and the history of this run."},
            "stage": _review_stage(stage), "items": _items_for_review(engine, run, actor),
        }

    def reviews_decide(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        approval = current_human_approval()
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        run_id = str(args.get("run_id") or "")
        run = _run_for_project(engine, run_id, project_id)
        if str(args.get("stage_id") or "") != run["current_stage"]:
            raise PlatformConflictError("The review stage is no longer current.")
        run = engine.assert_assistant_review_allowed(run_id)
        decision = str((approval or {}).get("decision") or args.get("decision") or "")
        reason = str((approval or {}).get("reason") or args.get("reason") or "").strip()
        if decision not in {"approve", "reject"}:
            raise PlatformValidationError("Decision must be approve or reject.")
        if decision == "reject" and not reason:
            raise PlatformValidationError("A reason is required to reject a review.")
        label = str((approval or {}).get("approved_by") or _actor_label(actor))
        stage = engine._stage(run_id, run["current_stage"])
        stage_run = next((item for item in run["stages"] if item["stage_id"] == run["current_stage"]), {})
        output = stage_run.get("output", {}) if isinstance(stage_run, dict) else {}
        waiting = output.get("waiting", {}) if isinstance(output, dict) else {}
        context = {"tenant_id": tenant_id, "project_id": project_id, "user_id": label, "role": "editor", "synthetic": False}
        if isinstance(waiting, dict) and waiting.get("kind") == "review":
            items = _items_for_review(engine, run, actor)
            if not items:
                raise PlatformValidationError("No review items are available to decide.")
            decisions = [{
                "id": item["id"], "decision": "approved" if decision == "approve" else "refused",
                "reason": reason if decision == "reject" else "",
            } for item in items]
            from app.routers.production_lines import submit_operation_review

            try:
                result = submit_operation_review(run_id, {"items": decisions}, context=context)
            except Exception as exc:
                detail = getattr(exc, "detail", "Review decision failed.")
                raise PlatformOperationError(str(detail)) from exc
            return {"decision": decision, "run": _run_view(result["run"], args)}
        if stage.get("kind") != "gate:review":
            raise PlatformValidationError("This run is not waiting for a review decision.")
        continued = engine.continue_run(
            run_id, value={"approved": decision == "approve", "reason": reason},
            actor={"user_id": label, "name": label, "client_id": actor.client_id}, actor_id=label,
            decision_source="telegram" if str((approval or {}).get("approved_by") or "").startswith("telegram:") else "assistant",
        )
        return {"decision": decision, "run": _run_view(continued, args)}

    def operations_search(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        from app.services.automation_plans import public_operation_cards
        from app.services.integration_operations import build_tenant_operation_catalog

        operation_directory = build_tenant_operation_catalog(tenant_id)
        query = str(args.get("query") or "").strip()
        if len(query) > 200:
            raise PlatformValidationError("Operation search queries are limited to 200 characters.")
        limit = max(1, min(int(args.get("limit") or 20), 50))
        candidates = operation_directory.search(actor, project_id=project_id, query=query, limit=50,
                                    compact=True, include_schema=True)
        include_examples = args.get("include_development_examples") is True
        examples = [item for item in candidates if item.get("purpose") == "development_example"]
        eligible = candidates if include_examples else [item for item in candidates if item.get("purpose") != "development_example"]
        items = public_operation_cards(eligible[:limit])
        return {
            "project_id": project_id, "items": items,
            "search_scope": "installed_authorized_operations",
            "development_examples_hidden": 0 if include_examples else len(examples),
            "next_action": "Inspect schemas and validate the complete proposal with automation.preflight." if items else
                "No matching authorized production operation. Check connection permissions first: approved MCP read tools require mcp:client:use. If software is missing, inspect catalogue or managed-source setup readiness. Do not substitute development examples or request plan approval.",
        }

    def operations_read(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.integration_operations import build_tenant_operation_catalog
        tenant_id, project_id = _project(actor, str(args.get('project_id') or ''))
        catalog = build_tenant_operation_catalog(tenant_id)
        operation_id = str(args['operation_id'])
        descriptor = catalog.describe(actor, project_id=project_id, operation_id=operation_id)
        if (descriptor.get('source') not in {'mcp_discovery', 'service_contract', 'native_runtime'}
                or descriptor.get('read_only') is not True or descriptor.get('risk_class') != 'READ_ONLY'
                or descriptor.get('destructive') or descriptor.get('requires_approval')):
            raise PlatformOperationError('This endpoint only invokes approved read-only operations. Use a reviewed workflow for other operations.')
        arguments = dict(args['arguments'])
        if 'project_id' in arguments and arguments['project_id'] != project_id:
            raise PlatformValidationError('Operation arguments do not match the requested project.')
        if descriptor.get('source') in {'service_contract', 'native_runtime'}:
            arguments['project_id'] = project_id
        return catalog.invoke(actor, project_id=project_id, operation_id=operation_id, arguments=arguments,
                              read_revision=descriptor['revision'], invocation_key=uuid.uuid4().hex)

    def automation_preflight(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        from app.models.automation_plans import AutomationPlanEditInput, AutomationPlanInput
        from app.services.automation_plans import AutomationPlanService, definition_sha256, issue_preflight_receipt, preflight_definition
        from app.services.integration_operations import build_tenant_operation_catalog

        proposal = {key: value for key, value in args.items() if key in {
            "objective", "line_name", "definition", "constraints", "plan_id", "expected_revision",
        }}
        proposal["project_id"] = project_id
        base: dict[str, Any] | None = None
        try:
            if args.get("edits") is not None:
                if args.get("definition"):
                    raise PlatformValidationError("Send either definition or edits, not both.")
                # The reply shows parts of the version the edits start from.
                require_capability(actor, "lines:read" if args.get("base_line_id") else "automation:read")
                proposal, base = AutomationPlanService(runtime.store).edited_proposal(
                    {key: value for key, value in (args | {"project_id": project_id}).items() if key in AutomationPlanEditInput.model_fields},
                    tenant_id=tenant_id, project_id=project_id)
            else:
                if not args.get("definition") or any(args.get(key) for key in ("base_plan_hash", "base_line_id", "base_definition_sha256")):
                    raise PlatformValidationError("Send the complete definition for a new line, or edits with the exact version they start from.")
                proposal = AutomationPlanInput.model_validate(proposal).model_dump(exclude_none=True)
        except (PlatformNotFoundError, PlatformOperationError):
            raise
        except Exception as exc:
            return {"project_id": project_id, "status": "blocked", "issues": [{"code": "invalid_proposal", "message": str(exc)}], "next_action": "Correct the proposal and repeat preflight. Do not call automation.plan."}
        result = {"project_id": project_id, **preflight_definition(
            proposal["definition"], constraints=proposal["constraints"],
            operation_directory=build_tenant_operation_catalog(tenant_id),
            operation_actor=actor, project_id=project_id,
        )}
        if result["issues"]:
            result["next_action"] = "Resolve the listed prerequisites, then repeat preflight. Do not request plan approval, substitute example operations, or silently drop requested workflow stages."
            return result
        try:
            result["preflight_receipt"] = issue_preflight_receipt(proposal, tenant_id=tenant_id, client_id=actor.client_id)
            from app.services.automation_plans import PreflightReceiptStore

            result["receipt_ref"] = PreflightReceiptStore(runtime.store).save(
                result["preflight_receipt"], proposal, tenant_id=tenant_id, client_id=actor.client_id,
            )
        except PlatformValidationError as exc:
            result["status"] = "blocked"
            result["issues"].append({"code": "proposal_too_large", "message": str(exc)})
            return result
        result["definition_sha256"] = definition_sha256(result["normalized_definition"])
        if base is not None:
            from app.services.json_edits import change_page, changes
            result["base"] = {key: value for key, value in base.items() if key != "definition"}
            result.update(change_page(changes(base["definition"], result["normalized_definition"])))
        result["proposal_summary"] = {"line_name": proposal["line_name"], "objective": proposal["objective"], "stage_count": len(proposal["definition"]["stages"])}
        result["next_action"] = "Show the validated proposal to the user. Pass only receipt_ref (or the full preflight_receipt) to automation.plan to save it. It expires in 10 minutes, can be used once, and is not execution approval."
        return result

    def automation_preflight_short(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        asked = {"include": args.get("include")}
        wanted(asked, "definition", "receipt")
        return preflight_reply(automation_preflight(actor, {key: value for key, value in args.items() if key != "include"}), asked)

    def automation_plan(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.automation_plans import AutomationPlanService, PreflightReceiptStore
        from app.services.integration_operations import build_tenant_operation_catalog

        # MCP transports may send every declared property, absent ones as null.
        args = {key: value for key, value in args.items() if value is not None}
        # Legacy cached calls with a raw definition cannot bypass preflight.
        if set(args) not in ({"preflight_receipt"}, {"receipt_ref"}):
            raise PlatformValidationError("automation.plan accepts only receipt_ref or preflight_receipt from automation.preflight. Refresh tool discovery and run automation.preflight first; do not submit raw definitions for approval.")
        tenant_id = str(actor.tenant_id or DEFAULT_TENANT_ID)
        receipts = PreflightReceiptStore(runtime.store)
        proposal, claimed = receipts.claim(
            tenant_id=tenant_id, client_id=actor.client_id,
            receipt_ref=args.get("receipt_ref"), receipt=args.get("preflight_receipt"),
        )
        try:
            _, project_id = _project(actor, proposal.get("project_id", ""))
            return plan_reply(AutomationPlanService(runtime.store).create_or_revise(
                proposal, tenant_id=tenant_id, created_by=_actor_label(actor),
                originating_client_id=actor.client_id,
                operation_directory=build_tenant_operation_catalog(tenant_id), operation_actor=actor,
            ))
        except BaseException:
            receipts.release(tenant_id=tenant_id, ref=claimed)
            raise

    def automation_get_plan(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        from app.services.automation_plans import AutomationPlanService

        return plan_reply(AutomationPlanService(runtime.store).get_plan(
            str(args.get("plan_id") or ""), tenant_id=tenant_id, project_id=project_id,
        ), args)

    def automation_apply(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        from app.services.automation_plans import AutomationPlanService
        from app.services.integration_operations import build_tenant_operation_catalog

        operation_directory = build_tenant_operation_catalog(tenant_id)
        return plan_reply(AutomationPlanService(runtime.store).apply_preview(
            str(args.get("plan_id") or ""), tenant_id=tenant_id, project_id=project_id,
            revision=int(args.get("revision") or 0), plan_hash=str(args.get("plan_hash") or ""),
            created_by=_actor_label(actor), operation_directory=operation_directory, operation_actor=actor,
        ))

    def automation_authorize(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
        tenant_id, project_id = _project(actor, args.get("project_id", ""))
        from app.services.automation_plans import AutomationPlanService

        return plan_reply(AutomationPlanService(runtime.store).authorize(
            str(args.get("plan_id") or ""), tenant_id=tenant_id, project_id=project_id,
            revision=int(args.get("revision") or 0), plan_hash=str(args.get("plan_hash") or ""),
            approved_by=str(approval.get("approved_by") or _actor_label(actor)),
        ))

    line_id_schema = obj | {"required": ["line_id"], "properties": {"line_id": {"type": "string"}, **project_schema["properties"]}}
    run_schema = obj | {"required": ["run_id"], "properties": {"run_id": {"type": "string"}, **project_schema["properties"]}}
    part_properties = {
        "path": {"type": "string", "maxLength": 500, "description": "One value only, for example args_template.prompt or /args_template/prompt."},
        "offset": {"type": "integer", "minimum": 0, "description": "First byte of that value; next_offset gives the next one."},
        "length": {"type": "integer", "minimum": 1, "maximum": MAX_PART_BYTES, "description": "Bytes to return; default 65,536."},
    }

    def include_property(*parts: str) -> dict[str, Any]:
        return {"include": {"type": "array", "items": {"type": "string", "enum": list(parts)}, "description": "Parts to add to the short answer."}}

    line_get_schema = line_id_schema | {"properties": {
        **line_id_schema["properties"], **include_property("definition"),
        "stage_id": {"type": "string", "description": "Only this stage of the definition."}, **part_properties}}
    run_view_schema = obj | {"required": ["run_id"], "properties": {
        "run_id": {"type": "string"}, "verbose": {"type": "boolean", "default": False}, **project_schema["properties"]}}
    run_get_schema = run_view_schema | {"properties": {
        **run_view_schema["properties"], **include_property("vars", "outputs", "timeline"),
        "stage_id": {"type": "string", "description": "Only this stage; path then starts at output, error or progress."},
        **part_properties, "path": {"type": "string", "maxLength": 500, "description": "One value only, for example vars.topic or stages.write.output."}}}
    hold_reason_schema = {"type": "string", "minLength": 1, "maxLength": 500,
                          "description": "Why it is held. Shown to everyone who looks at the run or line."}
    repair_inspect_schema = obj | {"properties": {
        **project_schema["properties"],
        "component_id": {"type": "string", "maxLength": 96, "description": "Optional component from the diagnostic registry."},
        "run_id": {"type": "string", "maxLength": 160, "description": "Optional authorized production run whose failed stages should be summarized; requires runs:read in addition to system:diagnostics."},
        "stage_offset": {"type": "integer", "minimum": 0, "default": 0},
        "page_size": {"type": "integer", "minimum": 1, "maximum": 32, "default": 32},
        "attention_offset": {"type": "integer", "minimum": 0, "default": 0},
    }}
    repair_prepare_schema = obj | {"required": ["action_name"], "properties": {
        **project_schema["properties"],
        "action_name": {"type": "string", "enum": ["runs.retry_stage", "jobs.retry_failed", "resources.reconcile_attention", "source_runtimes.promote", "source_runtimes.rollback", "runs.resume_after_source_promotion"]},
        "run_id": {"type": "string", "maxLength": 160}, "stage_id": {"type": "string", "maxLength": 160},
        "job_id": {"type": "string", "pattern": "^job_[a-f0-9]{24}$"},
        "runtime_id": {"type": "string", "pattern": "^srt_[a-f0-9]{32}$"},
        "integration_id": {"type": "string", "minLength": 1, "maxLength": 160},
        "connection_id": {"type": "string", "minLength": 1, "maxLength": 100},
        "verification_id": {"type": "string", "pattern": "^sck_[a-f0-9]{32}$"},
        "deployment_id": {"type": "string", "pattern": "^srd_[a-f0-9]{32}$"},
        "promotion_id": {"type": "string", "pattern": "^srd_[a-f0-9]{32}$", "description": "Deployment transition ID returned as deployment_id by the verified promotion; not its repair plan ID."},
        "promotion_plan_id": {"type": "string", "pattern": "^ocp_[a-f0-9]{24}$", "description": "Verified source_runtimes.promote repair plan ID. Workflow recovery also requires its promotion_id transition."},
    }}
    repair_plan_schema = obj | {"required": ["plan_id"], "properties": {
        **project_schema["properties"], "plan_id": {"type": "string", "pattern": "^ocp_[a-f0-9]{24}$"},
    }}
    repair_statuses = ["proposed", "awaiting_approval", "approved", "executing", "awaiting_verification", "uncertain", "rejected", "applied", "verified", "apply_failed", "rolled_back", "escalated", "blocked_attempt_limit"]
    repair_list_schema = obj | {"properties": {
        **project_schema["properties"],
        "status": {"type": "string", "enum": repair_statuses},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
    }}
    review_schema = obj | {"required": ["run_id"], "properties": {"run_id": {"type": "string"}, "stage_id": {"type": "string"}, **project_schema["properties"]}}
    decision_schema = obj | {"required": ["run_id", "stage_id", "decision"], "properties": {
        "run_id": {"type": "string"}, "stage_id": {"type": "string"},
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "reason": {"type": "string"}, **project_schema["properties"],
    }}
    operations_schema = obj | {"properties": {
        "project_id": {"type": "string"}, "query": {"type": "string", "maxLength": 1000},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "include_development_examples": {"type": "boolean", "default": False, "description": "Only enable when the user explicitly asks to inspect development fixtures. They do not implement production research, generation, browser QA or packaging."},
    }}
    plan_schema = obj | {"required": ["objective"], "properties": {
        "project_id": {"type": "string", "minLength": 1},
        "objective": {"type": "string", "minLength": 1, "maxLength": 2000, "description": "What the line is for, or why it changes. The person who approves reads it."},
        "line_name": {"type": "string", "minLength": 1, "maxLength": 200, "description": "Required with definition. With edits it stays the same unless given."},
        "edits": EDITS_SCHEMA,
        "base_plan_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$", "description": "With edits, plan_id and expected_revision: the plan_hash of that revision, which the edits start from."},
        "base_line_id": {"type": "string", "minLength": 1, "maxLength": 160, "description": "With edits, instead of plan_id: the existing line they start from. Its plan gets a new revision; the line itself stays as it is."},
        "base_definition_sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$", "description": "With base_line_id: definition_sha256 from lines.get."},
        "definition": {
            "default": None,
            "type": "object", "required": ["stages"], "additionalProperties": False,
            "properties": {
                "review_by": {"type": "string", "enum": ["dashboard", "dashboard_or_assistant", "telegram"],
                              "description": "This field belongs inside definition. Use telegram for Telegram-only decisions on generic gate:review stages. It does not route software installation or deployment approvals."},
                "corrections": {"type": "object", "description": "Optional: which file of a finished run may be changed and where the line runs again from (docs: Correcting a finished result)."},
                "stages": {"type": "array", "minItems": 1, "maxItems": 100, "items": {
                    "type": "object", "required": ["id", "kind"],
                    "properties": {
                        "id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["operation", "stepped_operation", "async_operation", "for_each", "map", "gate:choice", "gate:review", "notify", "condition"]},
                        "operation_id": {"type": "string", "description": "Exact ID returned by installed operation discovery. For operation, stepped_operation, and async_operation stages this alone identifies the operation; Lynewright resolves and stores its contract and operation name."},
                        "contract": {"type": "string", "description": "Use the exact contract returned by operations.search when specifying an operation by name."},
                        "operation": {"type": "string", "description": "Use the exact operation name returned by operations.search when specifying an operation by contract and name."},
                        "args_template": {"oneOf": [{"type": "object"}, {"type": "string", "pattern": r"^\{\{\s*[a-zA-Z0-9_.-]+\??\s*\}\}$"}], "description": "Use a JSON object, not JSON encoded inside a string. The only allowed string is a whole context reference such as {{run.vars.input}} or {{stages.stage_id.output}}."},
                        "items_template": {"type": ["array", "string"], "description": "Required for gate:review. Items or a reference to previous stage outputs."},
                    },
                }},
            },
            "description": "The complete line. Needed for a new line; to change an existing one send edits instead. Place review_by inside this definition object, not at the request root. For operation, stepped_operation, and async_operation stages, use kind and the exact operation_id from operations.search (Lynewright resolves contract and operation automatically); alternatively copy both contract and operation from the same result. Match args_template to that operation's returned input schema. Use items_template for gate:review; do not use type, params, or a review_gate type. Workflow review_by:telegram applies to generic run review gates. Software deployment approval is a separate human action requested through deployments.approve in the connected client or its linked Telegram reviewer. Validate through automation.preflight before requesting plan approval.",
        },
        "constraints": {"type": "object", "description": "Planning metadata only. Values such as max_repairs do not implement runtime behavior."},
        "plan_id": {"type": "string", "pattern": "^apl_[a-f0-9]{32}$"},
        "expected_revision": {"type": "integer", "minimum": 1},
    }}
    plan_reference_schema = obj | {"required": ["plan_id"], "properties": {
        "plan_id": {"type": "string", "pattern": "^apl_[a-f0-9]{32}$"},
        **project_schema["properties"],
    }}
    apply_schema = obj | {"required": ["plan_id", "revision", "plan_hash"], "properties": {
        "plan_id": {"type": "string", "pattern": "^apl_[a-f0-9]{32}$"},
        "revision": {"type": "integer", "minimum": 1},
        "plan_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
        **project_schema["properties"],
    }}
    tools = [
        ("environments.create", "environments:create", "Create an empty tenant workspace after human approval and bind this OAuth application/user to it, including renewed sign-ins. Does not copy integrations, credentials, workers or workflows. Shared VPS, not a host sandbox. One environment per application/user; replay returns the same environment.", environments_create, obj | {"required": ["name"], "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 100}, **project_schema["properties"]}}, False, True),
        ("assistant.context", "system:read", "Discover the connection's authorized projects, default project, effective permissions, and setup guidance. Start here for a new workflow; users do not need to know project IDs.", assistant_context, obj, True, False),
        ("lines.list", "lines:read", "List production lines in the authorized project, without their definitions. Use lines.get for one full definition.", lines_list, project_schema, True, False),
        ("lines.get", "lines:read", "Get a line: its required and optional inputs, and its stages with their sizes. stage_id or path reads one part; include=['definition'] everything.", lines_get, line_get_schema, True, False),
        ("lines.delete", "lines:delete", "Request human approval to delete one exact project-owned production line. Refuses active runs. Preserves run history, managed files and installed integrations.", lines_delete, line_id_schema, False, True),
        ("automation.activate", "automation:activate", "Request human approval in this AI conversation or the linked Telegram reviewer to enable one exact project line revision. Activation does not start a run.", automation_activate, line_id_schema, False, True),
        ("runs.list", "runs:read", "List runs with optional line/status filters: status, stages, errors and the last event. Use runs.get for one run; verbose=true there adds stage outputs and the full timeline.", runs_list, obj | {"properties": {
            "project_id": {"type": "string"}, "line_id": {"type": "string"},
            "status": {"type": "string", "enum": list(RUN_STATUSES)}, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        }}, True, False),
        ("runs.get", "runs:read", "Get a compact run summary: stage statuses, attempts, errors, sizes and the last events. stage_id or path reads one value; include adds the run's vars, all outputs or the timeline, with secrets hidden.", runs_get, run_get_schema, True, False),
        ("runs.diagnose", "runs:read", "Explain a stuck or failed run compactly: per stage status, attempts, last event age, step-queue row, executor job id/lifecycle/exit code/reason and a redacted 40-line log tail, plus a why_stuck hint.", runs_diagnose, run_schema, True, False),
        ("repairs.inspect", "system:diagnostics", "Read scoped component health and, with runs:read, bounded failure evidence from one authorized run. Failed-stage error text is redacted, marked untrusted, and limited to 1,000 characters. This is diagnosis only; it does not prepare, approve, or apply a repair.", repairs_inspect, repair_inspect_schema, True, False),
        ("repairs.prepare", "system:diagnostics", "Persist a project-scoped failed-stage/job retry, resource reconciliation, source promotion/rollback, or eligible workflow recovery proposal. Recovery requires both the verified promotion_plan_id (ocp_) and its deployment transition promotion_id (srd_). Preparation does not execute the action.", repairs_prepare, repair_prepare_schema, False, False),
        ("repairs.get", "system:diagnostics", "Read one repair plan owned by this MCP client; pending verification is refreshed from the exact target operation.", repairs_get, repair_plan_schema, True, False),
        ("repairs.list", "system:diagnostics", "List this MCP client's durable repair plans in the authorized project.", repairs_list, repair_list_schema, True, False),
        ("repairs.apply", "system:diagnostics", "Apply a persisted repair plan through the registered action policy. Approval-required plans remain pending until repairs.approve records an exact human decision.", repairs_apply, repair_plan_schema, False, True),
        ("repairs.approve", "system:diagnostics", "For a proposed plan, first verify policy requires approval, then request a human decision for that exact plan through MCP elicitation or the linked Telegram reviewer. Approval executes the registered action; it never bypasses policy.", repairs_approve, repair_plan_schema, False, True),
        ('runs.artifacts', 'media:read', 'Get short-lived preview/download links for managed artifacts explicitly referenced by this authorized run. Requires runs:read and media:read. Optionally select a stage; use this to retrieve the completed output package without rerunning it.', runs_artifacts, review_schema, True, False),
        ("runs.start", "runs:start", "Start a production line with the supplied variables. Answers at once with a job_id (the run id), accepted and next_step, while the server does the work; follow it with runs.get. Every call starts a new run, so if a reply is lost, check runs.list first. To continue a failed or cancelled run instead of starting over (for example on a corrected revision of its line), pass continue_from_run_id: the new run reuses that run's finished results for every stage before continue_from_stage (default: its first unfinished stage) and starts there; those earlier stages must be defined identically in both lines, and vars then only override that run's variables (give a new value to any variable used as an idempotency key by the stages that run again). An approval already given is reused only for the same content: when the inputs or the steps after it changed, the new run asks the person again first and the answer says so in approval_note. Refuses when an input that every run needs is missing. automation_id fills vars as that rule would, for a start by hand.", runs_start, obj | {"required": ["line_id"], "properties": {
            "line_id": {"type": "string"}, "project_id": {"type": "string"}, "vars": {"type": "object"},
            "automation_id": {"type": "string", "pattern": "^oam_[a-f0-9]{24}$", "description": "Take the inputs this rule would give now (automation.list_rules); vars win. Needs automation:read."},
            "allow_missing": {"type": "boolean", "default": False, "description": "true starts although required inputs are missing."},
            "continue_from_run_id": {"type": "string"}, "continue_from_stage": {"type": "string"},
            "verbose": {"type": "boolean", "default": False},
        }}, False, False),
        ("runs.cancel", "runs:cancel", "Cancel an active run. Returns the compact run view (verbose=true for everything).", runs_cancel, run_view_schema, False, True),
        ("runs.retry_stage", "runs:retry", "Retry a failed stage. Default preserves downstream idempotency. After reconciling the previous outcome, new_attempt=true explicitly re-executes a failed operation with a fresh idempotency key and may repeat effects. Never use it to hide an unknown outcome.", runs_retry, obj | {"required": ["run_id", "stage_id"], "properties": {
            "run_id": {"type": "string"}, "stage_id": {"type": "string"}, "new_attempt":{"type":"boolean","default":False},
            "verbose": {"type": "boolean", "default": False}, **project_schema["properties"],
        }}, False, False),
        ("runs.hold", "runs:retry", "Hold an active run, for example while something is fixed. The stage already in flight finishes and its result is stored; no further stage starts until runs.release. Review decisions are still recorded and runs.cancel still works. Holding a held run changes nothing; a finished run is refused.", runs_hold, obj | {"required": ["run_id", "reason"], "properties": {
            "run_id": {"type": "string"}, "reason": hold_reason_schema,
            "verbose": {"type": "boolean", "default": False}, **project_schema["properties"],
        }}, False, False),
        ("runs.release", "runs:retry", "Lift the hold of a run; it continues from exactly where it stopped. Releasing a run that is not held changes nothing. A run that failed while held needs runs.retry_stage after the release.", runs_release, run_view_schema, False, False),
        ("lines.hold", "runs:retry", "Hold a project-owned production line: every new start (manual, assistant, automation rule or event) still creates a run, but that run is held from the beginning and starts nothing. include_active=true also holds the runs the line has now. Review gates and publish approvals are not changed.", lines_hold, obj | {"required": ["line_id", "reason"], "properties": {
            "line_id": {"type": "string"}, "reason": hold_reason_schema,
            "include_active": {"type": "boolean", "default": False}, **project_schema["properties"],
        }}, False, False),
        ("lines.release", "runs:retry", "Lift the hold of a production line. By default also releases the runs this line hold caused to be held, all at once; runs held individually stay held. release_runs=false keeps those runs held so they can be released one at a time with runs.release.", lines_release, obj | {"required": ["line_id"], "properties": {
            "line_id": {"type": "string"},
            "release_runs": {"type": "boolean", "default": True}, **project_schema["properties"],
        }}, False, False),
        ("reviews.list", "reviews:read", "List waiting review gates in the authorized project.", reviews_list, project_schema, True, False),
        ("reviews.get", "reviews:read", "Get a waiting review item and short-lived media links.", reviews_get, review_schema, True, False),
        ("reviews.decide", "reviews:decide", "Request a human approve or reject decision through standard MCP elicitation, or the linked Telegram reviewer if the client cannot present it. Assistant supplied decisions are ignored.", reviews_decide, decision_schema, False, True),
    ]
    if include_automation:
        def catalogue_search(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
            _project(actor, str(args.get("project_id") or ""))
            from app.services.catalogue import CatalogueService
            query = str(args.get("query") or "").casefold()
            catalogue = CatalogueService()
            status = catalogue.status()
            entries = catalogue.list_installable()
            tokens = {token for token in query.replace("_", " ").replace("-", " ").split() if token}
            matches = []
            for entry in entries:
                searchable = " ".join(str(entry.get(key, "")) for key in ("id", "name", "summary", "description", "licence")).casefold()
                if not tokens or tokens.issubset(set(searchable.replace("_", " ").replace("-", " ").split())) or all(token in searchable for token in tokens):
                    matches.append(entry)
            return {"entries": [{key: entry[key] for key in (
                "id", "version", "name", "summary", "kind", "description", "licence", "limits", "permissions", "requires_operator_setup",
            ) if key in entry} for entry in matches[:50]],
                "catalogue_status": status["status"],
                "catalogue_serial": status.get("serial"),
                "catalogue_fetched_at": status.get("fetched_at"),
                "catalogue_error": status.get("last_error"),
                "total_entries": len(entries), "match_count": len(matches),
                "search_complete": status["status"] == "ready",
                "no_matches_reason": ("The trusted catalogue is unavailable or stale; zero results are inconclusive."
                                      if status["status"] != "ready" else
                                      "The trusted catalogue has no matching installable entry." if not matches else None),
                "supported_staging_kinds": ["package", "container"],
                "next_action": ("Explain that the trusted catalogue is unavailable or stale and retry after an administrator restores it."
                                if status["status"] != "ready" else
                                "No signed match was found; if this setup has integrations:discover, search public projects and inspect candidates."
                                if not matches else
                                "Review an exact signed result and prepare its version. Staging does not deploy or enable a runtime."),
                "external_project_installation": "This service stages signed catalogue artifacts only; an empty catalogue is not a verdict on source installation. For inspected single-package npm MCP projects, discover deployments.workers and use the separately approved source_builds and source_runtimes lanes when fresh capabilities are available. Those lanes do not expose arbitrary host commands or execute repository Dockerfiles."}

        def install_requests(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.integration_host import management_service
            from app.services.integration_install_requests import IntegrationInstallRequests
            tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
            return IntegrationInstallRequests(
                management_service(tenant_id, _actor_label(actor), server_admin=acts_for_server_admin(PlatformStore(), actor)),
                project_id=project_id, client_id=actor.client_id,
            )

        def prepare_install(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
            return install_requests(actor, args).prepare(str(args["integration_id"]), str(args["version"]))

        def apply_install(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
            approval = current_human_approval()
            if not approval or approval.get("decision") != "approve":
                raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
            tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
            from app.services.integration_host import management_service
            from app.services.integration_install_requests import IntegrationInstallRequests

            requests = IntegrationInstallRequests(
                management_service(tenant_id, str(approval.get("approved_by") or _actor_label(actor)),
                                   server_admin=acts_for_server_admin(PlatformStore(), actor)),
                project_id=project_id, client_id=actor.client_id,
            )
            return requests.apply(str(args["request_id"]), str(args["summary_hash"]))

        def install_status(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
            return install_requests(actor, args).get(str(args["request_id"]))

        def source_service(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.source_builds import SourceBuilds
            tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
            return SourceBuilds(runtime.store, tenant_id=tenant_id), project_id

        def source_prepare(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = source_service(actor, args)
            return service.prepare(draft_id=str(args["draft_id"]), worker_id=str(args["worker_id"]),
                                   project_id=project_id, client_id=actor.client_id, actor=_actor_label(actor), options=args["options"])

        def source_get(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = source_service(actor, args)
            return service.get(str(args["build_id"]), project_id=project_id, client_id=actor.client_id)

        def source_list(actor,args):
            service,project_id=source_service(actor,args)
            return service.list(project_id=project_id,client_id=actor.client_id)

        def inspect_public_image(actor,args):
            from execution_contracts.oci_acquisition import PublicOCI
            _project(actor,str(args.get('project_id') or ''))
            return PublicOCI.inspect(str(args['reference']),str(args['target_platform']))

        def source_approve(actor: CapabilityActor, args: dict[str, Any]):
            approval = current_human_approval()
            if not approval or approval.get("decision") != "approve":
                raise PlatformOperationError("A human decision through MCP elicitation or the linked Telegram reviewer is required for source execution.")
            service, project_id = source_service(actor, args)
            return service.approve(str(args["build_id"]), intent_hash=str(args["intent_hash"]),
                                   project_id=project_id, client_id=actor.client_id, actor=str(approval["approved_by"]))

        def source_cancel(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = source_service(actor, args)
            return service.cancel(str(args["build_id"]), project_id=project_id, client_id=actor.client_id)

        def source_release(actor,args):
            service,project_id=source_service(actor,args)
            return service.release(str(args['build_id']),project_id=project_id,client_id=actor.client_id,actor=_actor_label(actor))

        def runtime_service(actor, args):
            from app.services.source_runtimes import SourceRuntimes
            tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
            return SourceRuntimes(runtime.store, tenant_id=tenant_id), project_id

        def runtime_prepare(actor, args):
            service, project_id = runtime_service(actor, args)
            return service.prepare(str(args["build_id"]), project_id=project_id, client_id=actor.client_id, environment=args.get("environment"), hosting=args.get("hosting"))

        def runtime_get(actor, args):
            service, project_id = runtime_service(actor, args)
            return service.get(str(args["runtime_id"]), project_id=project_id, client_id=actor.client_id)

        def runtime_list(actor,args):
            service,project_id=runtime_service(actor,args)
            return service.list(project_id=project_id,client_id=actor.client_id)

        def runtime_approve(actor, args):
            approval = current_human_approval()
            if not approval or approval.get("decision") != "approve":
                raise PlatformOperationError("An exact human runtime deployment decision is required.")
            service, project_id = runtime_service(actor, args)
            return service.approve(str(args["runtime_id"]), project_id=project_id, client_id=actor.client_id,
                                   intent_hash=str(args["intent_hash"]), actor=str(approval["approved_by"]))

        def runtime_stop(actor, args):
            service, project_id = runtime_service(actor, args)
            return service.stop(str(args["runtime_id"]), project_id=project_id, client_id=actor.client_id)

        def runtime_discover(actor, args):
            service, project_id = runtime_service(actor, args)
            return service.discover(str(args["runtime_id"]), project_id=project_id, client_id=actor.client_id)

        def runtime_create_draft(actor, args):
            service, project_id = runtime_service(actor, args)
            return service.create_draft(str(args["runtime_id"]), project_id=project_id, client_id=actor.client_id, actor=_actor_label(actor))

        def runtime_deployment(actor, args):
            service, project_id = runtime_service(actor, args)
            from app.services.platform_capabilities import require_capability
            require_capability(actor, "integrations:discover")
            return service.deployment_status(
                integration_id=str(args["integration_id"]), connection_id=str(args["connection_id"]),
                project_id=project_id, client_id=actor.client_id,
            )

        def runtime_verify_candidate(actor, args):
            approval = current_human_approval() or {}
            service, project_id = runtime_service(actor, args)
            preview = service.check_preview(
                str(args["runtime_id"]), integration_id=str(args["integration_id"]),
                connection_id=str(args["connection_id"]), project_id=project_id,
                client_id=actor.client_id, checks=args["checks"],
            )
            subject = {key: preview[key] for key in (
                "runtime_id", "candidate_intent_hash", "integration_id", "connection_id", "active_runtime_id",
                "active_revision", "check_fingerprint", "contract_fingerprint", "contract_matches", "checks_supported",
            )}
            if (approval.get("decision") != "approve" or approval.get("approval_subject") != subject
                    or approval.get("approval_project_id") != project_id):
                raise PlatformConflictError("A human must approve this exact candidate check and active revision.")
            return service.run_functional_checks(
                str(args["runtime_id"]), integration_id=str(args["integration_id"]),
                connection_id=str(args["connection_id"]), project_id=project_id,
                client_id=actor.client_id, checks=args["checks"], expected_preview=preview,
            )

        def source_storage_service(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.source_storage_cleanup import SourceStorageCleanup
            tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
            return SourceStorageCleanup(runtime.store, tenant_id=tenant_id, project_id=project_id)

        def source_storage_plan(actor: CapabilityActor, args: dict[str, Any]):
            return source_storage_service(actor, args).plan(args.get("draft_ids"))

        def source_storage_cleanup(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.platform_capabilities import require_capability
            # The tool is listed under connections:request-setup; deletion also needs media:delete.
            require_capability(actor, "media:delete")
            service = source_storage_service(actor, args)
            cleanup_hash = str(args.get("cleanup_hash") or "")
            if service.find_applied(cleanup_hash) is not None:
                # Resumes only file removal already approved and journalled for this exact hash.
                return service.execute(cleanup_hash, draft_ids=args.get("draft_ids"), approval_subject_value=None)
            approval = current_human_approval()
            if not approval or approval.get("decision") != "approve":
                raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
            if approval.get("approval_project_id") != service.project_id:
                raise PlatformConflictError("The approval does not match this project. Plan the cleanup again and request approval.")
            return service.execute(
                cleanup_hash, draft_ids=args.get("draft_ids"),
                approval_subject_value=approval.get("approval_subject"),
                approved_by=str(approval.get("approved_by") or _actor_label(actor)),
            )

        def draft_service(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.integration_drafts import IntegrationDraftService
            from app.services.integration_host import management_service
            tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
            return IntegrationDraftService(
                management_service(tenant_id, _actor_label(actor), server_admin=acts_for_server_admin(PlatformStore(), actor)),
                project_id=project_id, actor_id=_actor_label(actor),
            ), project_id

        def source_workspace_service(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.source_workspaces import SourceWorkspaceService
            drafts, _project_id = draft_service(actor, args)
            return SourceWorkspaceService(drafts, client_id=actor.client_id, actor=_actor_label(actor))

        def source_workspace_create(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).create(
                draft_id=str(args["draft_id"]), worker_id=str(args["worker_id"]),
                source_root=str(args.get("source_root") or "."),
            )

        def source_workspace_list(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).list()

        def source_workspace_get(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).get(str(args["workspace_id"]))

        def source_workspace_files(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).list_files(
                str(args["workspace_id"]), prefix=str(args.get("prefix") or ""),
                offset=int(args.get("offset") or 0), limit=int(args.get("limit") or 100),
            )

        def source_workspace_read(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).read_file(
                str(args["workspace_id"]), path=str(args["path"]), offset=args.get("offset"), length=args.get("length"),
            )

        def source_workspace_search(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).search(
                str(args["workspace_id"]), query=str(args["query"]),
                prefix=str(args.get("prefix") or ""), limit=int(args.get("limit") or 100),
            )

        def source_workspace_patch(actor: CapabilityActor, args: dict[str, Any]):
            return source_workspace_service(actor, args).apply_patch(
                str(args["workspace_id"]), expected_revision=args["expected_revision"],
                changes=args["changes"],
            )

        def draft_create(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.create(
                source_kind=str(args["source_kind"]), url=str(args.get("url") or ""),
                text=str(args.get("text") or ""),
                credential_refs=[str(item) for item in args.get("credential_refs") or []],
                internal_endpoint_ref=str(args.get("internal_endpoint_ref") or ""),
                ai_assisted=args.get("ai_assisted") or False,
            )

        def draft_list(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = draft_service(actor, args)
            return {"project_id": project_id, "items": service.list()}

        def draft_get(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.get(str(args["draft_id"]))

        def draft_update(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.update(str(args["draft_id"]), args["draft_json"])

        def draft_probe(actor: CapabilityActor, args: dict[str, Any]):
            approval = current_human_approval() or {}
            service, project_id = draft_service(actor, args)
            draft_id = str(args["draft_id"])
            operation_id = str(args["operation_id"])
            values = args.get("arguments", {})
            arguments_hash = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
            subject = {"draft_id": draft_id, "draft_fingerprint": service.approval_snapshot(draft_id)["fingerprint"],
                       "operation_id": operation_id, "arguments_hash": arguments_hash}
            if approval.get("decision") != "approve" or approval.get("approval_subject") != subject or approval.get("approval_project_id") != project_id:
                raise PlatformConflictError("A human must approve probing this exact draft, operation and request first.")
            return service.probe(draft_id, operation_id=operation_id, arguments=values,
                                 expected_fingerprint=subject["draft_fingerprint"])

        def draft_enable(actor: CapabilityActor, args: dict[str, Any]):
            approval = current_human_approval() or {}
            service, project_id = draft_service(actor, args)
            draft_id = str(args["draft_id"])
            prepared = service.prepare_enable(draft_id)
            subject = {"draft_id": draft_id, "draft_fingerprint": prepared["draft"]["fingerprint"],
                       "install_summary_hash": prepared["install_confirmation"]["summary_hash"]}
            if approval.get("decision") != "approve" or approval.get("approval_subject") != subject or approval.get("approval_project_id") != project_id:
                raise PlatformConflictError("A human must approve the current probed integration draft before enabling it.")
            return service.enable(draft_id, confirm=prepared["install_confirmation"],
                                  expected_fingerprint=subject["draft_fingerprint"])

        def github_search(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.search_github_repositories(
                str(args["query"]), limit=int(args.get("limit") or 10),
                sort=str(args.get("sort") or "best-match"),
            )

        def github_inspect(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.create(source_kind="github_repo", url=str(args["url"]))

        def draft_acquire_source(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.queue_source_archive_acquisition(str(args["draft_id"]))

        def source_archive_status(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.get_source_archive_acquisition(int(args["job_id"]))

        def cancel_source_archive_acquisition(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.cancel_source_archive_acquisition(int(args["job_id"]))

        def draft_inspect_node_source(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.inspect_node_source(
                str(args["draft_id"]), source_root=str(args.get("source_root") or "."),
            )

        def draft_acquire_node_dependencies(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.start_node_dependency_acquisition(
                str(args["draft_id"]), source_root=str(args.get("source_root") or "."),
                target_platform=str(args.get("target_platform") or "all"),
            )

        def source_dependency_status(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.get_node_dependency_acquisition(int(args["job_id"]))

        def cancel_source_dependency_acquisition(actor: CapabilityActor, args: dict[str, Any]):
            service, _project_id = draft_service(actor, args)
            return service.cancel_node_dependency_acquisition(int(args["job_id"]))

        workspace_ref = obj | {"required": ["workspace_id"], "properties": {**project_schema["properties"], "workspace_id": {"type": "string", "pattern": "^swk_[a-f0-9]{24}$"}}}
        workspace_changes = {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "object", "required": ["path", "before_sha256"], "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 1024}, "before_sha256": {"type": ["string", "null"], "pattern": "^[a-f0-9]{64}$"}, "content": {"type": ["string", "null"], "maxLength": 1000000, "description": "The complete new text; null deletes the file."},
            "edits": {"type": "array", "minItems": 1, "maxItems": 100, "description": 'For an existing file, instead of content: exact replacements, applied in order. Each old_text must occur once. Example: [{"old_text": "timeout = 5", "new_text": "timeout = 9"}]', "items": {"type": "object", "additionalProperties": False, "required": ["old_text", "new_text"], "properties": {"old_text": {"type": "string", "minLength": 1}, "new_text": {"type": "string"}}}}}, "additionalProperties": False}}
        build_schema = obj | {"required": ["build_id"], "properties": {**project_schema["properties"], "build_id": {"type": "string", "pattern": "^bld_[a-f0-9]{32}$"}}}
        runtime_schema = obj | {"required": ["runtime_id"], "properties": {**project_schema["properties"], "runtime_id": {"type": "string", "pattern": "^srt_[a-f0-9]{32}$"}}}
        runtime_deployment_schema = obj | {"required": ["integration_id", "connection_id"], "properties": {
            **project_schema["properties"], "integration_id": {"type": "string", "minLength": 1, "maxLength": 160},
            "connection_id": {"type": "string", "minLength": 1, "maxLength": 100},
        }}
        functional_check_schema = {"type": "object", "required": ["version", "tool_name", "arguments", "assertions"],
            "properties": {"version": {"type": "integer", "const": 1}, "tool_name": {"type": "string", "minLength": 1, "maxLength": 200},
                "arguments": {"type": "object", "maxProperties": 32}, "assertions": {"type": "array", "minItems": 1, "maxItems": 8,
                    "items": {"type": "object", "required": ["path", "equals"], "properties": {
                        "path": {"type": "string", "maxLength": 512}, "equals": {}}, "additionalProperties": False}},
            }, "additionalProperties": False}
        runtime_verify_schema = runtime_deployment_schema | {"required": ["runtime_id", "integration_id", "connection_id", "checks"],
            "properties": {**runtime_deployment_schema["properties"], "runtime_id": runtime_schema["properties"]["runtime_id"],
                "checks": {"type": "array", "minItems": 1, "maxItems": 3, "items": functional_check_schema}}}
        tools += [
            ("integrations.inspect_image","connections:request-setup","Inspect an anonymous public OCI image tag or digest from docker.io, ghcr.io or quay.io for the explicit Linux worker platform. Returns an immutable image reference and manifest metadata for companion preparation. Does not download layers, execute code, install software or prove runtime compatibility. Verify upstream license/source independently.",inspect_public_image,obj|{"required":["reference","target_platform"],"properties":{**project_schema['properties'],"reference":{"type":"string","maxLength":2048},"target_platform":{"type":"string","enum":["linux/amd64","linux/arm64"]}}},True,False),
            ("source_builds.list","integrations:discover","Discover this connection's existing project-scoped source builds to resume work in a fresh chat without asking the user for internal IDs. Returns at most the latest 50 summaries.",source_list,project_schema,True,False),
            ("source_workspaces.create", "connections:request-setup", "Open a durable project/client-scoped investigation over a retained pinned GitHub archive. Binds the workspace to a fresh enrolled worker and digest-pinned Node/npm toolchain; it does not execute project code.", source_workspace_create, obj | {"required": ["draft_id", "worker_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "worker_id": {"type": "string", "pattern": "^dw_[a-f0-9]{32}$"}, "source_root": {"type": "string", "maxLength": 1024, "default": "."}}}, False, False),
            ("source_workspaces.list", "connections:request-setup", "Resume this MCP client's latest 50 isolated source investigations in the authorized project.", source_workspace_list, project_schema, True, False),
            ("source_workspaces.get", "connections:request-setup", "Read the current immutable source workspace revision, derived draft, and pinned worker/toolchain identity.", source_workspace_get, workspace_ref, True, False),
            ("source_workspaces.list_files", "connections:request-setup", "List at most 100 relative paths from the current retained source revision; no host paths are accepted.", source_workspace_files, workspace_ref | {"properties": {**workspace_ref["properties"], "prefix": {"type": "string", "maxLength": 1024}, "offset": {"type": "integer", "minimum": 0, "maximum": 10000}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}, True, False),
            ("source_workspaces.read_file", "connections:request-setup", "Read one UTF-8 file from the current retained source revision, up to 100,000 bytes per call; offset and length read a larger file in parts. Binary files are refused.", source_workspace_read, workspace_ref | {"required": ["workspace_id", "path"], "properties": {**workspace_ref["properties"], "path": {"type": "string", "minLength": 1, "maxLength": 1024}, "offset": {"type": "integer", "minimum": 0, "description": "First byte to read."}, "length": {"type": "integer", "minimum": 1, "maximum": 100000}}}, True, False),
            ("source_workspaces.search", "connections:request-setup", "Search bounded UTF-8 source files by literal text and return at most 100 matching lines.", source_workspace_search, workspace_ref | {"required": ["workspace_id", "query"], "properties": {**workspace_ref["properties"], "query": {"type": "string", "minLength": 1, "maxLength": 256}, "prefix": {"type": "string", "maxLength": 1024}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}, True, False),
            ("source_workspaces.apply_patch", "connections:request-setup", "Apply up to 20 expected-hash UTF-8 file changes to an isolated proposal: edits for small changes to an existing file, content for a complete new text, null content to delete. Stale bases, traversal, links, malformed npm metadata and patches over 1 MB are refused. Creates a content-addressed derived draft, retains original source and patch evidence, and clears old dependency admission; this does not execute or promote code.", source_workspace_patch, workspace_ref | {"required": ["workspace_id", "expected_revision", "changes"], "properties": {**workspace_ref["properties"], "expected_revision": {"type": "integer", "minimum": 0}, "changes": workspace_changes}}, False, False),
            ("source_runtimes.list","integrations:discover","Discover this connection's private runtime summaries in the authorized project before preparing duplicates. Read individual status for exact network policy, companion requirements and remaining verification.",runtime_list,project_schema,True,False),
            ("source_runtimes.deployment", "integrations:discover", "Read the active managed source runtime and connection revision plus bounded retained functional-check and promotion/rollback history for this authorized MCP client and project.", runtime_deployment, runtime_deployment_schema, True, False),
            ("source_runtimes.prepare", "integrations:deploy", "Prepare private hosting for a built source image with separate exact human approval. Hosting can request egress_profile brokered_http, network.allowed_hosts (DNS names, wildcard subdomains or explicit all-public '*') and companions (name, public digest-pinned OCI image, port, python relay interpreter, optional literal argv/user/environment/files/temporary_paths and resource ceilings). Companions are reached as http://NAME.lynewright.invalid:PORT through the private proxy; config files may use ${managed_proxy_url} and ${managed_random_secret}. No host ports or direct network. Public registry images are bounded/hash verified before loading; only Python-capable images are supported. Do not assume arbitrary packages, credentials or private networks are supported.", runtime_prepare, build_schema | {"properties": {**build_schema["properties"], "environment": {"type": "object", "maxProperties": 32, "additionalProperties": {"type": "string", "maxLength": 2048}}, "hosting": {"type": "object", "properties": {"egress_profile": {"type":"string","enum":["none","brokered_http"]}, "memory_bytes":{"type":"integer","minimum":134217728,"maximum":8589934592,"description":"Must not exceed the worker's current max_memory_bytes from deployments.workers; an administrator sets that in Lynewright resource settings."}, "cpu_millis":{"type":"integer","minimum":100,"maximum":8000,"description":"Must not exceed the worker's current max_cpu_millis."}, "pids":{"type":"integer","minimum":16,"maximum":256}, "network":{"type":"object","properties":{"allowed_hosts":{"type":"array","items":{"type":"string"},"maxItems":64}},"additionalProperties":False},"companions":{"type":"array","maxItems":3,"items":{"type":"object"}}},"additionalProperties":False}}}, False, False),
            ("source_runtimes.get", "integrations:discover", "Read this client's private source runtime status and limitations. Running means container liveness, not protocol or functional readiness.", runtime_get, runtime_schema, True, False),
            ("source_runtimes.approve", "integrations:approve-deployment", "Request human approval through MCP elicitation or Telegram for this exact private runtime image, configuration and resource limits. The assistant cannot approve its own deployment.", runtime_approve, runtime_schema | {"required": ["runtime_id", "intent_hash"], "properties": {**runtime_schema["properties"], "intent_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}}, False, True),
            ("source_runtimes.discover", "integrations:discover", "Verify live MCP initialization and tool discovery for an approved private runtime, returning a disabled integration_file declaration. Create a setup draft from that declaration, perform an approved functional probe, and request enablement before workflow use. Does not call production tools or prove external companion services work.", runtime_discover, runtime_schema, True, False),
            ("source_runtimes.verify_candidate", "integrations:deploy", "After exact human approval, call one to three explicitly read-only approved MCP tools on the isolated candidate and assert exact JSON values. Stores bounded hashes and assertion outcomes, not raw remote output. A contract mismatch or failed assertion is retained as failed evidence and blocks promotion. Writes, unknown-safety tools and changed tool schemas are unsupported.", runtime_verify_candidate, runtime_verify_schema, False, True),
            ("source_runtimes.stop", "integrations:deploy", "Stop this client's private source runtime; pending MCP requests are invalidated and the worker removes only its owned container. No automatic restart.", runtime_stop, runtime_schema, False, True),
            ("source_runtimes.create_draft", "connections:request-setup", "Retain a deterministic disabled integration setup draft from the private runtime's live tool discovery. Uses no AI-generated manifest and grants nothing. Continue with the standard draft validation, human-approved read-only functional probe and enablement flow.", runtime_create_draft, runtime_schema, False, False),
            ("source_builds.prepare", "integrations:deploy", "Prepare an immutable offline Node source build from this project's retained derived or upstream source and newly acquired targeted dependency bundle. Discover deployments.workers for fresh source capabilities and supported toolchains. Provide entrypoint, optional package script (including a test script), transport and runtime_argv in options. The exact source, script, toolchain, fixed recipe, worker, resources and offline network policy are hash-bound. Preparation does not execute code; source_builds.approve requires an exact human decision and then runs the selected package script inside the isolated worker. Source builds are separate from catalogue trust and cannot bypass catalogue-only policy.", source_prepare,
             obj | {"required": ["draft_id", "worker_id", "options"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "worker_id": {"type": "string", "pattern": "^dw_[a-f0-9]{32}$"}, "options": {"type": "object", "required": ["entrypoint"], "properties": {"entrypoint": {"type": "string", "maxLength": 1024}, "source_root": {"type": "string", "maxLength": 1024}, "build_script": {"type": "string", "maxLength": 80}, "transport": {"type": "string", "enum": ["mcp_http", "mcp_stdio"]}, "service_port": {"type": "integer", "minimum": 1024, "maximum": 65535}, "mcp_path": {"type": "string", "maxLength": 256}, "runtime_argv": {"type":"array","minItems":2,"maxItems":16,"items":{"type":"string","maxLength":256}}, "memory_bytes":{"type":"integer","minimum":134217728,"maximum":8589934592,"description":"Must not exceed the worker's current max_memory_bytes from deployments.workers; an administrator sets that in Lynewright resource settings."}, "cpu_millis":{"type":"integer","minimum":100,"maximum":8000,"description":"Must not exceed the worker's current max_cpu_millis."}, "pids":{"type":"integer","minimum":16,"maximum":1024}, "build_disk_bytes":{"type":"integer","minimum":100000000,"maximum":10000000000,"description":"Must not exceed the worker's current max_build_disk_bytes."}, "build_timeout_seconds":{"type":"integer","minimum":60,"maximum":3600,"description":"Must not exceed the worker's current max_build_timeout_seconds."}}, "additionalProperties": False}}}, False, False),
            ("source_builds.get", "integrations:discover", "Read this client's source build intent, provenance result and exact remaining state. Built does not mean deployed, enabled or functionally verified.", source_get, build_schema, True, False),
            ("source_builds.approve", "integrations:approve-deployment", "Ask a human to approve executing this exact source build inside the enrolled offline sandbox. Uses standard MCP elicitation or linked Telegram fallback; assistant-supplied decisions do not count. This queues source compilation, not runtime deployment.", source_approve, build_schema | {"required": ["build_id", "intent_hash"], "properties": {**build_schema["properties"], "intent_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}}, False, True),
            ("source_builds.cancel", "integrations:deploy", "Cancel this client's pending source build. Active worker commands stop when they next check their lease; expired or uncertain work is never blindly replayed.", source_cancel, build_schema, False, True),
            ("source_builds.release", "integrations:deploy", "Release an inactive source build's owned image after all of its runtimes are stopped. The worker checks exact ownership and never uses force/prune; images still referenced by any container are retained. Source evidence and approvals are preserved. This recovers bounded build capacity without deleting user artifacts.", source_release, build_schema, False, True),
        ]

        request_properties = {**project_schema["properties"], "request_id": {"type": "string", "minLength": 1, "maxLength": 100}}
        def deployments(actor: CapabilityActor, args: dict[str, Any]):
            from app.services.integration_deployments import IntegrationDeployments
            tenant_id, project_id = _project(actor,str(args.get("project_id") or ""))
            return IntegrationDeployments(runtime.store,tenant_id=tenant_id), project_id

        def deployment_workers(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = deployments(actor,args)
            return {"project_id":project_id,"workers":service.workers()}

        def deployment_enroll(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = deployments(actor,args)
            return service.enroll(name=args['name'],base_image=args['base_image'],bootstrap_actor=actor,project_id=project_id)

        def deployment_prepare(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = deployments(actor,args)
            return service.prepare(installation_id=args["installation_id"],worker_id=args["worker_id"],
                                   project_id=project_id,client_id=actor.client_id,actor=_actor_label(actor))

        def deployment_get(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = deployments(actor,args)
            return service.get(args["deployment_id"],project_id=project_id,client_id=actor.client_id)

        def deployment_replace(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = deployments(actor,args)
            return service.prepare_replacement(integration_id=args["integration_id"],project_id=project_id,
                                               client_id=actor.client_id,actor=_actor_label(actor))

        def deployment_approve(actor: CapabilityActor, args: dict[str, Any]):
            approval = current_human_approval()
            if not approval or approval.get("decision") != "approve":
                raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
            service, project_id = deployments(actor,args)
            # approve() is tenant-scoped; verify the project boundary first.
            service.get(args["deployment_id"], project_id=project_id)
            return service.approve(
                args["deployment_id"], intent_hash=args["intent_hash"],
                actor=str(approval.get("approved_by") or _actor_label(actor)),
            )

        def deployment_enable(actor: CapabilityActor, args: dict[str, Any]):
            service, project_id = deployments(actor, args)
            return service.enable(args['deployment_id'], project_id=project_id, client_id=actor.client_id,
                                  summary_hash=args['summary_hash'], actor=actor)

        def bundled_setup(actor, args, action):
            from app.services.bundled_integration_setup import BundledIntegrationSetup
            tenant_id, project_id = _project(actor, str(args.get('project_id') or ''))
            service = BundledIntegrationSetup(runtime.store, tenant_id)
            if action == 'search':
                return {'items':service.search(str(args.get('query') or ''))}
            if action == 'prepare':
                return service.prepare(args['integration_id'], project_id)
            return service.enable(args['integration_id'], project_id, args['summary_hash'], actor)

        tools.extend([
            ('integrations.search_bundled', 'integrations:discover', 'Discover integrations already shipped in this host build. These are not external catalogue packages and remain unavailable until separately enabled for this tenant.',
             lambda actor,args: bundled_setup(actor,args,'search'), obj | {'properties':{**project_schema['properties'],'query':{'type':'string','maxLength':200}}}, True, False),
            ('integrations.prepare_bundled_enable', 'integrations:install', 'Review the exact host-bundled manifest and tenant-wide permissions without enabling it.',
             lambda actor,args: bundled_setup(actor,args,'prepare'), obj | {'required':['integration_id'],'properties':{**project_schema['properties'],'integration_id':{'type':'string','maxLength':160}}}, True, False),
            ('integrations.enable_bundled', 'integrations:install', 'Request exact human approval to register and enable one integration already shipped in this host build, with its declared tenant-wide permissions. Requires an OAuth workspace owner/admin. Does not install repository code or start a workflow.',
             lambda actor,args: bundled_setup(actor,args,'enable'), obj | {'required':['integration_id','summary_hash'],'properties':{**project_schema['properties'],'integration_id':{'type':'string','maxLength':160},'summary_hash':{'type':'string','pattern':'^[a-f0-9]{64}$'}}}, False, True),
            ('deployments.enable', 'integrations:install', 'Request separate human approval to enable a healthy signed deployment and grant its exact manifest capabilities across this tenant. Requires an OAuth workspace owner/admin. Does not start a workflow.', deployment_enable,
             obj | {'required':['deployment_id','summary_hash'], 'properties':{**project_schema['properties'], 'deployment_id':{'type':'string','pattern':'^dep_[a-f0-9]{32}$'}, 'summary_hash':{'type':'string','pattern':'^[a-f0-9]{64}$'}}}, False, True),
            ('deployments.prepare_enable', 'integrations:install', 'Read the exact current deployment enablement summary and hash, including tenant-wide manifest grants. Does not change permissions or enable anything.',
             lambda actor,args: deployments(actor,args)[0].prepare_enable(args['deployment_id'], project_id=deployments(actor,args)[1], client_id=actor.client_id),
             obj | {'required':['deployment_id'], 'properties':{**project_schema['properties'], 'deployment_id':{'type':'string','pattern':'^dep_[a-f0-9]{32}$'}}}, True, False),
            ("deployments.prepare_replacement", "integrations:deploy", "Prepare an exact replacement of a managed deployment needing attention with revoked runner credentials. Preserves signed inputs, worker and limits. Requires fresh deployments.approve human approval before stopping the old owned runtime and issuing a new credential. No automatic replay or grant changes.", deployment_replace, obj | {"required":["integration_id"],"properties":{**project_schema["properties"],"integration_id":{"type":"string","minLength":1,"maxLength":160}}}, False, False),
            ("deployments.workers", "integrations:discover", "List enrolled deployment targets. An enrolled worker is infrastructure, not a production operation; no general host shell is exposed.", deployment_workers, project_schema, True, False),
            ("deployments.enroll_worker", "integrations:deploy", "Request exact human approval to register a dedicated worker identity. Requires an OAuth workspace owner/admin. In an explicitly isolated clean workspace, the same approval binds its one-time bootstrap credential to exactly one enabled parent supervisor and one target project; the credential is written only to a private VPS env file, then deleted from Lynewright after acknowledgement. In a regular workspace, the existing one-time local host-operator handoff remains. Returns no credentials or shell access and starts no agent until the supervisor's separately deployed first-party service acts. Replays return the same enrollment.", deployment_enroll, obj | {"required":['name','base_image'],"properties":{**project_schema['properties'],'name':{'type':'string','minLength':1,'maxLength':100},'base_image':{'type':'string','minLength':1,'maxLength':2048}}}, False, True),
            ("deployments.prepare", "integrations:deploy", "Prepare deployment of a completed signed catalogue installation on an enrolled worker. The exact intent must be approved through deployments.approve using MCP elicitation or the linked Telegram reviewer before it queues. Approval leaves the integration disabled and does not enable or run it. Offline adapters only; missing dependencies require a different pinned base.", deployment_prepare, obj | {"required":["installation_id","worker_id"],"properties":{**project_schema["properties"],"installation_id":{"type":"string","pattern":"^install_[a-f0-9]{32}$"},"worker_id":{"type":"string","pattern":"^dw_[a-f0-9]{32}$"}}}, False, False),
            ("deployments.get", "integrations:deploy", "Read this connection's deployment and approval status. Runtime readiness confirms loaded contracts and recent container observations, not functional task success. Do not request another deployment to bypass a failed or interrupted one.", deployment_get, obj | {"required":["deployment_id"],"properties":{**project_schema["properties"],"deployment_id":{"type":"string","pattern":"^dep_[a-f0-9]{32}$"}}}, True, False),
            ("deployments.approve", "integrations:approve-deployment", "Ask a human to approve this exact deployment intent through in-conversation MCP elicitation or the linked Telegram reviewer. Approval queues the deployment and issues worker credentials; it does not enable or run the integration. Assistant decisions never count as human approval.", deployment_approve, obj | {"required":["deployment_id","intent_hash"],"properties":{**project_schema["properties"],"deployment_id":{"type":"string","pattern":"^dep_[a-f0-9]{32}$"},"intent_hash":{"type":"string","pattern":"^[a-f0-9]{64}$"}}}, False, True),
            ("integrations.search_catalogue", "integrations:discover", "Search the trusted signed catalogue when installed operations are missing. Results are candidates, not installed or working capabilities. Do not invent catalogue entries or treat staging as deployment.", catalogue_search, obj | {"properties": {**project_schema["properties"], "query": {"type": "string", "maxLength": 200}}}, True, False),
            ("integrations.prepare_install", "integrations:install", "Record a ten-minute preview of an exact signed wheel or container declaration. Review its permissions, hash and tenant-wide effect before calling integrations.install. Does not install anything.", prepare_install, obj | {"required": ["integration_id", "version"], "properties": {**project_schema["properties"], "integration_id": {"type": "string", "minLength": 1, "maxLength": 160}, "version": {"type": "string", "minLength": 1, "maxLength": 80}}}, False, False),
            ("integrations.install", "integrations:install", "Request human approval through the connected AI client or linked Telegram reviewer before staging this exact signed catalogue request. Staging leaves it disabled without grants; it does not build or deploy a runtime, enable a tool or install arbitrary repositories. Repeated calls return recorded state; never bypass an interrupted request by creating another.", apply_install, obj | {"required": ["request_id", "summary_hash"], "properties": {**request_properties, "summary_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}}, False, True),
            ("integrations.install_status", "integrations:install", "Read this connection's installation request. Installing or needs_attention requires administrator inspection; never automatically replay. Staged does not mean ready to run.", install_status, obj | {"required": ["request_id"], "properties": request_properties}, True, False),
            ("integrations.search_repositories", "integrations:discover", "Search public GitHub repositories for open-source projects that may fill a missing workflow capability. This is discovery only: results are unverified candidates, not approved software. Inspect promising repositories before deciding whether they can connect or be installed.", github_search, obj | {"required": ["query"], "properties": {**project_schema["properties"], "query": {"type": "string", "minLength": 1, "maxLength": 160}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}, "sort": {"type": "string", "enum": ["best-match", "updated", "stars"]}}}, True, False),
            ("integrations.inspect_repository", "connections:request-setup", "Inspect a public GitHub repository, pin its commit, and RETAIN the result as a disabled, project-scoped setup draft (not read-only: it writes one draft row and returns its draft_id for integrations.acquire_source and integrations.inspect_source_build). Repeating the call for the same repository and commit in the same project returns the existing unmodified draft instead of creating another. It does not enable, probe, run code or install anything. Inspection never invokes an AI model, runs code or approves permissions, and works without an integration_drafter provider. A source repository need not have an endpoint before an offline build: inspect retained Node inputs and fresh deployments.workers capabilities, then use source_builds/source_runtimes for supported npm MCP services. Arbitrary CLI or Dockerfile execution is unsupported.", github_inspect, obj | {"required": ["url"], "properties": {**project_schema["properties"], "url": {"type": "string", "minLength": 1, "maxLength": 500}}}, False, False),
            ("integrations.acquire_source", "connections:request-setup", "Queue a durable, project-scoped job to fetch the inspected GitHub repository at its pinned commit, validate archive paths and size, and retain it as managed media. Returns a job reference; poll integrations.source_archive_status. Acquisition stores source data only; it does not execute, build, deploy or enable repository code. Requires the enabled runtime worker.", draft_acquire_source, obj | {"required": ["draft_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}}}, False, False),
            ("integrations.source_archive_status", "connections:request-setup", "Read progress and the retained source archive result for a job in this authorized project. A completed acquisition is not a built or installed integration.", source_archive_status, obj | {"required": ["job_id"], "properties": {**project_schema["properties"], "job_id": {"type": "integer", "minimum": 1}}}, True, False),
            ("integrations.cancel_source_archive_acquisition", "connections:request-setup", "Cancel a queued or running source archive acquisition in this authorized project. The bounded HTTP transfer can finish before cancellation is observed.", cancel_source_archive_acquisition, obj | {"required": ["job_id"], "properties": {**project_schema["properties"], "job_id": {"type": "integer", "minimum": 1}}}, False, False),
            ("integrations.inspect_source_build", "connections:request-setup", "Inspect package.json and package-lock.json from a retained pinned GitHub archive. Reports the observed lockfile version, validates npm v3 integrity and dependency metadata, and returns separate acquisition and build blockers. Optional platform variants can be retained as data without selecting a build target. It records the resulting admission report in that setup draft's metadata (the only write) and otherwise only reads retained source: it never executes code, downloads dependencies, builds, deploys or enables the project. A report marked metadata_admitted still does not mean a build worker is ready.", draft_inspect_node_source, obj | {"required": ["draft_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "source_root": {"type": "string", "minLength": 1, "maxLength": 1024, "default": "."}}}, False, False),
            ("integrations.acquire_source_dependencies", "connections:request-setup", "Queue a durable, project-scoped job to download npm lockfile v3 tarballs from registry.npmjs.org, verify every SRI digest, and retain a deterministic bounded dependency bundle. Returns a job reference; poll integrations.source_dependency_status. Expected compatibility refusals return status blocked with precise blocker codes. Default target_platform all retains every locked variant. An explicit linux/amd64 or linux/arm64 target omits incompatible optional OS/CPU binaries and binds the selection to the manifest and job identity; libc variants remain retained. This is an acquisition target only, not proof of worker compatibility. If the aggregate budget is exceeded, do not repeat the identical request; select a verified intended deployment target or report the resource blocker. Acquisition does not run npm or source code, build, deploy, or enable the project. Requires an admitted pinned source archive and an enabled runtime worker.", draft_acquire_node_dependencies, obj | {"required": ["draft_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "source_root": {"type": "string", "minLength": 1, "maxLength": 1024, "default": "."}, "target_platform": {"type": "string", "enum": ["all", "linux/amd64", "linux/arm64"], "default": "all"}}}, False, False),
            ("integrations.source_dependency_status", "connections:request-setup", "Read progress and the retained dependency bundle result for an acquisition job in this authorized project. A completed download is still not an installed or enabled integration.", source_dependency_status, obj | {"required": ["job_id"], "properties": {**project_schema["properties"], "job_id": {"type": "integer", "minimum": 1}}}, True, False),
            ("integrations.cancel_source_dependency_acquisition", "connections:request-setup", "Cancel a queued or running source dependency acquisition in this authorized project. A currently active bounded HTTP transfer can finish before cancellation is observed.", cancel_source_dependency_acquisition, obj | {"required": ["job_id"], "properties": {**project_schema["properties"], "job_id": {"type": "integer", "minimum": 1}}}, False, False),
            ("integrations.create_draft", "connections:request-setup", "Create a setup draft from an OpenAPI URL, running MCP endpoint, public GitHub repository, or pasted API documentation. Drafts are scoped to the selected authorized project. GitHub inspection is model-free by default; set ai_assisted=true only when you explicitly want a configured model to draft a CLI wrapper from bounded repository evidence. Drafting does not execute source code or enable an integration.", draft_create, obj | {"required": ["source_kind"], "properties": {**project_schema["properties"], "source_kind": {"type": "string", "enum": ["github_repo", "openapi_url", "mcp_endpoint", "pasted_docs"]}, "url": {"type": "string", "maxLength": 2000}, "text": {"type": "string", "maxLength": 200000}, "credential_refs": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 100}}, "internal_endpoint_ref": {"type": "string", "maxLength": 64}, "ai_assisted": {"type": "boolean", "default": False}}}, False, False),
            ("integrations.list_drafts", "integrations:discover", "List setup drafts in the authorized project, including their review state and validation errors.", draft_list, project_schema, True, False),
            ("integrations.get_draft", "integrations:discover", "Read one setup draft in the authorized project, including its operations, probe result and current state. Use this to understand a draft before editing, probing or requesting approval.", draft_get, obj | {"required": ["draft_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}}}, True, False),
            ("integrations.update_draft", "connections:request-setup", "Replace a setup draft's declarative integration data. This clears prior probe results; inspect and probe the exact updated draft before asking to enable it. Source code is never executed.", draft_update, obj | {"required": ["draft_id", "draft_json"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "draft_json": {"type": "object"}}}, False, False),
            ("integrations.probe_draft", "connections:request-setup", "Probe one enabled read-only operation from an OpenAPI or MCP setup draft. OpenAPI probes accept GET, HEAD or OPTIONS; MCP probes require explicit read-only and non-destructive annotations. This can contact the external service and may have effects defined by that operation. Lynewright asks the human to approve the exact draft, operation and arguments in this AI conversation or through the linked Telegram reviewer. Never include secret values in arguments; use named credential references.", draft_probe, obj | {"required": ["draft_id", "operation_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "operation_id": {"type": "string", "minLength": 1, "maxLength": 200}, "arguments": {"type": "object"}}}, False, True),
            ("integrations.enable_draft", "integrations:install", "Request human approval to enable a successfully probed OpenAPI or MCP integration draft. Approval is bound to the current draft and install summary; it grants network access and named credential references and makes the integration available across the tenant. CLI/source-code drafts cannot be enabled by this path.", draft_enable, obj | {"required": ["draft_id"], "properties": {**project_schema["properties"], "draft_id": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}}}, False, True),
            ("source_storage.plan_cleanup", "integrations:discover", "Read-only plan of retained source storage this project can free: disabled setup drafts and retained source archives/dependency bundles that nothing still needs, with bytes per item and project usage before/after the source storage limit. Returns a cleanup_hash over the exact candidate set. Never lists enabled or locked drafts, anything used by a source build that is not failed/cancelled/released, a source runtime that is not stopped, an in-flight acquisition or a source workspace. Deletes nothing.", source_storage_plan, obj | {"properties": {**project_schema["properties"], "draft_ids": {"type": "array", "maxItems": 100, "items": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "description": "Optional: restrict the plan to these draft ids (and storage used only by them)."}}}, True, False),
            ("source_storage.cleanup", "connections:request-setup", "PERMANENTLY deletes the exact candidate set of a source_storage.plan_cleanup plan: the listed disabled drafts and their unused retained source archives and dependency bundles, which cannot be restored. Requires the plan's cleanup_hash (and the same draft_ids filter) and exact human approval of that set in this AI conversation or through the linked Telegram reviewer; refuses if anything changed since the plan. Requires media:delete as well as setup permission. Never deletes enabled or locked drafts or anything a retained build, running runtime, in-flight acquisition or source workspace still uses. Replaying an applied hash only finishes file removal.", source_storage_cleanup, obj | {"required": ["cleanup_hash"], "properties": {**project_schema["properties"], "cleanup_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, "draft_ids": {"type": "array", "maxItems": 100, "items": {"type": "string", "pattern": "^drf_[a-f0-9]{24}$"}, "description": "Must equal the filter used for the plan, if any."}}}, False, True),
        ("operations.search", "integrations:discover", "Discover installed authorized production operations and their real schemas. Development fixtures are excluded by default. Empty results mean setup is needed, not permission to invent operations or replace them with fixtures.", operations_search, operations_schema, True, False),
        ("operations.read", "mcp:client:use", "Invoke one installed, approved MCP or native read-only operation discovered by operations.search. Pass its exact operation_id and arguments matching the operation card schema. Project scope, explicit read-only safety, connection approval, schema validation and execution tracing remain enforced. Mutating and unknown-safety operations are refused.", operations_read,
         obj | {"required":["operation_id","arguments"], "properties":{**project_schema['properties'], "operation_id":{"type":"string","maxLength":256}, "arguments":{"type":"object"}}}, True, False),
            ("automation.preflight", "integrations:discover", "Required first step before saving any plan. Read-only validation of the complete proposal; returns issues or a short-lived receipt. To change an existing line, do not send it back: send objective, base_line_id, base_definition_sha256 and edits; the server builds and checks the complete result and answers with changes. A blocked result has no receipt: explain missing setup and stop before plan approval. Do not drop requested stages or substitute development examples to get a receipt.", automation_preflight_short, plan_schema | {"properties": {**plan_schema["properties"], **include_property("definition", "receipt")}}, True, False),
            ("automation.plan", "automation:plan", "Save exactly the proposal validated by automation.preflight. Pass its receipt_ref (or full preflight_receipt), unexpired and unused; raw definitions are not accepted. Never call when preflight is blocked. This saves a preview plan only; it does not approve, apply, enable or run it.", automation_plan, obj | {"properties": {"receipt_ref": {"type": "string", "pattern": "^pfr_[a-f0-9]{32}$", "description": "Short reference returned by a successful automation.preflight (preferred). Usable once, within 10 minutes. Never invent it."}, "preflight_receipt": {"type": "string", "minLength": 32, "description": "Full receipt from automation.preflight with include=['receipt']. Pass this or receipt_ref, not both. Never modify it."}}}, False, False),
            ("automation.get_plan", "automation:read", "Read an automation plan: its current immutable revision, approval status, and stages with their sizes. stage_id or path reads one part of its definition; include adds everything.", automation_get_plan, plan_reference_schema | {"properties": {
                **plan_reference_schema["properties"], **include_property("definition"),
                "stage_id": {"type": "string", "description": "Only this stage of the definition."}, **part_properties}}, True, False),
            ("automation.authorize", "automation:approve", "Request human approval through the connected AI client or the linked Telegram reviewer for this exact plan revision. Approval only authorizes creating a disabled preview line; it does not enable or run it.", automation_authorize, apply_schema, False, True),
            ("automation.apply", "automation:provision", "Apply an approved plan by creating its disabled preview line.", automation_apply, apply_schema, False, False),
        ])
    for name, capability, description, handler, schema, read_only, destructive in tools:
        _tool(runtime, name, capability, description, handler, schema,
              read_only=read_only, destructive=destructive)
    if include_automation:
        # Explicit line promotion and superseded-review hygiene tools.
        from app.services.line_ops_tools import register_line_ops_tools
        register_line_ops_tools(runtime)
        from app.services.line_compare_tools import register_line_compare_tools
        register_line_compare_tools(runtime)
        from app.services.automation_rule_tools import register_automation_rule_tools
        register_automation_rule_tools(runtime)
        from app.services.correction_tools import register_correction_tools
        register_correction_tools(runtime)
        from app.services.creation_tools import register_creation_tools
        register_creation_tools(runtime)
        from app.services.health_tools import register_health_tools
        register_health_tools(runtime)
        from app.services.app_tools import register_app_tools
        register_app_tools(runtime)
