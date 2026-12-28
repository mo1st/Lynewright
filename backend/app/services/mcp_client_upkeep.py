"""Clean up app registrations that nobody ever connected.

Any app may register itself before a person signs in, so the registration table
is open to the internet. A registration counts as used once a person approved a
connection for it; it is then kept for good, also after the connection ends.
"""
from __future__ import annotations

import sqlite3
import time

from app.config import get_settings

# A person needs a moment between an app registering itself and the consent page
# opening. A registration younger than this is never removed to make room.
GRACE_SECONDS = 3600
_BATCH = 200


def remove_unused(db: sqlite3.Connection, *, older_than_seconds: float) -> int:
    """Delete one bounded batch of never-connected registrations, oldest first."""
    return int(db.execute(
        """DELETE FROM mcp_oauth_clients WHERE client_id IN (
               SELECT c.client_id FROM mcp_oauth_clients c
               WHERE c.created_at < datetime('now', ?)
                 AND NOT EXISTS (SELECT 1 FROM mcp_oauth_grants g WHERE g.client_id=c.client_id)
                 AND c.client_id NOT IN (
                     SELECT r.client_id FROM mcp_oauth_requests r
                     WHERE r.status='pending' AND r.expires_at_epoch>?)
               ORDER BY c.created_at LIMIT ?)""",
        (f"-{int(older_than_seconds)} seconds", time.time(), _BATCH),
    ).rowcount)


def remove_old(db: sqlite3.Connection) -> int:
    return remove_unused(db, older_than_seconds=get_settings().mcp_unused_app_days * 86400)


def has_room(db: sqlite3.Connection) -> bool:
    """Whether one more registration fits under the limit for all clients together.

    A flood of registrations must not lock real apps out until the normal
    clean-up age is reached, so at the limit the oldest unused ones make room.
    """
    limit = get_settings().mcp_max_registered_apps

    def full() -> bool:
        return int(db.execute("SELECT COUNT(*) FROM mcp_oauth_clients").fetchone()[0]) >= limit

    if full():
        remove_unused(db, older_than_seconds=GRACE_SECONDS)
    return not full()
