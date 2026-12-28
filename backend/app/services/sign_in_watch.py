"""Remember where each person signs in from, and tell them about a new place.

A remembered address has two uses: a sign-in from any other address sends a
short notice, and guessing from elsewhere cannot lock the person out at an
address they already use.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from typing import Any

from app.config import get_settings
from app.database import get_connection, init_db
from app.services.application_logging import log_event
from app.services.client_address import visitor_key

EVENT_CLASS = "security"


def is_known(email: str, address: str) -> bool:
    init_db()
    with closing(get_connection()) as db:
        return db.execute(
            """SELECT 1 FROM sign_in_addresses a JOIN users u ON u.id=a.user_id
               WHERE u.email=? AND a.address=? AND a.last_seen_at>=datetime('now', ?)""",
            (email.strip().lower(), visitor_key(address), _memory()),
        ).fetchone() is not None


def remember(user_id: int, address: str) -> str:
    """Record a successful sign-in. Returns "new" for an address not used before, "first" when none
    was remembered for this person at all, and "" for a known one."""
    init_db()
    with closing(get_connection()) as db, db:
        db.execute("DELETE FROM sign_in_addresses WHERE last_seen_at<datetime('now', ?)", (_memory(),))
        first = db.execute("SELECT 1 FROM sign_in_addresses WHERE user_id=? LIMIT 1", (int(user_id),)).fetchone() is None
        added = db.execute(
            "INSERT OR IGNORE INTO sign_in_addresses(user_id,address) VALUES(?,?)",
            (int(user_id), visitor_key(address)),
        ).rowcount == 1
        if not added:
            db.execute(
                "UPDATE sign_in_addresses SET last_seen_at=CURRENT_TIMESTAMP WHERE user_id=? AND address=?",
                (int(user_id), visitor_key(address)),
            )
    return "" if not added else "first" if first else "new"


def _memory() -> str:
    return f"-{get_settings().sign_in_address_memory_days} days"


def announce(user: dict[str, Any], address: str, *, first: bool = False) -> None:
    """Log a sign-in from a new address and send the notice. Never raises: the person is already signed in."""
    log_event(
        level="info", category="auth", source="auth.login",
        message=f"{user['email']} signed in from a new address.",
        details={"ip": address, "email": user["email"]}, request_path="/api/auth/login",
    )
    if not get_settings().sign_in_notice_enabled:
        return
    try:
        _send(user, address, first=first)
    except Exception as exc:
        log_event(
            level="warning", category="auth", source="auth.login",
            message="The notice about a sign-in from a new address could not be sent.",
            details={"email": user["email"], "error": str(exc)[:300]}, request_path="/api/auth/login",
        )


def _send(user: dict[str, Any], address: str, *, first: bool) -> None:
    from app.services.notification_gateway import send_notification
    from app.services.tenancy import list_user_tenants

    # The first remembered address proves nothing: it is most likely the person's usual place.
    where = (f"signed in from {address}. From now on Lynewright remembers these addresses and tells you about a new one."
             if first else f"signed in from {address}, an address not used before.")
    for tenant in list_user_tenants(int(user["id"])):
        for project_id in _projects(tenant):
            outcome = asyncio.run(send_notification(
                tenant_id=str(tenant["id"]), project_id=project_id, event_class=EVENT_CLASS,
                title="New sign-in",
                body=(
                    f"{user['email']} {where}\n"
                    "If this was not you, change the password in Account and disconnect your AI apps."
                ),
                actor="system",
            ))
            if any(result.get("status") in {"sent", "silent", "queued_digest"} for result in outcome["results"]):
                return


def _projects(tenant: dict[str, Any]) -> list[str]:
    """Projects that can reach a person: a chosen route for these notices first, then any linked chat."""
    from app.services.interaction_conversations import list_conversations
    from app.services.notification_gateway import list_routes

    tenant_id = str(tenant["id"])
    routed = [str(route["project_id"]) for route in list_routes(tenant_id=tenant_id)
              if route["event_class"] == EVENT_CLASS]
    linked = [str(chat["project_id"]) for chat in list_conversations(tenant_id=tenant_id)]
    return list(dict.fromkeys(routed + linked))
