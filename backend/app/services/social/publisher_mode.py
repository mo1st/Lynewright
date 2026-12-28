"""Per-account selection between Buffer, direct, and disabled publishing."""
from __future__ import annotations

import sqlite3
import time


_MODES = {"buffer", "direct", "disabled"}


class PublisherMode:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS social_publisher_mode (
                account_key TEXT PRIMARY KEY,
                mode TEXT NOT NULL,
                actor TEXT NOT NULL,
                reason TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS social_publisher_mode_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_key TEXT NOT NULL,
                mode TEXT NOT NULL,
                actor TEXT NOT NULL,
                reason TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS social_publisher_mode_history_no_update
                BEFORE UPDATE ON social_publisher_mode_history BEGIN
                    SELECT RAISE(ABORT,'social publisher mode history is append-only');
                END;
            CREATE TRIGGER IF NOT EXISTS social_publisher_mode_history_no_delete
                BEFORE DELETE ON social_publisher_mode_history BEGIN
                    SELECT RAISE(ABORT,'social publisher mode history is append-only');
                END;
            """
        )

    def get(self, account_key: str) -> str:
        row = self.db.execute(
            "SELECT mode FROM social_publisher_mode WHERE account_key=?", (account_key,),
        ).fetchone()
        return str(row[0]) if row is not None else "buffer"

    def set(self, account_key: str, mode: str, *, actor: str, reason: str) -> None:
        if mode not in _MODES:
            raise ValueError("Publisher mode must be 'buffer', 'direct', or 'disabled'.")
        updated_at = time.time()
        with self.db:
            self.db.execute(
                """INSERT INTO social_publisher_mode(account_key,mode,actor,reason,updated_at) VALUES(?,?,?,?,?)
                   ON CONFLICT(account_key) DO UPDATE SET mode=excluded.mode,actor=excluded.actor,
                   reason=excluded.reason,updated_at=excluded.updated_at""",
                (account_key, mode, actor, reason, updated_at),
            )
            self.db.execute(
                "INSERT INTO social_publisher_mode_history(account_key,mode,actor,reason,updated_at) VALUES(?,?,?,?,?)",
                (account_key, mode, actor, reason, updated_at),
            )
