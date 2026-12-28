"""Async stage retry after a failed poll, transient poll errors, the stall watchdog and diagnose."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from app.services import run_diagnostics, runtime_limits
from app.services.line_engine import ProductionLineEngine
from app.services.line_runner import POLL_TRANSIENT_RETRIES, ContractStepRunStore, _is_retryable
from app.services.platform_services import PlatformOperationError, PlatformStore

PROJECT = "stall-project"


def _queue() -> ContractStepRunStore:
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    return ContractStepRunStore(PlatformStore(lambda: db), tenant_id="t")


def _claim_and(queue: ContractStepRunStore, **result: Any) -> dict[str, Any]:
    claimed = queue.claim_next(worker_id="w")
    assert claimed is not None
    return claimed


# ------------------------------------------------------------- step queue

def test_retry_of_a_succeeded_step_requeues_instead_of_silently_doing_nothing() -> None:
    queue = _queue()
    queue.schedule(contract="executor", operation="submit", payload={"idempotency_key": "k"}, run_key="rk",
                   project_id="p", actor=None, notify_failure=False)
    claimed = queue.claim_next(worker_id="w")
    queue.complete_step(claimed, worker_id="w", result={"status": "succeeded", "job_id": "ej_1"})
    assert queue.get("rk")["status"] == "succeeded"  # stop_after_one-like: a submit that returned a job

    again = queue.schedule(contract="executor", operation="submit", payload={"idempotency_key": "k"},
                           run_key="rk", project_id="p", actor=None, retry=True, notify_failure=False)
    assert again["status"] == "queued" and again["retry_outcome"] == "requeued"
    assert again["retried_from"] == "succeeded" and again["manual_retry_count"] == 1


def test_retry_of_an_active_step_reports_it_instead_of_pretending() -> None:
    queue = _queue()
    queue.schedule(contract="c", operation="o", payload={}, run_key="rk", project_id="p", actor=None,
                   notify_failure=False)
    queue.claim_next(worker_id="w")
    again = queue.schedule(contract="c", operation="o", payload={}, run_key="rk", project_id="p", actor=None,
                           retry=True, notify_failure=False)
    assert again["retry_outcome"] == "already_running"


@pytest.mark.parametrize("message", [
    "Executor service returned HTTP 502", "HTTP 503 Service Unavailable", "[Errno 111] Connection refused",
    "upstream timed out",
])
def test_transient_executor_errors_are_retryable(message: str) -> None:
    assert _is_retryable(PlatformOperationError(message))


def test_permanent_errors_stay_permanent() -> None:
    assert not _is_retryable(PlatformOperationError("Executor returned HTTP 409: reference reused"))


def test_poll_rides_out_an_executor_restart_but_submit_keeps_the_normal_limit() -> None:
    queue = _queue()
    queue.schedule(contract="executor", operation="result", payload={"job_id": "ej_1"}, run_key="poll",
                   project_id="p", actor=None, notify_failure=False, metadata={"phase": "poll-3"})
    for attempt in range(1, POLL_TRANSIENT_RETRIES + 1):
        with queue._connection() as db, db:
            db.execute("UPDATE contract_step_runs SET available_at=0")
        claimed = queue.claim_next(worker_id="w")
        updated, failed = queue.fail_or_retry(claimed, worker_id="w",
                                              error=PlatformOperationError("Executor service returned HTTP 502"))
        assert not failed and updated["status"] == "queued", attempt
    with queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET available_at=0")
    claimed = queue.claim_next(worker_id="w")
    _, failed = queue.fail_or_retry(claimed, worker_id="w", error=PlatformOperationError("HTTP 502"))
    assert failed  # bounded: about 25 minutes of backoff, then a visible failure

    queue.schedule(contract="executor", operation="submit", payload={}, run_key="submit", project_id="p",
                   actor=None, notify_failure=False, metadata={"phase": "start"})
    for expected_failed in (False, False, False, True):
        with queue._connection() as db, db:
            db.execute("UPDATE contract_step_runs SET available_at=0 WHERE run_key='submit'")
        claimed = queue.claim_next(worker_id="w")
        _, failed = queue.fail_or_retry(claimed, worker_id="w", error=PlatformOperationError("HTTP 502"))
        assert failed is expected_failed


def test_poll_result_reporting_a_transient_error_is_requeued() -> None:
    queue = _queue()
    queue.schedule(contract="executor", operation="result", payload={"job_id": "ej_1"}, run_key="poll",
                   project_id="p", actor=None, notify_failure=False, metadata={"phase": "poll"})
    claimed = queue.claim_next(worker_id="w")
    updated = queue.complete_step(claimed, worker_id="w",
                                  result={"status": "failed", "error": "Executor service returned HTTP 502"})
    assert updated["status"] == "queued" and updated["retry_count"] == 1


# --------------------------------------------------------------- engine retry

def _stub_engine(runner_phase: str, context: dict[str, Any]) -> tuple[ProductionLineEngine, list, list]:
    engine = ProductionLineEngine.__new__(ProductionLineEngine)
    run = {"context": context, "stages": [{"stage_id": "voice", "status": "failed"}]}
    engine.get_run = lambda _id: run
    engine._stage = lambda *_a: {"id": "voice", "kind": "async_operation", "args_template": {}}
    engine._stage_runner = lambda *_a: {"runner_phase": runner_phase, "runner_key": "rk"}
    engine._stage_update = lambda *a, **k: None
    engine._set_run = lambda *a, **k: None
    events: list = []
    engine._event = lambda *a, **k: events.append((a, k))
    calls: list = []
    engine._schedule_stage = lambda *a, **k: (calls.append(k) or {"run_key": "rk", "status": "queued"})
    return engine, calls, events


def test_retry_after_a_failed_poll_resumes_polling_the_same_job() -> None:
    context = {"_poll_payloads": {"voice": {"job_id": "ej_18e4"}}, "_poll_counts": {"voice": 4}}
    engine, calls, events = _stub_engine("poll-4", context)
    engine.retry_stage("run", "voice")
    assert calls[-1]["phase"] == "poll-5" and calls[-1]["payload"] == {"job_id": "ej_18e4"}
    assert context["_poll_counts"]["voice"] == 5


def test_retry_of_a_failed_submit_submits_again() -> None:
    engine, calls, _ = _stub_engine("start", {})
    engine.retry_stage("run", "voice")
    assert calls[-1]["phase"] == "start" and calls[-1]["payload"] is None


def test_noop_retry_is_recorded_as_an_event() -> None:
    engine, _calls, events = _stub_engine("start", {})
    engine._schedule_stage = lambda *a, **k: {"run_key": "rk", "status": "queued", "retry_outcome": "already_running"}
    engine.retry_stage("run", "voice")
    assert events[-1][0][1] == "stage.retry_noop"


# ------------------------------------------------- watchdog and diagnose

OPERATIONS = {("demo", "op"): {"schema": {"type": "object"}}}


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "stall.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    store = PlatformStore(connect)
    eng = ProductionLineEngine(store=store, tenant_id="ten_stall")
    eng.db.put_line("voice-line", name="Voice", project_id=PROJECT, definition={"stages": [
        {"id": "voice", "kind": "operation", "contract": "demo", "operation": "op",
         "args_template": {"text": "hi", "idempotency_key": "k"}},
    ]}, enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    queue = ContractStepRunStore(store, tenant_id="ten_stall")

    def schedule(run_id: str, stage: dict[str, Any], **_k: Any) -> dict[str, str]:
        queue.schedule(contract="demo", operation="op", payload={"job_id": "ej_1"}, run_key="rk-voice",
                       project_id=PROJECT, actor=None, notify_failure=False,
                       metadata={"line_run_id": run_id, "stage_id": "voice", "phase": "poll"})
        eng._stage_update(run_id, "voice", status="running", runner_key="rk-voice", runner_phase="poll",
                          runner_payload={"job_id": "ej_1"}, increment=True)
        eng._set_run(run_id, status="running", current_stage="voice")
        eng._event(run_id, "stage.queued", stage_id="voice", detail={})
        return {"run_key": "rk-voice", "status": "queued"}

    monkeypatch.setattr(eng, "_schedule_stage", schedule)
    real_limit = runtime_limits.get_limit
    monkeypatch.setattr(runtime_limits, "get_limit",
                        lambda key: 15 if key == runtime_limits.STAGE_STALL_ALERT else real_limit(key))
    monkeypatch.setattr(eng, "_notify_status", lambda *a, **k: None, raising=False)
    yield eng, store, queue
    for connection in opened:
        connection.close()


def _age_everything(store: PlatformStore, seconds: float) -> None:
    with store.connection() as db:
        db.execute("UPDATE line_run_events SET created_at=created_at-?", (seconds,))
        db.execute("UPDATE line_stage_runs SET started_at=started_at-?", (seconds,))
        db.execute("UPDATE contract_step_runs SET updated_at=updated_at-?", (seconds,))
        db.commit()


def test_watchdog_leaves_a_progressing_stage_alone(engine) -> None:
    eng, store, _queue_ = engine
    eng.start("voice-line", variables={}, project_id=PROJECT)
    assert run_diagnostics.sweep_stalled_stages(store=store) == []


def test_watchdog_fails_a_silent_stage_visibly_and_explains_why(engine) -> None:
    eng, store, queue = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    _age_everything(store, 20 * 60)
    flagged = run_diagnostics.sweep_stalled_stages(store=store)
    assert [f["stage_id"] for f in flagged] == ["voice"]
    after = eng.get_run(run["id"])
    assert after["status"] == "failed"
    assert any(e["type"] == "stage.stalled" for e in after["timeline"])
    assert "Stalled" in next(s for s in after["stages"] if s["stage_id"] == "voice")["error"]
    assert queue.get("rk-voice")["status"] == "cancelled"  # no worker keeps polling behind the retry
    assert run_diagnostics.sweep_stalled_stages(store=store) == []  # one alert, not one per sweep


def test_watchdog_applies_a_finished_result_the_stage_never_heard_about(engine) -> None:
    eng, store, queue = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    claimed = queue.claim_next(worker_id="w")
    queue.complete_step(claimed, worker_id="w", result={"status": "succeeded", "job_id": "ej_1"})
    with store.connection() as db:
        db.execute("UPDATE contract_step_runs SET updated_at=updated_at-300")
        db.commit()
    flagged = run_diagnostics.sweep_stalled_stages(store=store)
    assert flagged and flagged[0]["recovered"] is True
    after = eng.get_run(run["id"])
    assert after["status"] == "done"  # the stored result finished the stage; nothing was failed
    assert after["stages"][0]["output"]["job_id"] == "ej_1"
    assert any(e["type"] == "stage.result_recovered" for e in after["timeline"])
    assert run_diagnostics.sweep_stalled_stages(store=store) == []


def test_watchdog_fails_the_stage_when_the_finished_result_cannot_be_applied(engine, monkeypatch) -> None:
    from app.services import line_engine

    eng, store, queue = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    claimed = queue.claim_next(worker_id="w")
    queue.complete_step(claimed, worker_id="w", result={"status": "succeeded", "job_id": "ej_1"})
    with store.connection() as db:
        db.execute("UPDATE contract_step_runs SET updated_at=updated_at-300")
        db.commit()

    def boom(_step: dict[str, Any], **_kwargs: Any) -> None:
        raise line_engine.PlatformValidationError("Run context exceeds the limit.")

    monkeypatch.setattr(line_engine, "handle_runner_update", boom)
    flagged = run_diagnostics.sweep_stalled_stages(store=store)
    assert flagged and "never updated" in flagged[0]["reason"]
    after = eng.get_run(run["id"])
    assert after["status"] == "failed"
    stalled = next(e for e in after["timeline"] if e["type"] == "stage.stalled")
    assert "Run context exceeds the limit" in stalled["detail"]["recovery_error"]


def test_watchdog_keeps_checking_after_one_row_cannot_be_examined(engine, monkeypatch) -> None:
    eng, store, _queue_ = engine
    first = eng.start("voice-line", variables={}, project_id=PROJECT)
    with store.connection() as db:  # a second running stage with its own queued step
        db.execute("UPDATE contract_step_runs SET run_key='rk-first'")
        db.execute("UPDATE line_stage_runs SET runner_key='rk-first'")
        db.commit()
    second = eng.start("voice-line", variables={}, project_id=PROJECT)
    _age_everything(store, 20 * 60)
    real = run_diagnostics._step_row

    def step_row(engine_: Any, run_key: str) -> Any:
        if run_key == "rk-first":
            raise RuntimeError("unreadable row")
        return real(engine_, run_key)

    monkeypatch.setattr(run_diagnostics, "_step_row", step_row)
    flagged = run_diagnostics.sweep_stalled_stages(store=store)
    assert [f["run_id"] for f in flagged] == [second["id"]]
    assert eng.get_run(first["id"])["status"] == "running"
    assert eng.get_run(second["id"])["status"] == "failed"


def test_watchdog_leaves_a_step_that_is_held_back_until_later(engine) -> None:
    eng, store, _queue_ = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    _age_everything(store, 20 * 60)
    with store.connection() as db:
        db.execute("UPDATE contract_step_runs SET available_at=?", (time.time() + 600,))
        db.commit()
    assert run_diagnostics.sweep_stalled_stages(store=store) == []
    assert eng.get_run(run["id"])["status"] == "running"


def test_diagnose_is_compact_and_says_why(engine) -> None:
    eng, store, queue = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    claimed = queue.claim_next(worker_id="w")
    log = "\n".join(f"line {i} token=abcdef123456" for i in range(100))  # gitleaks:allow
    queue.complete_step(claimed, worker_id="w", result={
        "status": "succeeded", "job": {"job_id": "ej_18e4", "lifecycle": "finished", "exit_code": 0,
                                       "stderr_tail": log}})
    report = run_diagnostics.diagnose(eng, run["id"])
    voice = report["stages"][0]
    assert voice["executor"]["job_id"] == "ej_18e4" and voice["executor"]["exit_code"] == 0
    assert len(voice["executor"]["log_tail"]) == 40 and "abcdef123456" not in json.dumps(report)
    assert voice["step_queue"]["status"] == "succeeded"
    assert "never updated" in report["why_stuck"]
    assert len(json.dumps(report)) < 12000


def test_compact_run_drops_outputs_and_keeps_recent_events(engine) -> None:
    eng, _store, _queue_ = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    eng._stage_update(run["id"], "voice", status="running", output={"blob": "x" * 50_000})
    view = run_diagnostics.compact_run(eng.get_run(run["id"]))
    assert len(json.dumps(view)) < 5000 and "blob" not in json.dumps(view)
    assert view["stages"][0]["status"] == "running"


# ------------------------------------------- run context size and lost updates

def test_run_context_limit_is_editable_and_separate_from_stage_output() -> None:
    from app.services.line_engine import _encode
    from app.services.platform_services import PlatformValidationError

    big = {"stages": {f"s{i}": {"output": {"text": "x" * 30_000}} for i in range(6)}}  # ~180 KB in total
    assert _encode(big, "Run context")  # default 512 KiB
    with pytest.raises(PlatformValidationError, match="64 KiB"):
        _encode({"text": "x" * 70_000}, "Stage output")  # a single output keeps its 64 KiB bound
    original = runtime_limits.get_limit
    try:
        runtime_limits.get_limit = lambda key: 64 * 1024 if key == runtime_limits.RUN_CONTEXT_BYTES else original(key)
        with pytest.raises(PlatformValidationError, match="Settings > Limits"):
            _encode(big, "Run context")
    finally:
        runtime_limits.get_limit = original
    field = runtime_limits.FIELD_BY_KEY[runtime_limits.RUN_CONTEXT_BYTES]
    assert (field.minimum, field.maximum, runtime_limits.defaults()[field.key]) == (65536, 4194304, 524288)
    assert runtime_limits.MAX_EXECUTION_SECONDS == 1200


def test_an_update_that_cannot_be_applied_fails_the_stage_at_once(engine, monkeypatch) -> None:
    from app.services import line_engine, line_runner

    eng, _store, _queue_ = engine
    run = eng.start("voice-line", variables={}, project_id=PROJECT)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_k: eng)

    def boom(_run: dict[str, Any]) -> None:
        raise line_engine.PlatformValidationError("Run context exceeds the 64 KiB limit.")

    monkeypatch.setattr(line_engine, "handle_runner_update", boom)
    line_runner._notify_line_update({"tenant_id": "ten_stall", "run_key": "rk-voice", "status": "succeeded",
                                     "result": {}, "metadata": {"line_run_id": run["id"], "stage_id": "voice",
                                                                "phase": "poll"}})
    after = eng.get_run(run["id"])
    assert after["status"] == "failed"
    error = next(s for s in after["stages"] if s["stage_id"] == "voice")["error"]
    assert "could not be applied" in error and "64 KiB" in error


def test_a_full_executor_makes_the_step_wait_in_line_without_using_its_retries(monkeypatch) -> None:
    from app.services import line_runner

    monkeypatch.setattr(line_runner, "busy_wait", lambda: (5.0, 600.0))
    full = "Executor service returned HTTP 429 (admission_rejected): Executor aggregate memory admission budget is full."
    queue = _queue()
    queue.schedule(contract="executor", operation="submit", payload={}, run_key="busy", project_id="p",
                   actor=None, notify_failure=False, metadata={"phase": "start"})
    for _ in range(12):  # far past the normal retry limit
        with queue._connection() as db, db:
            db.execute("UPDATE contract_step_runs SET available_at=0")
        claimed = queue.claim_next(worker_id="w")
        refusal = PlatformOperationError(full)
        refusal.retry_text = "Executor service returned HTTP 429."  # what the executor provider sets
        updated, failed = queue.fail_or_retry(claimed, worker_id="w", error=refusal)
        assert not failed and updated["status"] == "queued" and updated["retry_count"] == 0
    # Every time is a new request, and none counts toward the limit of a step that is not finished yet.
    assert updated["step_index"] == 12 and updated["max_steps"] == line_runner.MAX_STEPS + 12
    # The same refusal reported as a result waits in line too.
    with queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET available_at=0")
    claimed = queue.claim_next(worker_id="w")
    updated = queue.complete_step(claimed, worker_id="w", result={"status": "failed", "error": full})
    assert updated["status"] == "queued" and updated["retry_count"] == 0
    # Past the limit the usual retry rules decide, and the step fails visibly.
    with queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET busy_since=busy_since-601")
    for expected_failed in (False, False, False, True):
        with queue._connection() as db, db:
            db.execute("UPDATE contract_step_runs SET available_at=0")
        claimed = queue.claim_next(worker_id="w")
        _, failed = queue.fail_or_retry(claimed, worker_id="w", error=PlatformOperationError(full))
        assert failed is expected_failed
