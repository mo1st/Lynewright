"""Paced and bounded async waits, supervised human decisions, and retry of non-operation stages."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from app.config import get_settings
from app.services import choice_channel, line_engine, review_media, run_diagnostics
from app.services.interaction_channels import SendResult
from app.services.line_engine import ProductionLineEngine, handle_runner_update, validate_definition
from app.services.line_runner import ContractStepRunStore, poll_delay
from app.services.platform_services import PlatformConflictError, PlatformStore, PlatformValidationError

TENANT = "ten_waits"
PROJECT = "waits-project"
OPERATIONS = {
    ("demo", "submit"): {"schema": {"type": "object"}},
    ("demo", "status"): {"schema": {"type": "object"}},
}


def _async_stage(**options: Any) -> dict[str, Any]:
    return {
        "id": "render", "kind": "async_operation", "contract": "demo", "operation": "submit",
        "args_template": {}, "status_operation": {"contract": "demo", "operation": "status"},
        "async_ref_path": "job_id", **options,
    }


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "waits.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    yield PlatformStore(connect)
    for connection in opened:
        connection.close()


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run status notifications, recorded instead of sent."""
    seen: list[str] = []
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change",
                        lambda _self, _run_id, status: seen.append(status))
    return seen


@pytest.fixture
def schedules(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every operation the engine queues, recorded instead of run."""
    calls: list[dict[str, Any]] = []

    def schedule(self: ProductionLineEngine, run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        phase = str(kwargs.get("phase") or "start")
        calls.append({"phase": phase, "payload": kwargs.get("payload"),
                      "delay": float(kwargs.get("delay_seconds") or 0)})
        self._stage_update(run_id, str(stage["id"]), status="running", runner_key=f"rk-{phase}",
                           runner_phase=phase, runner_payload=kwargs.get("payload") or {},
                           increment=phase == "start")
        self._set_run(run_id, status="running", current_stage=str(stage["id"]))
        return {"run_key": f"rk-{phase}", "status": "queued"}

    monkeypatch.setattr(ProductionLineEngine, "_schedule_stage", schedule)
    return calls


def _line(store: PlatformStore, stages: list[dict[str, Any]], **definition: Any) -> ProductionLineEngine:
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)
    engine.db.put_line("waits-line", name="Waits", project_id=PROJECT, definition={"stages": stages, **definition},
                       enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    return engine


def _update(store: PlatformStore, run_id: str, *, phase: str, status: str = "succeeded",
            result: dict[str, Any] | None = None, error: str = "", run_key: str = "") -> None:
    handle_runner_update({
        "tenant_id": TENANT, "run_key": run_key or f"rk-{phase}", "status": status, "result": result or {},
        "error": error, "metadata": {"line_run_id": run_id, "stage_id": "render", "phase": phase},
    }, store=store)


def _context(engine: ProductionLineEngine, run_id: str) -> dict[str, Any]:
    return engine.get_run(run_id)["context"]


def _shift_poll_start(engine: ProductionLineEngine, run_id: str, seconds: float) -> None:
    context = _context(engine, run_id)
    context["_poll_started_at"]["render"] -= seconds
    engine._set_run(run_id, context=context)


# ----------------------------------------------------------------- A: pacing

def test_poll_delay_starts_small_and_grows_to_its_ceiling() -> None:
    pacing = [2.0, 30.0, 1.5]
    assert poll_delay(pacing, 0) == 0.0  # the first check right after submitting is immediate
    assert [poll_delay(pacing, n) for n in (1, 2, 3)] == [2.0, 3.0, 4.5]
    assert poll_delay(pacing, 50) == 30.0 and poll_delay(pacing, 100_000) == 30.0
    assert poll_delay([0, 30, 2], 5) == 0.0 and poll_delay(None, 3) == 0.0


def test_a_delayed_step_is_not_claimable_until_its_time(store: PlatformStore) -> None:
    queue = ContractStepRunStore(store, tenant_id=TENANT)
    queue.schedule(contract="demo", operation="status", payload={}, run_key="later", project_id=PROJECT,
                   actor=None, notify_failure=False, delay_seconds=30)
    assert queue.claim_next(worker_id="w") is None
    with queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET available_at=available_at-31")
    assert queue.claim_next(worker_id="w")["run_key"] == "later"


def _available_in(queue: ContractStepRunStore, run_key: str) -> float:
    with queue._connection() as db:
        return float(db.execute("SELECT available_at FROM contract_step_runs WHERE run_key=?",
                                (run_key,)).fetchone()[0]) - time.time()


def test_a_status_check_asked_again_by_the_queue_is_paced(store: PlatformStore, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_LINE_POLL_INTERVAL_MULTIPLIER", "2")
    queue = ContractStepRunStore(store, tenant_id=TENANT)
    queue.schedule(contract="demo", operation="status", payload={}, run_key="poll", project_id=PROJECT, actor=None,
                   notify_failure=False, metadata={"phase": "poll", "poll_pacing": {"poll_interval_seconds": 20.0,
                                                               "poll_interval_max_seconds": 60.0}})
    updated = queue.complete_step(queue.claim_next(worker_id="w"), worker_id="w", result={"status": "running"})
    assert updated["status"] == "queued" and 15 < _available_in(queue, "poll") <= 20
    with queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET available_at=0")
    queue.complete_step(queue.claim_next(worker_id="w"), worker_id="w", result={"status": "running"})
    assert 35 < _available_in(queue, "poll") <= 40  # the second wait is longer
    with queue._connection() as db, db:
        db.execute("UPDATE contract_step_runs SET available_at=0")
    queue.complete_step(queue.claim_next(worker_id="w"), worker_id="w",
                        result={"status": "running", "requeue_after_seconds": 5})
    assert _available_in(queue, "poll") <= 5  # the operation's own hint wins

    queue.schedule(contract="demo", operation="step", payload={}, run_key="stepped", project_id=PROJECT, actor=None,
                   notify_failure=False, metadata={"phase": "start"})
    queue.complete_step(queue.claim_next(worker_id="w"), worker_id="w", result={"status": "running"})
    assert _available_in(queue, "stepped") <= 0  # a stepped operation still continues at once


def test_each_next_poll_waits_longer_and_a_stage_can_set_its_own_pace(store, schedules, notices) -> None:
    engine = _line(store, [_async_stage()])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", result={"job_id": "j1"})
    assert schedules[-1] == {"phase": "poll", "payload": {"ref": "j1"}, "delay": 0.0}
    assert _context(engine, run["id"])["_poll_started_at"]["render"] <= time.time()
    settings = get_settings()
    for count in (1, 2, 3):
        _update(store, run["id"], phase="poll" if count == 1 else f"poll-{count - 1}", result={"status": "running"})
        expected = settings.line_poll_interval_seconds * settings.line_poll_interval_multiplier ** (count - 1)
        assert schedules[-1]["phase"] == f"poll-{count}" and schedules[-1]["delay"] == pytest.approx(expected)
    for _ in range(40):
        _update(store, run["id"], phase=schedules[-1]["phase"], result={"status": "running"})
    assert schedules[-1]["delay"] == settings.line_poll_interval_max_seconds
    _update(store, run["id"], phase=schedules[-1]["phase"], result={"status": "done"})
    assert engine.get_run(run["id"])["status"] == "done"


def test_stage_poll_interval_overrides_the_setting(store, schedules, notices, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_LINE_POLL_INTERVAL_MULTIPLIER", "3")
    engine = _line(store, [_async_stage(poll_interval_seconds=7, poll_interval_max_seconds=10)])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", result={"job_id": "j1"})
    _update(store, run["id"], phase="poll", result={"status": "processing"})
    assert schedules[-1]["delay"] == 7.0
    _update(store, run["id"], phase="poll-1", result={"status": "processing"})
    assert schedules[-1]["delay"] == 10.0  # 7 * 3, held at the stage's own ceiling


def test_only_a_stages_own_pace_travels_with_a_status_check(store, monkeypatch) -> None:
    """Step metadata is compared when a step is resumed, so settings must never leak into it."""
    from app.services import line_runner

    assert line_engine._poll_overrides(_async_stage()) == {}
    assert line_engine._poll_overrides(_async_stage(poll_interval_seconds=4, max_wait_seconds=9)) == {
        "poll_interval_seconds": 4.0}
    monkeypatch.setenv("LYNEWRIGHT_LINE_POLL_INTERVAL_SECONDS", "11")
    monkeypatch.setenv("LYNEWRIGHT_LINE_POLL_INTERVAL_MAX_SECONDS", "13")
    assert line_runner.poll_pacing(None)[:2] == [11.0, 13.0]
    assert line_runner.poll_pacing({"poll_interval_seconds": 4.0})[:2] == [4.0, 13.0]
    assert line_runner.poll_pacing({"poll_interval_seconds": 20.0})[:2] == [20.0, 20.0]  # never above its own start


# ----------------------------------------------------------------- A: wait limit

def test_a_job_still_running_past_max_wait_fails_the_stage_once_and_retry_resumes(store, schedules, notices) -> None:
    engine = _line(store, [_async_stage(max_wait_seconds=100, timeout_seconds=150)])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", result={"job_id": "j1"})
    _update(store, run["id"], phase="poll", result={"status": "running"})
    assert engine.get_run(run["id"])["status"] == "running"  # timeout_seconds (150) is not the wait limit

    _shift_poll_start(engine, run["id"], 101)
    queued = len(schedules)
    _update(store, run["id"], phase="poll-1", result={"status": "running"})
    after = engine.get_run(run["id"])
    assert after["status"] == "failed" and len(schedules) == queued  # failed, not polled again
    error = after["stages"][0]["error"]
    assert "still running after" in error and "Retry resumes checking it" in error
    from app.services.run_failure_channel import is_technical_failure

    assert is_technical_failure(error)  # so a content re-run is never started for it
    assert not any(e["type"] == "stage.auto_retry" for e in after["timeline"])
    assert notices[-1] == "failed"

    before_retry = time.time()
    engine.retry_stage(run["id"], "render")
    assert schedules[-1]["phase"] == "poll-2" and schedules[-1]["payload"] == {"ref": "j1"}
    assert _context(engine, run["id"])["_poll_started_at"]["render"] >= before_retry  # the clock restarted
    _update(store, run["id"], phase="poll-2", result={"status": "running"})
    assert engine.get_run(run["id"])["status"] == "running" and schedules[-1]["phase"] == "poll-3"
    _update(store, run["id"], phase="poll-3", result={"status": "done"})
    assert engine.get_run(run["id"])["status"] == "done"


def test_max_wait_zero_means_no_limit_and_the_setting_is_the_default(store, schedules, notices, monkeypatch) -> None:
    engine = _line(store, [_async_stage(max_wait_seconds=0)])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", result={"job_id": "j1"})
    _shift_poll_start(engine, run["id"], 10 * 24 * 3600)
    _update(store, run["id"], phase="poll", result={"status": "running"})
    assert engine.get_run(run["id"])["status"] == "running"

    assert line_engine._max_wait_seconds({}) == get_settings().line_async_max_wait_seconds > 3600
    monkeypatch.setenv("LYNEWRIGHT_LINE_ASYNC_MAX_WAIT_SECONDS", "45")
    assert line_engine._max_wait_seconds({}) == 45.0 and line_engine._max_wait_seconds({"max_wait_seconds": 9}) == 9.0


def test_an_automatic_retry_of_a_failed_check_keeps_the_wait_clock(store, schedules, notices) -> None:
    engine = _line(store, [_async_stage(max_wait_seconds=100)])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", result={"job_id": "j1"})
    _shift_poll_start(engine, run["id"], 60)
    started = _context(engine, run["id"])["_poll_started_at"]["render"]
    _update(store, run["id"], phase="poll", status="failed", error="Executor service returned HTTP 502")
    after = engine.get_run(run["id"])
    assert any(e["type"] == "stage.auto_retry" for e in after["timeline"]) and after["status"] == "running"
    assert schedules[-1]["phase"] == "poll-1"
    assert _context(engine, run["id"])["_poll_started_at"]["render"] == started
    _shift_poll_start(engine, run["id"], 50)
    _update(store, run["id"], phase="poll-1", result={"status": "running"})
    assert engine.get_run(run["id"])["status"] == "failed"  # 110 s in total: no endless retry loop


def test_a_check_repeated_by_the_queue_itself_also_meets_the_wait_limit(store, schedules, notices) -> None:
    engine = _line(store, [_async_stage(max_wait_seconds=100)])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", result={"job_id": "j1"})
    queue = ContractStepRunStore(store, tenant_id=TENANT)
    queue.schedule(contract="demo", operation="status", payload={}, run_key="rk-live", project_id=PROJECT,
                   actor=None, notify_failure=False)
    _update(store, run["id"], phase="poll", status="queued", result={"status": "running"}, run_key="rk-live")
    assert engine.get_run(run["id"])["status"] == "running"
    _shift_poll_start(engine, run["id"], 101)
    _update(store, run["id"], phase="poll", status="queued", result={"status": "running"}, run_key="rk-live")
    assert engine.get_run(run["id"])["status"] == "failed"
    assert queue.get("rk-live")["status"] == "cancelled"  # nothing keeps asking behind the failure


def test_a_for_each_item_is_paced_and_fails_alone_past_max_wait(store, monkeypatch, notices) -> None:
    operations = {
        ("demo", "start"): {"schema": {"type": "object"},
                            "async": {"status_contract": "demo", "status_operation": "status",
                                      "status_argument": "job_id"}},
        ("demo", "status"): {"schema": {"type": "object"}},
    }
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)
    engine.db.put_line("items", name="Items", project_id=PROJECT, definition={"stages": [{
        "id": "batch", "kind": "for_each", "items": "{{run.vars.values}}", "operation": "demo.start",
        "input": {"value": "{{item.value}}"}, "status_operation": {"contract": "demo", "operation": "status"},
        "status_args_template": {"job_id": "{{stages.batch.output.job_id}}"},
        "max_wait_seconds": 50, "poll_interval_seconds": 9,
    }]}, enabled=True, actor_id="test", operation_directory=operations, create_only=True)
    calls: list[dict[str, Any]] = []

    def schedule(run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        index, phase = int(kwargs["item_index"]), str(kwargs.get("phase") or "start")
        calls.append({"index": index, "phase": phase, "delay": float(kwargs.get("delay_seconds") or 0)})
        engine._stage_item_update(run_id, "batch", index, status="running", keep_output=True,
                                  runner_key=f"rk-{index}-{phase}", runner_phase=phase,
                                  runner_payload=kwargs.get("payload") or {})
        return {"run_key": f"rk-{index}-{phase}", "status": "queued"}

    monkeypatch.setattr(engine, "_schedule_stage", schedule)
    run = engine.start("items", variables={"values": [{"value": "a"}, {"value": "b"}]}, project_id=PROJECT)

    def item_update(index: int, phase: str, result: dict[str, Any]) -> None:
        engine._handle_for_each_update(run["id"], engine._stage(run["id"], "batch"), {
            "status": "succeeded", "result": result, "metadata": {"item_index": index, "phase": phase}})

    item_update(0, "start", {"job_id": "job-0"})
    item_update(0, "poll", {"status": "running"})
    assert calls[-1] == {"index": 0, "phase": "poll-1", "delay": 9.0}
    with engine.db._connection() as db, db:
        db.execute("UPDATE line_stage_items SET started_at=started_at-51 WHERE item_index=0")
    item_update(0, "poll-1", {"status": "running"})
    rows = engine._stage_item_rows(run["id"], "batch")
    assert rows[0]["status"] == "failed" and "still running after" in rows[0]["error"]
    assert calls[-1] == {"index": 1, "phase": "start", "delay": 0.0}  # the next item still runs
    item_update(1, "start", {"job_id": "job-1"})
    item_update(1, "poll", {"status": "done"})
    assert engine.get_run(run["id"])["status"] == "done_with_errors"


def test_wait_fields_are_optional_numbers_and_unknown_fields_are_still_refused() -> None:
    validate_definition({"stages": [_async_stage()]}, operation_directory=OPERATIONS)  # an existing line is unchanged
    validate_definition({"stages": [_async_stage(max_wait_seconds=7200, poll_interval_seconds=1.5,
                                                 poll_interval_max_seconds=20)]}, operation_directory=OPERATIONS)
    validate_definition({"stages": [{"id": "pick", "kind": "gate:choice", "options_template": ["a"],
                                     "remind_after_seconds": 600, "expires_after_seconds": 0}]},
                        operation_directory=OPERATIONS)
    for bad in ({"max_wait_seconds": -1}, {"poll_interval_seconds": "2"}, {"max_wait_seconds": True},
                {"remind_after_seconds": 5}, {"poll_wait": 3}):
        with pytest.raises(PlatformValidationError):
            validate_definition({"stages": [_async_stage(**bad)]}, operation_directory=OPERATIONS)
    with pytest.raises(PlatformValidationError):
        validate_definition({"stages": [{"id": "ok", "kind": "gate:review", "items_template": [],
                                         "expires_after_seconds": -5}]}, operation_directory=OPERATIONS)


# ----------------------------------------------------------------- B: decisions that wait

class _Chat:
    """Stand-in for the chat channel: remembers requests, reminders and closed prompts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, delivered: str = "open") -> None:
        self.delivered = delivered
        self.sessions: list[dict[str, Any]] = []
        self.reminders: list[tuple[str, str]] = []
        monkeypatch.setattr(choice_channel, "request_choice", self.request)
        monkeypatch.setattr(choice_channel, "latest_session", self.latest)
        monkeypatch.setattr(choice_channel, "supersede_live", self.supersede)
        monkeypatch.setattr(choice_channel, "send_reminder", self.remind)
        monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_k: True)
        monkeypatch.setattr(review_media, "attach_review_media", lambda items, **_k: items)

    def request(self, **kwargs: Any) -> dict[str, Any]:
        session = {"id": f"chc_{len(self.sessions)}", "status": self.delivered, "set_key": kwargs["set_key"],
                   "detail": "" if self.delivered == "open" else "No linked Telegram chat for this project.",
                   "options": kwargs["options"]}
        self.sessions.append(session)
        return {"session_id": session["id"], "status": "sending"}

    def latest(self, *, tenant_id: str, project_id: str, set_key: str) -> dict[str, Any] | None:
        found = [s for s in self.sessions if s["set_key"] == set_key]
        return {**found[-1], "live": found[-1]["status"] in {"sending", "delivering", "open"}} if found else None

    def supersede(self, *, tenant_id: str, project_id: str, set_key: str) -> int:
        live = [s for s in self.sessions if s["set_key"] == set_key and s["status"] in {"sending", "delivering", "open"}]
        for session in live:
            session["status"] = "superseded"
        return len(live)

    async def remind(self, session_id: str, *, text: str) -> dict[str, Any]:
        self.reminders.append((session_id, text))
        return {"status": "sent"}

    def wait_for_reminders(self, count: int) -> None:
        deadline = time.monotonic() + 2
        while len(self.reminders) < count and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(self.reminders) == count


def _review_gate(store: PlatformStore, **options: Any) -> ProductionLineEngine:
    return _line(store, [{"id": "approve", "kind": "gate:review", "label": "Final check",
                          "items_template": [{"id": "a", "title": "Draft"}], **options}], review_by="telegram")


HOUR = 3600.0


def test_an_open_decision_is_reminded_once_without_a_second_request(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch)
    engine = _review_gate(store)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    assert run["status"] == "waiting" and len(chat.sessions) == 1
    now = time.time()
    remind_after = get_settings().line_gate_remind_after_seconds
    assert remind_after == 6 * HOUR and get_settings().line_gate_remind_limit == 1
    assert engine.supervise_gate(run["id"], "approve", now=now + remind_after - 60) is None
    assert engine.supervise_gate(run["id"], "approve", now=now + remind_after + 60) == {"action": "reminded", "number": 1}
    chat.wait_for_reminders(1)
    session_id, text = chat.reminders[0]
    assert session_id == "chc_0" and "Waits" in text and "Final check" in text and "6 h" in text
    assert engine.supervise_gate(run["id"], "approve", now=now + 10 * remind_after) is None  # once by default
    assert len(chat.sessions) == 1 and engine.get_run(run["id"])["status"] == "waiting"  # never expires by default
    approved = engine.continue_run(run["id"], value={"choice": {"approved": True}}, decision_source="telegram")
    assert approved["status"] == "done"


def test_a_gate_sets_its_own_reminder_time_and_the_limit_is_a_setting(store, notices, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_LINE_GATE_REMIND_LIMIT", "2")
    chat = _Chat(monkeypatch)
    engine = _review_gate(store, remind_after_seconds=600)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    now = time.time()
    assert engine.supervise_gate(run["id"], "approve", now=now + 601)["number"] == 1
    with store.connection() as db:  # pin the reminder to the simulated clock; later passes count from it
        db.execute("UPDATE line_run_events SET created_at=? WHERE event_type='gate.reminder_sent'", (now + 601,))
        db.commit()
    assert engine.supervise_gate(run["id"], "approve", now=now + 700) is None  # counted from the last reminder
    assert engine.supervise_gate(run["id"], "approve", now=now + 1202)["number"] == 2
    assert engine.supervise_gate(run["id"], "approve", now=now + 9999) is None
    chat.wait_for_reminders(2)

    quiet = _Chat(monkeypatch)
    with store.connection() as db:
        db.execute("UPDATE production_lines SET definition_json=REPLACE(definition_json,'600','0')")
        db.commit()
    second = engine.start("waits-line", variables={}, project_id=PROJECT)
    assert engine.supervise_gate(second["id"], "approve", now=time.time() + 30 * 24 * HOUR) is None  # 0 = no reminder
    assert quiet.reminders == []


def test_a_dashboard_decision_is_reminded_through_the_notification_path(store, notices, monkeypatch) -> None:
    from app.services import notification_gateway

    sent: list[dict[str, Any]] = []

    async def send_notification(**kwargs: Any) -> None:
        sent.append(kwargs)

    monkeypatch.setattr(notification_gateway, "send_notification", send_notification)
    monkeypatch.setattr(review_media, "attach_review_media", lambda items, **_k: items)
    engine = _line(store, [{"id": "approve", "kind": "gate:review", "items_template": [{"id": "a"}],
                            "remind_after_seconds": 60}])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    assert engine.supervise_gate(run["id"], "approve", now=time.time() + 61)["action"] == "reminded"
    deadline = time.monotonic() + 2
    while not sent and time.monotonic() < deadline:
        time.sleep(0.005)
    assert sent[0]["event_class"] == "review_waiting" and sent[0]["project_id"] == PROJECT
    assert "still waiting" in sent[0]["body"] and sent[0]["dedupe_key"].endswith(":1")


def test_a_gate_with_expires_after_fails_visibly_and_retry_asks_again(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch)
    engine = _review_gate(store, expires_after_seconds=2 * HOUR, remind_after_seconds=0)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    now = time.time()
    assert engine.supervise_gate(run["id"], "approve", now=now + 2 * HOUR - 5) is None
    assert engine.supervise_gate(run["id"], "approve", now=now + 2 * HOUR + 5) == {"action": "expired"}
    after = engine.get_run(run["id"])
    assert after["status"] == "failed" and notices[-1] == "failed"
    assert "No decision was made within 2 h" in after["stages"][0]["error"]
    assert chat.sessions[0]["status"] == "superseded"  # the old buttons no longer decide anything
    with pytest.raises(PlatformConflictError):
        engine.continue_run(run["id"], value={"choice": {"approved": True}}, decision_source="telegram")

    retried = engine.retry_stage(run["id"], "approve")  # used to raise KeyError('contract')
    assert retried["status"] == "waiting" and len(chat.sessions) == 2 and chat.sessions[1]["status"] == "open"
    assert engine.supervise_gate(run["id"], "approve", now=time.time() + 60) is None  # the wait counts from the retry
    done = engine.continue_run(run["id"], value={"choice": {"approved": True}}, decision_source="telegram")
    assert done["status"] == "done"


def test_a_decision_made_first_wins_over_expiry(store, notices, monkeypatch) -> None:
    _Chat(monkeypatch)
    engine = _review_gate(store, expires_after_seconds=60)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    engine.continue_run(run["id"], value={"choice": {"approved": True}}, decision_source="telegram")
    assert engine.fail_waiting_gate(run["id"], "approve", "late") is False
    assert engine.get_run(run["id"])["status"] == "done"


def test_an_undelivered_request_is_sent_again_with_backoff_then_fails_the_gate(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch, delivered="no_chat")
    engine = _review_gate(store)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    settings = get_settings()
    grace, limit = settings.line_gate_delivery_grace_seconds, settings.line_gate_delivery_retry_limit
    now = time.time()
    assert engine.supervise_gate(run["id"], "approve", now=now + grace - 5) is None  # still inside the grace time
    clock = now + grace + 1
    for attempt in range(1, limit + 1):
        assert engine.supervise_gate(run["id"], "approve", now=clock) == {"action": "redelivered", "attempt": attempt}
        assert len(chat.sessions) == attempt + 1
        with store.connection() as db:  # pin the attempt's time to the simulated clock
            db.execute("UPDATE line_run_events SET created_at=? WHERE id=(SELECT MAX(id) FROM line_run_events "
                       "WHERE event_type='gate.delivery_retried')", (clock,))
            db.commit()
        backoff = min(settings.line_gate_delivery_retry_max_seconds,
                      settings.line_gate_delivery_retry_initial_seconds
                      * settings.line_gate_delivery_retry_multiplier ** (attempt - 1))
        assert engine.supervise_gate(run["id"], "approve", now=clock + backoff - 2) is None or attempt == limit
        clock += backoff + 1
    assert engine.get_run(run["id"])["status"] == "failed"
    error = engine.get_run(run["id"])["stages"][0]["error"]
    assert "could not be delivered" in error and "No linked Telegram chat" in error and f"{limit} time(s)" in error
    assert notices[-1] == "failed"

    chat.delivered = "open"  # the chat link is repaired
    assert engine.retry_stage(run["id"], "approve")["status"] == "waiting"
    assert chat.sessions[-1]["status"] == "open"
    assert engine.supervise_gate(run["id"], "approve", now=time.time() + grace + 1) is None


def test_a_request_delivered_on_a_later_attempt_stops_the_retries(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch, delivered="send_failed")
    engine = _review_gate(store)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    chat.delivered = "open"
    later = time.time() + get_settings().line_gate_delivery_grace_seconds + 1
    assert engine.supervise_gate(run["id"], "approve", now=later)["action"] == "redelivered"
    assert engine.supervise_gate(run["id"], "approve", now=later + 5000) is None
    assert len(chat.sessions) == 2 and engine.get_run(run["id"])["status"] == "waiting"


def test_undelivered_gates_keep_waiting_when_the_setting_says_so(store, notices, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_LINE_GATE_FAIL_WHEN_UNDELIVERED", "false")
    monkeypatch.setenv("LYNEWRIGHT_LINE_GATE_DELIVERY_RETRY_LIMIT", "0")
    _Chat(monkeypatch, delivered="no_chat")
    engine = _line(store, [{"id": "pick", "kind": "gate:choice", "options_template": [{"label": "One"}]}])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    assert engine.supervise_gate(run["id"], "pick", now=time.time() + 9999) is None
    assert engine.continue_run(run["id"], value={"choice": {"label": "One"}})["status"] == "done"


def test_a_choice_in_a_project_without_a_chat_keeps_waiting_for_the_dashboard(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch, delivered="no_chat")
    engine = _line(store, [{"id": "pick", "kind": "gate:choice", "options_template": [{"label": "One"}]}])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    sent = len(chat.sessions)
    grace = get_settings().line_gate_delivery_grace_seconds
    assert engine.supervise_gate(run["id"], "pick", now=time.time() + grace + 60) is None
    assert len(chat.sessions) == sent and engine.get_run(run["id"])["status"] == "waiting"
    assert engine.continue_run(run["id"], value={"choice": {"label": "One"}})["status"] == "done"


def test_the_sweep_recovers_a_waiting_gate_that_has_no_request_at_all(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch)
    engine = _line(store, [{"id": "pick", "kind": "gate:choice", "options_template": [{"label": "One"}]}])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    chat.sessions.clear()  # the request was never stored (the process stopped right after the gate opened)
    grace = get_settings().line_gate_delivery_grace_seconds
    assert run_diagnostics.sweep_waiting_gates(store=store, now=time.time() + grace - 5) == []
    handled = run_diagnostics.sweep_waiting_gates(store=store, now=time.time() + grace + 5)
    assert [(h["run_id"], h["stage_id"], h["action"]) for h in handled] == [(run["id"], "pick", "redelivered")]
    assert len(chat.sessions) == 1 and chat.sessions[0]["set_key"] == f"production-line:{run['id']}:pick"


def test_the_gate_sweep_survives_a_row_it_cannot_supervise(store, notices, monkeypatch) -> None:
    _Chat(monkeypatch)
    engine = _review_gate(store, expires_after_seconds=60)
    first = engine.start("waits-line", variables={}, project_id=PROJECT)
    second = engine.start("waits-line", variables={}, project_id=PROJECT)
    real = ProductionLineEngine.supervise_gate

    def supervise(self: ProductionLineEngine, run_id: str, stage_id: str, **kwargs: Any) -> Any:
        if run_id == first["id"]:
            raise RuntimeError("unreadable run")
        return real(self, run_id, stage_id, **kwargs)

    monkeypatch.setattr(ProductionLineEngine, "supervise_gate", supervise)
    handled = run_diagnostics.sweep_waiting_gates(store=store, now=time.time() + 120)
    assert [h["run_id"] for h in handled] == [second["id"]]
    assert engine.get_run(first["id"])["status"] == "waiting" and engine.get_run(second["id"])["status"] == "failed"


def test_an_operation_stage_waiting_for_input_is_not_treated_as_a_gate(store, schedules, notices) -> None:
    engine = _line(store, [_async_stage()])
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    _update(store, run["id"], phase="start", status="waiting", result={"waiting": {"kind": "review"}})
    assert engine.get_run(run["id"])["status"] == "waiting"
    assert run_diagnostics.sweep_waiting_gates(store=store, now=time.time() + 30 * 24 * HOUR) == []
    assert engine.get_run(run["id"])["status"] == "waiting"


# ------------------------------------------------- the chat channel's own helpers

@pytest.fixture
def channel_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(tmp_path / "choices.sqlite3")
        db.row_factory = sqlite3.Row
        db.executescript(choice_channel._SCHEMA_SQL)
        return db

    monkeypatch.setattr(choice_channel, "_db", connect)
    return connect


def _request(set_key: str = "gate") -> str:
    return choice_channel.request_choice(
        tenant_id="t", project_id="p", set_key=set_key, title="Line", text="Pick",
        options=[{"key": 1, "label": "One"}], submit={"contract": "c", "operation": "o"}, background=False,
    )["session_id"]


def test_latest_session_reports_delivery_state_and_supersede_live_closes_it(channel_db, monkeypatch) -> None:
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_a: None)
    assert choice_channel.latest_session(tenant_id="t", project_id="p", set_key="gate") is None
    first = _request()
    latest = choice_channel.latest_session(tenant_id="t", project_id="p", set_key="gate")
    assert latest["id"] == first and latest["status"] == "no_chat" and latest["live"] is False
    assert "No linked Telegram chat" in latest["detail"]

    async def stay_sending(_session_id: str) -> dict[str, Any]:
        return {"status": "sending"}

    monkeypatch.setattr(choice_channel, "send_session", stay_sending)
    second = _request()  # the dead request does not block a new one
    latest = choice_channel.latest_session(tenant_id="t", project_id="p", set_key="gate")
    assert latest["id"] == second != first and latest["live"] is True
    assert choice_channel.supersede_live(tenant_id="t", project_id="p", set_key="other") == 0
    assert choice_channel.supersede_live(tenant_id="t", project_id="p", set_key="gate") == 1
    assert choice_channel.latest_session(tenant_id="t", project_id="p", set_key="gate")["status"] == "superseded"


def test_a_reminder_is_a_plain_message_that_leaves_the_open_request_alone(channel_db, monkeypatch) -> None:
    import asyncio

    from app.services import interaction_channels

    sent: list[Any] = []

    class _Adapter:
        async def send_message(self, *, connection: Any, chat_ref: str, message: Any) -> SendResult:
            sent.append((chat_ref, message))
            return SendResult(ok=True, external_message_id=f"m{len(sent)}")

    class _Registry:
        def get(self, _name: str) -> _Adapter:
            return _Adapter()

    monkeypatch.setattr(interaction_channels, "default_registry", lambda: _Registry())
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_a: ({"id": "conn"}, "chat-1"))
    session_id = _request()
    before = choice_channel.get_session(session_id)
    assert before["status"] == "open" and before["message_id"] == "m1"

    outcome = asyncio.run(choice_channel.send_reminder(session_id, text="Reminder: still waiting."))
    assert outcome["status"] == "sent"
    chat_ref, message = sent[-1]
    assert chat_ref == "chat-1" and message.text == "Reminder: still waiting." and message.buttons == ()
    after = choice_channel.get_session(session_id)
    assert (after["status"], after["message_id"]) == ("open", "m1")  # same single decision, same message
    with channel_db() as db:
        assert db.execute("SELECT COUNT(*) FROM choice_sessions").fetchone()[0] == 1

    choice_channel.supersede(session_id)
    assert asyncio.run(choice_channel.send_reminder(session_id, text="x"))["status"] == "not_open"
    assert len(sent) == 2


# ----------------------------------------------------------------- D: retry of non-operation stages

def test_retry_of_a_failed_data_stage_enters_it_again(store, notices) -> None:
    engine = _line(store, [{"id": "rows", "kind": "map", "items": "{{run.vars.rows}}",
                            "fields": {"name": "{{item.name}}"}}])
    run = engine.start("waits-line", variables={"rows": "not a list"}, project_id=PROJECT)
    assert run["status"] == "failed"
    again = engine.retry_stage(run["id"], "rows")  # used to raise KeyError('contract') with the run left 'running'
    assert again["status"] == "failed" and "must resolve to a list" in again["stages"][0]["error"]

    context = again["context"]
    context["vars"]["rows"] = [{"name": "kept"}]
    engine._set_run(run["id"], context=context)
    fixed = engine.retry_stage(run["id"], "rows")
    assert fixed["status"] == "done" and fixed["stages"][0]["output"]["items"] == [{"name": "kept"}]
    assert [e["detail"] for e in fixed["timeline"] if e["type"] == "stage.retry_requested"][-1]["phase"] == "enter"


def test_retry_still_refuses_a_stage_that_did_not_fail(store, notices, monkeypatch) -> None:
    _Chat(monkeypatch)
    engine = _review_gate(store)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    with pytest.raises(PlatformConflictError, match="Only a failed stage"):
        engine.retry_stage(run["id"], "approve")
    assert engine.get_run(run["id"])["status"] == "waiting"
    with pytest.raises(PlatformConflictError):
        engine.retry_stage(run["id"], "approve", new_attempt=True)


# ------------------------------------------- continue a stopped run from a stage

def _two_revisions(store: PlatformStore, *, second_shape: dict[str, Any] | None = None) -> ProductionLineEngine:
    shape = {"id": "shape", "kind": "map", "items": "{{run.vars.values}}", "fields": {"value": "{{item.value}}"}}
    engine = _line(store, [shape, _async_stage(args_template={"check": "old"})])
    engine.db.put_line("waits-line-2", name="Waits 2", project_id=PROJECT, enabled=True, actor_id="test",
                       definition={"stages": [second_shape or shape, _async_stage(args_template={"check": "new"})]},
                       operation_directory=OPERATIONS, create_only=True)
    return engine


def test_a_stopped_run_continues_on_another_revision_from_its_unfinished_stage(
        store: PlatformStore, schedules: list[dict[str, Any]], notices: list[str]) -> None:
    engine = _two_revisions(store)
    first = engine.start("waits-line", variables={"values": [{"value": 1}, {"value": 2}], "key": "a"}, project_id=PROJECT)
    assert first["current_stage"] == "render" and len(schedules) == 1
    with pytest.raises(PlatformConflictError):  # still running: nothing to continue yet
        engine.start("waits-line-2", variables={}, project_id=PROJECT, continue_from={"run_id": first["id"]})
    engine.cancel(first["id"], actor_id="test")

    second = engine.start("waits-line-2", variables={"key": "b"}, project_id=PROJECT,
                          continue_from={"run_id": first["id"]})
    assert second["id"] != first["id"] and second["current_stage"] == "render"
    assert len(schedules) == 2  # only the unfinished stage was queued again, not the first one
    stages = {item["stage_id"]: item for item in second["stages"]}
    assert stages["shape"]["status"] == "done"
    assert stages["shape"]["output"] == {item["stage_id"]: item for item in first["stages"]}["shape"]["output"]
    context = _context(engine, second["id"])
    assert context["vars"] == {"values": [{"value": 1}, {"value": 2}], "key": "b"}
    assert context["stages"]["shape"] == _context(engine, first["id"])["stages"]["shape"]
    started = [event for event in second["timeline"] if event["type"] == "run.started"][0]
    assert started["detail"]["continued_from"] == {
        "run_id": first["id"], "line_id": "waits-line", "stage_id": "render", "carried_stages": 1}


def test_a_run_is_not_continued_over_an_earlier_stage_that_changed(
        store: PlatformStore, schedules: list[dict[str, Any]], notices: list[str]) -> None:
    engine = _two_revisions(store, second_shape={
        "id": "shape", "kind": "map", "items": "{{run.vars.values}}", "fields": {"other": "{{item.value}}"}})
    first = engine.start("waits-line", variables={"values": [{"value": 1}]}, project_id=PROJECT)
    engine.cancel(first["id"], actor_id="test")
    with pytest.raises(PlatformConflictError, match="shape"):
        engine.start("waits-line-2", variables={}, project_id=PROJECT, continue_from={"run_id": first["id"]})
    # Continuing from the changed stage itself runs it again on the new line.
    second = engine.start("waits-line-2", variables={}, project_id=PROJECT,
                          continue_from={"run_id": first["id"], "stage_id": "shape"})
    assert {item["stage_id"]: item for item in second["stages"]}["shape"]["output"]["items"] == [{"other": 1}]


# ------------------------------------------------------------- one last reminder before a request runs out

MINUTE = 60.0


def test_a_request_about_to_expire_is_reminded_once_and_still_expires_on_time(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch)
    monkeypatch.setattr(choice_channel, "get_session", lambda _id: {"submit": {"_about": "How paper is made"}})
    engine = _review_gate(store, expires_after_seconds=6 * HOUR)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    now = time.time()
    check = lambda seconds: engine.supervise_gate(run["id"], "approve", now=now + seconds)  # noqa: E731
    assert check(5 * HOUR - MINUTE) is None
    reminded = check(5 * HOUR + MINUTE)
    assert reminded["before_expiry"] and 58 * 60 <= reminded["seconds_left"] <= 59 * 60
    chat.wait_for_reminders(1)
    session_id, text = chat.reminders[0]
    assert session_id == "chc_0"
    assert text.splitlines()[0] == "⏰ Last reminder: Waits still waits for your answer at Final check."
    assert "About: How paper is made" in text and "Without an answer the run stops." in text
    assert "Time left: 5" in text and "Use the buttons on the earlier message." in text
    for later in (5 * HOUR + 2 * MINUTE, 5.5 * HOUR, 6 * HOUR - MINUTE):
        assert check(later) is None  # never a second one, also not the ordinary reminder
    waiting = engine.get_run(run["id"])
    assert waiting["status"] == "waiting" and len(chat.sessions) == 1  # nothing answered, nothing asked again
    assert check(6 * HOUR + 5) == {"action": "expired"}  # and nothing extended
    assert len(chat.reminders) == 1

    # Asking again after the expiry is a new request with its own reminder.
    engine.retry_stage(run["id"], "approve")
    again = time.time()
    assert engine.supervise_gate(run["id"], "approve", now=again + 5.5 * HOUR)["before_expiry"]


def test_the_last_reminder_comes_beside_the_ordinary_one(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch)
    engine = _review_gate(store, expires_after_seconds=6 * HOUR, remind_after_seconds=2 * HOUR)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    now = time.time()
    first = engine.supervise_gate(run["id"], "approve", now=now + 2 * HOUR + 5)
    assert first == {"action": "reminded", "number": 1}
    with store.connection() as db:
        db.execute("UPDATE line_run_events SET created_at=? WHERE event_type='gate.reminder_sent'", (now + 2 * HOUR,))
        db.commit()
    assert engine.supervise_gate(run["id"], "approve", now=now + 5.5 * HOUR)["before_expiry"]
    chat.wait_for_reminders(2)


@pytest.mark.parametrize(("minutes", "lead"), [("0", None), ("20", 20 * MINUTE), ("600", 3 * HOUR)])
def test_how_long_before_the_deadline_is_a_setting(store, notices, monkeypatch, minutes: str, lead: float | None) -> None:
    monkeypatch.setenv("LYNEWRIGHT_LINE_GATE_REMIND_BEFORE_EXPIRY_MINUTES", minutes)
    chat = _Chat(monkeypatch)
    engine = _review_gate(store, expires_after_seconds=6 * HOUR, remind_after_seconds=30 * HOUR)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    now = time.time()
    if lead is None:  # 0 = off
        assert engine.supervise_gate(run["id"], "approve", now=now + 6 * HOUR - 5) is None and chat.reminders == []
        return
    assert engine.supervise_gate(run["id"], "approve", now=now + 6 * HOUR - lead - 5) is None
    assert engine.supervise_gate(run["id"], "approve", now=now + 6 * HOUR - lead + 5)["before_expiry"]


def test_no_last_reminder_without_a_deadline_on_hold_or_after_an_answer(store, notices, monkeypatch) -> None:
    chat = _Chat(monkeypatch)
    engine = _review_gate(store, remind_after_seconds=90 * 24 * HOUR)
    run = engine.start("waits-line", variables={}, project_id=PROJECT)
    assert engine.supervise_gate(run["id"], "approve", now=time.time() + 60 * 24 * HOUR) is None
    with store.connection() as db:
        db.execute("UPDATE production_lines SET definition_json=REPLACE(definition_json,'\"remind_after_seconds\"',"
                   "'\"expires_after_seconds\": 21600, \"remind_after_seconds\"')")
        db.execute("UPDATE line_runs SET held_at=?", (time.time(),))
        db.commit()
    assert engine.supervise_gate(run["id"], "approve", now=time.time() + 5.5 * HOUR) is None
    with store.connection() as db:
        db.execute("UPDATE line_runs SET held_at=NULL")
        db.commit()
    engine.continue_run(run["id"], value={"choice": {"approved": True}}, decision_source="telegram")
    assert engine.supervise_gate(run["id"], "approve", now=time.time() + 5.5 * HOUR) is None
    assert chat.reminders == []
