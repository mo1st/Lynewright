from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from execution_contracts import ExecutionResult

from app.integrations.recoverable_executor.provider import (
    RecoverableExecutor, _parse_diag, _redact_diagnostic_text,
)
from app.services import run_diagnostics
from app.services.line_engine import ProductionLineEngine
from app.services.line_runner import ContractStepRunStore, _execution_failure_message, _tenant_invoke
from app.services.platform_services import PlatformOperationError, PlatformStore


def _execution_result(diagnostics: str = "") -> ExecutionResult:
    return ExecutionResult.model_validate({
        "schema_version": 1,
        "job_id": "ej_job",
        "lifecycle": "failed",
        "exit_code": 3,
        "signal": None,
        "reason": "Executor job failed",
        "started_at": "2026-01-01T00:00:00Z",
        "completed_at": "2026-01-01T00:00:01Z",
        "export_status": "failed",
        "applied_policy": {},
        "containment_evidence": {},
        "measurements": {},
        "diagnostics": diagnostics,
        "cleanup_state": "complete",
    })


def _diag(stderr_tail: str = "Traceback\nKeyError: 'beats'") -> str:
    return json.dumps({
        "schema": "lw.exec.diag/1",
        "category": "nonzero_exit",
        "exit_code": 3,
        "signal": None,
        "oom_killed": False,
        "timed_out": False,
        "stdout_tail": "render start",
        "stderr_tail": stderr_tail,
        "tail_bytes_limit": 3000,
        "truncated": {"stdout": False, "stderr": False},
        "redacted": True,
        "log_capture": "captured",
        "image_digest": "sha256:" + "a" * 64,
        "job_id": "ej_job",
        "future_key": "ignored",
    }, sort_keys=True, separators=(",", ":"))


def _provider_result(monkeypatch, result: ExecutionResult) -> dict:
    executor = RecoverableExecutor()
    monkeypatch.setattr(executor, "_status", lambda *_: {"status": "failed"})
    monkeypatch.setattr(executor, "_request", lambda *_args, **_kwargs: result.model_dump(mode="json"))
    return executor._result(SimpleNamespace(), result.job_id, "test-token")


def test_provider_surfaces_c1_diagnostics(monkeypatch):
    result = _provider_result(monkeypatch, _execution_result(_diag()))

    assert result["failure"] == {
        "category": "nonzero_exit",
        "exit_code": 3,
        "signal": None,
        "oom_killed": False,
        "timed_out": False,
        "log_capture": "captured",
    }
    assert result["stderr_tail"] == "Traceback\nKeyError: 'beats'"
    assert result["stdout_tail"] == "render start"
    assert "category=nonzero_exit; exit=3; job=ej_job" in result["error"]
    assert "future_key" not in result
    parsed = _parse_diag(_diag())
    assert parsed is not None and "future_key" not in parsed


def test_provider_without_diagnostics_preserves_old_result(monkeypatch):
    execution_result = _execution_result()
    result = _provider_result(monkeypatch, execution_result)

    old_output = {
        "job_id": execution_result.job_id,
        "lifecycle": execution_result.lifecycle,
        "status": "failed",
        "error": execution_result.reason,
        "execution_result": execution_result.model_dump(mode="json"),
        "artifacts": [],
        "media_refs": [],
    }
    assert result == {
        **old_output,
        "failure": {
            "category": "unknown",
            "exit_code": None,
            "signal": None,
            "oom_killed": None,
            "timed_out": None,
            "log_capture": None,
        },
    }


def test_provider_redacts_a_secret_missed_upstream(monkeypatch):
    secret = "EXAMPLESECRET_ABCDEFGHIJKLMNOPQRSTUVWX"
    result = _provider_result(monkeypatch, _execution_result(_diag(secret)))

    assert secret not in json.dumps(result)
    assert result["stderr_tail"] == "[redacted]"


def test_provider_local_redaction_covers_c1_secret_forms():
    secret = "EXAMPLESECRET_ABCDEFGHIJKLMNOPQRSTUVWX"
    text = "\n".join([
        "Bearer " + "a" * 30,
        "key=" + secret,
        "api_key=" + secret,
        '"token":"' + secret + '"',
        "token=" + secret,
        "secret=" + secret,
        "password=" + secret,
        "authorization=" + secret,
        "cookie=" + secret,
        "sk-" + "A" * 24,
        "person@example.test",
        "https://example.test/path?token=" + secret,
        "-----BEGIN PRIVATE KEY-----\n" + secret + "\n-----END PRIVATE KEY-----",
        "a" * 40,
        "Q" * 40,
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345-_",
        secret,
    ])
    redacted = _redact_diagnostic_text(text)

    assert secret not in redacted
    assert "Bearer " + "a" * 30 not in redacted
    assert "person@example.test" not in redacted
    assert "https://example.test/path?token=" + secret not in redacted
    assert "-----BEGIN PRIVATE KEY-----" not in redacted
    assert "a" * 40 not in redacted
    assert "Q" * 40 not in redacted
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345-_" not in redacted


class ErrorHTTP:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def internal_url(self, path: str, *, internal_endpoint_ref: str) -> str:
        return "http://executor.invalid" + path

    def request(self, *_args, **_kwargs) -> dict:
        return {"status_code": self.status, "body": self.body}


def _request_error(status: int, body: bytes) -> str:
    sdk = SimpleNamespace(http=ErrorHTTP(status, body))
    with pytest.raises(PlatformOperationError) as raised:
        RecoverableExecutor._request(sdk, method="GET", path="/v1/capabilities", token="fake-token")
    return str(raised.value)


def test_sync_422_rejection_includes_redacted_detail_and_keeps_prefix():
    error = _request_error(
        422,
        b'{"detail":"Requested image digest is not approved for this executor scope."}',
    )

    assert error.startswith("Executor service returned HTTP ")
    assert "policy_or_input_rejected" in error
    assert "Requested image digest is not approved for this executor scope." in error
    long_error = _request_error(422, json.dumps({"detail": "image rejected " * 40}).encode())
    assert len(long_error.rsplit(": ", 1)[-1]) == 300


def test_sync_429_rejection_has_admission_category():
    error = _request_error(429, b'{"detail":"AdmissionRejected"}')

    assert "admission_rejected" in error
    assert "AdmissionRejected" in error


def test_sync_non_json_rejection_has_no_body_detail():
    error = _request_error(400, b"proxy body that is not JSON")

    assert "http_error" in error
    assert "proxy body that is not JSON" not in error


def test_sync_rejection_redacts_test_secret():
    secret = "EXAMPLESECRET_ABCDEFGHIJKLMNOPQRSTUVWX"
    error = _request_error(422, json.dumps({"detail": f"failed {secret}"}).encode())

    assert secret not in error
    assert "[redacted]" in error


def test_sync_401_never_echoes_the_body():
    error = _request_error(401, b'{"detail":"credential rejected: private auth body"}')

    assert "auth_failed" in error
    assert "credential rejected" not in error
    assert "private auth body" not in error


def test_run_diagnostics_surfaces_nested_executor_failure():
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    store = PlatformStore(lambda: connection)
    eng = ProductionLineEngine(store=store, tenant_id="ten_diag")
    operations = {("demo", "op"): {"schema": {"type": "object"}}}
    eng.db.put_line(
        "diag-line",
        name="Diagnostics",
        project_id="diag-project",
        definition={"stages": [{
            "id": "render", "kind": "operation", "contract": "demo", "operation": "op",
            "args_template": {"idempotency_key": "k"},
        }]},
        enabled=True,
        actor_id="test",
        operation_directory=operations,
        create_only=True,
    )
    queue = ContractStepRunStore(store, tenant_id="ten_diag")

    def schedule(run_id, _stage, **_kwargs):
        queue.schedule(
            contract="demo", operation="op", payload={}, run_key="rk-render",
            project_id="diag-project", actor=None, notify_failure=False,
            metadata={"line_run_id": run_id, "stage_id": "render", "phase": "start"},
        )
        eng._stage_update(
            run_id, "render", status="running", runner_key="rk-render", runner_phase="start",
            runner_payload={}, increment=True,
        )
        eng._set_run(run_id, status="running", current_stage="render")
        eng._event(run_id, "stage.queued", stage_id="render", detail={})
        return {"run_key": "rk-render", "status": "queued"}

    eng._schedule_stage = schedule
    eng._notify_status = lambda *_args, **_kwargs: None
    try:
        run = eng.start("diag-line", variables={}, project_id="diag-project")
        claimed = queue.claim_next(worker_id="w")
        assert claimed is not None
        queue.complete_step(claimed, worker_id="w", result={
            "id": "generic-id",
            "execution_result": {
                "job_id": "ej_x",
                "failure": {"category": "nonzero_exit", "exit_code": 3},
                "stderr_tail": "Traceback: missing beats",
            },
            "stdout_tail": "ordinary output",
        })
        report = run_diagnostics.diagnose(eng, run["id"])
        stage = report["stages"][0]["executor"]

        assert stage["job_id"] == "ej_x"
        assert stage["failure"]["category"] == "nonzero_exit"
        assert stage["log_tail"] == ["[stderr_tail] Traceback: missing beats"]
    finally:
        connection.close()


def test_generic_error_hides_executor_evidence(monkeypatch):
    class Catalogue:
        def resolve_operation(self, actor, *, project_id, operation_id, contract, operation):
            return {"descriptor": {"read_only": True}, "entry": {}, "operation_id": "op"}

        def invoke(self, actor, *, project_id, operation_id, arguments, invocation_key):
            return {
                "execution_id": "exe_1",
                "status": "failed",
                "error": "Executor job failed",
                "result": {
                    "job_id": "ej_abc",
                    "failure": {"category": "nonzero_exit", "exit_code": 3},
                },
            }

    monkeypatch.setattr(
        "app.services.integration_operations.build_tenant_operation_catalog",
        lambda _tenant_id: Catalogue(),
    )
    run = {
        "tenant_id": "tenant",
        "run_key": "run",
        "metadata": {"line_run_id": "line", "operation_catalog_id": "op"},
    }

    with pytest.raises(PlatformOperationError) as raised:
        _tenant_invoke(run)("contract", "operation", {}, "project", object())

    assert str(raised.value) == (
        "Integration execution did not succeed: failed "
        "(execution exe_1; job ej_abc; Executor job failed)"
    )
    assert len(str(raised.value)) <= 1000


def test_execution_failure_message_uses_result_error_then_execution_error():
    with_result_error = _execution_failure_message({
        "execution_id": "exe_2",
        "status": "failed",
        "error": "outer error",
        "result": {"job_id": "ej_inner", "error": "inner error"},
    })
    without_result_error = _execution_failure_message({
        "status": "failed",
        "error": "outer fallback",
        "result": {"execution_result": {"job_id": "ej_nested"}},
    })

    assert with_result_error == (
        "Integration execution did not succeed: failed "
        "(execution exe_2; job ej_inner; inner error)"
    )
    assert without_result_error == (
        "Integration execution did not succeed: failed (job ej_nested; outer fallback)"
    )
    assert with_result_error.startswith("Integration execution did not succeed: ")
    oversized = _execution_failure_message({
        "status": "failed", "execution_id": "e" * 1200,
        "result": {"error": "detail"},
    })
    assert len(oversized) <= 1000


# The added evidence must not change retry decisions.
def test_added_evidence_does_not_make_a_failed_stage_retryable(monkeypatch):
    from app.services.line_runner import _is_retryable

    class Catalogue:
        def resolve_operation(self, actor, *, project_id, operation_id, contract, operation):
            return {"descriptor": {"read_only": True}, "entry": {}, "operation_id": "op"}

        def invoke(self, actor, *, project_id, operation_id, arguments, invocation_key):
            return {
                "execution_id": "exe_3",
                "status": "failed",
                "result": {"error": "Upstream returned HTTP 503 Service Unavailable; timed out"},
            }

    monkeypatch.setattr(
        "app.services.integration_operations.build_tenant_operation_catalog",
        lambda _tenant_id: Catalogue(),
    )
    run = {"tenant_id": "tenant", "run_key": "run",
           "metadata": {"line_run_id": "line", "operation_catalog_id": "op"}}

    with pytest.raises(PlatformOperationError) as raised:
        _tenant_invoke(run)("contract", "operation", {}, "project", object())

    assert "HTTP 503" in str(raised.value)
    assert not _is_retryable(raised.value)


def test_sync_rejection_detail_does_not_change_retry_decision():
    from app.services.line_runner import _is_retryable

    def raised(status: int, body: bytes) -> PlatformOperationError:
        sdk = SimpleNamespace(http=ErrorHTTP(status, body))
        with pytest.raises(PlatformOperationError) as caught:
            RecoverableExecutor._request(sdk, method="GET", path="/v1/capabilities", token="fake-token")
        return caught.value

    rejected = raised(422, b'{"detail":"connection refused while the upstream timed out"}')
    assert "connection refused" in str(rejected)
    assert not _is_retryable(rejected)
    assert _is_retryable(raised(503, b'{"detail":"down"}'))
    assert _is_retryable(raised(429, b'{"detail":"AdmissionRejected"}'))
