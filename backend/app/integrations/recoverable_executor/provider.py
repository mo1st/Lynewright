"""SDK-scoped adapter for the private recoverable executor API."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import quote

from execution_contracts import (
    ArtifactAcknowledgement, ArtifactAcknowledgementEntry, ExecutionIntent,
    ExecutionResult, ExecutionStatus, canonical_json,
)

from app.services.platform_services import PlatformOperationError, PlatformValidationError


_CONTRACT = "lynewright.execution.executor"
_CREDENTIAL_REF = "lynewright_executor_token"
_INTERNAL_ENDPOINT = "executor"
_MAX_ARTIFACT_BYTES = 100_000_000
_DIAG_CATEGORIES = frozenset({
    "succeeded", "nonzero_exit", "signal", "timeout", "oom", "cancelled",
    "admission_rejected", "input_rejected", "export_rejected", "sandbox_error", "indeterminate",
})
_LOG_CAPTURE_VALUES = frozenset({"captured", "unavailable_in_image", "disabled", "failed"})
_REDACT_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----"
    r"|(?i:\bBearer\s+[A-Za-z0-9._~+/-]+={0,2})"
    r"|(?i:\b(?:api[_-]?key|key|token|secret|password|authorization|cookie)\b[\"']?\s*[:=]\s*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;]+))"
    r"|(?i:\bsk-[A-Za-z0-9_-]{12,}\b)"
    r"|(?i:\bEXAMPLESECRET_[A-Z0-9_]+\b)"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|https?://[^\s?#]+\?[^\s#]*"
    r"|\b(?:[0-9a-f]{32,}|[A-Za-z0-9+/_-]{32,}={0,2})\b",
    re.IGNORECASE | re.DOTALL,
)


def _redact_diagnostic_text(value: Any) -> str:
    return _REDACT_RE.sub("[redacted]", str(value or ""))


def _parse_diag(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("schema") != "lw.exec.diag/1":
        return None
    return {key: value[key] for key in (
        "category", "exit_code", "signal", "oom_killed", "timed_out",
        "stdout_tail", "stderr_tail", "log_capture",
    ) if key in value}


def _diagnostic_tail(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.encode("utf-8", errors="replace")[-3000:]
    redacted = _redact_diagnostic_text(raw.decode("utf-8", errors="replace"))
    return redacted.encode("utf-8", errors="replace")[-3000:].decode("utf-8", errors="replace")


def _intent_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "execution_reference": {"type": "string", "minLength": 1, "maxLength": 255},
            "parent_execution_reference": {"type": ["string", "null"], "maxLength": 255},
            "image": {"type": "string", "minLength": 1, "maxLength": 512, "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[a-f0-9]{64}$"},
            "argv": {"type": "array", "minItems": 1, "maxItems": 256, "items": {"type": "string", "maxLength": 65536}},
            "input_artifacts": {
                "type": "array", "maxItems": 128,
                "description": "Managed media in this project, transferred and mounted read-only under /inputs/<path>. Provide exact SHA-256, byte size, and relative path. No URLs, host paths, or archives are resolved/extracted.",
                "items": {"type": "object", "properties": {
                    "artifact_id": {"type": "string", "pattern": r"^med_[A-Za-z0-9_-]+$", "maxLength": 128},
                    "sha256": {"type": "string", "pattern": r"^[a-f0-9]{64}$"},
                    "bytes": {"type": "integer", "minimum": 0, "maximum": 20000000},
                    "path": {"type": "string", "minLength": 1, "maxLength": 1024,
                             "pattern": r'^(?!/)(?!.*(?:^|/)\.{1,2}(?:/|$))[^\\,\x00-\x1f:\"]+$'},
                }, "required": ["artifact_id", "sha256", "bytes", "path"], "additionalProperties": False},
            },
            "outputs": {
                "type": "object",
                "properties": {
                    "paths": {"type": "array", "minItems": 1, "maxItems": 128, "items": {"type": "string", "maxLength": 1024, "pattern": r"^(?!/)(?!.*(?:^|/)\.{1,2}(?:/|$))[^\\\x00-\x1f]+$"}, "description": "Relative file paths under /work, for example report.json; never /out/report.json."},
                    "required_paths": {"type": "array", "maxItems": 128, "items": {"type": "string", "maxLength": 1024, "pattern": r"^(?!/)(?!.*(?:^|/)\.{1,2}(?:/|$))[^\\\x00-\x1f]+$"}},
                    "max_files": {"type": "integer", "minimum": 1, "maximum": 128},
                    "max_file_bytes": {"type": "integer", "minimum": 1, "maximum": 2000000000},
                    "max_total_bytes": {"type": "integer", "minimum": 1, "maximum": 4000000000},
                },
                "required": ["paths"],
                "additionalProperties": False,
            },
            "resources": {
                "type": "object",
                "properties": {
                    "cpu_millis": {"type": "integer", "minimum": 1, "maximum": 64000},
                    "memory_bytes": {"type": "integer", "minimum": 16777216, "maximum": 274877906944},
                    "process_limit": {"type": "integer", "minimum": 1, "maximum": 8192},
                    "workspace_bytes": {"type": "integer", "minimum": 1048576, "maximum": 4000000000},
                    "log_bytes": {"type": "integer", "minimum": 0, "maximum": 100000000},
                    "wall_time_seconds": {"type": "integer", "minimum": 1, "maximum": 604800},
                },
                "additionalProperties": False,
                "required": ["cpu_millis", "memory_bytes", "process_limit", "workspace_bytes", "log_bytes", "wall_time_seconds"],
            },
        },
        "required": ["execution_reference", "image", "argv", "outputs", "resources"],
        "additionalProperties": False,
    }


class RecoverableExecutor:
    operation_schemas = {
        "capabilities": {
            "type": "object", "properties": {}, "additionalProperties": False,
            "caller_capability": "network:use", "read_only": True, "risk_class": "READ_ONLY",
            "description": "Read live executor readiness, exact approved image digests, resource limits, output directory, and unsupported features before composing any execution intent. Offline means network isolation, not a stopped service.",
        },
        "submit": {
            "type": "object",
            "properties": {"intent": _intent_schema()},
            "required": ["intent"],
            "additionalProperties": False,
            "caller_capability": "network:use",
            "read_only": False,
            "risk_class": "PUBLICATION",
            "description": "Submit execution only after reading capabilities. Use an approved image digest and explicit resources within live limits. Managed project input files are verified and mounted read-only under /inputs; commands write to /work. Output paths are relative to /work; use required_paths for mandatory artifacts. Network and secrets remain unavailable. An exit code alone does not prove quality.",
        },
        "status": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "minLength": 1, "maxLength": 128}},
            "required": ["job_id"],
            "additionalProperties": False,
            "caller_capability": "network:use",
            "read_only": True,
            "risk_class": "READ_ONLY",
            "description": "Read an executor job's current lifecycle and recovery state.",
        },
        "result": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "minLength": 1, "maxLength": 128}},
            "required": ["job_id"],
            "additionalProperties": False,
            "caller_capability": "media:create",
            "read_only": False,
            "risk_class": "PUBLICATION",
            "description": "Poll execution; import and acknowledge verified outputs before returning terminal success.",
        },
        "cancel": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "minLength": 1, "maxLength": 128}},
            "required": ["job_id"],
            "additionalProperties": False,
            "caller_capability": "network:use",
            "read_only": False,
            "risk_class": "DESTRUCTIVE",
            "description": "Request cancellation of an active executor job.",
        },
    }

    def invoke(
        self,
        sdk: Any,
        operation: str,
        payload: dict[str, Any],
        *,
        invocation_context: Any = None,
    ) -> dict[str, Any]:
        if operation == "capabilities":
            return sdk.credentials.use_declared(
                _CREDENTIAL_REF,
                lambda token: self._capabilities(sdk, token),
            )
        if operation == "submit":
            return sdk.credentials.use_declared(
                _CREDENTIAL_REF,
                lambda token: self._submit(sdk, payload, token, invocation_context),
            )
        if operation == "status":
            return sdk.credentials.use_declared(
                _CREDENTIAL_REF,
                lambda token: self._status(sdk, str(payload.get("job_id") or ""), token),
            )
        if operation == "result":
            return sdk.credentials.use_declared(
                _CREDENTIAL_REF,
                lambda token: self._result(sdk, str(payload.get("job_id") or ""), token),
            )
        if operation == "cancel":
            return sdk.credentials.use_declared(
                _CREDENTIAL_REF,
                lambda token: self._cancel(sdk, str(payload.get("job_id") or ""), token),
            )
        raise PlatformValidationError("Unsupported executor operation.")

    def _submit(self, sdk: Any, payload: dict[str, Any], token: str, context: Any) -> dict[str, Any]:
        raw = payload.get("intent")
        if not isinstance(raw, dict):
            raise PlatformValidationError("Execution intent must be an object.")
        # The registry/contributions hop does not forward invocation_context to
        # handlers; the host key lives on the SDK the host built for this call.
        context = context or getattr(sdk, "invocation_context", None)
        idempotency_key = str(getattr(context, "idempotency_key", "") or "").strip()
        if not 8 <= len(idempotency_key) <= 128:
            raise PlatformValidationError("Executor submission requires a host idempotency key.")
        try:
            intent = ExecutionIntent.model_validate({
                **raw,
                "schema_version": 1,
                "idempotency_key": idempotency_key,
                "network_profile": "offline",
                "secret_profiles": [],
                "side_effect_classification": "none",
            })
        except Exception as exc:
            raise PlatformValidationError("Execution intent does not satisfy the versioned contract.") from exc
        capabilities = self._capabilities(sdk, token)
        if intent.image not in capabilities.get("allowed_images", []):
            raise PlatformValidationError("Executor image is not approved for this scope.")
        limits = capabilities.get("limits") or {}
        requested = {**intent.resources.model_dump(mode="json"),
                     **{key: getattr(intent.outputs, key) for key in ("max_files", "max_file_bytes", "max_total_bytes")}}
        if any(key not in limits or value > limits[key] for key, value in requested.items()):
            raise PlatformValidationError("Execution resources or output quotas exceed live executor limits.")
        self._transfer_inputs(sdk, intent, capabilities, token)
        response = self._request(
            sdk, method="POST", path="/v1/jobs", token=token,
            body=intent.model_dump(mode="json"),
        )
        status = ExecutionStatus.model_validate(response)
        return {
            "schema_version": status.schema_version,
            "job_id": status.job_id,
            "lifecycle": status.lifecycle,
            "status": self._line_status(status.lifecycle),
            "latest_event_sequence": status.latest_event_sequence,
            "created_at": status.created_at,
        }

    def _status(self, sdk: Any, job_id: str, token: str) -> dict[str, Any]:
        self._capabilities(sdk, token)
        status = ExecutionStatus.model_validate(self._request(
            sdk, method="GET", path=f"/v1/jobs/{quote(job_id, safe='')}", token=token,
        ))
        if status.job_id != job_id:
            raise PlatformValidationError("Executor status refers to another job.")
        return {**status.model_dump(mode="json"), "status": self._line_status(status.lifecycle)}

    @staticmethod
    def _line_status(lifecycle: str) -> str:
        if lifecycle in {"succeeded", "failed", "cancelled"}:
            return lifecycle
        if lifecycle == "indeterminate":
            return "failed"
        return "processing"

    def _result(self, sdk: Any, job_id: str, token: str) -> dict[str, Any]:
        current = self._status(sdk, job_id, token)
        if current["status"] == "processing":
            return current
        result = ExecutionResult.model_validate(self._request(
            sdk, method="GET", path=f"/v1/jobs/{quote(job_id, safe='')}/result", token=token,
        ))
        if result.job_id != job_id or (result.manifest is not None and result.manifest.job_id != job_id):
            raise PlatformValidationError("Executor result refers to another job.")
        if result.lifecycle == "succeeded" and (
            result.manifest is None or not result.manifest.complete or result.export_status != "committed"
        ):
            raise PlatformValidationError("Executor success requires a complete committed artifact manifest.")
        artifacts: list[dict[str, Any]] = []
        if result.manifest is not None:
            calculated_hash = hashlib.sha256(canonical_json(result.manifest).encode("utf-8")).hexdigest()
            if calculated_hash != result.manifest_sha256:
                raise PlatformValidationError("Executor manifest hash does not match its result receipt.")
            for entry in result.manifest.entries:
                encoded_path = quote(entry.path, safe="/")
                url = sdk.http.internal_url(
                    f"/v1/jobs/{quote(job_id, safe='')}/artifacts/{encoded_path}",
                    internal_endpoint_ref=_INTERNAL_ENDPOINT,
                )
                media = sdk.media.import_execution_artifact(
                    artifact_url=url,
                    authorization_token=token,
                    source_system="lynewright-executor",
                    remote_job_id=job_id,
                    manifest_sha256=str(result.manifest_sha256),
                    artifact_path=entry.path,
                    expected_sha256=entry.sha256,
                    expected_bytes=entry.bytes,
                    content_type=entry.content_type,
                    max_bytes=_MAX_ARTIFACT_BYTES,
                    internal_endpoint_ref=_INTERNAL_ENDPOINT,
                )
                artifacts.append({
                    "path": entry.path,
                    "sha256": entry.sha256,
                    "bytes": entry.bytes,
                    "content_type": entry.content_type,
                    **media,
                })
            acknowledgement = ArtifactAcknowledgement(
                schema_version=1,
                job_id=job_id,
                manifest_sha256=str(result.manifest_sha256),
                entries=[
                    ArtifactAcknowledgementEntry(
                        path=str(item["path"]),
                        media_id=str(item["media_id"]),
                        sha256=str(item["sha256"]),
                        bytes=int(item["bytes"]),
                    )
                    for item in artifacts
                ],
            )
            acknowledged = self._request(
                sdk,
                method="POST",
                path=f"/v1/jobs/{quote(job_id, safe='')}/ack",
                token=token,
                body=acknowledgement.model_dump(mode="json"),
            )
            if acknowledged.get("acknowledged") is not True:
                raise PlatformOperationError("Executor did not confirm the artifact import receipt.")
        diag = _parse_diag(result.diagnostics)
        execution_result = result.model_dump(mode="json")
        if diag is None:
            failure = {
                "category": "unknown", "exit_code": None, "signal": None,
                "oom_killed": None, "timed_out": None, "log_capture": None,
            }
            error = result.reason
            tails = {}
        else:
            category = diag.get("category")
            category = category if isinstance(category, str) and category in _DIAG_CATEGORIES else "unknown"
            exit_code = diag.get("exit_code")
            exit_code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
            signal = diag.get("signal")
            signal = signal if isinstance(signal, int) and not isinstance(signal, bool) else None
            failure = {
                "category": category,
                "exit_code": exit_code,
                "signal": signal,
                "oom_killed": diag.get("oom_killed") if isinstance(diag.get("oom_killed"), bool) else False,
                "timed_out": diag.get("timed_out") if isinstance(diag.get("timed_out"), bool) else False,
                "log_capture": diag.get("log_capture") if isinstance(diag.get("log_capture"), str) and diag.get("log_capture") in _LOG_CAPTURE_VALUES else None,
            }
            tails = {
                "stderr_tail": _diagnostic_tail(diag.get("stderr_tail")),
                "stdout_tail": _diagnostic_tail(diag.get("stdout_tail")),
            }
            execution_result["diagnostics"] = _redact_diagnostic_text(result.diagnostics)
            execution_result["reason"] = _redact_diagnostic_text(result.reason)
            error = (
                f"{execution_result['reason']} [category={category}; exit={exit_code}; job={result.job_id}]"
            )[:500]
        return {
            "job_id": result.job_id,
            "lifecycle": result.lifecycle,
            "status": self._line_status(result.lifecycle),
            **({"error": error} if result.lifecycle != "succeeded" else {}),
            "failure": failure,
            **tails,
            "execution_result": execution_result,
            "artifacts": artifacts,
            "media_refs": artifacts,
        }

    def _cancel(self, sdk: Any, job_id: str, token: str) -> dict[str, Any]:
        self._capabilities(sdk, token)
        status = ExecutionStatus.model_validate(self._request(
            sdk, method="POST", path=f"/v1/jobs/{quote(job_id, safe='')}/cancel", token=token,
        ))
        return status.model_dump(mode="json")

    def _capabilities(self, sdk: Any, token: str) -> dict[str, Any]:
        value = self._request(sdk, method="GET", path="/v1/capabilities", token=token)
        expected = {"tenant_id": sdk.tenant_id, "project_id": sdk.project_id, "integration_id": sdk.integration_id}
        scope = value.get("scope")
        if not isinstance(scope, dict) or set(scope) != set(expected) or any(not isinstance(scope.get(key), str) or not scope[key] for key in expected):
            raise PlatformValidationError("Executor did not return a valid credential scope. Upgrade or configure the executor before using this adapter.")
        mismatches = [key for key in expected if scope[key] != expected[key]]
        if mismatches:
            raise PlatformValidationError("Executor credential scope does not match: " + ", ".join(mismatches) + ". Rebind the private executor to the intended scope before using this adapter.")
        return value

    def _transfer_inputs(self, sdk: Any, intent: ExecutionIntent, capabilities: dict[str, Any], token: str) -> None:
        if not intent.input_artifacts:
            return
        if capabilities.get("input_artifact_transfer") is not True:
            raise PlatformValidationError("Executor does not support managed input transfer.")
        limits = capabilities.get("limits") or {}
        per_file = min(20_000_000, int(limits.get("max_input_file_bytes") or 0))
        total_limit = int(limits.get("max_input_total_bytes") or 0)
        total = 0
        if len(intent.input_artifacts) > int(limits.get("max_input_files") or 0):
            raise PlatformValidationError("Input count exceeds the executor limit.")
        # Verify all project ownership and declared sizes before the first upload.
        for artifact in intent.input_artifacts:
            record = sdk.media.get(artifact.artifact_id)
            if record.get("project_id") != sdk.project_id:
                raise PlatformValidationError("Input artifact is outside this project.")
            if artifact.bytes is None or artifact.bytes > per_file:
                raise PlatformValidationError("Input requires an exact size within the live file limit.")
            total += artifact.bytes
        if total > total_limit:
            raise PlatformValidationError("Inputs exceed the live per-job byte limit.")
        for artifact in intent.input_artifacts:
            body = sdk.media.read_managed(artifact.artifact_id, max_bytes=max(1, artifact.bytes))
            if len(body) != artifact.bytes or hashlib.sha256(body).hexdigest() != artifact.sha256:
                raise PlatformValidationError("Managed input bytes do not match the approved size and hash.")
            url = sdk.http.internal_url(f"/v1/inputs/{artifact.sha256}", internal_endpoint_ref=_INTERNAL_ENDPOINT)
            response = sdk.http.request(url, method="PUT", headers={
                "Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream", "Content-Length": str(len(body)),
            }, content=body, max_bytes=4096, timeout_seconds=120, internal_endpoint_ref=_INTERNAL_ENDPOINT)
            if not 200 <= int(response.get("status_code", 0)) < 300:
                raise PlatformOperationError(f"Executor input transfer returned HTTP {response.get('status_code', 0)}. No job was submitted.")
            try:
                receipt = json.loads(bytes(response.get("body") or b"").decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise PlatformOperationError("Executor input receipt is invalid.") from exc
            if (not isinstance(receipt, dict) or receipt.get("stored") is not True
                    or receipt.get("sha256") != artifact.sha256 or receipt.get("bytes") != artifact.bytes):
                raise PlatformValidationError("Executor did not confirm the input's size and hash.")

    @staticmethod
    def _request(
        sdk: Any,
        *,
        method: str,
        path: str,
        token: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = sdk.http.internal_url(path, internal_endpoint_ref=_INTERNAL_ENDPOINT)
        response = sdk.http.request(
            url,
            method=method,
            headers={"Authorization": f"Bearer {token}"},
            json_body=body,
            max_bytes=1_000_000,
            timeout_seconds=30,
            internal_endpoint_ref=_INTERNAL_ENDPOINT,
        )
        status_code = int(response.get("status_code", 0))
        if not 200 <= status_code < 300:
            categories = {
                422: "policy_or_input_rejected", 429: "admission_rejected",
                413: "input_too_large", 408: "input_timeout", 409: "idempotency_conflict",
                401: "auth_failed", 503: "executor_unavailable",
            }
            detail = ""
            if status_code != 401:
                try:
                    error_body = json.loads(bytes(response.get("body") or b"").decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
                    error_body = None
                if isinstance(error_body, dict) and "detail" in error_body:
                    raw_detail = error_body["detail"]
                    detail = raw_detail if isinstance(raw_detail, str) else json.dumps(
                        raw_detail, ensure_ascii=False, separators=(",", ":"),
                    )
                    detail = _redact_diagnostic_text(detail)[:300]
            category = categories.get(status_code, "http_error")
            rejection = PlatformOperationError(
                f"Executor service returned HTTP {status_code} ({category}): {detail}"
            )
            # Retry classification sees only the plain status text, never the executor's detail.
            rejection.retry_text = f"Executor service returned HTTP {status_code}."
            # 429 is the executor's admission check: it said no before it created a job.
            rejection.nothing_started = status_code == 429
            raise rejection
        try:
            decoded = json.loads(bytes(response.get("body") or b"").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PlatformOperationError("Executor service returned an invalid response document.") from exc
        if not isinstance(decoded, dict):
            raise PlatformOperationError("Executor service response must be an object.")
        return decoded


__all__ = ["RecoverableExecutor"]
