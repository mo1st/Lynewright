"""Machine-readable system explanation for the future Operator.

A model should not have to infer Lynewright's architecture from raw logs. This
module exposes a small component registry:

    component_id, status, summary, dependencies, recent_failure_refs,
    safe_actions, relevant_setting_keys, health_check refs

and one entry point, :func:`explain_system`, that renders every registered
component with its current health. It deliberately does NOT model the whole
source tree — only operational components with real health surfaces.

Built-ins are wired to existing infrastructure (platform health, runtime job
queue health, AI provider status) through lazy callables so importing this
module never touches a database and failing probes degrade to ``unknown``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from app.services.platform_services import PlatformValidationError


COMPONENT_STATUSES: tuple[str, ...] = ("healthy", "degraded", "unhealthy", "unknown", "disabled")
MAX_DEPENDENCIES = 24


@dataclass(frozen=True)
class ComponentDescriptor:
    component_id: str
    summary: str
    dependencies: tuple[str, ...] = ()
    health_check: Callable[[], dict[str, Any]] | None = None
    safe_actions: tuple[str, ...] = ()  # operator action names from the policy registry
    relevant_setting_keys: tuple[str, ...] = ()
    remediation_notes: str = ""
    tags: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if not self.component_id or len(self.component_id) > 96:
            raise PlatformValidationError("Component ids must be 1-96 characters.")
        if len(self.dependencies) > MAX_DEPENDENCIES:
            raise PlatformValidationError(f"Components declare at most {MAX_DEPENDENCIES} dependencies.")


def status_from_health(health: dict[str, Any]) -> str:
    """Map an existing health payload onto the shared status vocabulary."""
    if not isinstance(health, dict):
        return "unknown"
    state = str(health.get("status") or health.get("state") or "").strip().lower()
    if state in {"disabled", "policy_blocked"}:
        return "disabled"
    if state in {"ok", "healthy", "online", "ready", "active"}:
        return "healthy"
    if state in {"degraded", "needs_attention", "half_open", "pending"}:
        return "degraded"
    if state in {"error", "failed", "unavailable", "offline", "open"}:
        return "unhealthy"
    return "unknown"


class ComponentRegistry:
    def __init__(self) -> None:
        self._components: dict[str, ComponentDescriptor] = {}

    def register(self, descriptor: ComponentDescriptor) -> ComponentDescriptor:
        self._components[str(descriptor.component_id)] = descriptor
        return descriptor

    def get(self, component_id: str) -> ComponentDescriptor | None:
        return self._components.get(str(component_id))

    def list(self) -> list[ComponentDescriptor]:
        return sorted(self._components.values(), key=lambda item: item.component_id)


def describe_component(descriptor: ComponentDescriptor, *, include_health: bool = True) -> dict[str, Any]:
    record: dict[str, Any] = {
        "component_id": descriptor.component_id,
        "summary": descriptor.summary,
        "dependencies": list(descriptor.dependencies),
        "safe_actions": list(descriptor.safe_actions),
        "relevant_setting_keys": list(descriptor.relevant_setting_keys),
        "remediation_notes": descriptor.remediation_notes,
        "tags": list(descriptor.tags),
        "health_check": "registered" if descriptor.health_check is not None else None,
    }
    health: dict[str, Any] | None = None
    if include_health and descriptor.health_check is not None:
        try:
            health = descriptor.health_check()
            if not isinstance(health, dict):
                health = {"status": "unknown", "detail": str(health)}
        except Exception as exc:
            health = {"status": "unknown", "error": type(exc).__name__}
    if health is not None:
        record["health"] = health
        record["status"] = status_from_health(health)
    else:
        record["status"] = "unknown"
    return record


def summarize_components(components: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize exactly the supplied component set (also used for filters)."""
    counts: dict[str, int] = {}
    for item in components:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    overall = "healthy"
    if counts.get("unhealthy"):
        overall = "unhealthy"
    elif counts.get("degraded"):
        overall = "degraded"
    elif counts.get("unknown") and len(components) == counts.get("unknown", 0):
        overall = "unknown"
    return {
        "overall_status": overall,
        "component_count": len(components),
        "status_counts": counts,
        "components": components,
    }


def explain_system(registry: ComponentRegistry, *, include_health: bool = True) -> dict[str, Any]:
    """The ``lynewright.system.components`` equivalent at service level."""
    components = [describe_component(item, include_health=include_health) for item in registry.list()]
    return summarize_components(components)


# ------------------------------------------------------------------ built-ins

def default_component_registry(
    store: Any | None = None, *, tenant_id: str = "", project_id: str = "",
) -> ComponentRegistry:
    """Components backed by existing Lynewright health surfaces.

    Probes are lazy so construction never performs I/O; failures degrade to
    ``unknown`` rather than raising into callers. ``tenant_id`` and ``project_id``
    scope the probes that inspect tenant-owned operational state; an empty
    project counts tenant-wide.
    """
    import json
    import os
    import time

    from app.config import get_settings
    from app.services.platform_services import PlatformStore
    from app.services.tenant_schema import DEFAULT_TENANT_ID

    registry = ComponentRegistry()
    scoped_store = store if store is not None else PlatformStore()
    tenant = tenant_id or DEFAULT_TENANT_ID
    project_clause = " AND project_id=?" if project_id else ""
    project_args: tuple[str, ...] = (project_id,) if project_id else ()

    def table_exists(db: Any, name: str) -> bool:
        return db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
        ).fetchone() is not None

    # "Degraded" says that something is wrong now. A failure counts for as long as the setting
    # says; the totals in each answer go back to the beginning and are only information.
    def recent_seconds() -> int:
        return int(float(get_settings().health_failure_window_hours) * 3600)

    def database_health() -> dict[str, Any]:
        from app.services.platform_services import SystemService
        return SystemService().get_health()

    def job_queue_health() -> dict[str, Any]:
        from app.services.job_queue import DatabaseRuntimeJobQueue
        return DatabaseRuntimeJobQueue().health()

    def ai_provider_health() -> dict[str, Any]:
        from app.services.platform_services import AIService
        status = AIService().get_provider_status()
        configured = bool(status.get("api_key_set"))
        return {"status": "healthy" if configured else "degraded", **status}

    def builder_agent_health() -> dict[str, Any]:
        from app.services.operator_builder_hooks import get_builder_agent_hook
        hook = get_builder_agent_hook()
        if hook is None:
            return {"status": "unknown", "detail": "not available"}
        status = hook.status()
        return {
            "status": "healthy" if status.get("enabled") else "disabled",
            "details": {key: status.get(key) for key in ("enabled", "ai_provider_configured", "blocking_reasons")},
        }

    def source_acquisition_health() -> dict[str, Any]:
        with scoped_store.connection() as db:
            if not table_exists(db, "integration_source_acquisition_jobs"):
                return {"status": "unknown", "active_jobs": 0, "jobs_by_status": {}}
            rows = db.execute(
                "SELECT q.status, COUNT(*) FROM integration_source_acquisition_jobs s "
                "JOIN runtime_jobs q ON q.id=s.runtime_job_id WHERE s.tenant_id=?" +
                (" AND s.project_id=?" if project_id else "") + " GROUP BY q.status",
                (tenant, *project_args),
            ).fetchall()
            failed_recently = db.execute(
                "SELECT 1 FROM integration_source_acquisition_jobs s "
                "JOIN runtime_jobs q ON q.id=s.runtime_job_id WHERE s.tenant_id=?" +
                (" AND s.project_id=?" if project_id else "") +
                " AND q.status='failed' AND q.updated_at>=datetime('now',?) LIMIT 1",
                (tenant, *project_args, f"-{recent_seconds()} seconds"),
            ).fetchone() is not None
        counts = {str(row[0]): int(row[1]) for row in rows}
        active = counts.get("pending", 0) + counts.get("running", 0)
        status = "degraded" if failed_recently else "healthy" if counts else "unknown"
        return {"status": status, "active_jobs": active, "jobs_by_status": counts}

    def source_build_workers_health() -> dict[str, Any]:
        if os.getenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "") != "1":
            return {"status": "disabled", "detail": "Managed source builds are disabled."}
        from app.services.source_builds import source_worker_summary
        with scoped_store.connection() as db:
            if not table_exists(db, "deployment_workers"):
                return {"status": "degraded", "workers": 0, "ready_workers": 0}
            workers = db.execute(
                "SELECT id FROM deployment_workers WHERE tenant_id=? AND enabled=1", (tenant,),
            ).fetchall()
            summaries = [source_worker_summary(db, tenant, str(row[0])) for row in workers]
        ready = sum(1 for item in summaries if item.get("source_build_ready"))
        return {"status": "healthy" if ready else "degraded",
                "workers": len(workers), "ready_workers": ready}

    def source_runtime_workers_health() -> dict[str, Any]:
        if os.getenv("LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED", "") != "1":
            return {"status": "disabled", "detail": "Managed private runtimes are disabled."}
        if os.getenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "") != "1":
            return {"status": "degraded", "detail": "Managed source builds are disabled."}
        from app.services.source_runtimes import runtime_worker_summary
        with scoped_store.connection() as db:
            if not table_exists(db, "deployment_workers"):
                return {"status": "degraded", "workers": 0, "ready_workers": 0}
            workers = db.execute(
                "SELECT id FROM deployment_workers WHERE tenant_id=? AND enabled=1", (tenant,),
            ).fetchall()
            summaries = [runtime_worker_summary(db, tenant, str(row[0])) for row in workers]
        ready = sum(1 for item in summaries if item.get("private_mcp_ready"))
        return {"status": "healthy" if ready else "degraded",
                "workers": len(workers), "ready_workers": ready}

    def apps_health() -> dict[str, Any]:
        from app.services.apps_helpers import shortcomings
        from app.services.apps_store import apps_enabled, helper_rows
        if not apps_enabled():
            return {"status": "disabled", "detail": "Apps are switched off."}
        with scoped_store.connection() as db:
            if not table_exists(db, "app_helpers"):
                return {"status": "unknown", "computers": 0, "ready_computers": 0, "apps_by_state": {}}
            computers = helper_rows(db, tenant)
            ready = sum(1 for row in computers if not shortcomings(db, row))
            states = {str(row[0]): int(row[1]) for row in db.execute(
                "SELECT state,COUNT(*) FROM apps WHERE tenant_id=? AND removed_at IS NULL" + project_clause + " GROUP BY state",
                (tenant, *project_args)).fetchall()}
        broken = states.get("failed", 0) + states.get("unhealthy", 0) + states.get("waiting_to_restart", 0)
        status = "unknown" if not computers and not states else "degraded" if broken or not ready else "healthy"
        return {"status": status, "computers": len(computers), "ready_computers": ready, "apps_by_state": states}

    def integration_protocol_health() -> dict[str, Any]:
        from app.services.integration_drafts import IntegrationDraftService
        with scoped_store.connection() as db:
            if not table_exists(db, "integration_drafts"):
                return {"status": "unknown", "draft_count": 0,
                        "successful_probes": 0, "failed_probes": 0}
            rows = db.execute(
                "SELECT draft_json,status,probe_result_json,probe_draft_hash FROM integration_drafts "
                "WHERE tenant_id=?" + project_clause, (tenant, *project_args),
            ).fetchall()
            failed = failed_recently = 0
            if table_exists(db, "platform_operation_traces"):
                failed, failed_recently = (int(value or 0) for value in db.execute(
                    "SELECT COUNT(*),SUM(COALESCE(completed_at,created_at)>=datetime('now',?)) "
                    "FROM platform_operation_traces "
                    "WHERE tenant_id=? AND operation='integration_draft.probe' AND status='failed'" +
                    project_clause, (f"-{recent_seconds()} seconds", tenant, *project_args),
                ).fetchone())
        successful = 0
        for row in rows:
            if str(row["status"]) != "enabled":
                continue
            try:
                value = json.loads(row["draft_json"])
                probe = json.loads(row["probe_result_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if (isinstance(probe, dict) and probe.get("status") == "passed"
                    and row["probe_draft_hash"] == IntegrationDraftService._hash(value)):
                successful += 1
        status = "degraded" if failed_recently else "healthy" if successful else "unknown"
        return {"status": status, "draft_count": len(rows),
                "successful_probes": successful, "failed_probes": failed}

    def package_deployments_health() -> dict[str, Any]:
        if os.getenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "") != "1":
            return {"status": "disabled", "detail": "Managed deployments are disabled."}
        with scoped_store.connection() as db:
            if not table_exists(db, "integration_deployments"):
                return {"status": "unknown", "deployments_by_state": {}}
            rows = db.execute(
                "SELECT state, COUNT(*) FROM integration_deployments WHERE tenant_id=?" +
                project_clause + " GROUP BY state", (tenant, *project_args),
            ).fetchall()
            candidates = db.execute(
                "SELECT id, state, intent_json FROM integration_deployments WHERE tenant_id=?" +
                project_clause, (tenant, *project_args),
            ).fetchall()
        counts = {str(row[0]): int(row[1]) for row in rows}
        # A failed/needs_attention deployment that a live replacement formally
        # names (intent.replaces_deployment_id) is superseded, not outstanding.
        replaced_by_live: set[str] = set()
        for row in candidates:
            if str(row["state"]) not in {"ready", "deploying", "awaiting_readiness"}:
                continue
            try:
                intent = json.loads(row["intent_json"])
            except (TypeError, ValueError):
                continue
            replaced = intent.get("replaces_deployment_id") if isinstance(intent, dict) else None
            if isinstance(replaced, str) and replaced:
                replaced_by_live.add(replaced)
        attention = 0
        superseded = 0
        for row in candidates:
            if str(row["state"]) not in {"failed", "needs_attention"}:
                continue
            if str(row["id"]) in replaced_by_live:
                superseded += 1
            else:
                attention += 1
        status = "degraded" if attention else "healthy" if counts else "unknown"
        return {"status": status, "deployments_by_state": counts, "superseded": superseded}

    def workflow_execution_health() -> dict[str, Any]:
        with scoped_store.connection() as db:
            if not table_exists(db, "line_runs"):
                return {"status": "unknown", "runs_by_status": {}}
            from app.services.line_corrections import correction_sql

            rows = db.execute(
                "SELECT status, COUNT(*) FROM line_runs WHERE tenant_id=?" + project_clause +
                " GROUP BY status", (tenant, *project_args),
            ).fetchall()
            # A line is failing when the newest run that came to an end by itself failed. (SQLite takes
            # the other columns from the row that has the MAX.) A cancelled run proves nothing.
            newest = db.execute(
                "SELECT line_id, status, MAX(updated_at) FROM line_runs WHERE tenant_id=?" + project_clause +
                " AND status IN ('done','done_with_errors','rejected','failed') AND archived_at IS NULL"
                # A correction says nothing about whether the line works.
                f" AND NOT {correction_sql()}"
                " AND updated_at>=? GROUP BY line_id",
                (tenant, *project_args, time.time() - recent_seconds()),
            ).fetchall()
            failing = sorted(str(row["line_id"]) for row in newest if str(row["status"]) == "failed")
            names = {}
            if failing and table_exists(db, "production_lines"):
                marks = ",".join("?" * len(failing[:20]))
                names = {str(row["id"]): str(row["name"] or "") for row in db.execute(
                    f"SELECT id,name FROM production_lines WHERE tenant_id=? AND id IN ({marks})",
                    (tenant, *failing[:20]),
                ).fetchall()}
        counts = {str(row[0]): int(row[1]) for row in rows}
        active = counts.get("pending", 0) + counts.get("running", 0)
        status = "degraded" if failing else "healthy" if counts else "unknown"
        return {"status": status, "runs_by_status": counts, "active_runs": active,
                "failing_lines": [{"line_id": line, "name": names.get(line, "")} for line in failing[:20]]}

    registry.register(ComponentDescriptor(
        component_id="database",
        summary="SQLite platform storage backing jobs, events, settings, media, clients.",
        dependencies=(),
        health_check=database_health,
        safe_actions=("system.inspect_health", "system.run_diagnostics"),
        remediation_notes="Database errors are environmental; escalate rather than mutate.",
        tags=("storage", "critical"),
    ))
    registry.register(ComponentDescriptor(
        component_id="runtime_job_queue",
        summary="Durable runtime_jobs queue with leases, retries, circuit breakers.",
        dependencies=("database",),
        health_check=job_queue_health,
        safe_actions=("workers.recover_stale", "jobs.inspect", "jobs.retry_failed"),
        relevant_setting_keys=(),
        remediation_notes="Stale leases recover via workers.recover_stale; open circuits need human review.",
        tags=("workers", "reliability"),
    ))
    registry.register(ComponentDescriptor(
        component_id="ai_providers",
        summary="BYOK AI provider configuration used by task-specific AI and the Builder Agent.",
        dependencies=("credentials",),
        health_check=ai_provider_health,
        safe_actions=("providers.view_status", "providers.refresh_health"),
        remediation_notes="Provider failures usually mean missing/expired keys; never log or move secrets.",
        tags=("ai",),
    ))
    registry.register(ComponentDescriptor(
        component_id="builder_agent",
        summary="Controlled source-code change primitive: generate/apply/verify/rollback change sets.",
        dependencies=("ai_providers",),
        health_check=builder_agent_health,
        safe_actions=("builder.generate_change_set", "builder.verify_change_set",
                      "builder.apply_change_set", "builder.rollback_change_set"),
        remediation_notes="Source repair goes exclusively through Builder change sets under approval policy.",
        tags=("code",),
    ))
    registry.register(ComponentDescriptor(
        component_id="source_acquisition",
        summary="Bounded source and dependency acquisition jobs for inspected repository candidates.",
        dependencies=("database", "runtime_job_queue"),
        health_check=source_acquisition_health,
        safe_actions=("jobs.inspect", "jobs.retry_failed"),
        remediation_notes="Acquisition failures usually mean pinned-source or storage-limit problems; inspect the job before retrying.",
        tags=("integrations", "source"),
    ))
    registry.register(ComponentDescriptor(
        component_id="source_build_workers",
        summary="Enrolled isolated workers that turn retained source into verified MCP build images.",
        dependencies=("database", "source_acquisition"),
        health_check=source_build_workers_health,
        safe_actions=("deployments.workers", "jobs.inspect"),
        relevant_setting_keys=("LYNEWRIGHT_SOURCE_BUILDS_ENABLED",),
        remediation_notes="Enable managed source builds and enroll a worker with a fresh capability report.",
        tags=("integrations", "workers"),
    ))
    registry.register(ComponentDescriptor(
        component_id="source_runtime_workers",
        summary="Enrolled workers hosting approved private MCP runtimes behind the finite relay.",
        dependencies=("database", "source_build_workers"),
        health_check=source_runtime_workers_health,
        safe_actions=("deployments.workers", "source_runtimes.inspect"),
        relevant_setting_keys=("LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED",),
        remediation_notes="Private hosting needs fresh runtime capabilities and an approved exact runtime intent.",
        tags=("integrations", "workers", "runtime"),
    ))
    registry.register(ComponentDescriptor(
        component_id="apps",
        summary="Programs of a project that a connected computer builds, runs and watches.",
        dependencies=("database",),
        health_check=apps_health,
        relevant_setting_keys=("LYNEWRIGHT_APPS_ENABLED",),
        remediation_notes="apps.get shows why an app failed and apps.logs its messages. Without a ready computer nothing can start: connect one under Apps > Computers.",
        tags=("integrations", "workers", "runtime"),
    ))
    registry.register(ComponentDescriptor(
        component_id="integration_protocol",
        summary="Draft inspection, exact probe evidence, and enablement readiness for integrations.",
        dependencies=("database",),
        health_check=integration_protocol_health,
        safe_actions=("integrations.probe_draft", "integrations.inspect"),
        remediation_notes="Failed or stale probes require probing the current draft revision before enablement.",
        tags=("integrations",),
    ))
    registry.register(ComponentDescriptor(
        component_id="package_deployments",
        summary="Owner-approved deployments of catalogue packages to enrolled isolated workers.",
        dependencies=("database", "integration_protocol"),
        health_check=package_deployments_health,
        safe_actions=("deployments.inspect", "deployments.workers"),
        relevant_setting_keys=("LYNEWRIGHT_DEPLOYMENTS_ENABLED",),
        remediation_notes="Deployments needing attention require worker and intent review before any retry.",
        tags=("integrations", "deployments"),
    ))
    registry.register(ComponentDescriptor(
        component_id="workflow_execution",
        summary="Production-line runs, stage attempts, and terminal status distribution.",
        dependencies=("database",),
        health_check=workflow_execution_health,
        safe_actions=("runs.inspect", "runs.retry_stage", "runs.cancel"),
        remediation_notes="Failed runs are evidence, not authorization: inspect the stage error before retrying.",
        tags=("workflows",),
    ))
    return registry


__all__ = [
    "COMPONENT_STATUSES",
    "ComponentRegistry",
    "ComponentDescriptor",
    "default_component_registry",
    "describe_component",
    "explain_system",
    "status_from_health",
    "summarize_components",
]
