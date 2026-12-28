"""Line lifecycle events as automation triggers: filters, data passing, loop guard."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.services.line_engine import ProductionLineEngine
from app.services.operator_automation import (
    FIRING_SUPPRESSED_CHAIN,
    OperatorAutomationService,
)
from app.services.platform_services import EventService, PlatformStore, PlatformValidationError


TENANT = "ten_triggers"
OK_STAGES = {"stages": [{"id": "note", "kind": "notify", "message_template": "hello"}]}
BROKEN_STAGES = {"stages": [{"id": "note", "kind": "notify", "message_template": "{{run.vars.missing}}"}]}


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []
    database_path = tmp_path / "triggers.sqlite3"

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


def events_of(store: PlatformStore, event_type: str) -> list[dict[str, Any]]:
    return [item for item in EventService(store, tenant_id=TENANT).list(limit=500) if item["type"] == event_type]


def runs_of(engine: ProductionLineEngine, line_id: str) -> list[dict[str, Any]]:
    return engine.list_runs(line_id=line_id, limit=500)


def firing_statuses(automations: OperatorAutomationService, automation_id: str) -> list[str]:
    return [row["status"] for row in automations.list_firings(automation_id, limit=500)]


def test_run_lifecycle_reaches_the_platform_event_log(engine, store):
    add_line(engine, "ok-line")
    run = engine.start("ok-line", variables={})
    assert run["status"] == "done"
    started, done = events_of(store, "line.run.started"), events_of(store, "line.run.done")
    assert len(started) == 1 and len(done) == 1
    assert done[0]["payload"]["line_id"] == "ok-line"
    assert done[0]["payload"]["run_id"] == run["id"]
    assert done[0]["payload"]["chain_depth"] == 0


def test_failed_run_publishes_stage_and_error(engine, store):
    add_line(engine, "broken-line", BROKEN_STAGES)
    run = engine.start("broken-line", variables={})
    assert run["status"] == "failed"
    failed = events_of(store, "line.run.failed")
    assert len(failed) == 1
    assert failed[0]["payload"]["stage_id"] == "note"
    assert "missing" in failed[0]["payload"]["error"]
    assert not events_of(store, "line.run.done")


def test_filtered_trigger_starts_the_next_line_with_the_source_run(engine, automations):
    for line_id in ("render", "other", "publish"):
        add_line(engine, line_id)
    created = automations.create(
        name="Publish after render",
        trigger_type="event",
        trigger_config={
            "patterns": ["line.run.done"],
            "where": [{"path": "payload.line_id", "op": "eq", "value": "render"}],
        },
        action={"line_id": "publish", "payload": {"source_run": "{{event.payload.run_id}}", "note": "from {{event.type}}"}},
    )
    other = engine.start("other", variables={})
    render = engine.start("render", variables={})
    automations.drain_recent_events()
    automations.drain_recent_events()  # a second pass must not start anything twice

    published = runs_of(engine, "publish")
    assert len(published) == 1
    assert published[0]["context"]["vars"] == {"source_run": render["id"], "note": "from line.run.done"}
    assert published[0]["context"]["vars"]["source_run"] != other["id"]
    assert engine.run_origin(published[0]["id"])["chain_depth"] == 1
    assert engine.run_origin(published[0]["id"])["automation_id"] == created["id"]
    assert firing_statuses(automations, created["id"]) == ["dispatched"]


def test_a_line_that_retriggers_itself_stops_at_the_chain_limit(engine, automations):
    add_line(engine, "loop")
    created = automations.create(
        name="Run again",
        trigger_type="event",
        trigger_config={"patterns": ["line.run.done"], "max_chain_depth": 2,
                        "where": [{"path": "payload.line_id", "op": "eq", "value": "loop"}]},
        action={"line_id": "loop", "payload": {}},
    )
    engine.start("loop", variables={})
    for _ in range(6):
        automations.drain_recent_events()
    assert len(runs_of(engine, "loop")) == 3  # the first run plus two chained ones
    assert firing_statuses(automations, created["id"]).count(FIRING_SUPPRESSED_CHAIN) == 1


def test_a_burst_larger_than_one_batch_is_not_dropped(engine, automations, store, monkeypatch):
    from app.services import operator_automation

    monkeypatch.setattr(operator_automation, "_EVENT_BATCH", 10)
    add_line(engine, "target")
    created = automations.create(
        name="On ping", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {"n": "{{event.payload.n}}"}},
    )
    events = EventService(store, tenant_id=TENANT)
    events.publish({"type": "test.ping", "payload": {"n": 0}})
    automations.drain_recent_events()  # establishes the read position
    for index in range(1, 26):
        events.publish({"type": "test.ping", "payload": {"n": index}})
    # More than two batches arrived between ticks; one tick must see them all,
    # including the events the started runs publish in between.
    automations.drain_recent_events(limit=5)
    assert firing_statuses(automations, created["id"]).count("dispatched") == 26
    assert sorted(run["context"]["vars"]["n"] for run in runs_of(engine, "target")) == list(range(26))


def test_event_started_line_waits_while_another_run_is_working(engine, automations, store):
    add_line(engine, "busy")
    add_line(engine, "target")
    created = automations.create(
        name="After ping", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {"n": "{{event.payload.n}}"}},
    )
    working = engine.start("busy", variables={})
    with store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='running' WHERE id=?", (working["id"],))
    EventService(store, tenant_id=TENANT).publish({"type": "test.ping", "payload": {"n": 7}})
    automations.drain_recent_events()
    assert firing_statuses(automations, created["id"]) == ["waiting_busy"]
    assert automations.process_waiting_events()["waiting"] == 1
    assert runs_of(engine, "target") == []

    with store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='done' WHERE id=?", (working["id"],))
    assert automations.process_waiting_events()["started"] == [created["id"]]
    assert [run["context"]["vars"] for run in runs_of(engine, "target")] == [{"n": 7}]
    assert firing_statuses(automations, created["id"]) == ["dispatched"]


def test_project_scoped_trigger_ignores_other_projects(engine, automations, store):
    add_line(engine, "target")
    created = automations.create(
        name="Scoped", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        objective_template="React to {event_type}", project_id="alpha",
    )
    outcome = automations.handle_event(
        {"id": "evt_1", "type": "test.ping", "project_id": "beta", "payload": {}, "tenant_id": TENANT},
    )
    assert outcome["delivered"] == [] and firing_statuses(automations, created["id"]) == []


def test_missing_event_value_fails_the_firing_instead_of_starting_a_run(engine, automations):
    add_line(engine, "target")
    created = automations.create(
        name="Needs a value", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "target", "payload": {"must": "{{event.payload.absent}}", "may": "{{event.payload.absent?}}"}},
    )
    automations.handle_event({"id": "evt_2", "type": "test.ping", "payload": {}, "tenant_id": TENANT})
    assert firing_statuses(automations, created["id"]) == ["failed"]
    assert runs_of(engine, "target") == []


@pytest.mark.parametrize("where", [
    [{"path": "secrets.token", "op": "eq", "value": "x"}],
    [{"path": "payload.status", "op": "matches", "value": "x"}],
    [{"path": "payload.status", "op": "in", "value": "failed"}],
    [{"path": "payload.status"}],
])
def test_invalid_filters_are_rejected(automations, where):
    with pytest.raises(PlatformValidationError):
        automations.create(
            name="Bad", trigger_type="event", objective_template="x",
            trigger_config={"patterns": ["line.run.failed"], "where": where},
        )


def test_event_values_need_an_event_trigger(engine, automations):
    add_line(engine, "target")
    with pytest.raises(PlatformValidationError):
        automations.create(
            name="Bad", trigger_type="schedule",
            trigger_config={"kind": "interval", "interval_seconds": 3600},
            action={"line_id": "target", "payload": {"x": "{{event.payload.run_id}}"}},
        )
