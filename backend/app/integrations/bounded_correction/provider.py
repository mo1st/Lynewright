"""Persisted correction using authorized operation references and managed artifacts.

Each poll advances at most one child call. A saved prepared invocation is
reconciled after interruption; an unknown remote effect is never replayed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
import time
from typing import Any

from execution_contracts import CorrectionArtifact, CorrectionRequest, ValidationReport, canonical_json

from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformValidationError


CONTRACT = "lynewright.execution.correction"
_LEASE_SECONDS = 900
_SESSION = re.compile(r"^cs_[a-f0-9]{40}$")
_HANDLE_SCHEMA = {"type": "object", "properties": {"session_id": {"type": "string", "pattern": _SESSION.pattern}},
                  "required": ["session_id"], "additionalProperties": False}
_REQUEST_SCHEMA = CorrectionRequest.model_json_schema()
_REQUEST_DEFINITIONS = _REQUEST_SCHEMA.pop("$defs", {})


class _LeaseLost(PlatformOperationError):
    """Another poll owns reconciliation; the old caller must stop writing."""


def _field(value: dict[str, Any], path: str) -> Any:
    node: Any = value
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _argument(path: str, value: Any) -> dict[str, Any]:
    parts = path.split(".")
    if not 1 <= len(parts) <= 8 or any(not part or part.startswith("_") for part in parts):
        raise PlatformValidationError("Invalid declared polling argument path.")
    result: dict[str, Any] = {}
    node = result
    for part in parts[:-1]:
        node[part] = {}
        node = node[part]
    node[parts[-1]] = value
    return result


class BoundedCorrection:
    operation_schemas = {
        "start": {
            "type": "object", "properties": {"request": _REQUEST_SCHEMA}, "$defs": _REQUEST_DEFINITIONS,
            "required": ["request"], "additionalProperties": False,
            "caller_capability": "mcp:client:use", "read_only": False, "risk_class": "PUBLICATION",
            "description": "Start generic persisted correction on existing managed artifacts. Pin validator/corrector operation IDs and revisions. Validator consumes artifacts and validator_revision and returns validation_report (schema v1); corrector consumes artifacts and validation_report and returns artifacts. No producer, installation, host shell, or automatic human approval. Poll to advance. Monetary budgets unavailable; each child must enforce its own execution limits.",
        },
        "status": {**_HANDLE_SCHEMA, "caller_capability": "storage:read", "read_only": True,
                   "risk_class": "READ_ONLY", "description": "Read correction progress and retained evidence without dispatching work."},
        "poll": {**_HANDLE_SCHEMA, "caller_capability": "mcp:client:use", "read_only": False,
                 "risk_class": "PUBLICATION", "description": "Reconcile one child or advance one bounded correction step; never replay unknown external effects."},
        "cancel": {**_HANDLE_SCHEMA, "caller_capability": "mcp:client:use", "read_only": False,
                   "risk_class": "PUBLICATION", "description": "Stop new correction steps. An already dispatched child is observed to completion; this does not forcibly terminate a third-party job."},
    }

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        if not sdk.project_id:
            raise PlatformValidationError("Correction requires an explicit project scope.")
        if operation == "start":
            return self._start(sdk, payload, invocation_context)
        sid = str(payload.get("session_id") or "")
        if not _SESSION.fullmatch(sid):
            raise PlatformValidationError("Invalid correction session ID.")
        state = sdk.storage.get(sid)
        if operation == "status":
            return self._public(state)
        if operation == "cancel":
            for _ in range(8):
                if state["outcome"] != "processing":
                    return self._public(state)
                changed = {**state, "cancellation_requested": True}
                if sdk.storage.compare_and_set(sid, expected=state, value=changed):
                    return self._public(changed)
                state = sdk.storage.get(sid)
            raise PlatformOperationError("Correction is updating; try cancellation again.")
        if operation != "poll":
            raise PlatformValidationError("Unsupported correction operation.")
        return self._poll(sdk, sid, state)

    def _start(self, sdk: Any, payload: dict[str, Any], context: Any) -> dict[str, Any]:
        request = CorrectionRequest.model_validate(payload["request"])
        encoded = canonical_json(request)
        if len(json.dumps(request.model_dump(mode="json"), ensure_ascii=True).encode("utf-8")) > 20000:
            raise PlatformValidationError("Correction configuration exceeds 20 KB.")
        key = str(getattr(context or sdk.invocation_context, "idempotency_key", "") or "")
        if not key:
            raise PlatformValidationError("Correction start requires a host idempotency key.")
        sid = "cs_" + hashlib.sha256(key.encode()).hexdigest()[:40]
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        try:
            existing = sdk.storage.get(sid)
        except PlatformNotFoundError:
            existing = None
        if existing is not None:
            if existing["request_hash"] != fingerprint:
                raise PlatformValidationError("Correction idempotency key conflicts with another request.")
            return self._public(existing)
        steps = {}
        for kind, ref in (("validate", request.validator), ("repair", request.corrector)):
            descriptor = self._descriptor(sdk, ref.operation_id, ref.revision)
            properties = (descriptor.get("input_schema") or {}).get("properties") or {}
            required = {"artifacts", "validator_revision" if kind == "validate" else "validation_report"}
            if not required.issubset(properties):
                raise PlatformValidationError("Correction child does not declare the standard artifact/evidence input fields.")
            poll = sdk.operations.poll_descriptor(ref.operation_id)
            if poll:
                self._descriptor(sdk, poll["operation_id"], poll["revision"])
            steps[kind] = {
                "operation_id": ref.operation_id, "revision": ref.revision,
                "arguments": ref.arguments, "async": descriptor.get("async") or {},
                "poll": {"operation_id": poll["operation_id"], "revision": poll["revision"]} if poll else None,
            }
        artifacts = [item.model_dump(mode="json") for item in request.artifacts]
        self._verify_artifacts(sdk, artifacts, request.max_total_artifact_bytes)
        state = {
            "session_id": sid, "request_hash": fingerprint, "outcome": "processing", "reason": "",
            "created_at": time.time(), "dispatch_until": time.time() + request.dispatch_window_seconds,
            "max_repairs": request.max_repairs, "repairs_reserved": 0,
            "max_total_artifact_bytes": request.max_total_artifact_bytes,
            "max_polls": request.max_polls, "polls": 0, "steps": steps,
            "phase": "validate", "artifacts": artifacts, "history": [], "validation_report_ref": None,
            "pending": None, "task": None, "cancellation_requested": False,
            "lease_owner": "", "lease_until": 0, "next_poll_at": 0,
        }
        if not sdk.storage.compare_and_set(sid, expected=None, value=state):
            state = sdk.storage.get(sid)
            if state["request_hash"] != fingerprint:
                raise PlatformValidationError("Correction idempotency key conflicts with another request.")
        return self._public(state)

    @staticmethod
    def _descriptor(sdk: Any, operation_id: str, revision: str) -> dict[str, Any]:
        descriptor = sdk.operations.describe(operation_id)
        if descriptor["revision"] != revision:
            raise PlatformValidationError("Correction operation revision changed; approve a new session.")
        if descriptor.get("destructive") or descriptor.get("contract") == CONTRACT:
            raise PlatformValidationError("Correction cannot delegate destructive or recursive coordinator operations.")
        if descriptor.get("purpose") == "development_example":
            raise PlatformValidationError("Development examples cannot provide correction evidence.")
        return descriptor

    @staticmethod
    def _verify_artifacts(sdk: Any, artifacts: list[dict[str, Any]], budget: int) -> None:
        parsed = [CorrectionArtifact.model_validate(item) for item in artifacts]
        if not 1 <= len(parsed) <= 8 or len({item.artifact_id for item in parsed}) != len(parsed):
            raise PlatformValidationError("Correction requires one to eight unique artifacts.")
        if sum(item.bytes for item in parsed) > budget:
            raise PlatformValidationError("Correction artifacts exceed the session byte budget.")
        for item in parsed:
            body = sdk.media.read_managed(item.artifact_id, max_bytes=max(1, item.bytes))
            if len(body) != item.bytes or hashlib.sha256(body).hexdigest() != item.sha256:
                raise PlatformValidationError("Correction artifact bytes do not match their immutable reference.")

    def _persist(self, sdk: Any, sid: str, state: dict[str, Any], owner: str) -> None:
        for _ in range(8):
            current = sdk.storage.get(sid)
            if current.get("lease_owner") != owner:
                raise _LeaseLost("Correction poll lost its checkpoint lease.")
            state["cancellation_requested"] = current["cancellation_requested"]
            if state["cancellation_requested"] and state["outcome"] == "passed":
                self._finish(state, "cancelled", "Cancellation was recorded before the final checkpoint.")
            state["lease_owner"] = owner
            state["lease_until"] = time.time() + _LEASE_SECONDS
            if sdk.storage.compare_and_set(sid, expected=current, value=state):
                return
        raise PlatformOperationError("Correction checkpoint is busy.")

    def _poll(self, sdk: Any, sid: str, original: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        if original["outcome"] != "processing" or now < max(original["lease_until"], original["next_poll_at"]):
            return self._public(original)
        owner = secrets.token_hex(16)
        state = copy.deepcopy(original)
        state.update(lease_owner=owner, lease_until=now + _LEASE_SECONDS)
        if not sdk.storage.compare_and_set(sid, expected=original, value=state):
            return self._public(sdk.storage.get(sid))
        try:
            for step in state["steps"].values():
                self._descriptor(sdk, step["operation_id"], step["revision"])
                if step["poll"]:
                    self._descriptor(sdk, step["poll"]["operation_id"], step["poll"]["revision"])
            self._advance(sdk, sid, state, owner)
        except _LeaseLost:
            return self._public(sdk.storage.get(sid))
        except (PlatformValidationError, ValueError):
            self._finish(state, "execution_failed", "Operation contract, revision, or artifact verification failed.")
        except Exception:
            # A pending invocation is retained for inspection, never replayed.
            self._finish(state, "execution_failed", "Child dispatch or reconciliation failed; inspect the retained invocation before starting a new session.")
        finally:
            current = sdk.storage.get(sid)
            if current.get("lease_owner") == owner:
                self._persist(sdk, sid, state, owner)
            # Release only our own lease, preserving concurrent cancellation.
            for _ in range(8):
                current = sdk.storage.get(sid)
                if current.get("lease_owner") != owner:
                    break
                released = {**current, "lease_owner": "", "lease_until": 0, "next_poll_at": time.time() + 2}
                if sdk.storage.compare_and_set(sid, expected=current, value=released):
                    state = released
                    break
        return self._public(state)

    def _advance(self, sdk: Any, sid: str, state: dict[str, Any], owner: str) -> None:
        if not state["pending"]:
            if state["cancellation_requested"] and not state["task"]:
                self._finish(state, "cancelled", "Stopped before dispatching another child.")
                return
            if time.time() >= state["dispatch_until"] and not state["task"]:
                self._finish(state, "needs_review", "Dispatch window exhausted.")
                return
            if state["polls"] >= state["max_polls"]:
                self._finish(state, "execution_failed", "Polling budget exhausted; any outstanding child requires operator reconciliation.")
                return
            step = state["steps"][state["phase"]]
            if state["task"]:
                ref = step["poll"]
                arguments = _argument(str(step["async"].get("status_argument") or step["async"].get("job_id_path") or "id"), state["task"])
            else:
                ref = step
                arguments = {**step["arguments"], "artifacts": state["artifacts"]}
                if state["phase"] == "validate":
                    arguments["validator_revision"] = step["revision"]
                else:
                    if state["repairs_reserved"] >= state["max_repairs"]:
                        self._finish(state, "needs_review", "Repair limit exhausted.")
                        return
                    report_ref = state["validation_report_ref"]
                    self._verify_artifacts(sdk, [report_ref], 64000)
                    body = sdk.media.read_managed(report_ref["artifact_id"], max_bytes=64000)
                    arguments["validation_report"] = ValidationReport.model_validate_json(body).model_dump(mode="json")
            prepared = sdk.operations.prepare(ref["operation_id"], arguments,
                key=f"{sid}:{state['phase']}:{state['repairs_reserved']}:{state['polls']}", revision=ref["revision"])
            if state["phase"] == "repair" and not state["task"]:
                state["repairs_reserved"] += 1
            state["polls"] += 1
            state["pending"] = {"prepared_id": prepared["prepared_invocation_id"], "created_at": time.time()}
            self._persist(sdk, sid, state, owner)
        pending = state["pending"]
        prepared = sdk.operations.read_prepared(pending["prepared_id"])
        execution = prepared["execution"]
        if execution is None:
            # Re-read cancellation immediately before issuing a new effect.
            self._persist(sdk, sid, state, owner)
            if state["cancellation_requested"] and not state["task"]:
                self._finish(state, "cancelled", "Stopped before the prepared child was dispatched.")
                return
            if time.time() >= state["dispatch_until"] and not state["task"]:
                self._finish(state, "needs_review", "Dispatch window exhausted before child admission.")
                return
            execution = sdk.operations.invoke_prepared(pending["prepared_id"])
        if execution["status"] in {"failed", "cancelled"}:
            self._finish(state, "execution_failed", "Child operation failed; its invocation is retained.")
            return
        value = execution.get("result")
        if not isinstance(value, dict):
            if time.time() - pending["created_at"] >= _LEASE_SECONDS:
                self._finish(state, "execution_failed", "Child outcome is indeterminate; no automatic replay is permitted.")
            return
        # Mapped transports may add one provenance envelope.
        if isinstance(value.get("output"), dict):
            value = value["output"]
        step = state["steps"][state["phase"]]
        metadata = step["async"]
        lifecycle = str(_field(value, metadata.get("state_field") or "state") or value.get("status") or "").lower()
        active = set(metadata.get("active_states") or ["accepted", "queued", "running", "processing", "pending", "in_progress"])
        if metadata and lifecycle in active:
            task = str(_field(value, metadata.get("job_id_path") or "id") or state["task"] or "")
            if not task or not step["poll"] or len(task) > 255:
                raise PlatformValidationError("Async child lacks its declared task handle.")
            if state["task"] and state["task"] != task:
                raise PlatformValidationError("Async child changed its task identity.")
            state.update(task=task, pending=None)
            return
        if lifecycle in {"failed", "cancelled", "canceled", "rejected"}:
            self._finish(state, "execution_failed", "Async child reported failure.")
            return
        if metadata and lifecycle not in set(metadata.get("terminal_states") or ["completed", "succeeded"]):
            raise PlatformValidationError("Async child returned no recognized terminal state.")
        if state["phase"] == "validate":
            report = ValidationReport.model_validate(value.get("validation_report"))
            expected = sorted(state["artifacts"], key=lambda item: item["artifact_id"])
            observed = sorted([item.model_dump(mode="json") for item in report.artifacts], key=lambda item: item["artifact_id"])
            if report.validator_revision != step["revision"] or observed != expected:
                raise PlatformValidationError("Validation report is not bound to this validator and artifact set.")
            self._verify_artifacts(sdk, observed, state["max_total_artifact_bytes"])
            if report.evidence:
                self._verify_artifacts(sdk,[item.model_dump(mode="json") for item in report.evidence],16_000_000)
            report_body = canonical_json(report).encode("utf-8")
            media = sdk.media.upload_artifact(name=f"validation-{state['repairs_reserved']}.json",
                content_type="application/json", body=report_body)
            state["history"].append({"kind": "validation", "attempt": state["repairs_reserved"],
                                     "passed": report.passed, "report_media_id": media["media_id"],
                                     "evidence": [item.model_dump(mode="json") for item in report.evidence],
                                     "artifacts": observed, "prepared_id": pending["prepared_id"]})
            state["validation_report_ref"] = {"artifact_id": media["media_id"],
                "sha256": hashlib.sha256(report_body).hexdigest(), "bytes": len(report_body)}
            if report.passed and not state["cancellation_requested"]:
                self._finish(state, "passed", "Pinned validator passed the final verified artifact set.")
            elif state["repairs_reserved"] >= state["max_repairs"]:
                self._finish(state, "needs_review", "Validation failed and repair limit was reached.")
            else:
                state["phase"] = "repair"
        else:
            artifacts = value.get("artifacts")
            if not isinstance(artifacts, list):
                raise PlatformValidationError("Corrector must return artifact references.")
            self._verify_artifacts(sdk, artifacts, state["max_total_artifact_bytes"])
            state["artifacts"] = [CorrectionArtifact.model_validate(item).model_dump(mode="json") for item in artifacts]
            state["history"].append({"kind": "repair", "attempt": state["repairs_reserved"],
                                     "artifacts": state["artifacts"], "prepared_id": pending["prepared_id"]})
            state["phase"] = "validate"
        state.update(pending=None, task=None)
        if state["cancellation_requested"]:
            self._finish(state, "cancelled", "No new steps will start; the admitted child completed.")

    @staticmethod
    def _finish(state: dict[str, Any], outcome: str, reason: str) -> None:
        state.update(outcome=outcome, reason=reason)

    @staticmethod
    def _public(state: dict[str, Any]) -> dict[str, Any]:
        outcome = state["outcome"]
        evidence=next((item.get("evidence",[]) for item in reversed(state["history"]) if item["kind"]=="validation"),[])
        return {"schema_version": 1, "session_id": state["session_id"],
                "status": "processing" if outcome == "processing" else "succeeded" if outcome == "passed" else "cancelled" if outcome == "cancelled" else "failed",
                "outcome": outcome, "reason": state["reason"], "phase": state["phase"],
                "repairs_reserved": state["repairs_reserved"], "max_repairs": state["max_repairs"],
                "cancellation_requested": state["cancellation_requested"],
                "artifacts": state["artifacts"], "history": state["history"],
                "validation_report_ref": state.get("validation_report_ref"),
                "evidence": evidence,
                "items": [{"media_id":item["artifact_id"],"label":f"Validation evidence {index+1}"} for index,item in enumerate(evidence)],
                "pending_invocation": (state["pending"] or {}).get("prepared_id"),
                "monetary_budget": "unavailable", "dispatch_until": state["dispatch_until"]}
