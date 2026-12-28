"""Every rule start that did not happen is told to the owner once, in plain words, with the reason kept."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import notification_gateway, operator_automation as oa
from app.services.line_engine import ProductionLineEngine
from app.services.platform_services import PlatformStore, PlatformValidationError

TENANT = "ten_notices"
PROJECT = "notices-project"


@pytest.fixture()
def desk(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "rules.sqlite"

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)
    engine.db.put_line("line_a", name="Morning video", project_id=PROJECT, enabled=True, actor_id="a",
                       operation_directory=set(), definition={"stages": [
                           {"id": "review", "kind": "gate:review", "items_template": [{"id": "x"}]}]})
    clock = [1_800_000_000.0]
    service = oa.OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={}, now=lambda: clock[0])
    messages: list[dict[str, Any]] = []
    answers: list[Any] = []

    async def send(**kwargs: Any) -> dict[str, Any]:
        messages.append(kwargs)
        answer = answers.pop(0) if answers else "sent"
        if isinstance(answer, Exception):
            raise answer
        return {"duplicate": False, "results": [{"status": answer}]}

    monkeypatch.setattr(notification_gateway, "send_notification", send)
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **_: None)
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change", lambda *_a, **_k: None)

    def rule(due: float | None = None, name: str = "Morning start", **kwargs: Any) -> dict[str, Any]:
        item = service.create(**{
            "name": name, "trigger_type": "schedule",
            "trigger_config": {"kind": "daily", "time": "06:00", "timezone": "UTC"},
            "action": {"line_id": "line_a", "payload": {}}, "project_id": PROJECT, **kwargs})
        if due is not None:
            with store.connection() as db, db:
                db.execute("UPDATE operator_automations SET next_due_at_epoch=? WHERE id=?", (due, item["id"]))
        return item

    def notices(state: str = "") -> list[dict[str, Any]]:
        with store.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM operator_automation_firings WHERE notice_state<>'' "
                + ("AND notice_state=? " if state else "") + "ORDER BY rowid", (state,) if state else ()).fetchall()]

    def pass_time(seconds: float) -> None:
        """Let a delay between two tries pass."""
        with store.connection() as db, db:
            db.execute("UPDATE operator_automation_firings SET notice_after=notice_after-?, "
                       "triggered_at=datetime(triggered_at,?)", (seconds, f"-{int(seconds)} seconds"))

    return SimpleNamespace(service=service, store=store, clock=clock, rule=rule, messages=messages, answers=answers,
                           notices=notices, pass_time=pass_time, engine=engine,
                           sweep=lambda: oa.send_waiting_notices(store=store))


def _break_line(monkeypatch, error: Exception) -> None:
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise error
    monkeypatch.setattr(ProductionLineEngine, "start", refuse)


def test_a_line_that_could_not_start_is_told_once_with_its_real_reason(desk, monkeypatch) -> None:
    rule = desk.rule(due=desk.clock[0] - 60)
    _break_line(monkeypatch, PlatformValidationError("The line needs a value for topic."))
    assert desk.service.process_due()["failed"] == [rule["id"]]
    firing = desk.service.list_firings(rule["id"])[0]
    assert firing["reason"] == "line_action_failed: The line needs a value for topic."
    assert firing["summary"] == ("Failed: The line could not be started. "
                                 "The reason given was: The line needs a value for topic.")
    assert firing["told_owner"] == "waiting"
    assert not {"notice_json", "notice_tries", "notice_after", "notice_state"} & set(firing)

    assert len(desk.sweep()) == 1
    assert desk.sweep() == [] and len(desk.messages) == 1
    message = desk.messages[0]
    assert message["event_class"] == "rule_failed" and message["project_id"] == PROJECT
    assert message["title"] == "⚠️ A planned start did not happen"
    assert message["body"].splitlines() == [
        "Rule: Morning start",
        "Planned for: 15 Jan 2027, 07:59 UTC",
        "What happened: The line could not be started. The reason given was: The line needs a value for topic.",
        "What to do: Open the rule in the dashboard and check it. If you still need this run, start it by hand.",
    ]
    assert rule["id"] not in message["body"] and "oam_" not in message["body"]
    assert desk.service.list_firings(rule["id"])[0]["told_owner"] == "yes"


def test_a_start_given_up_because_another_line_was_working_names_that_line(desk) -> None:
    run = desk.engine.start("line_a", variables={}, project_id=PROJECT)
    with desk.store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='running', updated_at=? WHERE id=?", (desk.clock[0], run["id"]))
    rule = desk.rule(due=desk.clock[0] - oa.BUSY_MAX_WAIT_SECONDS - 5)
    desk.service.process_due()
    assert desk.service.list_firings(rule["id"])[0]["status"] == oa.FIRING_SKIPPED_BUSY
    desk.sweep()
    body = desk.messages[0]["body"]
    assert "Another line (Morning video) was working the whole time, so this start was given up after 4 hours." in body
    assert run["id"] not in body and "VPS" not in body


def test_missed_starts_make_one_message(desk) -> None:
    rule = desk.rule(due=desk.clock[0] - 3 * 86400 - 60)
    desk.service.process_due()
    firings = desk.service.list_firings(rule["id"])
    assert [item["status"] for item in firings].count(oa.FIRING_SKIPPED_MISSED) == 3
    assert len(desk.sweep()) == 1
    assert "What happened: This and 2 earlier planned starts passed while Lynewright was not running" \
        in desk.messages[0]["body"]


def test_a_message_that_did_not_arrive_is_tried_again_with_pauses_until_it_is_too_old(desk, monkeypatch) -> None:
    desk.rule(due=desk.clock[0] - 60)
    _break_line(monkeypatch, PlatformValidationError("no"))
    desk.service.process_due()
    desk.answers.extend(["failed", RuntimeError("network down"), "suppressed", "sent"])
    assert desk.sweep() == []
    assert desk.sweep() == [] and len(desk.messages) == 1  # not again at once
    for _ in range(2):
        desk.pass_time(1000)
        assert desk.sweep() == []
    desk.pass_time(1000)
    assert len(desk.sweep()) == 1 and len(desk.messages) == 4
    assert len({message["dedupe_key"] for message in desk.messages}) == 1

    desk.rule(due=desk.clock[0] - 60, name="Second")
    desk.service.process_due()
    desk.answers.append("failed")
    desk.sweep()
    desk.pass_time(86_500)
    assert desk.sweep() == [] and len(desk.messages) == 5
    assert len(desk.notices("gave_up")) == 1


def test_a_rule_that_did_what_it_was_told_sends_nothing(desk) -> None:
    rule = desk.rule(due=desk.clock[0] - 60, cooldown_seconds=3600)
    with desk.store.connection() as db, db:
        db.execute("UPDATE operator_automations SET last_triggered_epoch=?", (desk.clock[0] - 1300,))
    desk.service.process_due()
    assert desk.service.list_firings(rule["id"])[0]["status"] == oa.FIRING_SUPPRESSED_COOLDOWN
    assert desk.notices() == [] and desk.sweep() == []


def test_a_short_rule_error_that_heals_itself_is_not_reported_but_a_lasting_one_is(desk, monkeypatch) -> None:
    rule = desk.rule(due=desk.clock[0] - 60)
    real = oa.OperatorAutomationService._process_schedule_automation

    def broken(self, *_a: Any, **_k: Any) -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(oa.OperatorAutomationService, "_process_schedule_automation", broken)
    for _ in range(3):
        desk.service.process_due()
    assert len(desk.notices("pending")) == 1  # one for the due time, not one for every tick
    assert desk.sweep() == []  # and not at once
    monkeypatch.setattr(oa.OperatorAutomationService, "_process_schedule_automation", real)
    assert desk.service.process_due()["fired"] == [rule["id"]]
    desk.pass_time(400)
    assert desk.sweep() == [] and desk.messages == []

    with desk.store.connection() as db, db:
        db.execute("UPDATE operator_automations SET next_due_at_epoch=?, last_triggered_epoch=NULL", (desk.clock[0] - 30,))
        db.execute("UPDATE line_runs SET status='done'")
    monkeypatch.setattr(oa.OperatorAutomationService, "_process_schedule_automation", broken)
    desk.service.process_due()
    desk.pass_time(400)
    assert len(desk.sweep()) == 1
    assert "It keeps trying. The reason given was: RuntimeError: database is locked." in desk.messages[0]["body"]


def test_conditions_that_can_not_be_checked_are_one_message_a_day(desk, monkeypatch) -> None:
    desk.service.metric_resolvers["m"] = lambda _scope: 1
    rule = desk.rule(trigger_type="condition", name="Watcher", trigger_config={
        "all": [{"metric": "m", "op": "gt", "value": 0}]})

    def broken(self, *_a: Any, **_k: Any) -> Any:
        raise RuntimeError("metric store is away")

    monkeypatch.setattr(oa.OperatorAutomationService, "_evaluate_condition_tick", broken)
    for _ in range(4):
        desk.clock[0] += 15
        assert desk.service.process_condition_automations()["failed"] == [rule["id"]]
    assert len(desk.service.list_firings(rule["id"])) == 4
    assert len(desk.sweep()) == 1 and desk.messages[0]["title"] == "⚠️ A rule could not do its work"


def test_a_failed_run_is_not_reported_a_second_time_by_its_rule(desk) -> None:
    desk.rule(due=desk.clock[0] - 60)
    desk.service.process_due()
    with desk.store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='failed'")
    desk.service.process_due()
    with desk.store.connection() as db:
        row = db.execute("SELECT * FROM operator_automation_firings WHERE trigger_identity LIKE '%:error'").fetchone()
    assert row["status"] == oa.FIRING_FAILED and row["notice_state"] == ""


def test_another_delivery_can_still_be_registered_and_replaces_the_chat(desk, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    unregister = oa.register_delivery_hook(lambda **kwargs: calls.append(kwargs))
    try:
        desk.rule(due=desk.clock[0] - 60)
        _break_line(monkeypatch, PlatformValidationError("no"))
        desk.service.process_due()
    finally:
        unregister()
    assert [call["text"] for call in calls] == [
        "The rule Morning start did not start: The line could not be started. The reason given was: no."]
    assert desk.sweep() == []


def test_an_existing_database_gets_the_new_columns_and_old_rows_stay_quiet(tmp_path) -> None:
    db = sqlite3.connect(tmp_path / "old.sqlite")
    db.row_factory = sqlite3.Row
    db.executescript("""CREATE TABLE operator_automation_firings (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, automation_id TEXT NOT NULL, trigger_identity TEXT NOT NULL,
        status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', request_id TEXT,
        triggered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(tenant_id, automation_id, trigger_identity));
        INSERT INTO operator_automation_firings (id,tenant_id,automation_id,trigger_identity,status,reason)
        VALUES ('f1','t','a','schedule:1','failed','line_action_failed');""")
    oa.OperatorAutomationService.ensure_schema(db)
    oa.OperatorAutomationService.ensure_schema(db)
    assert db.execute("SELECT notice_state FROM operator_automation_firings").fetchone()[0] == ""
    # What the previous release writes still works on the changed table.
    db.execute("INSERT INTO operator_automation_firings (id,tenant_id,automation_id,trigger_identity,status) "
               "VALUES ('f2','t','a','schedule:2','reserved')")
    db.close()


def test_every_stored_reason_has_plain_words() -> None:
    for code in oa._REASON_TEXT:
        happened, todo = oa.explain_firing(oa.FIRING_FAILED, f"{code}: boom")
        for text in (happened, todo):
            assert text.endswith(".") and "_" not in text and "VPS" not in text and code not in text
    assert "loop" in oa.explain_firing(oa.FIRING_SUPPRESSED_CHAIN, "chain_depth_4_over_limit_3")[0]
