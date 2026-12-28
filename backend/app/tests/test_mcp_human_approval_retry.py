from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.services import choice_channel, interaction_actions, interaction_conversations
from app.services import mcp_human_approval as approvals

TOKEN = "123456789:AAEhBP0av28dXkq_Zr3KLmNopQrStUvWxYz"


class FakeTelegram:
    """In-memory stand-in for the interaction action store and Telegram sender."""

    def __init__(self, monkeypatch, results):
        self.rows: list[dict] = []
        self.sent: list[str] = []
        self.results = list(results)
        monkeypatch.setattr(choice_channel, "_telegram_target", lambda **kw: ({"id": "conn"}, "chat"))
        monkeypatch.setattr(interaction_conversations, "list_conversations", lambda **kw: [
            {"id": "conv", "connection_id": "conn", "external_chat_id": "chat", "link_id": "lnk"}])
        monkeypatch.setattr(interaction_actions, "list_actions", self.list_actions)
        monkeypatch.setattr(interaction_actions, "create_action", self.create_action)
        monkeypatch.setattr(interaction_actions, "cancel_action", self.cancel_action)
        monkeypatch.setattr(interaction_actions, "deliver_action", self.deliver_action)

    def list_actions(self, *, tenant_id, limit=100, **kw):
        return list(reversed(self.rows))  # newest first

    def create_action(self, *, payload_ref, summary, **kw):
        row = {"id": f"iax_{len(self.rows)}", "status": "pending", "payload_ref": payload_ref,
               "expires_at_epoch": 9e12, "resolved_by": "", "resolved_via": "", "resolution_note": ""}
        self.rows.append(row)
        return dict(row)

    def cancel_action(self, *, tenant_id, action_id, reason=""):
        row = next(r for r in self.rows if r["id"] == action_id)
        row.update(status="cancelled", resolved_by="system", resolved_via="api", resolution_note=reason)
        return dict(row)

    async def deliver_action(self, *, connection, action, intro_text=""):
        self.sent.append(action["id"])
        outcome = self.results.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return {"send_result": outcome}


def ask(subject=None):
    actor = SimpleNamespace(client_id="c1", tenant_id="t1")
    return asyncio.run(approvals.request_human_approval(
        context=None, actor=actor, tool_name="media.create", project_id="p1",
        subject=subject or {"workspace_id": "w", "revision": 1}, prompt="p",
        telegram_summary="s", channel="telegram"))


def test_delivery_failure_is_retryable_with_a_new_action(monkeypatch):
    fake = FakeTelegram(monkeypatch, [{"ok": False, "detail": "rate limited"}, {"ok": True, "detail": ""}])
    first = ask()
    assert first["status"] == "approval_unavailable" and "rate limited" in first["message"]
    second = ask()
    assert second["status"] == "awaiting_telegram_approval"
    assert second["action_id"] == "iax_1" and len(fake.sent) == 2
    assert [r["status"] for r in fake.rows] == ["cancelled", "pending"]
    # A third call reuses the live pending action instead of sending again.
    assert ask()["action_id"] == "iax_1" and len(fake.sent) == 2


def test_delivery_exception_withdraws_action_and_is_retryable(monkeypatch):
    fake = FakeTelegram(monkeypatch, [RuntimeError("boom " + TOKEN), {"ok": True, "detail": ""}])
    first = ask()
    assert first["status"] == "approval_unavailable" and TOKEN not in first["message"]
    assert fake.rows[0]["status"] == "cancelled"
    assert ask()["status"] == "awaiting_telegram_approval"


def seed(fake, subject, **fields):
    key = approvals._approval_key(tool_name="media.create", actor=SimpleNamespace(client_id="c1"),
                                  project_id="p1", subject=subject)
    row = {"id": f"iax_{len(fake.rows)}", "status": "pending", "payload_ref":
           '{"kind":"mcp_human_approval","key":"%s"}' % key, "expires_at_epoch": 9e12,
           "resolved_by": "", "resolved_via": "", "resolution_note": ""}
    row.update(fields)
    fake.rows.append(row)
    return row


SUBJECT = {"workspace_id": "w", "revision": 1}


@pytest.mark.parametrize("fields", [
    {"status": "cancelled", "resolved_by": "lnk", "resolved_via": "telegram", "resolution_note": ""},
    {"status": "cancelled", "resolved_by": "system", "resolved_via": "api", "resolution_note": "Withdrawn."},
    {"status": "cancelled", "resolved_by": "lnk", "resolved_via": "telegram", "resolution_note": approvals.DELIVERY_FAILED_NOTE},
    {"status": "cancelled", "resolved_by": "admin", "resolved_via": "api", "resolution_note": approvals.DELIVERY_FAILED_NOTE},
])
def test_reviewer_or_other_cancellation_stays_terminal(monkeypatch, fields):
    fake = FakeTelegram(monkeypatch, [])
    row = seed(fake, SUBJECT, **fields)
    assert ask(SUBJECT) == {"status": "cancelled", "action_id": row["id"]}
    assert fake.sent == [] and len(fake.rows) == 1


def test_expired_action_is_not_reused_or_retried_over(monkeypatch):
    fake = FakeTelegram(monkeypatch, [])
    row = seed(fake, SUBJECT, status="approved", expires_at_epoch=1, resolved_by="lnk", resolved_via="telegram")
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda **kw: None)
    assert ask(SUBJECT)["status"] == "approval_unavailable" and row["status"] == "approved"
    assert fake.sent == []


def test_approval_is_bound_to_subject_after_a_failed_delivery(monkeypatch):
    fake = FakeTelegram(monkeypatch, [{"ok": True, "detail": ""}])
    seed(fake, SUBJECT, status="approved", resolved_by="lnk", resolved_via="telegram")
    assert ask(SUBJECT)["status"] == "approved"
    other = ask({"workspace_id": "w", "revision": 2})
    assert other["status"] == "awaiting_telegram_approval" and len(fake.sent) == 1


def test_failure_detail_is_redacted_in_log_and_message(monkeypatch, caplog):
    detail = f"Bad Request: https://api.telegram.org/bot{TOKEN}/sendMessage chat_id=-1001234567890 failed"
    FakeTelegram(monkeypatch, [{"ok": False, "detail": detail}])
    with caplog.at_level(logging.WARNING, logger=approvals.logger.name):
        result = ask()
    text = result["message"] + caplog.text
    assert "failed" in text
    for secret in (TOKEN, TOKEN.split(":")[1], "123456789", "1001234567890"):
        assert secret not in text
    assert len(approvals._redact_delivery_detail("ab " * 1000)) == 200
