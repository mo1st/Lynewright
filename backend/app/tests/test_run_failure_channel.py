"""Telegram repair buttons for failed production line runs."""
from __future__ import annotations

import sqlite3
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import choice_channel, run_failure_channel as rfc
from app.services.line_engine import ProductionLineEngine
from app.services.platform_services import PlatformConflictError, PlatformStore

TENANT = "run_failure_tenant"
PROJECT = "run-failure-project"
LINK = {"id": "lnk_1", "tenant_id": TENANT, "project_id": PROJECT, "connection_id": "conn_1",
        "external_username": "owner"}


def _session(run_id: str = "run-1", key: str = "k1", stage: str = "render") -> dict[str, Any]:
    session = rfc.request_failure_prompt(
        tenant_id=TENANT, project_id=PROJECT, run_id=run_id, stage_id=stage,
        failure_key=f"{run_id}:{stage}:{key}:{time.time_ns()}", text="Run failed",
    )
    assert session is not None
    from contextlib import closing
    with closing(rfc._db()) as db, db:
        db.execute("UPDATE run_failure_sessions SET status='open', connection_id='conn_1', chat_ref='42', "
                   "message_id='7' WHERE id=?", (session["id"],))
    return rfc.get_session(session["id"])


class FakeEngine:
    def __init__(self, status: str = "failed") -> None:
        self.status = status
        self.calls: list[tuple] = []
        self.replaced_by = ""

    def restarted_as(self, run_id: str) -> str:
        return self.replaced_by

    def get_run(self, run_id: str) -> dict[str, Any]:
        return {"id": run_id, "status": self.status, "line_id": "line-1",
                "context": {"vars": {"topic": "pencils", "invocation_key": "old-key"}}}

    def retry_stage(self, run_id, stage_id, *, actor, actor_id):
        self.calls.append(("retry", run_id, stage_id, actor_id))

    def start(self, line_id, *, variables, project_id, actor, restart_of):
        assert restart_of.startswith("run-")
        self.calls.append(("start", line_id, variables, project_id))
        return {"id": "newrun0123456789"}

    def close_failed(self, run_id, *, actor_id):
        self.calls.append(("close", run_id, actor_id))


def test_failure_text_is_short_readable_and_redacted():
    error = "Traceback (most recent call last):\n  File x\nValueError: bad token=abc123 " + "x" * 500
    text = rfc.failure_text(line_name="Main line", stage_id="render", stage_kind="async_operation",
                            operation="lynewright.execution.executor.submit", error=error,
                            run_id="0123456789abcdef", dashboard_url="https://app.test/runs/0123")
    assert text.startswith("❌ Run stopped: Main line\nStopped at: render\n")
    assert "Operation: lynewright.execution.executor.submit" in text
    error_line = next(line for line in text.splitlines() if line.startswith("Technical details: "))
    assert "Traceback" not in error_line and "abc123" not in error_line and len(error_line) <= 300
    assert "token=[redacted]" in error_line


def test_buttons_fit_telegram_and_decode_round_trip():
    labels = [label for label, _ in rfc.buttons("rfs_0123456789abcdef")]
    assert labels == ["Retry this step", "Retry with another AI provider", "Restart run", "Cancel run"]
    for _label, data in rfc.buttons("rfs_0123456789abcdef"):
        assert len(data.encode()) <= 64
        assert rfc.decode(data)[1] == "rfs_0123456789abcdef"
    assert rfc.decode("f:r:../etc") is None and rfc.decode("c:p:x:1") is None


def test_same_failure_is_prompted_once_and_new_failure_supersedes_old():
    run = f"run-dup-{time.time_ns()}"
    first = rfc.request_failure_prompt(tenant_id=TENANT, project_id=PROJECT, run_id=run,
                                       stage_id="voice", failure_key=f"{run}:voice:1", text="a")
    assert first is not None
    assert rfc.request_failure_prompt(tenant_id=TENANT, project_id=PROJECT, run_id=run,
                                      stage_id="voice", failure_key=f"{run}:voice:1", text="a") is None
    second = rfc.request_failure_prompt(tenant_id=TENANT, project_id=PROJECT, run_id=run,
                                        stage_id="voice", failure_key=f"{run}:voice:2", text="b")
    assert second is not None and rfc.get_session(first["id"])["status"] == "superseded"


class _Chat:
    """A chat whose connection is down until ``up`` is set."""

    def __init__(self) -> None:
        self.up, self.sent = False, []

    async def send(self, _channel, *, connection, chat_ref, message, **_):
        if not self.up:
            raise ConnectionError("no route to the chat")
        self.sent.append(message.text)
        return SimpleNamespace(ok=True, detail="", external_message_id="9")


def _age(session_id: str, seconds: int) -> None:
    from contextlib import closing
    with closing(rfc._db()) as db, db:
        db.execute("UPDATE run_failure_sessions SET updated_at=datetime(updated_at,?) WHERE id=?",
                   (f"-{seconds} seconds", session_id))


@pytest.fixture
def chat(monkeypatch):
    from contextlib import closing
    with closing(rfc._db()) as db, db:
        db.execute("DELETE FROM run_failure_sessions WHERE status IN ('sending','delivering','send_failed')")
    chat = _Chat()
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_: ({"id": "conn_1"}, "42"))
    monkeypatch.setattr(choice_channel, "send_with_retry", chat.send)
    return chat


def _unsent(run_id: str) -> str:
    key = f"{run_id}:{time.time_ns()}"
    assert rfc.notify_line_failure(tenant_id=TENANT, project_id=PROJECT, run_id=run_id, stage_id="render",
                                   failure_key=key, text=f"{run_id} failed") == "send_failed"
    from contextlib import closing
    with closing(rfc._db()) as db:
        return str(db.execute("SELECT id FROM run_failure_sessions WHERE failure_key=?", (key,)).fetchone()["id"])


def _resend(monkeypatch, status: str = "failed") -> int:
    """One sweep, with every run in this state. Returns how many messages arrived."""
    monkeypatch.setattr(rfc, "_still_failed", lambda *_: status == "failed")
    return sum(item["status"] == "open" for item in rfc.recover_stale_deliveries())


def test_a_message_that_could_not_be_sent_is_sent_again_later(chat, monkeypatch):
    session_id = _unsent("run-unsent")
    chat.up = True
    assert _resend(monkeypatch) == 0 and chat.sent == []   # not at once
    _age(session_id, 1000)
    assert _resend(monkeypatch) == 1 and len(chat.sent) == 1 and chat.sent[0].startswith("run-unsent failed")
    assert rfc.get_session(session_id)["status"] == "open"
    _age(session_id, 1000)
    assert _resend(monkeypatch) == 0 and len(chat.sent) == 1


def test_a_message_that_fails_again_keeps_its_next_chance(chat, monkeypatch):
    session_id = _unsent("run-unsent-twice")
    _age(session_id, 1000)
    assert _resend(monkeypatch) == 0
    assert rfc.get_session(session_id)["status"] == "send_failed"
    chat.up = True
    _age(session_id, 1000)
    assert _resend(monkeypatch) == 1


def test_an_unsent_message_is_dropped_when_the_run_fails_again(chat, monkeypatch):
    old = _unsent("run-unsent-again")
    chat.up = True
    assert rfc.notify_line_failure(tenant_id=TENANT, project_id=PROJECT, run_id="run-unsent-again", stage_id="render",
                                   failure_key=f"newer:{time.time_ns()}", text="the newer failure") == "open"
    _age(old, 1000)
    assert _resend(monkeypatch) == 0 and chat.sent == ["the newer failure"]
    assert rfc.get_session(old)["status"] == "superseded"


@pytest.mark.parametrize("status", ["running", "done", "cancelled"])
def test_no_late_message_for_a_run_that_moved_on(chat, monkeypatch, status):
    session_id = _unsent(f"run-unsent-{status}")
    chat.up = True
    _age(session_id, 1000)
    assert _resend(monkeypatch, status) == 0 and chat.sent == []
    assert rfc.get_session(session_id)["status"] == "undelivered"


def test_a_message_older_than_a_day_is_left_alone(chat, monkeypatch):
    session_id = _unsent("run-unsent-old")
    chat.up = True
    _age(session_id, 100_000)
    from contextlib import closing
    with closing(rfc._db()) as db, db:
        db.execute("UPDATE run_failure_sessions SET created_at=datetime(created_at,'-2 days') WHERE id=?", (session_id,))
    assert _resend(monkeypatch) == 0 and chat.sent == []


def test_retry_button_retries_failed_stage_once():
    session = _session("run-retry")
    engine = FakeEngine()
    done = rfc.act(session_id=session["id"], action="retry", link=LINK, engine=engine)
    assert engine.calls == [("retry", "run-retry", "render", "telegram:lnk_1")]
    assert "Retrying step render" in done["message"]
    assert rfc.get_session(session["id"])["status"] == "resolved"
    with pytest.raises(rfc.RunFailureError, match="already handled"):
        rfc.act(session_id=session["id"], action="retry", link=LINK, engine=engine)
    assert len(engine.calls) == 1


def test_restart_button_starts_same_line_with_same_vars_and_fresh_key():
    session = _session("run-restart")
    engine = FakeEngine()
    done = rfc.act(session_id=session["id"], action="restart", link=LINK, engine=engine)
    _, line_id, variables, project_id = engine.calls[0]
    assert (line_id, project_id, variables["topic"]) == ("line-1", PROJECT, "pencils")
    assert variables["invocation_key"] != "old-key" and variables["invocation_key"].startswith("tg-restart-")
    assert done["result"]["new_run_id"] == "newrun0123456789"


def test_a_run_that_was_started_again_elsewhere_is_not_repeated_from_chat():
    engine = FakeEngine()
    engine.replaced_by = "newrun0123456789"
    for action in ("restart", "retry", "retry_provider"):
        session = _session(f"run-replaced-{action}")
        with pytest.raises(rfc.RunFailureError, match="already started again, as run newrun012345"):
            rfc.act(session_id=session["id"], action=action, link=LINK, engine=engine)
        assert rfc.get_session(session["id"])["status"] == "stale"
    assert engine.calls == []
    rfc.act(session_id=_session("run-replaced-cancel")["id"], action="cancel", link=LINK, engine=engine)
    assert engine.calls == [("close", "run-replaced-cancel", "telegram:lnk_1")]


def test_cancel_button_closes_the_failed_run():
    session = _session("run-cancel")
    engine = FakeEngine()
    rfc.act(session_id=session["id"], action="cancel", link=LINK, engine=engine)
    assert engine.calls == [("close", "run-cancel", "telegram:lnk_1")]


@pytest.mark.parametrize("field, value", [("tenant_id", "other"), ("project_id", "other"), ("connection_id", "conn_2")])
def test_only_the_linked_reviewer_of_that_project_and_bot_may_act(field, value):
    session = _session(f"run-auth-{field}")
    engine = FakeEngine()
    with pytest.raises(PermissionError):
        rfc.act(session_id=session["id"], action="retry", link={**LINK, field: value}, engine=engine)
    assert engine.calls == [] and rfc.get_session(session["id"])["status"] == "open"


def test_run_that_moved_on_is_not_touched():
    session = _session("run-moved")
    engine = FakeEngine(status="running")
    with pytest.raises(rfc.RunFailureError, match="no longer failed"):
        rfc.act(session_id=session["id"], action="retry", link=LINK, engine=engine)
    assert engine.calls == [] and rfc.get_session(session["id"])["status"] == "stale"


def test_engine_error_reopens_the_buttons():
    session = _session("run-error")
    engine = FakeEngine()
    engine.retry_stage = lambda *a, **k: (_ for _ in ()).throw(PlatformConflictError("Only a failed stage can be retried."))
    with pytest.raises(rfc.RunFailureError, match="Only a failed stage"):
        rfc.act(session_id=session["id"], action="retry", link=LINK, engine=engine)
    assert rfc.get_session(session["id"])["status"] == "open"


# --- engine integration ------------------------------------------------------

def _engine() -> tuple[ProductionLineEngine, sqlite3.Connection]:
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    engine = ProductionLineEngine(store=PlatformStore(lambda: db), tenant_id=TENANT)
    engine.db.put_line(
        "fail-line", name="Failing line", project_id=PROJECT,
        definition={"stages": [{"id": "check", "kind": "condition",
                                "when": {"path": "run.vars.go", "truthy": True, "action": "stop"}}]},
        enabled=True, actor_id="admin", operation_directory=set(),
    )
    return engine, db


def test_engine_failure_builds_prompt_and_close_failed_cancels(monkeypatch):
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_k: True)
    engine, db = _engine()
    try:
        run = engine.start("fail-line", variables={"go": True, "invocation_key": "k"}, project_id=PROJECT)
        engine._stage_update(run["id"], "check", status="failed", error="Template reference has no value: x")
        db.execute("UPDATE line_runs SET status='failed', current_stage='check' WHERE id=?", (run["id"],))
        db.commit()
        prompt = engine._failure_prompt(run["id"], engine.db.get_line("fail-line"), "check", "https://app.test/runs/x")
        assert prompt["stage_id"] == "check" and prompt["failure_key"].startswith(f"{run['id']}:check:")
        assert prompt["text"].startswith("❌ Run stopped: Failing line\nStopped at: check (step 1 of 1)")
        assert "Published:" not in prompt["text"] and "Template reference has no value" in prompt["text"]
        closed = engine.close_failed(run["id"], actor_id="telegram:lnk_1")
        assert closed["status"] == "cancelled" and closed["timeline"][-1]["type"] == "run.cancelled"
        with pytest.raises(PlatformConflictError):
            engine.close_failed(run["id"])
    finally:
        db.close()


def test_no_linked_chat_falls_back_to_plain_notice(monkeypatch):
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_k: False)
    engine, db = _engine()
    try:
        run = engine.start("fail-line", variables={"go": True}, project_id=PROJECT)
        assert engine._failure_prompt(run["id"], engine.db.get_line("fail-line"), "check", "") is None
    finally:
        db.close()


def test_line_stage_runner_failure_does_not_send_second_dashboard_notice(monkeypatch):
    from app.services import line_runner
    import app.services.notification_gateway as gateway

    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(gateway, "send_notification", fake_send)
    base = {"notify_failure": True, "project_id": PROJECT, "run_key": "rk", "contract": "c", "operation": "o"}
    line_runner._notify_failure({**base, "metadata": {"line_run_id": "r", "stage_id": "s"}})
    assert sent == []
    line_runner._notify_failure({**base, "metadata": {}})
    assert len(sent) == 1


def test_telegram_callback_applies_action_edits_prompt_and_replies(monkeypatch):
    import asyncio
    from app.services import telegram_updates

    session = _session("run-callback")
    sent: list[Any] = []
    answers: list[str] = []

    class Adapter:
        def client_for(self, _connection):
            return SimpleNamespace(answer_callback_query=self.answer)

        async def answer(self, _callback_id, text="", show_alert=False):
            answers.append(text)

        async def send_message(self, *, connection, chat_ref, message):
            sent.append((chat_ref, message))
            return SimpleNamespace(ok=True, detail="", external_message_id="9")

    adapter = Adapter()
    monkeypatch.setattr(telegram_updates, "default_registry", lambda: SimpleNamespace(get=lambda _t: adapter))
    monkeypatch.setattr(telegram_updates, "find_active_link", lambda **_k: LINK)
    engine = FakeEngine()
    real_act = rfc.act
    monkeypatch.setattr(rfc, "act", lambda **kw: real_act(**kw, engine=engine))
    query = {"id": "cb1", "data": f"f:r:{session['id']}", "from": {"id": 5}}
    result = asyncio.run(telegram_updates._handle_callback_query(connection={"id": "conn_1"}, query=query))
    assert result == {"ok": True, "handled": "run_failure_retry"}
    assert engine.calls[0][0] == "retry" and answers == ["Done."]
    edited, reply = sent
    assert edited[1].edit_external_message_id == "7" and edited[1].buttons == ()
    assert reply[0] == "42" and "Retrying step render" in reply[1].text
    again = asyncio.run(telegram_updates._handle_callback_query(connection={"id": "conn_1"}, query=query))
    assert again["rejected"] == "not_applied" and len(engine.calls) == 1
