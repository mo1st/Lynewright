"""Shared, revisioned planning and preview-line authoring service."""
from __future__ import annotations

import hashlib
import json
import uuid
import re
import secrets
import sqlite3
import time
from typing import Any

from app.models.automation_plans import AutomationPlanEditInput, AutomationPlanInput
from app.services.json_edits import apply_edits
from app.services.line_engine import ProductionLineEngine, definition_limit, validate_definition
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformValidationError,
    PlatformStore,
)

_SENSITIVE_KEY = re.compile(r"(?:secret|password|token|api[_-]?key|access[_-]?key|authorization|client[_-]?secret)", re.I)
_MAX_PLAN_BYTES = 256_000
_AUTHORIZATION_TTL_SECONDS = 30 * 24 * 60 * 60
_PREFLIGHT_TTL_SECONDS = 600
# The sealed receipt is base64 of the encrypted canonical proposal (about 1.4x its size). 256_000 chars fits a 160 KiB
# definition plus its proposal fields, within the plan data bound once saved.
_MAX_PREFLIGHT_RECEIPT_CHARS = 256_000
# The line that apply_preview creates for one revision of a plan.
_PLANNED_LINE = re.compile(r"^preview-([0-9a-f]{32})-([1-9][0-9]{0,8})$")


def plan_data_limit() -> int:
    """Bound of the plan data and of the sealed receipt; grows with the line definition size in Settings > Limits."""
    return max(_MAX_PLAN_BYTES, definition_limit() * 7 // 5 + 26_624)


def issue_preflight_receipt(value: dict[str, Any], *, tenant_id: str, client_id: str) -> str:
    """Seal a validated proposal without saving a business plan or granting access."""
    from app.services.secret_store import encrypt_secret

    envelope = {
        "purpose": "automation-preflight-v1", "tenant_id": tenant_id,
        "client_id": client_id, "expires_at": int(time.time()) + _PREFLIGHT_TTL_SECONDS,
        "proposal": value,
    }
    receipt = encrypt_secret(_canonical(envelope))
    if len(receipt) > plan_data_limit():
        raise PlatformValidationError("The proposal is too large for an MCP preflight receipt. Reduce inline content and use managed artifact references.")
    return receipt


def read_preflight_receipt(receipt: str, *, tenant_id: str, client_id: str) -> dict[str, Any]:
    from app.services.secret_store import decrypt_secret

    try:
        if not isinstance(receipt, str) or not receipt.startswith("enc:v1:") or len(receipt) > plan_data_limit():
            raise ValueError
        envelope = json.loads(decrypt_secret(receipt))
        if (
            envelope.get("purpose") != "automation-preflight-v1"
            or envelope.get("tenant_id") != tenant_id
            or envelope.get("client_id") != client_id
            or not isinstance(envelope.get("expires_at"), int)
            or envelope["expires_at"] <= int(time.time())
            or not isinstance(envelope.get("proposal"), dict)
        ):
            raise ValueError
        return envelope["proposal"]
    except (ValueError, TypeError, AttributeError, RuntimeError) as exc:
        raise PlatformValidationError("A valid, unexpired receipt from automation.preflight is required. Run preflight for this proposal and connection before requesting plan approval.") from exc


_RECEIPT_REF = re.compile(r"^pfr_[a-f0-9]{32}$")


class PreflightReceiptStore:
    """Keep each preflight receipt server-side for its lifetime.

    MCP clients pass a short ``receipt_ref`` instead of copying a large
    sealed receipt. A reference is bound to its tenant and client and can be
    used once; a failed save releases it so the caller can try again.
    """

    def __init__(self, store: PlatformStore) -> None:
        self.store = store

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.execute(
            """CREATE TABLE IF NOT EXISTS automation_preflight_receipts (
                   tenant_id TEXT NOT NULL, ref TEXT NOT NULL, client_id TEXT NOT NULL,
                   project_id TEXT NOT NULL, plan_id TEXT NOT NULL DEFAULT '',
                   expected_revision INTEGER, definition_sha256 TEXT NOT NULL,
                   receipt_sha256 TEXT NOT NULL, receipt TEXT NOT NULL,
                   expires_at INTEGER NOT NULL, used_at REAL,
                   PRIMARY KEY (tenant_id, ref))"""
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_preflight_receipts_hash "
            "ON automation_preflight_receipts(tenant_id, receipt_sha256)"
        )

    def save(self, receipt: str, proposal: dict[str, Any], *, tenant_id: str, client_id: str) -> str:
        ref = "pfr_" + secrets.token_hex(16)
        now = int(time.time())
        with self.store.connection() as db:
            self.ensure_schema(db)
            db.execute("DELETE FROM automation_preflight_receipts WHERE expires_at < ?", (now - 3600,))
            db.execute(
                """INSERT INTO automation_preflight_receipts
                   (tenant_id,ref,client_id,project_id,plan_id,expected_revision,definition_sha256,
                    receipt_sha256,receipt,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (tenant_id, ref, client_id, str(proposal.get("project_id") or ""),
                 str(proposal.get("plan_id") or ""), proposal.get("expected_revision"),
                 _definition_sha256(proposal), hashlib.sha256(receipt.encode("utf-8")).hexdigest(),
                 receipt, now + _PREFLIGHT_TTL_SECONDS),
            )
            db.commit()
        return ref

    def claim(self, *, tenant_id: str, client_id: str, receipt_ref: str | None = None,
              receipt: str | None = None) -> tuple[dict[str, Any], str | None]:
        """Return (proposal, claimed ref). Each stored receipt is usable once."""
        if (receipt_ref is None) == (receipt is None):
            raise PlatformValidationError(
                "Pass exactly one of receipt_ref or preflight_receipt from automation.preflight."
            )
        invalid = PlatformValidationError(
            "A valid, unused, unexpired receipt from automation.preflight is required. "
            "Run preflight for this proposal and connection again before requesting plan approval."
        )
        with self.store.connection() as db:
            self.ensure_schema(db)
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            try:
                if receipt_ref is not None:
                    if not isinstance(receipt_ref, str) or not _RECEIPT_REF.fullmatch(receipt_ref):
                        raise invalid
                    row = db.execute(
                        "SELECT * FROM automation_preflight_receipts WHERE tenant_id=? AND ref=?",
                        (tenant_id, receipt_ref),
                    ).fetchone()
                    if row is None:
                        raise invalid
                else:
                    row = db.execute(
                        "SELECT * FROM automation_preflight_receipts WHERE tenant_id=? AND receipt_sha256=?",
                        (tenant_id, hashlib.sha256(str(receipt).encode("utf-8")).hexdigest()),
                    ).fetchone()
                if row is not None and (row["client_id"] != client_id or row["used_at"] is not None
                                        or int(row["expires_at"]) <= int(time.time())):
                    raise invalid
                proposal = read_preflight_receipt(
                    row["receipt"] if row is not None else str(receipt),
                    tenant_id=tenant_id, client_id=client_id,
                )
                if row is not None:
                    if (str(proposal.get("project_id") or "") != row["project_id"]
                            or str(proposal.get("plan_id") or "") != row["plan_id"]
                            or proposal.get("expected_revision") != row["expected_revision"]
                            or _definition_sha256(proposal) != row["definition_sha256"]):
                        raise invalid
                    db.execute(
                        "UPDATE automation_preflight_receipts SET used_at=? "
                        "WHERE tenant_id=? AND ref=? AND used_at IS NULL",
                        (time.time(), tenant_id, row["ref"]),
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return proposal, (row["ref"] if row is not None else None)

    def release(self, *, tenant_id: str, ref: str | None) -> None:
        if not ref:
            return
        with self.store.connection() as db:
            db.execute(
                "UPDATE automation_preflight_receipts SET used_at=NULL WHERE tenant_id=? AND ref=?",
                (tenant_id, ref),
            )
            db.commit()


def definition_sha256(definition: dict[str, Any]) -> str:
    """Names one exact line definition, whatever line or plan holds it."""
    return hashlib.sha256(_canonical(definition).encode("utf-8")).hexdigest()


def _definition_sha256(proposal: dict[str, Any]) -> str:
    return definition_sha256(proposal.get("definition") or {})


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PlatformValidationError("Plan data must contain only finite JSON values.") from exc


def _check_json_size(value: Any) -> None:
    limit = plan_data_limit()
    if len(_canonical(value).encode("utf-8")) > limit:
        raise PlatformValidationError(f"Automation plan data exceeds the {limit // 1000} KB limit.")


def _reject_inline_secrets(value: Any, *, path: str = "plan", depth: int = 0) -> None:
    if depth > 24:
        raise PlatformValidationError("Automation plan data is nested too deeply.")
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            if _SENSITIVE_KEY.search(name):
                raise PlatformValidationError(
                    f"Plan field {path}.{name} looks like a secret. Use a configured credential reference."
                )
            _reject_inline_secrets(item, path=f"{path}.{name}", depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > 1_000:
            raise PlatformValidationError("Automation plan arrays are limited to 1,000 items.")
        for index, item in enumerate(value):
            _reject_inline_secrets(item, path=f"{path}[{index}]", depth=depth + 1)


def public_operation_cards(candidates: list[dict[str, Any]], *, max_bytes: int = 256_000) -> list[dict[str, Any]]:
    """Project operation descriptors to bounded schema cards safe for assistants."""
    fields = (
        "operation_id", "revision", "integration_id", "contract", "operation",
        "capability", "risk_class", "description", "output_schema", "kind",
        "purpose", "async", "input_semantics", "output_semantics", "completion_contract", "artifact_contract",
    )
    items: list[dict[str, Any]] = []
    total_bytes = 0
    for candidate in candidates[:50]:
        card = {key: candidate.get(key) for key in fields}
        card["schema"] = candidate.get("input_schema")
        card_bytes = len(_canonical(card).encode("utf-8"))
        if total_bytes + card_bytes > max(1, int(max_bytes)):
            break
        items.append(card)
        total_bytes += card_bytes
    return items


def preflight_definition(
    definition: dict[str, Any], *, constraints: dict[str, Any],
    operation_directory: Any, operation_actor: Any, project_id: str,
) -> dict[str, Any]:
    """Read-only authoring checks. Validation is never proof of execution."""
    issues: list[dict[str, str]] = []
    normalized: dict[str, Any] | None = None
    executor_policy: dict[str, Any] | None = None
    try:
        _check_json_size({"definition": definition, "constraints": constraints})
        _reject_inline_secrets(definition, path="definition")
        _reject_inline_secrets(constraints, path="constraints")
        normalized = validate_definition(
            json.loads(_canonical(definition)), operation_directory=operation_directory,
            actor=operation_actor, project_id=project_id,
        )
    except (PlatformValidationError, PlatformOperationError) as exc:
        issues.append({"code": "invalid_definition", "message": str(exc)})
    if normalized is not None:
        for stage in normalized.get("stages", []):
            operation_id = str(stage.get("operation_id") or "")
            if not operation_id:
                continue
            resolved = operation_directory.resolve_operation(
                operation_actor, project_id=project_id, operation_id=operation_id,
            )
            purpose = resolved.get("entry", {}).get("definition", {}).get("purpose")
            if purpose == "development_example" and constraints.get("allow_development_examples") is not True:
                issues.append({"code": "development_example", "stage_id": str(stage["id"]), "message":
                    "This stage uses a development example, not a production capability. Install a real provider. "
                    "Only an explicitly requested example workflow may set allow_development_examples=true."})
            descriptor = resolved.get("descriptor", {})
            if descriptor.get("contract") == "lynewright.execution.executor" and descriptor.get("operation") == "submit":
                try:
                    if executor_policy is None:
                        capability = operation_directory.resolve_operation(
                            operation_actor, project_id=project_id,
                            contract="lynewright.execution.executor", operation="capabilities",
                            integration_id=str(descriptor["integration_id"]),
                        )
                        response = operation_directory.invoke(
                            operation_actor, project_id=project_id,
                            operation_id=capability["operation_id"], arguments={"project_id": project_id},
                            # A fresh key forces a live read. Without it the call is
                            # deduplicated by arguments and replays the first stored
                            # result, so image allowlist or limit changes never appear.
                            invocation_key=uuid.uuid4().hex,
                        )
                        policy = response.get("result", response)
                        if isinstance(policy, dict) and isinstance(policy.get("output"), dict):
                            policy = policy["output"]
                        if not isinstance(policy, dict) or policy.get("service_status") != "ready":
                            raise PlatformValidationError("Executor capabilities could not be verified.")
                        executor_policy = policy
                    arguments = stage.get("args_template") or {}
                    intent = arguments.get("intent") if isinstance(arguments, dict) else None
                    if not isinstance(intent, dict) or not isinstance(intent.get("image"), str):
                        raise PlatformValidationError("Executor image and resource policy must be statically verifiable before planning.")
                    if intent["image"] not in executor_policy["allowed_images"]:
                        raise PlatformValidationError("Executor image is not in the live approved-image list. Read the capabilities operation; never invent a digest.")
                    limits = executor_policy["limits"]
                    inputs = intent.get("input_artifacts") or []
                    if inputs:
                        if executor_policy.get("input_artifact_transfer") is not True:
                            raise PlatformValidationError("Executor does not support input artifact transfer.")
                        from app.services.line_engine import is_template_reference
                        dynamic_inputs = is_template_reference(inputs)
                        if not dynamic_inputs and not isinstance(inputs, list):
                            raise PlatformValidationError("Executor inputs must be a reference list or a whole-field line template.")
                        if not dynamic_inputs and len(inputs) > limits.get("max_input_files", 0):
                            raise PlatformValidationError("Executor input count exceeds its live limit.")
                        total = 0
                        for artifact in ([] if dynamic_inputs else inputs):
                            if is_template_reference(artifact):
                                continue
                            if not isinstance(artifact, dict):
                                raise PlatformValidationError("Executor inputs must be declared managed artifact references.")
                            size = artifact.get("bytes")
                            if is_template_reference(size):
                                continue
                            if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= min(20_000_000, limits.get("max_input_file_bytes", 0)):
                                raise PlatformValidationError("Executor inputs require literal sizes within the live file limit.")
                            total += size
                        if total > limits.get("max_input_total_bytes", 0):
                            raise PlatformValidationError("Executor input bytes exceed its live total limit.")
                    for key, requested in (intent.get("resources") or {}).items():
                        if key in limits and (not isinstance(requested, (int, float)) or isinstance(requested, bool) or requested > limits[key]):
                            raise PlatformValidationError(f"Executor resource {key} exceeds the live authorized limit or is not a literal number.")
                    for key in ("max_files", "max_file_bytes", "max_total_bytes"):
                        requested = (intent.get("outputs") or {}).get(key)
                        if requested is not None and (not isinstance(requested, int) or isinstance(requested, bool) or requested > limits[key]):
                            raise PlatformValidationError(f"Executor output {key} exceeds the live authorized limit or is not a literal integer.")
                except Exception as exc:
                    issues.append({"code": "executor_not_ready", "stage_id": str(stage["id"]), "message": str(exc)[:800]})
    return {
        "status": "blocked" if issues else "valid_definition",
        "issues": issues,
        "normalized_definition": normalized if not issues else None,
        "execution_verified": False,
        "notes": [
            "A valid definition is not proof that its commands implement the requested task or that a run will succeed.",
            "Constraints are planning metadata; max_repairs does not implement a repair loop. Use an installed correction operation or report the gap.",
            "Before using an executor, discover its current capabilities and approved images. Never invent image digests or substitute echo commands for real checks.",
            "Managed inputs may resolve from earlier stages. Actual project ownership, sizes, hashes, and live byte limits are verified only at dispatch.",
        ],
    }


class AutomationPlanService:
    """Persists immutable revisions and creates only disabled preview lines."""

    def __init__(self, store: PlatformStore | None = None) -> None:
        self.store = store or PlatformStore()
        with self.store.connection() as db:
            self.ensure_schema(db)

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS automation_plans (
                tenant_id TEXT NOT NULL,
                id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                owner_id TEXT NOT NULL DEFAULT '',
                originating_client_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                current_revision INTEGER NOT NULL DEFAULT 1,
                expires_at_epoch INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (tenant_id,id)
            );
            CREATE INDEX IF NOT EXISTS idx_automation_plans_project
                ON automation_plans(tenant_id,project_id,status,updated_at DESC);
            CREATE TABLE IF NOT EXISTS automation_plan_revisions (
                tenant_id TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                plan_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (tenant_id,plan_id,revision),
                UNIQUE (tenant_id,plan_id,plan_hash),
                FOREIGN KEY (tenant_id,plan_id) REFERENCES automation_plans(tenant_id,id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS automation_authorizations (
                tenant_id TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                plan_hash TEXT NOT NULL,
                approved_by TEXT NOT NULL,
                scope_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at_epoch INTEGER NOT NULL,
                PRIMARY KEY (tenant_id,plan_id,revision),
                FOREIGN KEY (tenant_id,plan_id,revision)
                    REFERENCES automation_plan_revisions(tenant_id,plan_id,revision) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_automation_authorizations_expiry
                ON automation_authorizations(tenant_id,expires_at_epoch);
            CREATE TRIGGER IF NOT EXISTS automation_plan_revisions_no_update
                BEFORE UPDATE ON automation_plan_revisions
                BEGIN SELECT RAISE(ABORT,'automation plan revisions are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS automation_plan_revisions_no_delete
                BEFORE DELETE ON automation_plan_revisions
                BEGIN SELECT RAISE(ABORT,'automation plan revisions are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS automation_authorizations_no_update
                BEFORE UPDATE ON automation_authorizations
                BEGIN SELECT RAISE(ABORT,'automation approvals are append-only'); END;
            CREATE TRIGGER IF NOT EXISTS automation_authorizations_no_delete
                BEFORE DELETE ON automation_authorizations
                BEGIN SELECT RAISE(ABORT,'automation approvals are append-only'); END;
            """
        )
        plan_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(automation_plans)").fetchall()}
        if "expires_at_epoch" not in plan_columns:
            db.execute("ALTER TABLE automation_plans ADD COLUMN expires_at_epoch INTEGER NOT NULL DEFAULT 0")

    def create_or_revise(
        self, value: AutomationPlanInput | dict[str, Any], *, tenant_id: str,
        created_by: str, originating_client_id: str,
        operation_directory: Any, operation_actor: Any,
    ) -> dict[str, Any]:
        try:
            payload = value if isinstance(value, AutomationPlanInput) else AutomationPlanInput.model_validate(value)
        except Exception as exc:
            raise PlatformValidationError(str(exc)) from exc
        tenant_id = str(tenant_id or "").strip()
        project_id = str(payload.project_id).strip()
        objective = str(payload.objective).strip()
        line_name = str(payload.line_name).strip()
        if not tenant_id or not project_id or not objective or not line_name:
            raise PlatformValidationError("Tenant, project, objective, and line name are required.")
        _reject_inline_secrets(payload.definition, path="definition")
        _reject_inline_secrets(payload.constraints, path="constraints")
        _check_json_size({
            "project_id": project_id, "objective": objective, "line_name": line_name,
            "definition": payload.definition, "constraints": payload.constraints,
        })

        preflight = preflight_definition(
            payload.definition, constraints=payload.constraints, operation_directory=operation_directory,
            operation_actor=operation_actor, project_id=project_id,
        )
        if preflight["issues"]:
            raise PlatformValidationError("Plan preflight blocked: " + "; ".join(item["message"] for item in preflight["issues"]))
        normalized = preflight["normalized_definition"]
        plan_id = payload.plan_id or f"apl_{secrets.token_hex(16)}"
        expected_revision = payload.expected_revision
        revision = (expected_revision + 1) if expected_revision is not None else 1
        line_id = f"preview-{plan_id[4:]}-{revision}"
        revision_payload = {
            "schema_version": 1,
            "project_id": project_id,
            "objective": objective,
            "constraints": payload.constraints,
            "line": {"id": line_id, "name": line_name, "definition": normalized},
            "operation_snapshots": self._operation_snapshots(
                normalized, operation_directory=operation_directory,
                operation_actor=operation_actor, project_id=project_id,
            ),
        }
        _check_json_size(revision_payload)
        plan_hash = hashlib.sha256(_canonical(revision_payload).encode("utf-8")).hexdigest()

        with self.store.connection() as db, db:
            if expected_revision is None:
                db.execute(
                    "INSERT INTO automation_plans(tenant_id,id,project_id,owner_id,originating_client_id,status,current_revision,expires_at_epoch) "
                    "VALUES(?,?,?,?,?,'awaiting_authorization',1,?)",
                    (tenant_id, plan_id, project_id, str(created_by or ""), str(originating_client_id or ""),
                     int(time.time()) + _AUTHORIZATION_TTL_SECONDS),
                )
            else:
                row = db.execute(
                    "SELECT current_revision,status,project_id FROM automation_plans WHERE tenant_id=? AND id=?",
                    (tenant_id, plan_id),
                ).fetchone()
                if row is None or str(row["project_id"]) != project_id:
                    raise PlatformNotFoundError("Automation plan was not found in this project.")
                if int(row["current_revision"]) != expected_revision:
                    raise PlatformConflictError("Automation plan changed. Read the latest revision before revising it.")
                if str(row["status"]) in {"provisioning", "active"}:
                    raise PlatformConflictError("An automation plan cannot be revised while it is being applied or active.")
                db.execute(
                    "UPDATE automation_plans SET status='awaiting_authorization',current_revision=?,expires_at_epoch=?,updated_at=CURRENT_TIMESTAMP "
                    "WHERE tenant_id=? AND id=? AND current_revision=?",
                    (revision, int(time.time()) + _AUTHORIZATION_TTL_SECONDS, tenant_id, plan_id, expected_revision),
                )
            db.execute(
                "INSERT INTO automation_plan_revisions(tenant_id,plan_id,revision,plan_hash,payload_json,created_by) "
                "VALUES(?,?,?,?,?,?)",
                (tenant_id, plan_id, revision, plan_hash, _canonical(revision_payload), str(created_by or "")),
            )
        return self.get_plan(plan_id, tenant_id=tenant_id, project_id=project_id)

    def edited_proposal(self, value: dict[str, Any], *, tenant_id: str, project_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build the complete proposal that small edits to one exact version make. Saves nothing.

        Returns (proposal, base). The proposal has the form a caller could have sent in full, so the receipt, the plan
        hash and the approval that follow cover the whole result and never just the edits.
        """
        try:
            request = AutomationPlanEditInput.model_validate(value)
        except Exception as exc:
            raise PlatformValidationError(str(exc)) from exc
        plan_id, revision, wanted = request.plan_id, request.expected_revision, None
        if request.base_line_id is not None:
            match = _PLANNED_LINE.match(request.base_line_id)
            if match is None or plan_id not in {None, f"apl_{match.group(1)}"}:
                raise PlatformValidationError("This line was not made from that plan, or from any saved plan. "
                                              "Send the complete definition instead of edits.")
            plan_id, wanted = f"apl_{match.group(1)}", int(match.group(2))
        plan = self.get_plan(str(plan_id), tenant_id=tenant_id, project_id=project_id)
        current = int(plan["revision"])
        if revision is not None and revision != current:
            raise PlatformConflictError(f"The plan is at revision {current} now, not {revision}. Read it again and make the edits against that version.")
        if wanted is None:
            if not secrets.compare_digest(plan["plan_hash"], str(request.base_plan_hash)):
                raise PlatformConflictError("base_plan_hash does not belong to this plan revision. Read the plan again and make the edits against that version.")
            source, constraints = plan["line_preview"], plan["constraints"]
            base = {"plan_id": plan_id, "revision": current}
        else:
            source = ProductionLineEngine(self.store, tenant_id=str(tenant_id)).db.get_line(str(request.base_line_id))
            if str(source["project_id"]) != str(project_id):
                raise PlatformNotFoundError("Production line was not found in this project.")
            if not secrets.compare_digest(definition_sha256(source["definition"]), str(request.base_definition_sha256)):
                raise PlatformConflictError("This line changed after it was read. Call lines.get again and make the edits against that version.")
            if wanted != current and revision is None:
                raise PlatformConflictError(
                    f"This line is revision {wanted}, but its plan already has revision {current}, whose changes would be lost. "
                    f"Start from the plan, or pass expected_revision={current} to go on from this line anyway.")
            constraints = self._revision_payload(str(plan_id), wanted, tenant_id=tenant_id)["constraints"]
            base = {"line_id": str(source["id"]), "plan_id": plan_id, "revision": wanted}
        proposal = AutomationPlanInput.model_validate({
            "project_id": project_id, "objective": request.objective, "line_name": request.line_name or source["name"],
            "definition": apply_edits(source["definition"], request.edits),
            "constraints": request.constraints or constraints, "plan_id": plan_id, "expected_revision": current,
        }).model_dump(exclude_none=True)
        return proposal, base | {"definition": source["definition"]}

    def _revision_payload(self, plan_id: str, revision: int, *, tenant_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT payload_json FROM automation_plan_revisions WHERE tenant_id=? AND plan_id=? AND revision=?",
                (str(tenant_id), plan_id, revision),
            ).fetchone()
        if row is None:
            raise PlatformConflictError("The plan revision this line was made from is not available.")
        return json.loads(str(row["payload_json"]))

    @staticmethod
    def _operation_snapshots(
        definition: dict[str, Any], *, operation_directory: Any,
        operation_actor: Any, project_id: str,
    ) -> list[dict[str, Any]]:
        operation_ids: set[str] = set()
        for stage in definition.get("stages", []):
            if not isinstance(stage, dict):
                continue
            operation_id = str(stage.get("operation_id") or "").strip()
            if operation_id:
                operation_ids.add(operation_id)
            status = stage.get("status_operation")
            if isinstance(status, dict) and status.get("operation_id"):
                operation_ids.add(str(status["operation_id"]))
        snapshots = []
        for operation_id in sorted(operation_ids):
            resolved = operation_directory.resolve_operation(
                operation_actor, project_id=project_id, operation_id=operation_id,
            )
            descriptor = resolved["descriptor"]
            snapshots.append({
                key: descriptor.get(key) for key in (
                    "operation_id", "revision", "integration_id", "connection_id",
                    "contract", "operation", "capability", "risk_class",
                )
            })
        return snapshots

    def get_plan(self, plan_id: str, *, tenant_id: str, project_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            plan = db.execute(
                "SELECT * FROM automation_plans WHERE tenant_id=? AND id=? AND project_id=?",
                (str(tenant_id), str(plan_id), str(project_id)),
            ).fetchone()
            if plan is None:
                raise PlatformNotFoundError("Automation plan was not found in this project.")
            revision = db.execute(
                "SELECT * FROM automation_plan_revisions WHERE tenant_id=? AND plan_id=? AND revision=?",
                (str(tenant_id), str(plan_id), int(plan["current_revision"])),
            ).fetchone()
            authorization = db.execute(
                "SELECT * FROM automation_authorizations WHERE tenant_id=? AND plan_id=? AND revision=?",
                (str(tenant_id), str(plan_id), int(plan["current_revision"])),
            ).fetchone()
        if revision is None:
            raise PlatformConflictError("Automation plan revision is unavailable.")
        payload = json.loads(str(revision["payload_json"]))
        expires_at = int(authorization["expires_at_epoch"]) if authorization is not None else None
        now = int(time.time())
        line_preview = payload["line"] | {"enabled": False, "persisted": False}
        if str(plan["status"]) == "ready":
            try:
                saved_line = ProductionLineEngine(self.store, tenant_id=str(tenant_id)).db.get_line(
                    str(payload["line"]["id"]),
                )
            except PlatformNotFoundError:
                pass
            else:
                if str(saved_line["project_id"]) == str(project_id):
                    line_preview["enabled"] = bool(saved_line["enabled"])
                    line_preview["persisted"] = True
        return {
            "id": str(plan["id"]),
            "project_id": str(plan["project_id"]),
            "status": str(plan["status"]),
            "revision": int(plan["current_revision"]),
            "expires_at_epoch": int(plan["expires_at_epoch"]),
            "plan_hash": str(revision["plan_hash"]),
            "objective": payload["objective"],
            "constraints": payload["constraints"],
            "line_preview": line_preview,
            "operation_snapshots": payload["operation_snapshots"],
            "authorization": {
                "approved": bool(authorization is not None and expires_at is not None and expires_at > now
                                  and int(plan["expires_at_epoch"]) > now
                                  and str(authorization["plan_hash"]) == str(revision["plan_hash"])),
                "approved_by": str(authorization["approved_by"]) if authorization is not None else "",
                "approved_at": str(authorization["created_at"]) if authorization is not None else "",
                "expires_at_epoch": expires_at,
            },
        }

    def list_plans(self, *, tenant_id: str, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.store.connection() as db:
            rows = db.execute(
                "SELECT id FROM automation_plans WHERE tenant_id=? AND project_id=? "
                "ORDER BY updated_at DESC,id LIMIT ?",
                (str(tenant_id), str(project_id), max(1, min(int(limit), 100))),
            ).fetchall()
        return [self.get_plan(str(row["id"]), tenant_id=tenant_id, project_id=project_id) for row in rows]

    def authorize(
        self, plan_id: str, *, tenant_id: str, project_id: str,
        revision: int, plan_hash: str, approved_by: str,
    ) -> dict[str, Any]:
        with self.store.connection() as db, db:
            plan = db.execute(
                "SELECT current_revision,status FROM automation_plans WHERE tenant_id=? AND id=? AND project_id=?",
                (str(tenant_id), str(plan_id), str(project_id)),
            ).fetchone()
            if plan is None:
                raise PlatformNotFoundError("Automation plan was not found in this project.")
            if int(plan["current_revision"]) != int(revision):
                raise PlatformConflictError("Only the current automation plan revision can be approved.")
            if str(plan["status"]) in {"provisioning", "ready", "active"}:
                raise PlatformConflictError("This plan is already being applied or has been applied.")
            plan_expiration = db.execute(
                "SELECT expires_at_epoch FROM automation_plans WHERE tenant_id=? AND id=?",
                (str(tenant_id), str(plan_id)),
            ).fetchone()
            if plan_expiration is None or int(plan_expiration["expires_at_epoch"]) <= int(time.time()):
                raise PlatformConflictError("This automation plan has expired. Create a new revision before approving it.")
            stored = db.execute(
                "SELECT plan_hash FROM automation_plan_revisions WHERE tenant_id=? AND plan_id=? AND revision=?",
                (str(tenant_id), str(plan_id), int(revision)),
            ).fetchone()
            if stored is None or not secrets.compare_digest(str(stored["plan_hash"]), str(plan_hash)):
                raise PlatformConflictError("The plan changed. Review its current revision before approving it.")
            prior = db.execute(
                "SELECT * FROM automation_authorizations WHERE tenant_id=? AND plan_id=? AND revision=?",
                (str(tenant_id), str(plan_id), int(revision)),
            ).fetchone()
            if prior is None:
                scope = {"actions": ["create_disabled_preview_line"], "project_id": str(project_id)}
                db.execute(
                    "INSERT OR IGNORE INTO automation_authorizations(tenant_id,plan_id,revision,plan_hash,approved_by,scope_json,expires_at_epoch) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (str(tenant_id), str(plan_id), int(revision), str(plan_hash), str(approved_by),
                     _canonical(scope), int(time.time()) + _AUTHORIZATION_TTL_SECONDS),
                )
            db.execute(
                "UPDATE automation_plans SET status='authorized',updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant_id=? AND id=? AND current_revision=? AND status!='ready'",
                (str(tenant_id), str(plan_id), int(revision)),
            )
        return self.get_plan(plan_id, tenant_id=tenant_id, project_id=project_id)

    def apply_preview(
        self, plan_id: str, *, tenant_id: str, project_id: str,
        revision: int, plan_hash: str, created_by: str,
        operation_directory: Any, operation_actor: Any,
    ) -> dict[str, Any]:
        plan = self.get_plan(plan_id, tenant_id=tenant_id, project_id=project_id)
        if plan["revision"] != int(revision) or not secrets.compare_digest(plan["plan_hash"], str(plan_hash)):
            raise PlatformConflictError("The requested plan revision is no longer current.")
        if plan["status"] == "ready":
            return plan
        if int(plan["expires_at_epoch"]) <= int(time.time()):
            raise PlatformConflictError("This automation plan has expired. Create a new revision before applying it.")
        if not plan["authorization"]["approved"]:
            raise PlatformConflictError("A tenant administrator must approve this plan revision before it can be applied.")

        self._verify_operation_snapshots(
            plan["operation_snapshots"], operation_directory=operation_directory,
            operation_actor=operation_actor, project_id=project_id,
        )
        with self.store.connection() as db, db:
            authorization = db.execute(
                """SELECT p.current_revision,p.expires_at_epoch AS plan_expires,
                          a.plan_hash,a.expires_at_epoch AS authorization_expires
                   FROM automation_plans p JOIN automation_authorizations a
                     ON a.tenant_id=p.tenant_id AND a.plan_id=p.id AND a.revision=?
                   WHERE p.tenant_id=? AND p.id=? AND p.project_id=?""",
                (int(revision), str(tenant_id), str(plan_id), str(project_id)),
            ).fetchone()
            now = int(time.time())
            if (authorization is None or int(authorization["current_revision"]) != int(revision)
                    or int(authorization["plan_expires"]) <= now
                    or int(authorization["authorization_expires"]) <= now
                    or not secrets.compare_digest(str(authorization["plan_hash"]), str(plan_hash))):
                raise PlatformConflictError("This plan approval expired or no longer covers the current revision.")
            cursor = db.execute(
                "UPDATE automation_plans SET status='provisioning',updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant_id=? AND id=? AND project_id=? AND current_revision=? AND status!='ready'",
                (str(tenant_id), str(plan_id), str(project_id), int(revision)),
            )
            if cursor.rowcount != 1:
                current = db.execute(
                    "SELECT status,current_revision FROM automation_plans WHERE tenant_id=? AND id=?",
                    (str(tenant_id), str(plan_id)),
                ).fetchone()
                if current is None:
                    raise PlatformNotFoundError("Automation plan was not found.")
                if int(current["current_revision"]) != int(revision):
                    raise PlatformConflictError("The requested plan revision is no longer current.")
                if str(current["status"]) != "ready":
                    raise PlatformConflictError("This automation plan is already being applied.")

        preview = plan["line_preview"]
        engine = ProductionLineEngine(self.store, tenant_id=tenant_id)
        try:
            engine.db.put_line(
                str(preview["id"]), name=str(preview["name"]), project_id=str(project_id),
                definition=preview["definition"], enabled=False, actor_id=str(created_by or "automation-plan"),
                operation_directory=operation_directory, operation_actor=operation_actor, create_only=True,
            )
        except PlatformConflictError:
            # A retry after a lost response is safe only when the exact disabled
            # line from this revision already exists.
            try:
                line = engine.db.get_line(str(preview["id"]))
            except PlatformNotFoundError:
                self._set_status(tenant_id, plan_id, revision, "authorized")
                raise
            if (line["project_id"] != str(project_id) or line["name"] != preview["name"]
                    or line["definition"] != preview["definition"] or line["enabled"]):
                self._set_status(tenant_id, plan_id, revision, "failed")
                raise PlatformConflictError("The preview line id is already used by different line data.")
        except Exception:
            self._set_status(tenant_id, plan_id, revision, "authorized")
            raise
        self._set_status(tenant_id, plan_id, revision, "ready")
        return self.get_plan(plan_id, tenant_id=tenant_id, project_id=project_id)

    @staticmethod
    def _verify_operation_snapshots(
        snapshots: list[dict[str, Any]], *, operation_directory: Any,
        operation_actor: Any, project_id: str,
    ) -> None:
        for snapshot in snapshots:
            resolved = operation_directory.resolve_operation(
                operation_actor, project_id=project_id,
                operation_id=str(snapshot.get("operation_id") or ""),
            )
            descriptor = resolved["descriptor"]
            if any(descriptor.get(key) != snapshot.get(key) for key in snapshot):
                raise PlatformConflictError(
                    "An installed operation changed after plan approval. Create a new plan revision and review it."
                )

    def _set_status(self, tenant_id: str, plan_id: str, revision: int, status: str) -> None:
        with self.store.connection() as db, db:
            db.execute(
                "UPDATE automation_plans SET status=?,updated_at=CURRENT_TIMESTAMP "
                "WHERE tenant_id=? AND id=? AND current_revision=?",
                (str(status), str(tenant_id), str(plan_id), int(revision)),
            )
