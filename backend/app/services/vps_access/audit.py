from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
import time
from typing import Any, Callable

from app.services.vps_access.redaction import redact_text


_ZERO_HASH = "0" * 64


def _safe_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)[0]
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            safe[redact_text(str(key))[0]] = _safe_value(item)
        return safe
    if isinstance(value, (list, tuple)):
        return [_safe_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value))[0]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _row_json(
    audit_id: str,
    occurred_at: float,
    actor: str,
    tool: str,
    project_id: str,
    target: str,
    outcome: str,
    detail: dict[str, Any],
) -> str:
    return _json({
        "audit_id": audit_id,
        "occurred_at": occurred_at,
        "actor": actor,
        "tool": tool,
        "project_id": project_id,
        "target": target,
        "outcome": outcome,
        "detail": detail,
    })


_NO_DELETE_TRIGGER = """
    CREATE TRIGGER IF NOT EXISTS vps_audit_no_delete
    BEFORE DELETE ON vps_audit
    BEGIN
        SELECT RAISE(ABORT, 'vps_audit is append-only');
    END
"""


class AuditLog:
    def __init__(self, db: sqlite3.Connection, *, now: Callable[[], float] = time.time) -> None:
        self.db = db
        self.now = now
        self.ensure_schema(db)

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.execute("""
            CREATE TABLE IF NOT EXISTS vps_audit (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                audit_id TEXT NOT NULL UNIQUE,
                occurred_at REAL NOT NULL,
                actor TEXT NOT NULL,
                tool TEXT NOT NULL,
                project_id TEXT NOT NULL,
                target TEXT NOT NULL,
                outcome TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                row_hash TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TRIGGER IF NOT EXISTS vps_audit_no_update
            BEFORE UPDATE ON vps_audit
            BEGIN
                SELECT RAISE(ABORT, 'vps_audit is append-only');
            END
        """)
        db.execute(_NO_DELETE_TRIGGER)
        # After retention pruning, the chain restarts from the hash of the last removed row.
        db.execute("""
            CREATE TABLE IF NOT EXISTS vps_audit_anchor (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                through_sequence INTEGER NOT NULL,
                through_hash TEXT NOT NULL
            )
        """)

    def prune(self, *, older_than: float, keep_rows: int, actor: str = "reader") -> int:
        """Remove the oldest prefix of rows (by age or count); retained rows keep their time and hash."""
        db = self.db
        (total,) = db.execute("SELECT COUNT(*) FROM vps_audit").fetchone()
        (first_recent,) = db.execute(
            "SELECT MIN(sequence) FROM vps_audit WHERE occurred_at >= ?", (older_than,)
        ).fetchone()
        if first_recent is None:
            (by_age,) = db.execute("SELECT MAX(sequence) FROM vps_audit").fetchone()
        else:
            (by_age,) = db.execute(
                "SELECT MAX(sequence) FROM vps_audit WHERE sequence < ?", (first_recent,)
            ).fetchone()
        by_count = None
        if total > keep_rows:
            row = db.execute(
                "SELECT sequence FROM vps_audit ORDER BY sequence DESC LIMIT 1 OFFSET ?", (keep_rows,)
            ).fetchone()
            by_count = row[0] if row else None
        through = max((value for value in (by_age, by_count) if value is not None), default=None)
        if through is None:
            return 0
        (through_hash,) = db.execute(
            "SELECT row_hash FROM vps_audit WHERE sequence = ?", (through,)
        ).fetchone()
        inside = db.in_transaction
        db.execute("SAVEPOINT vps_audit_prune" if inside else "BEGIN IMMEDIATE")
        try:
            removed = db.execute(
                "SELECT COUNT(*) FROM vps_audit WHERE sequence <= ?", (through,)
            ).fetchone()[0]
            db.execute("DROP TRIGGER IF EXISTS vps_audit_no_delete")
            db.execute("DELETE FROM vps_audit WHERE sequence <= ?", (through,))
            db.execute(_NO_DELETE_TRIGGER)
            db.execute(
                "INSERT INTO vps_audit_anchor (id, through_sequence, through_hash) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET through_sequence = excluded.through_sequence, "
                "through_hash = excluded.through_hash",
                (through, through_hash),
            )
            self.record(actor=actor, tool="audit.prune_checkpoint", project_id="*", target="retention",
                        outcome="success", detail={"through_sequence": through, "through_hash": through_hash,
                                                   "removed_rows": removed})
            db.execute("RELEASE vps_audit_prune" if inside else "COMMIT")
        except BaseException:
            if inside:
                db.execute("ROLLBACK TO vps_audit_prune")
                db.execute("RELEASE vps_audit_prune")
            else:
                db.rollback()
            raise
        return removed

    def record(
        self,
        *,
        actor: str,
        tool: str,
        project_id: str,
        target: str,
        outcome: str,
        detail: dict,
    ) -> str:
        if not isinstance(detail, dict):
            raise TypeError("Audit detail must be a dictionary.")
        fields = [redact_text(str(value or ""))[0] for value in (actor, tool, project_id, target, outcome)]
        safe_actor, safe_tool, safe_project, safe_target, safe_outcome = fields
        safe_detail = _safe_value(detail)
        occurred_at = float(self.now())
        if not math.isfinite(occurred_at):
            raise ValueError("Audit time must be finite.")
        audit_id = "aud_" + secrets.token_hex(16)
        inside_transaction = self.db.in_transaction
        marker = "vps_audit_record"
        self.db.execute(f"SAVEPOINT {marker}" if inside_transaction else "BEGIN IMMEDIATE")
        try:
            previous = self.db.execute(
                "SELECT row_hash FROM vps_audit ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(previous[0]) if previous else _ZERO_HASH
            detail_json = _json(safe_detail)
            payload_json = _row_json(
                audit_id, occurred_at, safe_actor, safe_tool, safe_project,
                safe_target, safe_outcome, safe_detail,
            )
            row_hash = hashlib.sha256((prev_hash + payload_json).encode("utf-8")).hexdigest()
            self.db.execute(
                "INSERT INTO vps_audit "
                "(audit_id,occurred_at,actor,tool,project_id,target,outcome,detail_json,prev_hash,row_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (audit_id, occurred_at, safe_actor, safe_tool, safe_project, safe_target,
                 safe_outcome, detail_json, prev_hash, row_hash),
            )
            self.db.execute(f"RELEASE {marker}" if inside_transaction else "COMMIT")
        except BaseException:
            if inside_transaction:
                self.db.execute(f"ROLLBACK TO {marker}")
                self.db.execute(f"RELEASE {marker}")
            else:
                self.db.rollback()
            raise
        return audit_id

    def head(self) -> tuple[int, str]:
        """Sequence and hash of the newest row, for anchoring the chain outside this database."""
        row = self.db.execute("SELECT sequence, row_hash FROM vps_audit ORDER BY sequence DESC LIMIT 1").fetchone()
        return (int(row[0]), str(row[1])) if row else (0, _ZERO_HASH)

    def verify_chain(self) -> bool:
        try:
            rows = self.db.execute(
                "SELECT audit_id,occurred_at,actor,tool,project_id,target,outcome,"
                "detail_json,prev_hash,row_hash FROM vps_audit ORDER BY sequence"
            ).fetchall()
            anchor = self.db.execute(
                "SELECT through_sequence, through_hash FROM vps_audit_anchor WHERE id = 1"
            ).fetchone()
            previous = str(anchor[1]) if anchor else _ZERO_HASH
            if anchor and rows and self.db.execute(
                "SELECT MIN(sequence) FROM vps_audit"
            ).fetchone()[0] <= int(anchor[0]):
                return False
            for row in rows:
                audit_id, occurred_at, actor, tool, project_id, target, outcome, detail_json, prev_hash, row_hash = row
                detail = json.loads(detail_json)
                if not isinstance(detail, dict) or _json(detail) != detail_json or prev_hash != previous:
                    return False
                payload_json = _row_json(
                    audit_id, float(occurred_at), actor, tool, project_id, target, outcome, detail,
                )
                expected = hashlib.sha256((previous + payload_json).encode("utf-8")).hexdigest()
                if row_hash != expected:
                    return False
                previous = row_hash
            return True
        except (TypeError, ValueError, sqlite3.Error, json.JSONDecodeError):
            return False
