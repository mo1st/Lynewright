"""Integration check: executor diagnostics -> backend provider -> runs.diagnose.

Feeds the executor's real ``build_diagnostics`` output through the
backend provider ``_result`` and ``run_diagnostics.executor_view``.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from execution_contracts import ExecutionResult
from execution_contracts.diagnostics import build_diagnostics

from app.integrations.recoverable_executor.provider import RecoverableExecutor
from app.services import run_diagnostics

_SECRET = "EXAMPLESECRET_ABCDEFGHIJKLMNOPQRSTUVWX"
_JOB_ID = "ej_" + "0123456789abcdef" * 2


def _result_with(diagnostics: str) -> ExecutionResult:
    return ExecutionResult.model_validate({
        "schema_version": 1,
        "job_id": _JOB_ID,
        "lifecycle": "failed",
        "exit_code": 3,
        "signal": None,
        "reason": "task_nonzero_exit",
        "started_at": "2026-11-27T00:00:00Z",
        "completed_at": "2026-11-27T00:00:05Z",
        "export_status": "failed",
        "applied_policy": {},
        "containment_evidence": {},
        "measurements": {},
        "diagnostics": diagnostics,
        "cleanup_state": "complete",
    })


def _provider_result(monkeypatch, result: ExecutionResult) -> dict:
    executor = RecoverableExecutor()
    monkeypatch.setattr(executor, "_status", lambda *_: {"status": "failed"})
    monkeypatch.setattr(executor, "_request", lambda *_a, **_k: result.model_dump(mode="json"))
    return executor._result(SimpleNamespace(), result.job_id, "test-token")


def test_x1_real_executor_diagnostics_reach_runs_diagnose(monkeypatch):
    diagnostics = build_diagnostics(
        category="nonzero_exit",
        exit_code=3,
        signal=None,
        oom_killed=False,
        timed_out=False,
        stdout_tail=b"render start\n",
        stderr_tail=(
            b"Traceback (most recent call last):\n"
            b"  token=" + _SECRET.encode() + b"\n"
            b"KeyError: 'beats'\n"
        ),
        log_capture="captured",
        image_digest="sha256:" + "a" * 64,
        job_id=_JOB_ID,
    )
    provider_result = _provider_result(monkeypatch, _result_with(diagnostics))

    assert provider_result["failure"]["category"] == "nonzero_exit"
    assert provider_result["failure"]["exit_code"] == 3
    assert provider_result["failure"]["log_capture"] == "captured"
    assert "KeyError: 'beats'" in provider_result["stderr_tail"]
    assert f"category=nonzero_exit; exit=3; job={_JOB_ID}" in provider_result["error"]

    view = run_diagnostics.executor_view(provider_result)
    assert view["job_id"] == _JOB_ID
    assert view["failure"]["category"] == "nonzero_exit"
    assert any("KeyError" in line for line in view.get("log_tail", []))

    # Nested inside a step-queue result, the executor job id still wins over generic ids.
    nested = {"id": "step_1", "execution_id": "exe_9", "result": provider_result}
    assert run_diagnostics.executor_view(nested)["job_id"] == _JOB_ID

    everything = json.dumps([provider_result, view])
    assert _SECRET not in everything
    assert "EXAMPLESECRET_" not in everything


def test_x1_capture_disabled_diagnostics_are_accepted(monkeypatch):
    diagnostics = build_diagnostics(
        category="timeout", exit_code=None, signal=9, oom_killed=False, timed_out=True,
        stdout_tail=b"", stderr_tail=b"", log_capture="disabled",
        image_digest="sha256:" + "b" * 64, job_id=_JOB_ID, tail_bytes_limit=0,
    )
    provider_result = _provider_result(monkeypatch, _result_with(diagnostics))

    assert provider_result["failure"]["category"] == "timeout"
    assert provider_result["failure"]["timed_out"] is True
    assert provider_result["failure"]["log_capture"] == "disabled"
    assert run_diagnostics.executor_view(provider_result)["failure"]["category"] == "timeout"
