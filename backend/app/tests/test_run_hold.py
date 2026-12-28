"""Holding runs and lines: what stops, what goes on, and that nothing ever starts twice."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.services import line_holds, operator_automation, run_diagnostics, runtime_limits
from app.services.assistant_tools import register_assistant_tools
from app.services.core_tools import CoreToolRuntime
from app.services.line_engine import ProductionLineEngine, ProductionLineStore, handle_runner_update
from app.services.line_holds import sweep_released_runs
from app.services.operator_conditions import register_default_resolvers
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformStore,
    PlatformValidationError,
)

TENANT = "ten_hold"
PROJECT = "hold-project"
LINE = "hold-line"
OPERATIONS = {
    ("demo", "work"): {"schema": {"type": "object"}},
    ("demo", "submit"): {"schema": {"type": "object"}},
    ("demo", "status"): {"schema": {"type": "object"}},
}
TECHNICAL = "HTTP 503 service unavailable"


def _operation(stage_id: str, **options: Any) -> dict[str, Any]:
    return {"id": stage_id, "kind": "operation", "contract": "demo", "operation": "work", "args_template": {}, **options}


def _async(stage_id: str = "render", **options: Any) -> dict[str, Any]:
    return {"id": stage_id, "kind": "async_operation", "contract": "demo", "operation": "submit", "args_template": {},
            "status_operation": {"contract": "demo", "operation": "status"}, "async_ref_path": "job_id", **options}


def _batch(**options: Any) -> dict[str, Any]:
    return {"id": "batch", "kind": "for_each", "items": "{{run.vars.values}}", "operation": "demo.work",
            "input": {"value": "{{item.value}}"}, **options}


GATE = {"id": "approve", "kind": "gate:review", "items_template": [{"id": "a", "title": "A"}]}
CHOICE = {"id": "pick", "kind": "gate:choice", "options_template": [{"label": "one"}, {"label": "two"}]}


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "hold.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    yield PlatformStore(connect)
    for connection in opened:
        connection.close()


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Status notices and automatic-hold notices, recorded instead of sent."""
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change", lambda _s, _r, status: seen.append(("run", status)))
    monkeypatch.setattr(ProductionLineEngine, "_notify_line_held", lambda _s, _l, _n, _p, reason: seen.append(("line", reason)))
    for name in ("_send_choice", "_send_telegram_review", "_close_gate_prompt"):
        monkeypatch.setattr(ProductionLineEngine, name, lambda *_a, **_k: None)
    return seen


@pytest.fixture(autouse=True)
def starts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every operation the engine queues as (stage or stage#item, phase), recorded instead of run."""
    calls: list[tuple[str, str]] = []

    def schedule(self: ProductionLineEngine, run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        phase, stage_id, item = str(kwargs.get("phase") or "start"), str(stage["id"]), kwargs.get("item_index")
        key = f"rk-{stage_id}-{item}-{phase}"
        if item is None:
            calls.append((stage_id, phase))
            self._stage_update(run_id, stage_id, status="running", runner_key=key, runner_phase=phase,
                               runner_payload=kwargs.get("payload") or {}, increment=phase == "start")
            self._set_run(run_id, status="running", current_stage=stage_id)
        else:
            calls.append((f"{stage_id}#{item}", phase))
            self._stage_item_update(run_id, stage_id, int(item), status="running", keep_output=True, runner_key=key,
                                    runner_phase=phase, runner_payload={})
        return {"run_key": key, "status": "queued"}

    monkeypatch.setattr(ProductionLineEngine, "_schedule_stage", schedule)
    return calls


def _line(store: PlatformStore, *stages: dict[str, Any], line_id: str = LINE, project_id: str = PROJECT) -> ProductionLineEngine:
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)
    engine.db.put_line(line_id, name="Hold me", project_id=project_id, definition={"stages": list(stages)}, enabled=True,
                       actor_id="test", operation_directory=OPERATIONS)
    return engine


def _start(engine: ProductionLineEngine, line_id: str = LINE, **variables: Any) -> str:
    return str(engine.start(line_id, variables=variables, project_id=PROJECT)["id"])


def _finish(store: PlatformStore, run_id: str, stage_id: str, *, status: str = "succeeded", phase: str = "start",
            result: dict[str, Any] | None = None, error: str = "", item: int | None = None) -> None:
    metadata = {"line_run_id": run_id, "stage_id": stage_id, "phase": phase}
    if item is not None:
        metadata["item_index"] = item
    handle_runner_update({"tenant_id": TENANT, "run_key": f"rk-{stage_id}-{item}-{phase}", "status": status,
                          "result": result or {"ok": True}, "error": error, "metadata": metadata}, store=store)


def _stages(engine: ProductionLineEngine, run_id: str) -> dict[str, str]:
    return {item["stage_id"]: item["status"] for item in engine.get_run(run_id)["stages"]}


def _events(engine: ProductionLineEngine, run_id: str, kind: str) -> list[dict[str, Any]]:
    return [event for event in engine.get_run(run_id)["timeline"] if event["type"] == kind]


def _shift_events(engine: ProductionLineEngine, run_id: str, seconds: float, *kinds: str) -> None:
    with engine.db._connection() as db, db:
        db.execute(f"UPDATE line_run_events SET created_at=created_at-? WHERE run_id=? AND event_type IN ({','.join('?' for _ in kinds)})",
                   (seconds, run_id, *kinds))


def _set_limit(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setattr(runtime_limits, "get_limit",
                        lambda key: value if key == runtime_limits.HOLD_AFTER_FAILED_RUNS else runtime_limits.defaults()[key])


# ------------------------------------------------------------------ one run

def test_the_stage_in_flight_finishes_and_the_next_one_waits_for_the_release(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    held = engine.hold_run(run_id, reason="fixing the  worker", actor_id="me")
    assert (held["held"], held["held_by"], held["hold_reason"], held["hold_source"], held["status"]) == (
        True, "me", "fixing the worker", "run", "running")
    _finish(store, run_id, "one", result={"value": 7})
    after = engine.get_run(run_id)
    assert after["stages"][0]["output"] == {"value": 7} and _stages(engine, run_id) == {"one": "done"}
    assert starts == [("one", "start")] and after["status"] == "running"
    assert _events(engine, run_id, "run.hold_reached")[0]["detail"]["next_stage"] == "two"

    released = engine.release_run(run_id, actor_id="me")
    assert released["held"] is False and released["held_at"] is None and released["hold_reason"] == ""
    assert starts == [("one", "start"), ("two", "start")]
    _finish(store, run_id, "two")
    assert engine.get_run(run_id)["status"] == "done"
    assert [event["actor_id"] for kind in ("run.held", "run.released") for event in _events(engine, run_id, kind)] == ["me", "me"]


def test_hold_and_release_are_idempotent_and_a_release_in_flight_starts_nothing(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    first = engine.hold_run(run_id, reason="first")
    assert engine.hold_run(run_id, reason="second")["held_at"] == first["held_at"]
    assert engine.get_run(run_id)["hold_reason"] == "first" and len(_events(engine, run_id, "run.held")) == 1
    engine.release_run(run_id)
    engine.release_run(run_id)
    assert starts == [("one", "start")] and len(_events(engine, run_id, "run.released")) == 1
    _finish(store, run_id, "one")
    assert starts == [("one", "start"), ("two", "start")]
    assert engine.get_run(run_id)["stages"][0]["attempts"] == 1


def test_hold_is_refused_on_finished_runs_and_needs_a_reason(store) -> None:
    engine = _line(store, _operation("one"))
    run_id = _start(engine)
    with pytest.raises(PlatformValidationError, match="reason"):
        engine.hold_run(run_id, reason="   ")
    with pytest.raises(PlatformNotFoundError):
        engine.hold_run("missing", reason="x")
    _finish(store, run_id, "one")
    with pytest.raises(PlatformConflictError, match="this run is done"):
        engine.hold_run(run_id, reason="late")
    assert engine.release_run(run_id)["status"] == "done"


def test_a_held_run_whose_last_stage_finishes_is_done_and_no_longer_held(store) -> None:
    engine = _line(store, _operation("one"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one")
    run = engine.get_run(run_id)
    assert run["status"] == "done" and run["held"] is False and len(_events(engine, run_id, "run.done")) == 1


def test_map_condition_and_notify_stages_do_not_run_while_held(store, starts) -> None:
    engine = _line(
        store, _operation("one"),
        {"id": "shape", "kind": "map", "items": "{{run.vars.values}}", "fields": {"v": "{{item.value}}"}},
        {"id": "check", "kind": "condition", "when": {"path": "run.vars.go", "equals": True}},
        {"id": "tell", "kind": "notify", "message_template": "hello"}, _operation("two"))
    run_id = _start(engine, values=[{"value": 1}], go=True)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one")
    assert _stages(engine, run_id) == {"one": "done"} and not _events(engine, run_id, "notification")
    engine.release_run(run_id)
    assert _stages(engine, run_id) == {"one": "done", "shape": "done", "check": "done", "tell": "done", "two": "running"}
    assert len(_events(engine, run_id, "notification")) == 1 and starts[-1] == ("two", "start")


def test_an_async_job_is_still_checked_while_held_and_its_result_is_kept(store, starts) -> None:
    engine = _line(store, _async(), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "render", result={"job_id": "j1"})
    _finish(store, run_id, "render", phase="poll", result={"status": "running"})
    assert starts == [("render", "start"), ("render", "poll"), ("render", "poll-1")]
    # Losing contact with the job is retried at once too: the job itself is already running.
    _finish(store, run_id, "render", phase="poll-1", status="failed", error=TECHNICAL)
    assert starts[-1] == ("render", "poll-2") and _stages(engine, run_id)["render"] == "running"
    _finish(store, run_id, "render", phase="poll-2", result={"status": "done", "file": "x"})
    assert engine.get_run(run_id)["stages"][0]["output"]["file"] == "x"
    assert ("two", "start") not in starts
    engine.release_run(run_id)
    assert starts[-1] == ("two", "start")


def test_the_wait_limit_of_a_submitted_job_still_applies_while_held(store, starts) -> None:
    engine = _line(store, _async(max_wait_seconds=60), _operation("two"))
    run_id = _start(engine)
    _finish(store, run_id, "render", result={"job_id": "j1"})
    engine.hold_run(run_id, reason="wait")
    context = engine.get_run(run_id)["context"]
    context["_poll_started_at"]["render"] -= 120
    engine._set_run(run_id, context=context)
    _finish(store, run_id, "render", phase="poll", result={"status": "running"})
    assert engine.get_run(run_id)["status"] == "failed"  # the job itself is overdue; the hold did not slow it


def test_an_automatic_retry_waits_for_the_release_and_keeps_its_budget(store, starts, quiet) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="the executor is down")
    _finish(store, run_id, "one", status="failed", error=TECHNICAL)
    run = engine.get_run(run_id)
    assert run["status"] == "running" and _stages(engine, run_id) == {"one": "failed"}
    assert starts == [("one", "start")] and ("run", "failed") not in quiet
    assert "automatic retry runs after the release" in run_diagnostics.diagnose(engine, run_id)["why_stuck"]
    engine.release_run(run_id)
    engine.release_run(run_id)
    assert starts == [("one", "start")] * 2 and _stages(engine, run_id)["one"] == "running"
    _finish(store, run_id, "one", status="failed", error=TECHNICAL)  # the one automatic retry is used up now
    assert engine.get_run(run_id)["status"] == "failed" and len(starts) == 2


def test_a_deferred_retry_survives_a_second_hold(store, starts) -> None:
    engine = _line(store, _operation("one"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="a")
    _finish(store, run_id, "one", status="failed", error=TECHNICAL)
    original = ProductionLineEngine._auto_retry

    def hold_again(self: ProductionLineEngine, *args: Any, **kwargs: Any) -> bool:
        self.hold_run(run_id, reason="b")
        return original(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ProductionLineEngine, "_auto_retry", hold_again)
        engine.release_run(run_id)
    assert engine.get_run(run_id)["held"] is True and len(starts) == 1
    engine.release_run(run_id)
    assert len(starts) == 2


def test_content_recovery_is_prepared_but_its_rerun_waits(store, starts) -> None:
    engine = _line(store, _operation("write"), _operation(
        "check", on_content_failure={"rerun_from": "write", "max": 1, "note": "Fix the text."}))
    run_id = _start(engine)
    _finish(store, run_id, "write")
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "check", status="failed", error="The text is too long.")
    assert _stages(engine, run_id) == {"write": "queued", "check": "queued"} and len(starts) == 2
    # Standing still on purpose is not a stall, however long it takes.
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000) == []
    engine.release_run(run_id)
    assert starts[2:] == [("write", "start")] and engine.get_run(run_id)["current_stage"] == "write"


def test_a_stage_that_reruns_itself_waits_for_the_release(store, starts) -> None:
    engine = _line(store, _operation("write", on_content_failure={"rerun_from": "write", "max": 1, "note": "Fix it."}))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "write", status="failed", error="The answer is not valid JSON.")
    assert _stages(engine, run_id) == {"write": "queued"} and len(starts) == 1
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000) == []
    engine.release_run(run_id)
    assert starts[1:] == [("write", "start")]


# ----------------------------------------------------------------- for_each

def test_for_each_starts_no_new_item_while_held(store, starts) -> None:
    engine = _line(store, _batch(concurrency=2), _operation("two"))
    run_id = _start(engine, values=[{"value": n} for n in range(4)])
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "batch", item=0)
    assert starts == [("batch#0", "start"), ("batch#1", "start")]
    assert run_diagnostics.diagnose(engine, run_id)["why_stuck"].endswith("nothing starts after it.")
    _finish(store, run_id, "batch", item=1)
    assert [row["status"] for row in engine._stage_item_rows(run_id, "batch")] == ["succeeded", "succeeded", "queued", "queued"]
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000) == []

    engine.release_run(run_id)
    engine.release_run(run_id)
    assert starts[2:] == [("batch#2", "start"), ("batch#3", "start")]
    engine.hold_run(run_id, reason="again")
    _finish(store, run_id, "batch", item=2)
    _finish(store, run_id, "batch", item=3)
    assert _stages(engine, run_id) == {"batch": "done"}
    engine.release_run(run_id)
    assert starts[-1] == ("two", "start") and len(starts) == 5


def test_a_later_stage_that_failed_runs_again_after_the_failed_items_were_retried(store, starts) -> None:
    engine = _line(store, _batch(on_item_error="continue"), _operation("two"))
    run_id = _start(engine, values=[{"value": 1}, {"value": 2}])
    _finish(store, run_id, "batch", item=0, status="failed", error="Bad item.")
    _finish(store, run_id, "batch", item=1)
    _finish(store, run_id, "two", status="failed", error="Bad text.")
    assert _stages(engine, run_id) == {"batch": "done_with_errors", "two": "failed"}
    engine.retry_failed_items(run_id, "batch")
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "batch", item=0)
    assert starts[-1] == ("batch#0", "start")
    engine.release_run(run_id)
    engine.release_run(run_id)
    assert starts[3:] == [("batch#0", "start"), ("two", "start")]


def test_two_dispatches_at_once_respect_the_item_concurrency(store, starts) -> None:
    engine = _line(store, _batch(concurrency=1))
    run_id = _start(engine, values=[{"value": 1}, {"value": 2}])
    assert engine._claim_stage_item(run_id, "batch", concurrency=1) is None
    assert engine._claim_stage_item(run_id, "batch", concurrency=2)["item_index"] == 1


# -------------------------------------------------------------------- gates

def test_a_gate_decision_made_while_held_is_recorded_and_the_next_stage_waits(store, starts) -> None:
    engine = _line(store, GATE, _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    assert "A decision is recorded now" in run_diagnostics.diagnose(engine, run_id)["why_stuck"]
    decided = engine.continue_run(run_id, value={"approved": True}, actor_id="reviewer")
    assert decided["held"] is True and _stages(engine, run_id) == {"approve": "done"} and starts == []
    with pytest.raises(PlatformConflictError):
        engine.continue_run(run_id, value={"approved": True})
    engine.release_run(run_id)
    assert starts == [("two", "start")]


def test_a_rejection_while_held_ends_the_run(store, starts) -> None:
    engine = _line(store, GATE, _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    run = engine.continue_run(run_id, value={"approved": False})
    assert run["status"] == "rejected" and run["held"] is False and starts == []


def test_requested_changes_while_held_are_recorded_and_the_redo_waits(store, starts) -> None:
    engine = _line(store, _operation("write"), {**GATE, "on_reject": "redo", "redo_stage": "write"})
    run_id = _start(engine)
    _finish(store, run_id, "write")
    engine.hold_run(run_id, reason="wait")
    engine.continue_run(run_id, value={"items": [{"id": "a", "decision": "rejected", "reason": "shorter"}]})
    assert _stages(engine, run_id) == {"write": "queued", "approve": "queued"} and len(starts) == 1
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000) == []
    engine.release_run(run_id)
    assert starts == [("write", "start")] * 2
    assert engine.get_run(run_id)["context"]["review_feedback"]["write"] == ["shorter"]


def test_asking_for_new_options_while_held_waits_too(store, starts) -> None:
    engine = _line(store, _operation("ideas"), {
        "id": "pick", "kind": "gate:choice", "options_template": [{"label": "one"}],
        "regenerate": {"rerun_from": "ideas", "max": 2}})
    run_id = _start(engine)
    _finish(store, run_id, "ideas")
    engine.hold_run(run_id, reason="wait")
    engine.choice_regenerate(run_id)
    assert len(starts) == 1
    engine.release_run(run_id)
    assert starts == [("ideas", "start")] * 2


def test_a_gate_is_not_entered_while_held(store) -> None:
    engine = _line(store, _operation("one"), CHOICE)
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one")
    assert "pick" not in _stages(engine, run_id)
    assert engine.release_run(run_id)["status"] == "waiting"


def test_a_gate_does_not_remind_or_expire_because_of_a_hold(store) -> None:
    hour = 3600.0
    engine = _line(store, {**GATE, "expires_after_seconds": 2 * hour, "remind_after_seconds": hour})
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    # It began waiting 10 h ago and has been held for all but the first half hour.
    _shift_events(engine, run_id, 10 * hour, "stage.waiting")
    _shift_events(engine, run_id, 9.5 * hour, "run.held")
    assert engine.supervise_gate(run_id, "approve") is None
    assert engine.fail_waiting_gate(run_id, "approve", "late") is False
    engine.release_run(run_id)
    now = time.time()
    assert engine.supervise_gate(run_id, "approve", now=now + 60) is None
    assert engine.supervise_gate(run_id, "approve", now=now + 0.6 * hour)["action"] == "reminded"
    assert engine.supervise_gate(run_id, "approve", now=now + 1.6 * hour) == {"action": "expired"}


def test_an_operation_waiting_for_its_review_resumes_as_the_stage_in_flight(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    _finish(store, run_id, "one", status="waiting", result={"waiting": {"kind": "review"}})
    engine.hold_run(run_id, reason="wait")
    engine.continue_run(run_id, value={"review": {}})
    assert starts == [("one", "start")] * 2  # the same stage goes on
    _finish(store, run_id, "one")
    assert len(starts) == 2
    engine.release_run(run_id)
    assert starts[-1] == ("two", "start")


# ---------------------------------------------- actions of people on held runs

def test_retry_actions_are_refused_while_held_and_name_the_release(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="the executor is down")
    _finish(store, run_id, "one", status="failed", error="Bad text.")
    run = engine.get_run(run_id)
    assert run["status"] == "failed" and run["held"] is True
    for action in (lambda: engine.retry_stage(run_id, "one"), lambda: engine.retry_failed_items(run_id, "one")):
        with pytest.raises(PlatformConflictError, match=f"runs.release \\(run_id {run_id}\\)"):
            action()
    assert "needs a retry after the release" in run_diagnostics.diagnose(engine, run_id)["why_stuck"]
    assert engine.release_run(run_id)["status"] == "failed" and len(starts) == 1  # a release never retries a failed run
    engine.retry_stage(run_id, "one")
    assert len(starts) == 2


def test_cancel_works_while_held_and_keeps_finished_results(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one", result={"value": 1})
    run = engine.cancel(run_id)
    assert run["status"] == "cancelled" and run["held"] is False
    assert run["stages"][0]["status"] == "done" and run["stages"][0]["output"] == {"value": 1}
    engine.release_run(run_id)
    assert len(starts) == 1
    resumed = engine.start(LINE, variables={}, project_id=PROJECT, continue_from={"run_id": run_id})
    assert starts[-1] == ("two", "start") and resumed["stages"][0]["output"] == {"value": 1}


def test_skip_while_held_ends_the_current_stage_only(store, starts) -> None:
    engine = _line(store, GATE, _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    engine.skip_stage(run_id, "approve", reason="not needed")
    assert _stages(engine, run_id) == {"approve": "skipped"} and starts == []
    assert engine.get_run(run_id)["status"] == "running"  # no longer listed as waiting for a decision
    with pytest.raises(PlatformConflictError, match="already finished"):
        engine.skip_stage(run_id, "approve", reason="again")
    engine.release_run(run_id)
    assert starts == [("two", "start")]


def test_closing_a_failed_held_run_ends_the_hold(store) -> None:
    engine = _line(store, _operation("one"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one", status="failed", error="Bad text.")
    closed = engine.close_failed(run_id)
    assert closed["status"] == "cancelled" and closed["held"] is False


# ------------------------------------------------------------ races, restart

def test_a_release_cut_short_by_a_restart_is_continued_once(store, starts, monkeypatch) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one")
    with monkeypatch.context() as patch:
        patch.setattr(ProductionLineEngine, "resume_released", lambda *_a, **_k: False)  # stopped right after the release
        engine.release_run(run_id)
    assert len(starts) == 1
    assert sweep_released_runs(store=store) == 1 and starts[-1] == ("two", "start")
    assert sweep_released_runs(store=store) == 0 and len(starts) == 2


def test_a_process_that_died_while_continuing_is_replaced_after_its_lease(store, starts, monkeypatch) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "one")
    with monkeypatch.context() as patch:
        patch.setattr(ProductionLineEngine, "_advance", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("killed")))
        with pytest.raises(RuntimeError):
            engine.release_run(run_id)
    assert sweep_released_runs(store=store) == 0  # another process still has it
    with engine.db._connection() as db, db:
        db.execute("UPDATE line_runs SET hold_resume_at=hold_resume_at-?", (line_holds._RESUME_LEASE_SECONDS + 1,))
    assert sweep_released_runs(store=store) == 1 and starts == [("one", "start"), ("two", "start")]


def test_a_hold_survives_a_restart(store, starts, tmp_path) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    fresh = ProductionLineEngine(store=PlatformStore(store._connection_factory), tenant_id=TENANT)
    _finish(fresh.store, run_id, "one")
    assert fresh.get_run(run_id)["hold_reason"] == "wait" and len(starts) == 1
    assert sweep_released_runs(store=store) == 0
    fresh.release_run(run_id)
    assert len(starts) == 2


def _together(*actions: Any) -> None:
    barrier, errors = threading.Barrier(len(actions)), []

    def run(action: Any) -> None:
        barrier.wait()
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


def test_a_stage_never_starts_twice_when_release_and_completion_meet(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    for _ in range(12):
        starts.clear()
        run_id = _start(engine)
        engine.hold_run(run_id, reason="wait")
        _together(lambda: _finish(store, run_id, "one"), lambda: engine.release_run(run_id),
                  lambda: engine.release_run(run_id), lambda: engine._advance(run_id))
        assert starts == [("one", "start"), ("two", "start")]
        engine.cancel(run_id)


def test_hold_and_release_interleaved_end_in_a_consistent_state(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    for _ in range(12):
        starts.clear()
        run_id = _start(engine)
        engine.hold_run(run_id, reason="wait")
        _finish(store, run_id, "one")
        _together(lambda: engine.release_run(run_id), lambda: engine.hold_run(run_id, reason="again"),
                  lambda: engine.release_run(run_id))
        engine.release_run(run_id)
        assert starts == [("one", "start"), ("two", "start")] and engine.get_run(run_id)["held"] is False
        engine.cancel(run_id)


def test_a_stale_caller_cannot_claim_a_finished_or_held_stage(store) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    assert engine._claim_next_stage(run_id, "one") is False
    _finish(store, run_id, "one")
    assert engine._claim_next_stage(run_id, "one") is False
    engine.hold_run(run_id, reason="wait")
    assert engine._claim_next_stage(run_id, "three") is False


def test_a_line_changed_during_the_hold_ends_the_run_at_the_release(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    _line(store, _operation("one"), _operation("two", timeout_seconds=60))
    _finish(store, run_id, "one", result={"value": 1})
    assert engine.get_run(run_id)["status"] == "running"  # not failed behind the owner's back
    assert engine.release_run(run_id)["status"] == "failed"
    assert _events(engine, run_id, "run.workflow_revision_changed") and len(starts) == 1
    engine.start(LINE, variables={}, project_id=PROJECT, continue_from={"run_id": run_id})
    assert starts[-1] == ("two", "start")


# ------------------------------------------------------------------- lines

def test_new_runs_of_a_held_line_are_created_held_and_released_together(store, starts) -> None:
    engine = _line(store, _operation("one"))
    before = _start(engine)
    line = engine.hold_line(LINE, reason="fixing", actor_id="me")
    assert line["held"] is True and line["hold_source"] == "person" and line["held_runs"] == []
    first, second = _start(engine), _start(engine)
    run = engine.get_run(first)
    assert (run["status"], run["held"], run["hold_source"], run["hold_reason"], run["stages"]) == ("queued", True, "line", "fixing", [])
    assert "lines.release" in run_diagnostics.diagnose(engine, first)["why_stuck"]
    assert engine.get_run(before)["held"] is False and len(starts) == 1
    engine.hold_run(second, reason="keep this one", actor_id="someone")
    assert engine.hold_line(LINE, reason="other")["hold_reason"] == "fixing"

    released = engine.release_line(LINE, actor_id="me")
    assert released["held"] is False and released["released_runs"] == [first]
    assert len(starts) == 2 and engine.get_run(second)["held"] is True
    assert engine.release_line(LINE)["released_runs"] == [] and len(starts) == 2
    engine.release_run(second)
    assert len(starts) == 3
    with engine.db._connection() as db:
        kinds = [row[0] for row in db.execute("SELECT event_type FROM line_run_events WHERE run_id='' AND line_id=? ORDER BY id", (LINE,))]
    assert kinds == ["line.created", "line.held", "line.released"]


def test_a_line_hold_can_include_active_runs_and_leaves_individual_holds_alone(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    active, own = _start(engine), _start(engine)
    engine.hold_run(own, reason="mine")
    assert engine.hold_line(LINE, reason="fixing", include_active=True)["held_runs"] == [active]
    assert engine.hold_line(LINE, reason="fixing", include_active=True)["held_runs"] == []
    for run_id in (active, own):
        _finish(store, run_id, "one")
    assert len(starts) == 2
    assert engine.release_line(LINE)["released_runs"] == [active]
    assert len(starts) == 3 and engine.get_run(own)["hold_reason"] == "mine"


def test_a_line_can_be_released_without_its_runs(store, starts) -> None:
    engine = _line(store, _operation("one"))
    engine.hold_line(LINE, reason="fixing")
    run_id = _start(engine)
    released = engine.release_line(LINE, release_runs=False)
    assert released["still_held_runs"] == [run_id] and released["released_runs"] == []
    assert engine.get_run(run_id)["hold_source"] == "run" and starts == []
    engine.release_line(LINE)
    assert starts == []
    _start(engine)
    engine.release_run(run_id)
    assert len(starts) == 2


def test_one_run_of_a_held_line_can_be_released_to_try_the_fix(store, starts) -> None:
    engine = _line(store, _operation("one"))
    engine.hold_line(LINE, reason="fixing")
    first, second = _start(engine), _start(engine)
    engine.release_run(first)
    assert len(starts) == 1 and engine.get_run(second)["held"] is True and engine.db.get_line(LINE)["held"] is True


def test_saving_a_line_keeps_its_hold(store) -> None:
    engine = _line(store, _operation("one"))
    engine.hold_line(LINE, reason="fixing")
    _line(store, _operation("one", timeout_seconds=60))
    assert engine.db.get_line(LINE)["hold_reason"] == "fixing" and engine.db.list_lines()[0]["held"] is True


def test_a_started_run_continued_on_a_held_line_waits(store, starts) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    failed = _start(engine)
    _finish(store, failed, "one")
    _finish(store, failed, "two", status="failed", error="Bad text.")
    engine.hold_line(LINE, reason="fixing")
    run = engine.start(LINE, variables={}, project_id=PROJECT, continue_from={"run_id": failed})
    assert run["held"] is True and [item["stage_id"] for item in run["stages"]] == ["one"] and len(starts) == 2
    engine.release_line(LINE)
    assert starts[-1] == ("two", "start")


# ------------------------------------------------------ hold after failures

def _fail(engine: ProductionLineEngine, store: PlatformStore) -> str:
    run_id = _start(engine)
    _finish(store, run_id, "one", status="failed", error="Bad text.")
    return run_id


def test_a_line_is_not_held_after_failures_by_default(store) -> None:
    assert runtime_limits.defaults()[runtime_limits.HOLD_AFTER_FAILED_RUNS] == 0
    engine = _line(store, _operation("one"))
    for _ in range(4):
        _fail(engine, store)
    assert engine.db.get_line(LINE)["held"] is False


def test_a_line_is_held_after_the_set_number_of_failed_runs_in_a_row(store, starts, monkeypatch, quiet) -> None:
    _set_limit(monkeypatch, 2)
    engine = _line(store, _operation("one"))
    _fail(engine, store)
    _finish(store, _start(engine), "one")          # a success in between starts the count again
    _fail(engine, store)
    engine.cancel(_start(engine))                  # a cancelled run says nothing either way
    assert engine.db.get_line(LINE)["held"] is False
    last = _fail(engine, store)
    line = engine.db.get_line(LINE)
    assert line["held"] is True and line["hold_source"] == "automatic" and line["held_by"] == "system"
    assert last in line["hold_reason"] and "Bad text." in line["hold_reason"] and "last 2" in line["hold_reason"]
    assert [reason for kind, reason in quiet if kind == "line"] == [line["hold_reason"]]
    count = len(starts)
    assert engine.get_run(_start(engine))["held"] is True and len(starts) == count

    # After a release the earlier failures are settled: one new failure does not hold the line again.
    waiting = engine.release_line(LINE)["released_runs"]
    _finish(store, waiting[0], "one", status="failed", error="Bad text.")
    assert engine.db.get_line(LINE)["held"] is False
    _fail(engine, store)
    assert engine.db.get_line(LINE)["held"] is True


def test_a_failure_of_another_line_is_not_counted(store, monkeypatch) -> None:
    _set_limit(monkeypatch, 2)
    engine = _line(store, _operation("one"))
    _line(store, _operation("one"), line_id="other")
    _fail(engine, store)
    _finish(store, _start(engine, "other"), "one", status="failed", error="Bad text.")
    assert engine.db.get_line(LINE)["held"] is False and engine.db.get_line("other")["held"] is False


# --------------------------------------------- the rest of the platform

def test_a_held_idle_run_does_not_block_other_scheduled_lines(store) -> None:
    engine = _line(store, _operation("one"), _operation("two"))
    service = operator_automation.OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={})
    count = register_default_resolvers({}, store, tenant_id=TENANT)["runs.active_count"]
    run_id = _start(engine)
    engine.hold_run(run_id, reason="wait")
    assert run_id in (service.busy_reason() or "") and count({}) == 1  # its stage still works
    _finish(store, run_id, "one")
    assert service.busy_reason() is None and count({}) == 0
    engine.release_run(run_id)
    assert run_id in (service.busy_reason() or "") and count({}) == 1


def test_an_older_database_gets_the_columns_and_an_older_build_can_still_write(tmp_path) -> None:
    db = sqlite3.connect(tmp_path / "old.sqlite3")
    db.row_factory = sqlite3.Row
    ProductionLineStore.ensure_schema(db)
    old = {row[1] for table in ("line_runs", "production_lines") for row in db.execute(f"PRAGMA table_info({table})")}
    assert {"held_at", "hold_resume_at"} <= old
    # The statements an older build uses: they name their columns and leave the new ones to their defaults.
    db.execute("INSERT INTO production_lines(tenant_id,id,project_id,name,version,definition_json,enabled,created_at,updated_at) "
               "VALUES('t','l','p','n',1,'{}',1,0,0)")
    db.execute("INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,created_at,updated_at) VALUES('t','r','l','p','queued',0,0)")
    assert ProductionLineStore._line(db.execute("SELECT * FROM production_lines").fetchone())["held"] is False
    assert db.execute("SELECT held_at,hold_resume_at FROM line_runs").fetchone()[:] == (None, 0)
    db.execute("DROP INDEX line_runs_hold_resume")
    for table, columns in (("line_runs", ("held_at", "hold_deferred_json", "hold_resume_at")), ("production_lines", ("held_at",))):
        for column in columns:
            db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    ProductionLineStore.ensure_schema(db)
    ProductionLineStore.ensure_schema(db)
    assert db.execute("SELECT held_at FROM line_runs").fetchone()[0] is None
    db.close()


# ------------------------------------------------------------- MCP and REST

@pytest.fixture
def tools(store, monkeypatch) -> tuple[CoreToolRuntime, ProductionLineEngine]:
    def require_project(*, tenant_id: str, project_id: str) -> dict[str, str]:
        if tenant_id != TENANT or project_id not in {PROJECT, "other-project"}:
            raise ValueError("outside the tenant")
        return {"tenant_id": tenant_id, "project_id": project_id}

    monkeypatch.setattr("app.services.assistant_tools.require_project_in_tenant", require_project)
    runtime = CoreToolRuntime(store=store)
    register_assistant_tools(runtime)
    return runtime, _line(store, _operation("one"), _operation("two"))


def _client(*capabilities: str, projects: tuple[str, ...] = (PROJECT,)) -> CapabilityActor:
    return CapabilityActor(client_id="c", name="Helper", client_type="mcp", permission_mode="custom",
                           granted_capabilities=frozenset(capabilities), tenant_id=TENANT, project_ids=projects,
                           on_behalf_of="owner@example.test")


def test_the_mcp_tools_hold_and_release_without_new_permissions(tools, starts) -> None:
    from app.mcp_server import _ASSISTANT_TOOL_NAMES, _HUMAN_APPROVAL_TOOL_NAMES

    names = {"runs.hold", "runs.release", "lines.hold", "lines.release"}
    assert names <= _ASSISTANT_TOOL_NAMES and not names & _HUMAN_APPROVAL_TOOL_NAMES
    runtime, engine = tools
    actor = _client("runs:retry", "runs:read", "lines:read")
    run_id = _start(engine)
    held = runtime.invoke("runs.hold", actor, {"run_id": run_id, "reason": "fixing"})
    assert held["held"] is True and held["held_by"].startswith("mcp_client:Helper")
    assert runtime.invoke("runs.get", actor, {"run_id": run_id})["hold_reason"] == "fixing"
    assert runtime.invoke("runs.list", actor, {})["items"][0]["held"] is True
    assert runtime.invoke("runs.diagnose", actor, {"run_id": run_id})["held"] is True
    assert runtime.invoke("runs.release", actor, {"run_id": run_id})["held"] is False

    line = runtime.invoke("lines.hold", actor, {"line_id": LINE, "reason": "fixing", "include_active": True})
    assert line["held"] is True and line["held_runs"] == [run_id] and "definition" not in line
    assert runtime.invoke("lines.get", actor, {"line_id": LINE})["held"] is True
    assert runtime.invoke("lines.list", actor, {})["items"][0]["hold_reason"] == "fixing"
    assert runtime.invoke("lines.release", actor, {"line_id": LINE, "release_runs": False})["still_held_runs"] == [run_id]
    assert runtime.invoke("lines.release", actor, {"line_id": LINE})["held"] is False
    assert starts == [("one", "start")]


def test_the_mcp_tools_check_permission_and_project(tools, store) -> None:
    runtime, engine = tools
    run_id = _start(engine)
    arguments = {"runs.hold": {"run_id": run_id, "reason": "x"}, "runs.release": {"run_id": run_id},
                 "lines.hold": {"line_id": LINE, "reason": "x"}, "lines.release": {"line_id": LINE}}
    for name, args in arguments.items():
        with pytest.raises(PlatformOperationError, match="not authorized for this capability"):
            runtime.invoke(name, _client("runs:read", "runs:cancel"), args)
        with pytest.raises(PlatformNotFoundError):
            runtime.invoke(name, _client("runs:retry", projects=("other-project",)), args)
    _line(store, _operation("one"), line_id="shared", project_id="")
    with pytest.raises(PlatformNotFoundError, match="Only project-owned"):
        runtime.invoke("lines.hold", _client("runs:retry"), {"line_id": "shared", "reason": "x"})
    assert engine.db.get_line(LINE)["held"] is False and engine.get_run(run_id)["held"] is False


def test_the_rest_endpoints_hold_and_release(store, monkeypatch) -> None:
    from app.routers import production_lines as routes

    engine = _line(store, _operation("one"))
    monkeypatch.setattr(routes, "_engine", lambda _context: engine)
    context = {"tenant_id": TENANT, "user_id": "u1", "role": "editor"}
    run_id = _start(engine)
    assert routes.hold_run(run_id, {"reason": "fixing"}, context)["held_by"] == "u1"
    assert routes.release_run(run_id, context)["held"] is False
    assert routes.hold_line(LINE, {"reason": "fixing", "include_active": True}, context)["held_runs"] == [run_id]
    assert routes.release_line(LINE, {}, context)["released_runs"] == [run_id]
    with pytest.raises(Exception) as refused:
        routes.hold_run(run_id, {}, context)
    assert getattr(refused.value, "status_code", None) == 400
