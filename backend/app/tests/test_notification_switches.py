"""Saved notification switches are obeyed, and only a message that arrived counts as delivered."""
from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import notification_gateway as gateway
from app.services.interaction_schema import init_interaction_schema

TENANT, PROJECT = "ten_switches", "switches-project"


@pytest.fixture()
def desk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    path = tmp_path / "gateway.sqlite3"

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return db

    monkeypatch.setattr(gateway, "get_connection", connect)
    monkeypatch.setattr(gateway, "init_db", lambda: None)
    monkeypatch.setattr(gateway, "require_project_in_tenant", lambda **_: {})
    pushed: list[str] = []
    answers: list[dict[str, Any]] = []

    async def sender(*, title: str, **_: Any) -> tuple[str, dict[str, Any]]:
        pushed.append(title)
        return "42", dict(answers.pop(0)) if answers else {"status": "sent", "detail": ""}

    monkeypatch.setitem(gateway._CHANNEL_SENDERS, "telegram", sender)

    def send(event_class: str = "run_done", **kwargs: Any) -> dict[str, Any]:
        return asyncio.run(gateway.send_notification(
            tenant_id=TENANT, project_id=PROJECT, event_class=event_class, title=event_class,
            **{"intent": "IMMEDIATE", **kwargs}))

    def switch(event_class: str, intent: str = "IMMEDIATE", enabled: bool = True) -> None:
        gateway.set_route(tenant_id=TENANT, project_id=PROJECT, event_class=event_class, intent=intent,
                          channels=[{"channel": "telegram"}], enabled=enabled)

    return SimpleNamespace(send=send, switch=switch, pushed=pushed, answers=answers, connect=connect)


def _statuses(result: dict[str, Any]) -> list[str]:
    return [item["status"] for item in result["results"]]


@pytest.mark.parametrize(("intent", "enabled"), [("SILENT", True), ("IMMEDIATE", False)])
def test_a_switched_off_message_is_recorded_but_never_pushed(desk, intent: str, enabled: bool) -> None:
    desk.switch("run_done", intent, enabled)
    result = desk.send("run_done", dedupe_key="k1")
    assert desk.pushed == [] and _statuses(result) == ["silent"] and result["intent"] == "SILENT"
    assert gateway.is_switched_off(tenant_id=TENANT, project_id=PROJECT, event_class="run_done")
    assert [row["status"] for row in gateway.list_deliveries(tenant_id=TENANT)] == ["silent"]
    # Other messages still arrive.
    assert _statuses(desk.send("run_failed")) == ["sent"]


def test_a_switched_on_message_is_pushed_even_when_the_caller_asked_for_silence(desk) -> None:
    desk.switch("run_done")
    assert _statuses(desk.send("run_done", intent="SILENT")) == ["sent"]


@pytest.mark.parametrize(("intent", "enabled"), [("SILENT", True), ("IMMEDIATE", False)])
def test_an_approval_request_can_not_be_switched_off(desk, intent: str, enabled: bool) -> None:
    desk.switch("approval", intent, enabled)
    assert _statuses(desk.send("approval")) == ["sent"]
    assert not gateway.is_switched_off(tenant_id=TENANT, project_id=PROJECT, event_class="approval")


def test_a_digest_switch_does_not_lose_an_urgent_message(desk) -> None:
    desk.switch("run_failed", "DIGEST")
    assert _statuses(desk.send("run_failed")) == ["sent"]
    assert _statuses(desk.send("run_failed", intent=None)) == ["queued_digest"]


@pytest.mark.parametrize("first", [
    {"status": "failed", "detail": "Telegram timed out"}, {"status": "suppressed", "detail": "no linked telegram chat"},
])
def test_a_message_that_did_not_arrive_is_tried_again_and_then_only_once(desk, first: dict[str, str]) -> None:
    desk.answers.append(first)
    assert _statuses(desk.send(dedupe_key="same")) == [first["status"]]
    assert not gateway.has_delivery(tenant_id=TENANT, notification_key="same")
    again = desk.send(dedupe_key="same")
    assert not again["duplicate"] and _statuses(again) == ["sent"]
    assert desk.send(dedupe_key="same")["duplicate"]
    assert len(desk.pushed) == 2
    rows = gateway.list_deliveries(tenant_id=TENANT)
    assert [(row["status"], row["detail"]) for row in rows] == [("sent", "")]  # the failed attempt became the delivery


def test_only_the_channel_that_failed_is_tried_again(desk, monkeypatch) -> None:
    mail: list[str] = []
    replies = [{"status": "failed", "detail": "mailbox down"}, {"status": "sent", "detail": ""}]

    async def post(**_: Any) -> tuple[str, dict[str, Any]]:
        mail.append("x")
        return "me@example.test", replies.pop(0)

    monkeypatch.setitem(gateway._CHANNEL_SENDERS, "email", post)
    gateway.set_route(tenant_id=TENANT, project_id=PROJECT, event_class="run_done", intent="IMMEDIATE",
                      channels=[{"channel": "telegram"}, {"channel": "email"}])
    assert _statuses(desk.send(dedupe_key="two")) == ["sent", "failed"]
    assert _statuses(desk.send(dedupe_key="two")) == ["sent"]
    assert len(desk.pushed) == 1 and len(mail) == 2
    assert desk.send(dedupe_key="two")["duplicate"]


def test_one_chat_that_got_the_message_is_a_delivery_and_a_timeout_is_retried(desk, monkeypatch) -> None:
    from app.services import choice_channel

    class Adapter:
        calls: list[str] = []

        async def send_message(self, *, connection: Any, chat_ref: str, message: Any) -> Any:
            self.calls.append(chat_ref)
            if chat_ref == "gone":
                return SimpleNamespace(ok=False, detail="Forbidden: bot was blocked", external_message_id="")
            if self.calls.count(chat_ref) == 1:
                return SimpleNamespace(ok=False, detail="Read timed out", external_message_id="")
            return SimpleNamespace(ok=True, detail="", external_message_id="9")

    adapter = Adapter()
    monkeypatch.setattr(gateway, "default_registry", lambda: SimpleNamespace(get=lambda _name: adapter))
    monkeypatch.setattr(gateway, "list_conversations", lambda **_: [
        {"external_chat_id": "42", "connection_id": "c1"}, {"external_chat_id": "gone", "connection_id": "c1"}])
    monkeypatch.setattr(choice_channel, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(choice_channel, "log_event", lambda **_: None)
    db = desk.connect()
    init_interaction_schema(db)
    columns = [row for row in db.execute("PRAGMA table_info(interaction_connections)").fetchall()]
    values = {row["name"]: 1 if row["name"] == "enabled" else "c1" if row["name"] == "id" else "x"
              for row in columns if row["name"] in {"id", "enabled"} or (row["notnull"] and row["dflt_value"] is None)}
    db.execute(f"INSERT INTO interaction_connections ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
               tuple(values.values()))
    db.commit()
    db.close()
    monkeypatch.setattr("app.database.get_connection", desk.connect)
    target, outcome = asyncio.run(gateway._deliver_telegram(
        tenant_id=TENANT, project_id=PROJECT, text="hello", media_refs=[], chat_ref=None))
    assert (target, outcome["status"]) == ("42", "sent")
    assert adapter.calls == ["42", "42", "gone"]


def test_a_switched_off_failure_message_sends_no_repair_prompt_either(desk, monkeypatch) -> None:
    from app.services import line_engine, run_failure_channel
    from app.services.line_engine import ProductionLineEngine
    from app.services.platform_services import PlatformStore

    class Inline:
        def __init__(self, *, target: Any, **_: Any) -> None:
            self.start = target

    prompts: list[str] = []
    monkeypatch.setattr(line_engine.threading, "Thread", Inline)
    monkeypatch.setattr(ProductionLineEngine, "_failure_prompt", lambda *_a, **_k: {"run_id": "r"})
    monkeypatch.setattr(run_failure_channel, "notify_line_failure", lambda **_: prompts.append("sent") or "open")
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    engine = ProductionLineEngine(store=PlatformStore(lambda: db), tenant_id=TENANT)
    engine.db.put_line("l", name="Line", project_id=PROJECT, enabled=True, actor_id="a", operation_directory=set(),
                       definition={"stages": [{"id": "review", "kind": "gate:review", "items_template": [{"id": "x"}]}]})
    run = engine.start("l", variables={}, project_id=PROJECT)
    engine._notify_status_change(run["id"], "failed")
    assert prompts == ["sent"]
    desk.switch("run_failed", "SILENT")
    engine._notify_status_change(run["id"], "failed")
    assert prompts == ["sent"] and "run_failed" not in desk.pushed
    db.close()
