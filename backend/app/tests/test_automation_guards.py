"""Automation guards: extra conditions, any-groups, line metrics and decider lines."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.services.line_engine import ProductionLineEngine
from app.services.operator_automation import (
    FIRING_DECIDING,
    FIRING_DECLINED,
    FIRING_SKIPPED_GUARD,
    OperatorAutomationService,
    run_operator_automation_tick,
)
from app.services.operator_conditions import evaluate_conditions, validate_condition_spec
from app.services.platform_services import EventService, PlatformStore, PlatformValidationError


TENANT = "ten_guards"
OK_STAGES = {"stages": [{"id": "note", "kind": "notify", "message_template": "hello"}]}
BROKEN_STAGES = {"stages": [{"id": "note", "kind": "notify", "message_template": "{{run.vars.missing}}"}]}
# Decider: says yes when the run variable "go" is truthy.
DECIDER_STAGES = {"stages": [{"id": "check", "kind": "condition", "when": {"path": "run.vars.go", "truthy": True}}]}
DAILY = {"kind": "interval", "interval_seconds": 3600}


class Clock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []
    database_path = tmp_path / "guards.sqlite3"

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(database_path, timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    yield PlatformStore(connect)
    for connection in opened:
        connection.close()


@pytest.fixture
def engine(store: PlatformStore) -> ProductionLineEngine:
    return ProductionLineEngine(store=store, tenant_id=TENANT)


@pytest.fixture
def automations(store: PlatformStore) -> OperatorAutomationService:
    return OperatorAutomationService(store, tenant_id=TENANT)


def add_line(engine: ProductionLineEngine, line_id: str, definition: dict[str, Any] = OK_STAGES) -> None:
    engine.db.put_line(line_id, name=f"Line {line_id}", project_id="", definition=definition,
                       enabled=True, actor_id="test", create_only=True)


def runs_of(engine: ProductionLineEngine, line_id: str) -> list[dict[str, Any]]:
    return engine.list_runs(line_id=line_id, limit=500)


def firings(automations: OperatorAutomationService, automation_id: str) -> list[dict[str, Any]]:
    return automations.list_firings(automation_id, limit=500)


def statuses(automations: OperatorAutomationService, automation_id: str) -> list[str]:
    return [row["status"] for row in firings(automations, automation_id)]


def ping(store: PlatformStore, **payload: Any) -> None:
    EventService(store, tenant_id=TENANT).publish({"type": "test.ping", "payload": payload})


def guard_line_status(line_id: str, status: str) -> dict[str, Any]:
    return {"conditions": {"all": [
        {"metric": "line.last_run_status", "metric_args": {"line_id": line_id}, "op": "eq", "value": status},
    ]}}


# ------------------------------------------------------------------ conditions

def test_any_group_needs_one_clause_and_all_group_needs_every_clause():
    spec = validate_condition_spec({
        "all": [{"metric": "a", "op": "gt", "value": 1}],
        "any": [{"metric": "b", "op": "eq", "value": "x"}, {"metric": "c", "op": "eq", "value": "y"}],
    })
    assert evaluate_conditions(spec, {"a": 2, "b": "x", "c": "no"})["triggered"] is True
    assert evaluate_conditions(spec, {"a": 2, "b": "no", "c": "no"})["triggered"] is False
    assert evaluate_conditions(spec, {"a": 0, "b": "x", "c": "y"})["triggered"] is False
    only_any = validate_condition_spec({"any": [{"metric": "b", "op": "eq", "value": "x"}]})
    assert only_any["all"] == []
    assert evaluate_conditions(only_any, {"b": "x"})["triggered"] is True
    assert evaluate_conditions(only_any, {})["triggered"] is False


def test_old_all_only_spec_still_validates_the_same():
    assert validate_condition_spec({"all": [{"metric": "jobs.failed_count", "op": "gt", "value": 3}]}) == {
        "all": [{"metric": "jobs.failed_count", "op": "gt", "value": 3}],
    }
    with pytest.raises(PlatformValidationError):
        validate_condition_spec({"all": []})


def test_same_metric_for_two_lines_is_read_separately(engine, automations):
    add_line(engine, "good")
    add_line(engine, "bad", BROKEN_STAGES)
    engine.start("good", variables={})
    engine.start("bad", variables={})
    spec = validate_condition_spec({"all": [
        {"metric": "line.last_run_status", "metric_args": {"line_id": "good"}, "op": "eq", "value": "done"},
        {"metric": "line.last_run_status", "metric_args": {"line_id": "bad"}, "op": "eq", "value": "failed"},
    ]})
    assert automations._evaluate_guard({"id": "x", "project_id": ""}, spec)["triggered"] is True


def test_line_metrics(engine, automations, store):
    add_line(engine, "flaky", BROKEN_STAGES)
    add_line(engine, "fresh")
    resolvers = automations.metric_resolvers
    scope = {"line_id": "flaky"}
    assert resolvers["line.last_run_status"](scope) == "never_run"
    assert resolvers["line.seconds_since_last_run"](scope) is None
    engine.start("flaky", variables={})
    engine.start("flaky", variables={})
    assert resolvers["line.last_run_status"](scope) == "failed"
    assert resolvers["line.consecutive_failures"](scope) == 2
    assert resolvers["line.seconds_since_last_success"](scope) is None
    assert resolvers["line.runs_count"]({**scope, "status": "failed"}) == 2
    assert resolvers["line.runs_count"]({**scope, "status": "done"}) == 0
    engine.start("fresh", variables={})
    assert resolvers["line.consecutive_failures"]({"line_id": "fresh"}) == 0
    assert 0 <= resolvers["line.seconds_since_last_success"]({"line_id": "fresh"}) < 60
    assert resolvers["runs.active_count"]({}) == 0
    assert resolvers["reviews.pending_count"]({}) == 0
    with store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='running' WHERE line_id='fresh'")
    assert resolvers["runs.active_count"]({}) == 1
    assert resolvers["line.last_run_status"]({}) is None       # no line named: not evaluated


def test_clock_metrics_use_the_given_timezone(automations):
    resolvers = automations.metric_resolvers
    monday_noon_utc = 1_799_928_000.0     # 2027-01-15 is a Friday; computed below instead of trusted
    from datetime import datetime, timezone
    moment = datetime.fromtimestamp(monday_noon_utc, tz=timezone.utc)
    assert resolvers["clock.hour"]({"now": monday_noon_utc}) == moment.hour
    assert resolvers["clock.weekday"]({"now": monday_noon_utc}) == moment.isoweekday()
    tokyo = resolvers["clock.hour"]({"now": monday_noon_utc, "timezone": "Asia/Tokyo"})
    assert tokyo == (moment.hour + 9) % 24


# ---------------------------------------------------------------------- guards

def test_event_trigger_with_unmet_guard_starts_nothing_and_says_why(engine, automations, store):
    add_line(engine, "source", BROKEN_STAGES)
    add_line(engine, "target")
    created = automations.create(
        name="Only after a good source run", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {}}, guard=guard_line_status("source", "done"),
    )
    assert created["guard"]["conditions"]["all"][0]["metric"] == "line.last_run_status"
    engine.start("source", variables={})
    ping(store)
    automations.drain_recent_events()
    assert runs_of(engine, "target") == []
    [firing] = firings(automations, created["id"])
    assert firing["status"] == FIRING_SKIPPED_GUARD
    assert "line.last_run_status(line_id=source) is 'failed', wanted eq 'done'" in firing["reason"]
    assert firing["summary"].startswith("Not started: the guard conditions did not hold")
    assert firing["detail"]["guard"][0]["observed"] == "failed"


def test_guard_that_holds_lets_the_action_start(engine, automations, store):
    add_line(engine, "source")
    add_line(engine, "target")
    created = automations.create(
        name="After a good source run", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {}}, guard=guard_line_status("source", "done"),
    )
    engine.start("source", variables={})
    ping(store)
    automations.drain_recent_events()
    assert len(runs_of(engine, "target")) == 1
    [firing] = firings(automations, created["id"])
    assert firing["status"] == "dispatched" and firing["summary"].startswith("Started line run")


def test_schedule_with_guard_skips_the_window_and_moves_on(engine, store):
    clock = Clock()
    automations = OperatorAutomationService(store, tenant_id=TENANT, now=clock)
    add_line(engine, "source", BROKEN_STAGES)
    add_line(engine, "target")
    created = automations.create(
        name="Hourly unless source is broken", trigger_type="schedule", trigger_config=DAILY,
        action={"line_id": "target", "payload": {}}, guard=guard_line_status("source", "done"),
    )
    engine.start("source", variables={})
    first_due = automations.get(created["id"])["next_due_at_epoch"]
    clock.value = first_due + 1
    assert automations.process_due()["skipped_guard"] == [created["id"]]
    assert runs_of(engine, "target") == []
    assert automations.get(created["id"])["next_due_at_epoch"] > clock.value      # window consumed
    assert statuses(automations, created["id"]) == [FIRING_SKIPPED_GUARD]


def test_guard_validation(engine, automations):
    add_line(engine, "target")
    base = dict(name="x", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
                action={"line_id": "target", "payload": {}})
    for bad in (
        {"conditions": {"all": [{"metric": "no.such.metric", "op": "eq", "value": 1}]}},
        {"conditions": {"all": [{"metric": "runs.active_count", "op": "changed"}]}},
        {"conditions": {"all": [{"metric": "line.last_run_status", "op": "eq", "value": "done"}]}},
        {"decide": {"line_id": "target", "path": "anything.else"}},
        {"decide": {"line_id": "missing-line", "path": "status"}},
        {"decide": {"line_id": "target", "path": "status", "timeout_seconds": 5}},
        {"surprise": 1},
    ):
        with pytest.raises(Exception) as caught:
            automations.create(**base, guard=bad)
        assert type(caught.value).__name__ in {"PlatformValidationError", "PlatformNotFoundError"}, bad
    with pytest.raises(PlatformValidationError):     # decision values need a decider
        automations.create(**{**base, "action": {"line_id": "target", "payload": {"v": "{{decision.value}}"}}})


def test_guard_can_be_changed_and_removed(engine, automations):
    add_line(engine, "source")
    add_line(engine, "target")
    created = automations.create(
        name="g", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {}}, guard=guard_line_status("source", "done"),
    )
    updated = automations.update(created["id"], {"guard": {"conditions": {"any": [
        {"metric": "runs.active_count", "op": "eq", "value": 0},
    ]}}})
    assert updated["guard"]["conditions"]["any"][0]["metric"] == "runs.active_count"
    assert automations.update(created["id"], {"guard": None})["guard"] is None
    assert automations.update(created["id"], {"name": "renamed"})["guard"] is None


# --------------------------------------------------------------------- decider

def decider_automation(automations: OperatorAutomationService, **overrides: Any) -> dict[str, Any]:
    settings: dict[str, Any] = dict(
        name="Ask the decider", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {"n": "{{event.payload.n}}", "asked": "{{decision.run_id}}",
                                                  "answer": "{{decision.stages.check.output.matched}}"}},
        guard={"decide": {"line_id": "decider", "payload": {"go": "{{event.payload.go}}"},
                          "path": "stages.check.output.matched"}},
    )
    settings.update(overrides)
    return automations.create(**settings)


def test_decider_yes_starts_the_action_with_its_answer(engine, automations, store):
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "target")
    created = decider_automation(automations)
    ping(store, n=5, go=True)
    automations.drain_recent_events()
    assert statuses(automations, created["id"]) == [FIRING_DECIDING]
    assert runs_of(engine, "target") == []
    [decider_run] = runs_of(engine, "decider")
    assert engine.run_origin(decider_run["id"])["role"] == "decider"

    assert automations.process_deciding()["dispatched"] == [created["id"]]
    [target_run] = runs_of(engine, "target")
    assert target_run["context"]["vars"] == {"n": 5, "asked": decider_run["id"], "answer": True}
    [firing] = firings(automations, created["id"])
    assert firing["status"] == "dispatched" and firing["request_id"] == target_run["id"]
    assert firing["detail"]["decider_run_id"] == decider_run["id"]
    assert automations._load_state(created["id"], "decision:" + firing["trigger_identity"]) == {}
    # A second pass finds nothing left to decide.
    assert automations.process_deciding() == {"dispatched": [], "declined": [], "failed": [], "waiting": []}
    assert len(runs_of(engine, "target")) == 1


def test_decider_no_starts_nothing_and_says_why(engine, automations, store):
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "target")
    created = decider_automation(automations)
    ping(store, n=5, go=False)
    automations.drain_recent_events()
    assert automations.process_deciding()["declined"] == [created["id"]]
    assert runs_of(engine, "target") == []
    [firing] = firings(automations, created["id"])
    assert firing["status"] == FIRING_DECLINED
    assert firing["summary"].startswith("Not started: the decider said no")
    assert "stages.check.output.matched is False" in firing["reason"]


def test_decider_that_fails_is_reported_and_starts_nothing(engine, automations, store):
    add_line(engine, "decider", BROKEN_STAGES)
    add_line(engine, "target")
    created = decider_automation(automations, guard={"decide": {"line_id": "decider", "path": "status"}},
                                 action={"line_id": "target", "payload": {}})
    ping(store)
    automations.drain_recent_events()
    assert automations.process_deciding()["failed"] == [created["id"]]
    assert runs_of(engine, "target") == []
    [firing] = firings(automations, created["id"])
    assert firing["status"] == "failed" and firing["reason"].startswith("decider_failed")


def test_decider_that_never_finishes_times_out(engine, store):
    clock = Clock()
    automations = OperatorAutomationService(store, tenant_id=TENANT, now=clock)
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "target")
    created = decider_automation(automations, guard={"decide": {
        "line_id": "decider", "path": "stages.check.output.matched", "timeout_seconds": 60,
    }}, action={"line_id": "target", "payload": {}})
    ping(store)
    automations.drain_recent_events()
    with store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='running' WHERE line_id='decider'")
    clock.value += 30
    assert automations.process_deciding()["waiting"] == [created["id"]]
    clock.value += 60
    assert automations.process_deciding()["failed"] == [created["id"]]
    [firing] = firings(automations, created["id"])
    assert firing["status"] == "failed" and firing["reason"].startswith("decider_timeout")
    assert runs_of(engine, "target") == []


def test_decider_run_does_not_trigger_its_own_automation(engine, automations, store):
    """An automation listening to every finished run must not be re-fired by its decider's run."""
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "source")
    add_line(engine, "target")
    created = automations.create(
        name="After any run", trigger_type="event",
        trigger_config={"patterns": ["line.run.done"], "max_chain_depth": 1,
                        "where": [{"path": "payload.line_id", "op": "neq", "value": "target"}]},
        action={"line_id": "target", "payload": {}},
        guard={"decide": {"line_id": "decider", "payload": {"go": True}, "path": "stages.check.output.matched"}},
    )
    engine.start("source", variables={})
    for _ in range(4):
        run_operator_automation_tick(automations, tenant_id=TENANT)
    assert len(runs_of(engine, "decider")) == 1
    assert len(runs_of(engine, "target")) == 1
    assert statuses(automations, created["id"]) == ["dispatched"]


def test_decider_yes_still_waits_while_another_run_is_working(engine, automations, store):
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "busy")
    add_line(engine, "target")
    created = decider_automation(automations, action={"line_id": "target", "payload": {}})
    ping(store, go=True)
    automations.drain_recent_events()
    working = engine.start("busy", variables={})
    with store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='running' WHERE id=?", (working["id"],))
    assert automations.process_deciding()["waiting"] == [created["id"]]
    assert runs_of(engine, "target") == []
    with store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='done' WHERE id=?", (working["id"],))
    assert automations.process_deciding()["dispatched"] == [created["id"]]
    assert len(runs_of(engine, "target")) == 1
    assert len(runs_of(engine, "decider")) == 1          # asked once, not again


def test_schedule_with_decider(engine, store):
    clock = Clock()
    automations = OperatorAutomationService(store, tenant_id=TENANT, now=clock)
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "target")
    created = automations.create(
        name="Hourly if the decider agrees", trigger_type="schedule", trigger_config=DAILY,
        action={"line_id": "target", "payload": {"day": "{{due_date}}", "answer": "{{decision.value}}"}},
        guard={"decide": {"line_id": "decider", "payload": {"go": True}, "path": "stages.check.output.matched"}},
    )
    clock.value = automations.get(created["id"])["next_due_at_epoch"] + 1
    assert automations.process_due()["deciding"] == [created["id"]]
    assert automations.process_deciding()["dispatched"] == [created["id"]]
    [target_run] = runs_of(engine, "target")
    assert target_run["context"]["vars"]["answer"] is True
    assert len(target_run["context"]["vars"]["day"]) == 10


def test_rule_deleted_while_deciding_is_closed_quietly(engine, automations, store):
    add_line(engine, "decider", DECIDER_STAGES)
    add_line(engine, "target")
    created = decider_automation(automations, action={"line_id": "target", "payload": {}})
    ping(store, go=True)
    automations.drain_recent_events()
    automations.delete(created["id"])
    assert automations.process_deciding() == {"dispatched": [], "declined": [], "failed": [], "waiting": []}
    assert runs_of(engine, "target") == []
    with store.connection() as db:
        rows = db.execute("SELECT status,reason FROM operator_automation_firings").fetchall()
    assert [(row["status"], row["reason"]) for row in rows] == [("failed", "automation_deleted_while_deciding")]


# ------------------------------------------------------------- payload size limit

@pytest.fixture
def limits(tmp_path: Path, monkeypatch):
    """Settings > Limits stored in a throwaway database for this test."""
    from app.services import runtime_limits

    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "limits.sqlite3"))
    return runtime_limits


def sized(size: int) -> dict[str, Any]:
    """A payload whose stored JSON is exactly ``size`` bytes."""
    payload = {"blob": ""}
    payload["blob"] = "x" * (size - len(OperatorAutomationService._safe_json(payload, label="x")))
    return payload


def test_payload_just_over_4_kb_saves_with_the_default_limit(engine, automations, limits):
    add_line(engine, "target")
    add_line(engine, "decider", DECIDER_STAGES)
    assert limits.get_limit(limits.AUTOMATION_PAYLOAD_BYTES) == 16 * 1024
    created = automations.create(
        name="Big payload", trigger_type="schedule", trigger_config=DAILY,
        action={"line_id": "target", "payload": sized(4 * 1024 + 1)},
        guard={"decide": {"line_id": "decider", "payload": sized(4 * 1024 + 1), "path": "status"}},
    )
    assert len(created["action"]["payload"]["blob"]) > 4000
    automations.create(name="At the limit", trigger_type="schedule", trigger_config=DAILY,
                       action={"line_id": "target", "payload": sized(16 * 1024)})


def test_payload_over_the_limit_is_refused_with_the_limit_and_where_to_raise_it(engine, automations, limits):
    add_line(engine, "target")
    add_line(engine, "decider", DECIDER_STAGES)
    base = dict(name="Too big", trigger_type="schedule", trigger_config=DAILY)
    with pytest.raises(PlatformValidationError, match=r"action payload must be at most 16 KiB of JSON \(16,385 bytes given\)"
                                                      r"\. Raise it in Settings > Limits > Automation rule payload size\."):
        automations.create(**base, action={"line_id": "target", "payload": sized(16 * 1024 + 1)})
    with pytest.raises(PlatformValidationError, match=r"The decider payload must be at most 16 KiB.*Settings > Limits"):
        automations.create(**base, action={"line_id": "target", "payload": {}},
                           guard={"decide": {"line_id": "decider", "payload": sized(16 * 1024 + 1), "path": "status"}})
    created = automations.create(**base, action={"line_id": "target", "payload": {}})
    with pytest.raises(PlatformValidationError, match="at most 16 KiB"):
        automations.update(created["id"], {"action": {"line_id": "target", "payload": sized(16 * 1024 + 1)}})
    assert automations.get(created["id"])["action"]["payload"] == {}


def test_changing_the_payload_limit_takes_effect_on_the_next_save(engine, automations, limits):
    add_line(engine, "target")
    base = dict(name="Edited limit", trigger_type="schedule", trigger_config=DAILY)
    with pytest.raises(PlatformValidationError, match="at most 16 KiB"):
        automations.create(**base, action={"line_id": "target", "payload": sized(20 * 1024)})
    limits.update({limits.AUTOMATION_PAYLOAD_BYTES: 32 * 1024}, actor="admin")
    automations.create(**base, action={"line_id": "target", "payload": sized(20 * 1024)})
    limits.update({limits.AUTOMATION_PAYLOAD_BYTES: 4 * 1024}, actor="admin")
    with pytest.raises(PlatformValidationError, match=r"at most 4 KiB of JSON \(4,097 bytes given\)"):
        automations.create(**base, action={"line_id": "target", "payload": sized(4 * 1024 + 1)})
    for bad in (4 * 1024 - 1, 32 * 1024 + 1):
        with pytest.raises(PlatformValidationError, match="between 4096 and 32768"):
            limits.update({limits.AUTOMATION_PAYLOAD_BYTES: bad}, actor="admin")


@pytest.mark.parametrize("setting", [4 * 1024, 32 * 1024])
def test_resolved_payload_keeps_its_fixed_64_kib_bound(engine, automations, store, limits, setting):
    from app.services import operator_automation

    assert operator_automation._MAX_RESOLVED_PAYLOAD_BYTES == 64 * 1024
    limits.update({limits.AUTOMATION_PAYLOAD_BYTES: setting}, actor="admin")
    add_line(engine, "target")
    created = automations.create(
        name="Grows when filled", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {"a": "{{event.payload.big}}", "b": "{{event.payload.big}}"}},
    )
    ping(store, big="y" * (30 * 1024))            # filled in: about 60 KiB, under the bound
    automations.drain_recent_events()
    assert len(runs_of(engine, "target")) == 1
    ping(store, big="y" * (33 * 1024))            # filled in: about 66 KiB, over it whatever the setting
    automations.drain_recent_events()
    assert len(runs_of(engine, "target")) == 1
    [failed] = [row for row in firings(automations, created["id"]) if row["status"] == "failed"]
    assert failed["reason"].startswith("action_payload_unresolved")
    assert sorted(statuses(automations, created["id"])) == ["dispatched", "failed"]
