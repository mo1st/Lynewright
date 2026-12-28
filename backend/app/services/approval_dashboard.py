"""The dashboard's view of what assistants asked for, and an administrator's answer to it."""
from __future__ import annotations

import asyncio
import time
from contextlib import closing
from typing import Any

from app.database import get_connection
from app.services.application_logging import log_event
from app.services.approval_preferences import client_names
from app.services.approval_tools import describe
from app.services.interaction_actions import (
    ActionError, answerable_here, assistant_request, get_action, list_assistant_requests, resolve_action_via_api,
)


def _view(action: dict[str, Any], *, names: dict[str, str], now: float) -> dict[str, Any]:
    request = assistant_request(action) or {}
    item = describe(action, now=now)
    why_not = answerable_here(action) if item["state"] == "waiting" else "This question is closed."
    by = str(action.get("resolved_by") or "")
    answered = action.get("status") in {"approved", "rejected"}
    return {
        **{key: item[key] for key in ("project_id", "state", "tool", "question", "asked_at", "open_until", "answered_at",
                                      "usable_until", "reason")},
        "id": action["id"], "assistant": names.get(str(request.get("client_id") or ""), "An assistant"),
        "answered_by": "" if not answered else "Telegram" if action.get("resolved_via") == "telegram" else by or "Dashboard",
        "outcome": str(action.get("use_outcome") or "") or ("unknown" if item["state"] == "used" else ""),
        "can_answer_here": not why_not, "why_not": why_not,
    }


def list_approvals(*, tenant_id: str, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Newest first. ``state`` filters by what the question is worth now, for example ``waiting``."""
    rows = list_assistant_requests(tenant_id=tenant_id, limit=500 if state else limit)
    names = client_names({str((assistant_request(row) or {}).get("client_id") or "") for row in rows})
    now = time.time()
    items = [_view(row, names=names, now=now) for row in rows]
    return [item for item in items if state is None or item["state"] == state][:limit]


async def answer_approval(*, tenant_id: str, action_id: str, decision: str, note: str, person: str) -> dict[str, Any]:
    """Record a signed-in administrator's decision. The assistant that waits for it is woken by the commit."""
    if decision not in {"approve", "reject"}:
        raise ActionError("Choose Approve or Refuse.")
    # Off the event loop: a database that is busy for a moment must not stop every other request.
    action = await asyncio.to_thread(
        _record_answer, tenant_id=tenant_id, action_id=action_id, decision=decision, note=note, person=person)
    await _close_telegram_message(action, approved=decision == "approve")
    return await asyncio.to_thread(_view_one, action)


def _view_one(action: dict[str, Any]) -> dict[str, Any]:
    request = assistant_request(action) or {}
    return _view(action, names=client_names({str(request.get("client_id") or "")}), now=time.time())


def _record_answer(*, tenant_id: str, action_id: str, decision: str, note: str, person: str) -> dict[str, Any]:
    current = get_action(tenant_id=tenant_id, action_id=action_id)
    if current is None or assistant_request(current) is None:
        raise LookupError("Approval request not found.")
    action = resolve_action_via_api(tenant_id=tenant_id, action_id=action_id, decision=decision, resolved_by=person, note=note.strip())
    request = assistant_request(action) or {}
    log_event(level="info", category="interaction", source="dashboard", tenant_id=tenant_id, project_id=action.get("project_id"),
              message=f"Approval request answered in the dashboard: {decision}.",
              details={"event": "interaction.action.resolved", "action_id": action_id, "decision": decision,
                       "tool": request.get("tool"), "answered_by": person})
    return action


async def _close_telegram_message(action: dict[str, Any], *, approved: bool) -> None:
    """Best effort: the buttons in Telegram disappear once the question is answered here."""
    from app.services.clear_messages import settled_text
    from app.services.interaction_channels import default_registry

    if not action.get("prompt_ref"):
        return
    try:
        with closing(get_connection()) as db:
            row = db.execute(
                "SELECT c.* FROM interaction_conversations v JOIN interaction_connections c ON c.id=v.connection_id "
                "WHERE v.id=? AND v.tenant_id=?", (action["conversation_id"], action["tenant_id"])).fetchone()
        if row is not None:
            await default_registry().get(str(row["channel_type"])).answer_action_prompt(  # type: ignore[attr-defined]
                connection=dict(row), prompt_ref=str(action["prompt_ref"]),
                outcome=settled_text(str(action.get("summary") or ""), approved=approved,
                                     outcome=f"{'Approved' if approved else 'Refused'} in the dashboard"))
    except Exception:
        pass


__all__ = ["answer_approval", "list_approvals"]
