"""{{history.<path>}} in a rule's line action: what the line's earlier finished runs made."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.services.line_engine import ProductionLineEngine
from app.services.operator_automation import OperatorAutomationService
from app.services.platform_services import EventService, PlatformStore


TENANT = "ten_history"
OK_STAGES = {"stages": [{"id": "note", "kind": "notify", "message_template": "hello"}]}
BROKEN_STAGES = {"stages": [{"id": "note", "kind": "notify", "message_template": "{{run.vars.missing}}"}]}
PLAN = "preview-" + "ab" * 16
OTHER = "preview-" + "cd" * 16


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []
    database_path = tmp_path / "history.sqlite3"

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


def ping(store: PlatformStore) -> None:
    EventService(store, tenant_id=TENANT).publish({"type": "test.ping", "payload": {}})


def newest_run(engine: ProductionLineEngine, line_id: str) -> dict[str, Any]:
    return engine.list_runs(line_id=line_id, limit=1)[0]


def made(engine: ProductionLineEngine, line_id: str, item: str) -> None:
    run = engine.start(line_id, variables={"item": item})
    assert engine.get_run(run["id"])["status"] == "done"


def rule(automations: OperatorAutomationService, line_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return automations.create(name="Daily item", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
                              action={"line_id": line_id, "payload": payload})


def test_history_lists_what_every_revision_of_the_line_made_newest_first_without_repeats(engine, automations, store):
    add_line(engine, f"{PLAN}-1")
    add_line(engine, f"{PLAN}-2")
    add_line(engine, f"{OTHER}-1")
    made(engine, f"{PLAN}-1", "lamp")
    made(engine, f"{PLAN}-1", "feast")
    made(engine, f"{PLAN}-2", "lamp")          # made again: listed once
    made(engine, f"{OTHER}-1", "unrelated")    # another plan's line: not listed
    rule(automations, f"{PLAN}-2", {"made": "{{history.vars.item}}", "today": "x"})
    ping(store)
    automations.drain_recent_events()
    started = newest_run(engine, f"{PLAN}-2")
    # The new run itself is not finished history; lamp (newest) then feast.
    assert started["context"]["vars"]["made"] == ["lamp", "feast"]
    assert started["context"]["vars"]["today"] == "x"


def test_history_skips_runs_that_did_not_end_done(engine, automations, store):
    add_line(engine, f"{PLAN}-1", BROKEN_STAGES)
    add_line(engine, f"{PLAN}-2")
    failed = engine.start(f"{PLAN}-1", variables={"item": "broken"})
    assert engine.get_run(failed["id"])["status"] == "failed"
    made(engine, f"{PLAN}-2", "kept")
    rule(automations, f"{PLAN}-2", {"made": "{{history.vars.item}}"})
    ping(store)
    automations.drain_recent_events()
    assert newest_run(engine, f"{PLAN}-2")["context"]["vars"]["made"] == ["kept"]


def test_history_is_an_empty_list_before_the_first_finished_run(engine, automations, store):
    add_line(engine, f"{PLAN}-1")
    rule(automations, f"{PLAN}-1", {"made": "{{history.vars.item}}", "optional": "{{history.vars.nothing?}}"})
    ping(store)
    automations.drain_recent_events()
    variables = newest_run(engine, f"{PLAN}-1")["context"]["vars"]
    assert variables["made"] == [] and variables["optional"] == []


def test_history_inside_text_is_joined(engine, automations, store):
    add_line(engine, "plain-line")
    made(engine, "plain-line", "one")
    made(engine, "plain-line", "two")
    rule(automations, "plain-line", {"note": "Already made: {{history.vars.item}}."})
    ping(store)
    automations.drain_recent_events()
    assert newest_run(engine, "plain-line")["context"]["vars"]["note"] == "Already made: two, one."


def test_history_reference_is_accepted_when_saving_a_rule(engine, automations):
    add_line(engine, f"{PLAN}-1")
    created = rule(automations, f"{PLAN}-1", {"made": "{{history.stages.pick.output.label}}"})
    assert created["action"]["payload"]["made"] == "{{history.stages.pick.output.label}}"


def test_no_history_reference_reads_no_runs(engine, automations, monkeypatch):
    add_line(engine, f"{PLAN}-1")
    calls: list[str] = []
    monkeypatch.setattr(ProductionLineEngine, "finished_run_contexts",
                        lambda self, line_id, limit=100: calls.append(line_id) or [])
    created = rule(automations, f"{PLAN}-1", {"today": "x"})
    assert automations._history_values(f"{PLAN}-1", created["action"]["payload"]) == {}
    assert calls == []


def test_history_all_also_reads_runs_that_did_not_end_done_and_fills_a_list_item(engine, automations, store):
    add_line(engine, f"{PLAN}-1", BROKEN_STAGES)
    add_line(engine, f"{PLAN}-2")
    failed = engine.start(f"{PLAN}-1", variables={"item": "dropped-in-a-failed-run"})
    assert engine.get_run(failed["id"])["status"] == "failed"
    made(engine, f"{PLAN}-2", "kept")
    rule(automations, f"{PLAN}-2", {
        "done_only": "{{history.vars.item}}",
        "avoid": ["fixed", "{{history_all.vars.item}}"],
    })
    ping(store)
    automations.drain_recent_events()
    started_vars = newest_run(engine, f"{PLAN}-2")["context"]["vars"]
    assert started_vars["done_only"] == ["kept"]
    assert started_vars["avoid"] == ["fixed", ["kept", "dropped-in-a-failed-run"]]


def test_history_all_reference_is_accepted_when_saving_a_rule(engine, automations):
    add_line(engine, f"{PLAN}-1")
    created = rule(automations, f"{PLAN}-1", {"avoid": "{{history_all.vars.choice_dropped.pick}}"})
    assert created["action"]["payload"]["avoid"] == "{{history_all.vars.choice_dropped.pick}}"
