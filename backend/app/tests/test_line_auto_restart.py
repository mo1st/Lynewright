"""A failed step starts again by itself: which errors, how often, after which pause, and never a second post."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from app.config import get_settings
from app.services import (integration_operations, line_engine, line_runner, notification_gateway, run_diagnostics,
                          run_failure_channel)
from app.services.line_engine import ProductionLineEngine, handle_runner_update, validate_definition
from app.services.line_runner import ContractStepRunStore, process_claimed_step
from app.services.platform_services import PlatformOperationError, PlatformStore, PlatformValidationError

TENANT = "ten_restart"
PROJECT = "restart-project"
LINE = "restart-line"
OPERATIONS = {
    ("demo", name): {"schema": {"type": "object"}} for name in ("work", "submit", "status", "publish_video", "publish_post")
}
TECHNICAL = "HTTP 503 service unavailable"
TIMEOUT = "Render failed [category=timeout; exit=None; job=ej_1]"
OVER_BUDGET = "Integration demo.publish exceeded its 150-second execution budget."
MISSING = "Direct publishing was partial; successful platforms remain recorded in the social ledger. Missing: "
UNKNOWN_POST = f"{MISSING}youtube (auth_expired), instagram (outcome_unknown)."
KEYED = {"idempotency_key": "run-key-01"}
SETTING = "LYNEWRIGHT_LINE_AUTO_RETRY_DELAYS_SECONDS"


def _operation(stage_id: str = "one", operation: str = "work", **options: Any) -> dict[str, Any]:
    return {"id": stage_id, "kind": "operation", "contract": "demo", "operation": operation,
            "args_template": dict(KEYED), **options}


def _async(stage_id: str = "render", operation: str = "submit", **options: Any) -> dict[str, Any]:
    return {"id": stage_id, "kind": "async_operation", "contract": "demo", "operation": operation,
            "args_template": dict(KEYED), "status_operation": {"contract": "demo", "operation": "status"},
            "async_ref_path": "job_id", **options}


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "restart.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    yield PlatformStore(connect)
    for connection in opened:
        connection.close()


@pytest.fixture(autouse=True)
def owner(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Everything that would reach the owner, recorded instead of sent."""
    seen: list[str] = []
    monkeypatch.delenv(SETTING, raising=False)
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change", lambda _s, _r, status: seen.append(status))

    async def send(**kwargs: Any) -> None:
        seen.append(str(kwargs["title"]))

    monkeypatch.setattr(notification_gateway, "send_notification", send)
    return seen


@pytest.fixture
def schedules(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every operation the engine queues, recorded instead of run."""
    calls: list[dict[str, Any]] = []

    def schedule(self: ProductionLineEngine, run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        phase = str(kwargs.get("phase") or "start")
        calls.append({"phase": phase, "payload": kwargs.get("payload"), "retry": bool(kwargs.get("retry")),
                      "delay": float(kwargs.get("delay_seconds") or 0)})
        self._stage_update(run_id, str(stage["id"]), status="running", runner_key=f"rk-{phase}",
                           runner_phase=phase, runner_payload=kwargs.get("payload") or {},
                           increment=phase == "start")
        self._set_run(run_id, status="running", current_stage=str(stage["id"]))
        return {"run_key": f"rk-{phase}", "status": "queued"}

    monkeypatch.setattr(ProductionLineEngine, "_schedule_stage", schedule)
    return calls


def _line(store: PlatformStore, *stages: dict[str, Any]) -> ProductionLineEngine:
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)
    engine.db.put_line(LINE, name="Restart me", project_id=PROJECT, definition={"stages": list(stages)}, enabled=True,
                       actor_id="test", operation_directory=OPERATIONS)
    return engine


def _start(engine: ProductionLineEngine) -> str:
    return str(engine.start(LINE, variables={}, project_id=PROJECT)["id"])


def _finish(store: PlatformStore, run_id: str, stage_id: str = "one", *, status: str = "failed",
            phase: str = "start", result: dict[str, Any] | None = None, error: str = TECHNICAL) -> None:
    handle_runner_update({"tenant_id": TENANT, "run_key": f"rk-{phase}", "status": status, "result": result or {},
                          "error": error if status == "failed" else "",
                          "metadata": {"line_run_id": run_id, "stage_id": stage_id, "phase": phase}}, store=store)


def _events(engine: ProductionLineEngine, run_id: str, kind: str) -> list[dict[str, Any]]:
    return [event for event in engine.get_run(run_id)["timeline"] if event["type"] == kind]


def _stage(engine: ProductionLineEngine, run_id: str) -> dict[str, Any]:
    return engine.get_run(run_id)["stages"][0]


# ------------------------------------------------------ 1: the pauses setting

@pytest.mark.parametrize("raw,expected", [
    (None, (60.0, 600.0, 1800.0, 3600.0)), ("5, 10", (5.0, 10.0)), ("", ()),
    ("soon", (60.0, 600.0, 1800.0, 3600.0)), ("5,x", (60.0, 600.0, 1800.0, 3600.0)),
])
def test_the_pauses_are_a_setting(monkeypatch, raw, expected) -> None:
    if raw is not None:
        monkeypatch.setenv(SETTING, raw)
    assert get_settings().line_auto_retry_delays_seconds == expected


@pytest.mark.parametrize("raw,expected", [(None, [60, 600, 1800, 3600, 3600, 3600]), ("5,9", [5, 9, 9]), ("", [0, 0])])
def test_each_try_waits_longer_and_the_last_pause_repeats(monkeypatch, store, schedules, raw, expected) -> None:
    if raw is not None:
        monkeypatch.setenv(SETTING, raw)
    engine = _line(store, _operation(auto_retry=len(expected)))
    run_id = _start(engine)
    for _ in expected:
        _finish(store, run_id)
    assert [call["delay"] for call in schedules[1:]] == expected


# ------------------------------------------------------ 2: tries per stage

@pytest.mark.parametrize("value", [0, 1, 6])
def test_a_stage_may_ask_for_0_to_6_tries(value) -> None:
    validate_definition({"stages": [_operation(auto_retry=value)]}, operation_directory=OPERATIONS)


@pytest.mark.parametrize("value", [7, -1, True, "2"])
def test_other_tries_are_refused(value) -> None:
    with pytest.raises(PlatformValidationError, match="auto_retry"):
        validate_definition({"stages": [_operation(auto_retry=value)]}, operation_directory=OPERATIONS)


@pytest.mark.parametrize("options,tries", [({}, 1), ({"auto_retry": 0}, 0), ({"auto_retry": 3}, 3)])
def test_the_run_fails_when_the_tries_are_used(store, schedules, owner, options, tries) -> None:
    engine = _line(store, _operation(**options))
    run_id = _start(engine)
    for _ in range(tries):
        _finish(store, run_id)
        assert engine.get_run(run_id)["status"] == "running" and "failed" not in owner
    _finish(store, run_id)
    assert engine.get_run(run_id)["status"] == "failed" and len(schedules) == 1 + tries


def _began(engine: ProductionLineEngine, seconds_ago: float) -> None:
    with engine.db._connection() as db, db:
        db.execute("UPDATE line_stage_runs SET started_at=?", (time.time() - seconds_ago,))


@pytest.mark.parametrize("limit,tries", [(None, 2), ("0", 4)])
def test_a_step_that_needs_an_hour_for_every_try_stops_in_time(monkeypatch, store, schedules, limit, tries) -> None:
    """Otherwise it would keep the lines behind it waiting for most of a day."""
    if limit is not None:
        monkeypatch.setenv("LYNEWRIGHT_LINE_AUTO_RETRY_MAX_SECONDS", limit)
    engine = _line(store, _operation(auto_retry=4))
    run_id, spent = _start(engine), 0.0
    for pause in (0, 60, 600, 1800, 3600):
        spent += pause + 3600
        _began(engine, spent)
        if engine.get_run(run_id)["status"] == "running":
            _finish(store, run_id)
    assert len(schedules) == 1 + tries and engine.get_run(run_id)["status"] == "failed"


def test_the_first_try_is_allowed_however_long_the_step_took(store, schedules) -> None:
    engine = _line(store, _operation())
    run_id = _start(engine)
    _began(engine, 86400)
    _finish(store, run_id)
    assert len(schedules) == 2


# ------------------------------------------------------ 3: which errors

@pytest.mark.parametrize("error", [
    "Container runner not connected", "[category=timeout; exit=None; job=ej_1]", "[category=oom; exit=137; job=ej_1]",
    "[category=signal; exit=-9; job=ej_1]", "[category=sandbox_error; exit=None; job=ej_1]",
    "[category=export_rejected; exit=0; job=ej_1]", "Low disk space on the server", "No space left on device",
    "database is locked", "Stalled: no progress for 900 s. Use Retry to continue.", "HTTP 429 Too Many Requests",
    "HTTP 500 server error", "Integration execution did not succeed: failed (execution x; PlatformOperationError)",
    "x" * 900 + " [category=timeout; exit=None; job=ej_x]", OVER_BUDGET, UNKNOWN_POST,
    "Direct publishing failed everywhere. Missing: youtube (rate_limited), instagram (transient).",
])
def test_passing_faults_are_technical(error) -> None:
    assert run_failure_channel.is_technical_failure(error)


@pytest.mark.parametrize("error", [
    "Job failed [category=nonzero_exit; exit=1; job=ej_1]", "HTTP 401 unauthorized", "403 Forbidden",
    "Daily quota reached", "Template reference has no value: stages.x", "The text is too long.",
    f"{MISSING}youtube (auth_expired).", f"{MISSING}instagram (media_rejected), youtube (quota_exhausted).",
])
def test_content_credential_and_line_errors_are_not(store, schedules, error) -> None:
    assert not run_failure_channel.is_technical_failure(error)
    engine = _line(store, _operation(auto_retry=3))
    run_id = _start(engine)
    _finish(store, run_id, error=error)
    assert engine.get_run(run_id)["status"] == "failed" and len(schedules) == 1


# ------------------------------------------------------ 4: a job that is over

@pytest.mark.parametrize("error,over", [
    (TIMEOUT, True), ("Direct publishing was partial; x", True), ("Direct publishing failed everywhere.", True),
    ("Integration execution did not succeed: running", False), (TECHNICAL, False), ("", False),
])
def test_job_has_ended(error, over) -> None:
    assert run_failure_channel.job_has_ended(error) is over


def _failed_at_check(store: PlatformStore, engine: ProductionLineEngine, error: str) -> str:
    run_id = _start(engine)
    _finish(store, run_id, "render", status="succeeded", result={"job_id": "j1"})
    _finish(store, run_id, "render", phase="poll", error=error)
    return run_id


def test_retrying_a_dead_job_starts_a_new_one_with_a_fresh_key(store, schedules) -> None:
    engine = _line(store, _async(auto_retry=0))
    run_id = _failed_at_check(store, engine, TIMEOUT)
    engine.retry_stage(run_id, "render")
    last = schedules[-1]
    assert last["phase"] == "start" and last["payload"]["idempotency_key"] != KEYED["idempotency_key"]


def test_retrying_a_job_that_may_be_alive_checks_it_again(store, schedules) -> None:
    engine = _line(store, _async(auto_retry=0))
    run_id = _failed_at_check(store, engine, TECHNICAL)
    engine.retry_stage(run_id, "render")
    assert schedules[-1]["phase"] == "poll-1"


def test_retrying_a_finished_publication_keeps_its_own_key(store, schedules) -> None:
    engine = _line(store, _async(operation="publish_video", auto_retry=0))
    run_id = _failed_at_check(store, engine, "Direct publishing was partial. Missing: instagram (auth_expired).")
    engine.retry_stage(run_id, "render")
    last = schedules[-1]
    assert last["phase"] == "start" and last["payload"] is None and last["retry"]


# ------------------------------------------------------ 5: publishing

@pytest.mark.parametrize("error", [TECHNICAL, OVER_BUDGET, UNKNOWN_POST])
def test_an_async_publication_is_only_repeated_under_its_own_key(store, schedules, error) -> None:
    engine = _line(store, _async(operation="publish_video", auto_retry=3))
    run_id = _start(engine)
    for _ in range(3):
        _finish(store, run_id, "render", error=error)
    assert [call["payload"] for call in schedules] == [None] * 4
    _finish(store, run_id, "render", error=error)
    assert engine.get_run(run_id)["status"] == "failed" and len(schedules) == 4


@pytest.mark.parametrize("error", ["Container runner not connected", "connection refused", "HTTP 429 Too Many Requests"])
def test_a_one_shot_post_that_never_arrived_is_repeated_with_the_same_key(store, schedules, error) -> None:
    engine = _line(store, _operation(operation="publish_post"))
    run_id = _start(engine)
    _finish(store, run_id, error=error)
    assert len(schedules) == 2 and schedules[-1]["payload"] is None


@pytest.mark.parametrize("error", [TECHNICAL, TIMEOUT, OVER_BUDGET, "Integration execution did not succeed: running"])
def test_a_one_shot_post_that_may_have_arrived_is_not_repeated(store, schedules, error) -> None:
    engine = _line(store, _operation(operation="publish_post", auto_retry=6))
    run_id = _start(engine)
    _finish(store, run_id, error=error)
    assert engine.get_run(run_id)["status"] == "failed" and len(schedules) == 1


@pytest.mark.parametrize("error,warned", [(TECHNICAL, True), ("Container runner not connected", False)])
def test_the_owner_is_told_to_look_at_the_account_first(error, warned) -> None:
    text = run_failure_channel.failure_text(line_name="L", stage_id="post", stage_kind="operation",
                                            operation="demo.publish_post", error=error, run_id="r" * 20,
                                            dashboard_url="")
    assert ("Look at the account first" in text) is warned


# ------------------------------------------------------ 8: event and message

def test_the_event_says_which_try_and_when(store, schedules) -> None:
    engine = _line(store, _operation(auto_retry=2))
    run_id = _start(engine)
    before = time.time()
    _finish(store, run_id)
    detail = _events(engine, run_id, "stage.auto_retry")[0]["detail"]
    assert (detail["attempt"], detail["of"], detail["wait_seconds"]) == (1, 2, 60.0)
    assert before + 60 <= detail["next_try_at"] <= time.time() + 60


@pytest.mark.parametrize("tries,words", [(1, "once"), (4, "4 times")])
def test_the_final_message_says_how_often_it_was_tried(store, schedules, tries, words) -> None:
    engine = _line(store, _operation(auto_retry=tries))
    run_id = _start(engine)
    for _ in range(tries + 1):
        _finish(store, run_id)
    facts = engine._failure_facts(run_id, engine.db.get_line(LINE), "one", TECHNICAL)
    text = run_failure_channel.failure_text(line_name="L", stage_id="one", stage_kind="operation",
                                            operation="demo.work", error=TECHNICAL, run_id=run_id,
                                            dashboard_url="", facts=facts)
    assert f"It was already tried again by itself: {words}." in text


# ------------------------------------------------------ 9: stalls, lost results, overdue waits

def test_a_stalled_step_gets_its_tries_before_the_run_fails(store, schedules, owner) -> None:
    engine = _line(store, _operation())
    run_id = _start(engine)
    run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000)
    assert engine.get_run(run_id)["status"] == "running" and len(schedules) == 2 and "failed" not in owner
    run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 180_000)
    assert engine.get_run(run_id)["status"] == "failed" and len(schedules) == 2


def test_a_result_that_could_not_be_stored_gets_its_tries(store, schedules, monkeypatch) -> None:
    engine = _line(store, _operation())
    run_id = _start(engine)
    original = ProductionLineEngine.__init__
    monkeypatch.setattr(ProductionLineEngine, "__init__",
                        lambda self, *a, **k: original(self, store, tenant_id=TENANT))
    lost = {"tenant_id": TENANT, "run_key": "rk-start",
            "metadata": {"line_run_id": run_id, "stage_id": "one", "phase": "start"}}
    line_runner._fail_line_stage_visibly(lost, sqlite3.OperationalError("database is locked"))
    assert engine.get_run(run_id)["status"] == "running" and len(schedules) == 2
    line_runner._fail_line_stage_visibly(lost, sqlite3.OperationalError("database is locked"))
    assert engine.get_run(run_id)["status"] == "failed"


def test_an_overdue_wait_is_not_tried_again(store, schedules) -> None:
    engine = _line(store, _async(max_wait_seconds=60, auto_retry=3))
    run_id = _start(engine)
    _finish(store, run_id, "render", status="succeeded", result={"job_id": "j1"})
    context = engine.get_run(run_id)["context"]
    context["_poll_started_at"]["render"] -= 120
    engine._set_run(run_id, context=context)
    _finish(store, run_id, "render", status="succeeded", phase="poll", result={"status": "running"})
    assert engine.get_run(run_id)["status"] == "failed" and not _events(engine, run_id, "stage.auto_retry")


# ------------------------------------------------------ 6 and 7: the real queue

class _Directory:
    def resolve_operation(self, _actor: Any, **kwargs: Any) -> dict[str, Any]:
        return {"operation_id": f"{kwargs['contract']}.{kwargs['operation']}",
                "descriptor": {"input_schema": {}}, "entry": {}}


class _World:
    """The real engine and queue; only the integrations are played."""

    def __init__(self, store: PlatformStore, *stages: dict[str, Any]) -> None:
        self.store = store
        self.queue = ContractStepRunStore(store, tenant_id=TENANT)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers: dict[str, list[Any]] = {}
        self.engine = _line(store, *stages)
        self.run_id = _start(self.engine)

    def invoke(self, _contract: str, operation: str, payload: dict[str, Any], *_rest: Any) -> Any:
        self.calls.append((operation, payload))
        answer = self.answers[operation].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def claim(self) -> dict[str, Any] | None:
        return self.queue.claim_next(worker_id="w")

    def step(self) -> bool:
        run = self.claim()
        if run is None:
            return False
        process_claimed_step(run, "w", store=self.queue, invoke=self.invoke)
        return True

    def drain(self) -> None:
        while self.step():
            pass

    def due(self) -> None:
        with self.queue._connection() as db, db:
            db.execute("UPDATE contract_step_runs SET available_at=? WHERE status='queued'", (time.time() - 1,))

    def rows(self, status: str = "queued") -> list[dict[str, Any]]:
        with self.queue._connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM contract_step_runs WHERE status=?", (status,))]

    def status(self) -> str:
        return self.engine.get_run(self.run_id)["status"]


@pytest.fixture
def world(store: PlatformStore, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(integration_operations, "build_tenant_operation_catalog", lambda _tenant: _Directory())
    monkeypatch.setattr(line_runner, "_worker_is_configured", lambda: True)
    real = line_engine.handle_runner_update
    monkeypatch.setattr(line_engine, "handle_runner_update", lambda run, **_k: real(run, store=store))
    return lambda *stages: _World(store, *stages)


def _done(job: str) -> dict[str, Any]:
    return {"job_id": job}


def _dead(job: str) -> dict[str, Any]:
    return {"status": "failed", "error": f"Render failed [category=timeout; exit=None; job={job}]"}


def test_a_planned_try_waits_in_the_queue_and_is_not_stalled(world, store) -> None:
    w = world(_operation())
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}, {"ok": True}]
    before = time.time()
    w.drain()
    row = w.rows()[0]
    assert row["retry_at"] == row["available_at"] and before + 60 <= row["retry_at"] <= time.time() + 60
    assert w.claim() is None and w.status() == "running"
    why = run_diagnostics.diagnose(w.engine, w.run_id)["why_stuck"]
    assert "starts again by itself at" in why
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 30) == []
    w.due()
    w.drain()
    assert w.status() == "done" and len(w.calls) == 2


def test_an_older_database_gets_the_retry_column(tmp_path) -> None:
    db = sqlite3.connect(tmp_path / "old.sqlite3")
    db.row_factory = sqlite3.Row
    ContractStepRunStore.ensure_schema(db)
    db.execute("ALTER TABLE contract_step_runs DROP COLUMN retry_at")
    ContractStepRunStore.ensure_schema(db)
    columns = {row["name"]: row["dflt_value"] for row in db.execute("PRAGMA table_info(contract_step_runs)")}
    db.close()
    assert columns["retry_at"] == "0"


def test_a_planned_try_that_is_due_but_not_yet_claimed_is_not_stalled(world, store) -> None:
    """After a long pause the step is due; a sweep that runs before the worker must leave it alone."""
    w = world(_operation())
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}]
    w.drain()
    pause = run_diagnostics.stall_seconds_for(w.engine._stage(w.run_id, "one")) + 600
    with w.queue._connection() as db, db:
        db.execute("UPDATE line_run_events SET created_at=created_at-?", (pause,))
        db.execute("UPDATE line_stage_runs SET started_at=started_at-?", (pause,))
        db.execute("UPDATE contract_step_runs SET updated_at=updated_at-?,available_at=?,retry_at=?",
                   (pause, time.time() - 1, time.time() - 1))
    assert run_diagnostics.sweep_stalled_stages(store=store) == []


def _held_with_a_planned_try(world) -> _World:
    w = world(_operation())
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}, {"ok": True}]
    w.drain()
    w.engine.hold_run(w.run_id, reason="wait")
    w.due()
    w.drain()
    return w


def test_a_planned_try_of_a_held_run_waits_for_the_release_without_using_a_try(world) -> None:
    w = _held_with_a_planned_try(world)
    row = w.rows()[0]
    assert len(w.calls) == 1 and row["attempts"] == 0 and row["available_at"] > time.time()
    assert w.engine.get_run(w.run_id)["context"]["_auto_retries"] == {"one": 1}
    w.engine.release_run(w.run_id)
    w.due()
    w.drain()
    assert w.status() == "done" and len(w.calls) == 2


def test_a_held_planned_try_is_explained_as_waiting_for_the_release(world) -> None:
    w = _held_with_a_planned_try(world)
    with w.queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET retry_at=?", (time.time() - 100,))
    why = run_diagnostics.diagnose(w.engine, w.run_id)["why_stuck"]
    assert "was in flight and is left to finish" not in why


def test_a_stepped_retry_that_already_started_is_finished_while_held(world) -> None:
    """The hold keeps a planned try from starting; one that has started is the step in flight."""
    w = world({**_operation(), "kind": "stepped_operation"})
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}, {"status": "running"}, {"ok": True}]
    w.drain()
    w.due()
    assert w.step() and len(w.calls) == 2
    w.engine.hold_run(w.run_id, reason="wait")
    w.drain()
    assert len(w.calls) == 3


def test_a_whole_day_fails_twice_and_succeeds_at_the_third_try(world, owner) -> None:
    w = world(_async(auto_retry=2), _operation("two"))
    w.answers = {"submit": [_done("ej_1"), _done("ej_2"), _done("ej_3")],
                 "status": [_dead("ej_1"), _dead("ej_2"), {"status": "succeeded", "file": "x"}],
                 "work": [{"ok": True}]}
    for pause in (60, 600):
        w.drain()
        assert w.status() == "running" and w.rows()[0]["retry_at"] - time.time() == pytest.approx(pause, abs=5)
        w.due()
    w.drain()
    assert w.status() == "done"
    assert [name for name, _ in w.calls] == ["submit", "status"] * 3 + ["work"]
    assert len({payload["idempotency_key"] for name, payload in w.calls if name == "submit"}) == 3
    assert owner == ["done"]


def test_publishing_again_under_its_own_key_asks_again_and_checks_again(world) -> None:
    """The status check after the repeated start must be a new check, or the step hangs."""
    w = world(_async(operation="publish_video", auto_retry=0))
    partial = {"status": "failed", "error": "Direct publishing was partial. Missing: instagram (auth_expired)."}
    w.answers = {"publish_video": [_done("pub_1"), _done("pub_1")],
                 "status": [partial, {"status": "succeeded"}]}
    w.drain()
    assert w.status() == "failed"
    w.engine.retry_stage(w.run_id, "render")
    w.drain()
    assert [name for name, _ in w.calls] == ["publish_video", "status"] * 2
    assert w.calls[0][1] == w.calls[2][1] and w.status() == "done"


def test_a_job_without_a_key_started_again_is_checked_again(world) -> None:
    """Same for a dead job of a stage without an idempotency key: its new start needs a new check."""
    w = world(_async(args_template={}, auto_retry=0))
    w.answers = {"submit": [_done("ej_1"), _done("ej_1")], "status": [_dead("ej_1"), {"status": "succeeded"}]}
    w.drain()
    w.engine.retry_stage(w.run_id, "render")
    w.drain()
    assert [name for name, _ in w.calls] == ["submit", "status"] * 2 and w.status() == "done"


def test_the_same_job_handed_back_after_an_automatic_try_is_checked_anew(world) -> None:
    w = world(_async(auto_retry=2))
    w.answers = {"submit": [_done("ej_1")] * 3,
                 "status": [_dead("ej_1"), _dead("ej_1"), {"status": "succeeded"}]}
    for _ in range(2):
        w.drain()
        w.due()
    w.drain()
    assert [name for name, _ in w.calls] == ["submit", "status"] * 3 and w.status() == "done"


@pytest.mark.parametrize("operation,error,pause", [
    ("publish_video", "Direct publishing failed everywhere. Missing: youtube (transient); HTTP 503", 330),
    ("submit", TIMEOUT, 60),
])
def test_a_held_run_starts_nothing_again_until_the_release(store, schedules, operation, error, pause) -> None:
    """Checking a job that lives goes on while held; starting one again, publishing too, does not."""
    engine = _line(store, _async(operation=operation))
    run_id = _start(engine)
    _finish(store, run_id, "render", status="succeeded", result={"job_id": "j1"})
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id, "render", phase="poll", error=error)
    assert len(schedules) == 2 and _events(engine, run_id, "stage.auto_retry_deferred")
    engine.release_run(run_id)
    assert len(schedules) == 3 and schedules[-1]["phase"] == "start" and schedules[-1]["delay"] == pause


def test_how_a_job_ended_survives_a_long_reason() -> None:
    mark = " [category=timeout; exit=None; job=ej_1]"
    message = line_runner._execution_failure_message(
        {"status": "failed", "execution_id": "x1", "result": {"error": "y" * 900 + mark}})
    assert mark in message and run_failure_channel.job_has_ended(message)
    assert run_failure_channel.is_technical_failure(message)


# ------------------------------------------------------ what happens around a planned try

UNREACHABLE = "Outbound HTTP request failed."


@pytest.fixture
def one_database(store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The queue's own look at a run uses the test database too."""
    real = ProductionLineEngine.__init__
    monkeypatch.setattr(ProductionLineEngine, "__init__",
                        lambda self, *_a, **_k: real(self, store, tenant_id=TENANT))


def _edit(engine: ProductionLineEngine, *stages: dict[str, Any]) -> None:
    engine.db.put_line(LINE, name="Restart me", project_id=PROJECT, definition={"stages": list(stages)}, enabled=True,
                       actor_id="test", operation_directory=OPERATIONS)


def _busy_once(monkeypatch: pytest.MonkeyPatch, name: str, when: Any = lambda *_a, **_k: True) -> None:
    """One call of an engine method finds the database locked."""
    real, pending = getattr(ProductionLineEngine, name), [True]

    def method(self: ProductionLineEngine, *args: Any, **kwargs: Any) -> Any:
        if pending and when(*args, **kwargs):
            pending.clear()
            raise sqlite3.OperationalError("database is locked")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ProductionLineEngine, name, method)


def test_a_post_is_repeated_only_after_the_platform_had_time_to_list_the_first(store, schedules) -> None:
    engine = _line(store, _async(operation="publish_video", auto_retry=5))
    run_id = _start(engine)
    _finish(store, run_id, "render", status="succeeded", result={"job_id": "p1"})
    _finish(store, run_id, "render", phase="poll", error="lost contact with the runner")
    assert schedules[-1]["phase"] == "poll-1" and schedules[-1]["delay"] == 60  # only a question
    _finish(store, run_id, "render", phase="poll-1", error=f"{MISSING}instagram (transient).")
    assert schedules[-1]["phase"] == "start" and schedules[-1]["delay"] == 600
    first = _line(store, _async(operation="publish_video", auto_retry=1))
    run_id = _start(first)
    _finish(store, run_id, "render", error=f"{MISSING}instagram (transient).")
    assert schedules[-1]["delay"] == 330


@pytest.mark.parametrize("error,sent", [
    ("Buffer published nothing. tiktok: Buffer API returned HTTP 504.", 1),
    ("Container integration operation timed out.", 1), (UNREACHABLE, 1),
    ("connection refused", 2),
])
def test_the_queue_too_sends_a_one_shot_post_again_only_when_it_never_arrived(world, error, sent) -> None:
    w = world(_operation(operation="publish_video", auto_retry=6))
    w.answers["publish_video"] = [PlatformOperationError(error), {"ok": True}]
    for _ in range(4):
        w.drain()
        w.due()
    assert len(w.calls) == sent and w.status() == ("done" if sent == 2 else "failed")


@pytest.mark.parametrize("ending", ["fails", "stalls"])
def test_a_step_taken_out_of_the_line_in_the_pause_ends_the_run(world, store, one_database, ending) -> None:
    w = world(_operation(auto_retry=3))
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}] * 2
    w.drain()
    _edit(w.engine, _operation("renamed", auto_retry=3))
    w.due()
    if ending == "fails":
        w.drain()
    else:
        run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000)
    assert w.status() == "failed"


@pytest.mark.parametrize("where", ["submit", "status"])
def test_a_service_that_gave_no_answer_is_asked_again(world, where) -> None:
    w = world(_async())
    w.answers = {"submit": [_done("ej_1")], "status": [{"status": "succeeded"}]}
    w.answers[where].insert(0, PlatformOperationError(UNREACHABLE))
    for _ in range(2):
        w.drain()
        w.due()
    assert w.status() == "done" and len({payload.get("idempotency_key") for name, payload in w.calls if name == "submit"}) == 1


def test_an_answer_with_an_error_code_is_judged_by_the_code() -> None:
    assert run_failure_channel.is_technical_failure(UNREACHABLE)
    assert run_failure_channel.is_technical_failure("Outbound HTTP request failed: HTTP 503.")
    assert not run_failure_channel.is_technical_failure("Outbound HTTP request failed: HTTP 404.")


def test_a_failure_whose_next_try_was_never_planned_is_decided_again(world, store, one_database, monkeypatch) -> None:
    w = world(_operation(auto_retry=3))
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}, {"ok": True}]
    _busy_once(monkeypatch, "_event", lambda _run, kind, **_k: kind == "stage.auto_retry")
    w.drain()
    assert w.status() == "running" and _stage(w.engine, w.run_id)["status"] == "failed" and not w.rows()
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 60) == []
    assert len(run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 180)) == 1
    w.due()
    w.drain()
    assert w.status() == "done"


def test_a_failed_step_of_a_held_run_is_left_to_the_release(world, store, one_database) -> None:
    w = world(_operation(auto_retry=3))
    w.answers["work"] = [{"status": "failed", "error": TECHNICAL}]
    w.engine.hold_run(w.run_id, reason="wait")
    w.drain()
    assert _stage(w.engine, w.run_id)["status"] == "failed"
    assert run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 90_000) == [] and w.status() == "running"


def test_time_on_hold_does_not_use_up_the_time_for_tries(store, schedules) -> None:
    engine = _line(store, _operation(auto_retry=6))
    run_id = _start(engine)
    _finish(store, run_id)
    engine.hold_run(run_id, reason="wait")
    _finish(store, run_id)
    with engine.db._connection() as db, db:  # all of this was five hours ago
        db.execute("UPDATE line_stage_runs SET started_at=started_at-18000")
        db.execute("UPDATE line_run_events SET created_at=created_at-18000")
        db.execute("UPDATE line_runs SET held_at=held_at-18000")
    engine.release_run(run_id)
    assert engine.get_run(run_id)["status"] == "running" and len(schedules) == 3


def test_a_retry_by_a_person_brings_new_tries(store, schedules) -> None:
    engine = _line(store, _operation(auto_retry=2))
    run_id = _start(engine)
    for _ in range(3):
        _finish(store, run_id)
    assert engine.get_run(run_id)["status"] == "failed"
    _began(engine, 5 * 3600)
    engine.retry_stage(run_id, "one")
    for _ in range(2):
        _finish(store, run_id)
        assert engine.get_run(run_id)["status"] == "running"
    _finish(store, run_id)
    assert engine.get_run(run_id)["status"] == "failed"


def test_a_job_that_still_works_is_asked_after_the_time_for_tries(store, schedules) -> None:
    engine = _line(store, _async(auto_retry=3, max_wait_seconds=6 * 3600))
    run_id = _start(engine)
    _finish(store, run_id, "render", status="succeeded", result={"job_id": "j1"})
    _finish(store, run_id, "render", phase="poll", error="lost contact with the runner")
    _began(engine, 4 * 3600)
    _finish(store, run_id, "render", phase="poll-1")
    assert engine.get_run(run_id)["status"] == "running" and schedules[-1]["phase"] == "poll-2"


def test_a_planned_try_of_a_run_that_ended_is_dropped(world) -> None:
    w = world(_operation(operation="publish_video", auto_retry=3))
    w.answers["publish_video"] = [PlatformOperationError("Container runner not connected."), {"ok": True}]
    w.drain()
    w.engine._set_run(w.run_id, status="failed")
    w.due()
    w.drain()
    assert len(w.calls) == 1 and len(w.rows("cancelled")) == 1


def test_a_result_that_met_a_busy_database_is_applied_later_and_the_work_not_done_twice(
        world, store, one_database, monkeypatch) -> None:
    w = world(_async(auto_retry=2))
    w.answers = {"submit": [_done("ej_1")], "status": [{"status": "succeeded"}]}
    _busy_once(monkeypatch, "_merge_stage_output")
    w.drain()
    assert w.status() == "running" and [name for name, _ in w.calls] == ["submit"]
    run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 180)
    w.drain()
    assert w.status() == "done" and [name for name, _ in w.calls] == ["submit", "status"]


def test_a_busy_database_while_the_next_step_is_queued_is_a_passing_fault(world, store, monkeypatch) -> None:
    w = world(_operation(), _operation("two"))
    w.answers["work"] = [{"ok": True}, {"ok": True}]
    _busy_once(monkeypatch, "_schedule_stage")
    w.drain()
    assert w.status() == "running" and len(w.calls) == 1 and len(_events(w.engine, w.run_id, "stage.auto_retry")) == 1
    w.due()
    w.drain()
    assert w.status() == "done" and len(w.calls) == 2


def test_a_queued_step_is_not_queued_twice_for_a_missing_note(world, monkeypatch) -> None:
    w = world(_operation(), _operation("two"))
    w.answers["work"] = [{"ok": True}, {"ok": True}]
    _busy_once(monkeypatch, "_event", lambda _run, kind, **_k: kind == "stage.queued")
    w.drain()
    assert w.status() == "done" and len(w.calls) == 2


def test_a_submitted_job_is_followed_although_its_first_check_met_a_busy_database(
        world, store, one_database, monkeypatch) -> None:
    w = world(_async(auto_retry=3))
    w.answers = {"submit": [_done("ej_1")], "status": [{"status": "succeeded"}]}
    _busy_once(monkeypatch, "_schedule_stage", lambda *_a, **k: str(k.get("phase")).startswith("poll"))
    w.drain()
    assert w.status() == "running" and [name for name, _ in w.calls] == ["submit"]
    run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + 180)
    w.drain()
    assert w.status() == "done" and [name for name, _ in w.calls] == ["submit", "status"]


# ------------------------------------------------------ the process stops between two stages

STOP = {"id": "stop", "kind": "condition", "when": {"path": "run.vars.real?", "truthy": True, "action": "stop"}}
REVIEW = {"id": "review", "kind": "gate:review", "items_template": [{"id": "clip", "label": "the video"}]}
REFUSALS = ({"approved": False}, {"items": [{"id": "clip", "decision": "rejected"}]})


def _sweep(store: PlatformStore, seconds: float = 180) -> list[dict[str, Any]]:
    return run_diagnostics.sweep_stalled_stages(store=store, now=time.time() + seconds)


def test_a_run_that_stands_between_two_stages_goes_on(world, store, one_database, monkeypatch) -> None:
    w = world(_operation(), _operation("two"))
    w.answers["work"] = [{"ok": True}, {"ok": True}]
    _busy_once(monkeypatch, "_claim_next_stage")
    w.drain()
    assert w.status() == "running" and _stage(w.engine, w.run_id)["status"] == "done" and not w.rows()
    assert _sweep(store, 60) == [] and [row["recovered"] for row in _sweep(store)] == [True]
    assert _sweep(store) == []  # taken up once
    w.drain()
    assert w.status() == "done" and len(w.calls) == 2 and len(_events(w.engine, w.run_id, "run.taken_up")) == 1


@pytest.mark.parametrize("hours,goes_on", [(23, True), (25, False)])
@pytest.mark.parametrize("stands", ["between two stages", "after a lost failure"])
def test_a_run_that_stood_still_for_more_than_a_day_publishes_nothing(
        world, store, one_database, monkeypatch, stands, hours, goes_on) -> None:
    """What it would publish is out of date, and nobody expects it any more."""
    w = world(_operation(), _operation("two", operation="publish_video"))
    w.answers = {"work": [{"ok": True}], "publish_video": [{"ok": True}]}
    _busy_once(monkeypatch, "_claim_next_stage")
    w.drain()
    if stands == "after a lost failure":
        w.engine._claim_next_stage(w.run_id, "two")
        w.engine._stage_update(w.run_id, "two", status="failed", error="Container runner not connected.")
    assert bool(_sweep(store, hours * 3600)) is goes_on
    w.due()
    w.drain()
    assert (w.status(), len(w.calls)) == (("done", 2) if goes_on else ("running", 1))


def test_the_result_of_a_job_reaches_the_next_stage_after_a_restart_in_between(
        world, store, one_database, monkeypatch) -> None:
    w = world(_async(), _operation("two", args_template={**KEYED, "clip": "{{stages.render.output.clip}}"}))
    w.answers = {"submit": [_done("ej_1")], "status": [{"status": "succeeded", "clip": "med_1"}], "work": [{"ok": True}]}
    _busy_once(monkeypatch, "_merge_stage_output", lambda _run, _stage, output: "clip" in output)
    w.drain()
    assert w.status() == "running" and _sweep(store)
    w.drain()
    assert w.status() == "done" and w.calls[-1] == ("work", {**KEYED, "clip": "med_1"})


def test_a_stopped_test_never_goes_on_to_publishing(world, store, one_database, monkeypatch) -> None:
    w = world(_operation(), STOP, _operation("two", operation="publish_video"))
    w.answers["work"] = [{"ok": True}]
    _busy_once(monkeypatch, "_end_if_decided")
    w.drain()
    assert w.status() == "running" and _sweep(store)
    w.drain()
    assert w.status() == "done" and [name for name, _ in w.calls] == ["work"]
    assert len(_events(w.engine, w.run_id, "run.stopped")) == 1


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("answer", REFUSALS)
def test_a_refused_video_is_never_published(world, store, one_database, monkeypatch, answer, held) -> None:
    w = world(REVIEW, _operation("two", operation="publish_video"))
    assert w.status() == "waiting"
    _busy_once(monkeypatch, "_end_if_decided")
    with pytest.raises(sqlite3.OperationalError):
        w.engine.continue_run(w.run_id, value=answer)
    assert w.status() == "running"
    if held:
        w.engine.hold_run(w.run_id, reason="wait")
        assert _sweep(store, 90_000) == [] and w.status() == "running"
        w.engine.release_run(w.run_id)
    else:
        assert _sweep(store)
    w.drain()
    assert w.status() == "rejected" and w.calls == []


def test_an_approved_video_is_published_after_a_restart_in_between(world, store, one_database, monkeypatch) -> None:
    w = world(REVIEW, _operation("two", operation="publish_video"))
    w.answers["publish_video"] = [{"ok": True}]
    _busy_once(monkeypatch, "_end_if_decided")
    with pytest.raises(sqlite3.OperationalError):
        w.engine.continue_run(w.run_id, value={"approved": True})
    assert _sweep(store)
    w.drain()
    assert w.status() == "done" and len(w.calls) == 1


def test_a_run_that_was_created_but_never_began_begins(store, schedules, one_database, monkeypatch) -> None:
    engine = _line(store, _operation())
    _busy_once(monkeypatch, "_advance")
    with pytest.raises(sqlite3.OperationalError):
        _start(engine)
    assert not schedules and _sweep(store, 60) == [] and _sweep(store)
    assert len(schedules) == 1 and _sweep(store, 200) == []


def test_a_held_run_between_two_stages_waits_for_its_release(world, store, one_database) -> None:
    w = world(_operation(), _operation("two"))
    w.answers["work"] = [{"ok": True}, {"ok": True}]
    w.engine.hold_run(w.run_id, reason="wait")
    w.drain()
    assert _stage(w.engine, w.run_id)["status"] == "done" and _sweep(store, 90_000) == [] and len(w.calls) == 1


def test_an_attempt_without_an_outcome_is_repeated_under_its_own_key(world) -> None:
    w = world(_async(auto_retry=6))
    w.answers = {"submit": [_done("ej_1"), PlatformOperationError(OVER_BUDGET), _done("ej_2")],
                 "status": [_dead("ej_1"), {"status": "succeeded"}]}
    for _ in range(3):
        w.drain()
        w.due()
    first, second, third = [payload["idempotency_key"] for name, payload in w.calls if name == "submit"]
    assert first != second == third and w.status() == "done"


def test_new_inputs_forget_the_last_attempt_and_the_used_tries() -> None:
    context = {"_auto_retries": {"a": 2, "b": 1}, "_attempt_tags": {"a": "x", "b": "y"}}
    line_engine._tries_from_now(context, ["a"], new_inputs=True)
    assert context["_auto_retries"] == {"b": 1} and context["_attempt_tags"] == {"b": "y"}
