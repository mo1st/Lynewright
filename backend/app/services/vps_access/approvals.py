"""Bind a human decision to the exact content that was shown, and accept it only once.

The same check runs where the change happens (writer and action units), never only in the MCP process. The hash
covers everything the person saw, so an edited, stale, expired or repeated approval is refused.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
from typing import Any, Callable

MAX_APPROVAL_AGE_SECONDS = 15 * 60
CLOCK_SKEW_SECONDS = 60
MIN_KEY_BYTES = 32
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_IDENTITY = re.compile(r"^[^\x00-\x1f\x7f]{1,200}$")


class ApprovalRefused(ValueError):
    """The approval does not authorize this content. ``code`` is safe to show."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def content_hash(subject: dict[str, Any]) -> str:
    return hashlib.sha256(canonical({key: value for key, value in subject.items() if key != "content_hash"})).hexdigest()


def seal(subject: dict[str, Any]) -> dict[str, Any]:
    return {**subject, "content_hash": content_hash(subject)}


def sign_receipt(key: bytes, *, scope: str, content_hash: str, decision_id: str, approved_by: str,
                 approved_at: float) -> str:
    """Signature made by the process that received the person's tap (see docs/vps-control.md)."""
    if len(key) < MIN_KEY_BYTES:
        raise ValueError("The approval key is too short.")
    message = canonical({
        "v": 1, "scope": scope, "content_hash": content_hash, "decision_id": decision_id,
        "approved_by": approved_by, "approved_at": float(approved_at),
    })
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def read_key(path: str) -> bytes:
    with open(path, "rb") as source:
        key = source.read(4097).strip()
    if not MIN_KEY_BYTES <= len(key) <= 4096:
        raise ValueError("The approval key file must hold 32 to 4096 bytes.")
    return key


def configured_key() -> bytes | None:
    """The key systemd loaded for this unit, when the installation requires signed approvals."""
    if os.environ.get("LW_VPS_SIGNED_APPROVALS") != "1":
        return None
    return read_key(os.path.join(os.environ["CREDENTIALS_DIRECTORY"], "approval.key"))


class ApprovalGate:
    def __init__(self, db: sqlite3.Connection, *, key: bytes | None = None, now: Callable[[], float] = time.time,
                 max_age: float = MAX_APPROVAL_AGE_SECONDS) -> None:
        self.db, self.key, self.now, self.max_age = db, key, now, max_age
        self.ensure_schema(db)

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS vps_approval_uses (
            decision_id TEXT PRIMARY KEY, scope TEXT NOT NULL, content_hash TEXT NOT NULL,
            approved_by TEXT NOT NULL, used_at REAL NOT NULL)""")

    def check(self, *, scope: str, subject: dict[str, Any], approval: Any, required: bool) -> dict[str, Any]:
        """Return the approval to record, or raise. Does not spend it."""
        current = float(self.now())
        expected = content_hash(subject)
        if subject.get("content_hash") != expected:
            raise ApprovalRefused("approval_content_changed")
        if subject.get("expires_at") is not None and current >= float(subject["expires_at"]):
            raise ApprovalRefused("prepared_change_expired")
        if not required:
            # Decided by the root-owned policy file only; policy.py refuses this for production.
            return {"approved_by": "policy:approval-none", "decision_id": "policy:" + scope, "approved_at": current,
                    "scope": scope, "content_hash": expected}
        if not isinstance(approval, dict):
            raise ApprovalRefused("approval_required")
        approved_by, decision_id = approval.get("approved_by"), approval.get("decision_id")
        if any(not isinstance(item, str) or not _IDENTITY.fullmatch(item) for item in (approved_by, decision_id)):
            raise ApprovalRefused("approval_required")
        if decision_id.startswith("policy:") or approved_by.startswith("policy:"):
            raise ApprovalRefused("approval_required")
        if approval.get("scope") != scope:
            raise ApprovalRefused("approval_scope_mismatch")
        shown = approval.get("content_hash")
        if not isinstance(shown, str) or not _DIGEST.fullmatch(shown) or not hmac.compare_digest(shown, expected):
            raise ApprovalRefused("approval_content_changed")
        approved_at = approval.get("approved_at")
        if type(approved_at) not in {int, float} or not math.isfinite(approved_at):
            raise ApprovalRefused("approval_required")
        if (approved_at > current + CLOCK_SKEW_SECONDS or approved_at < current - self.max_age
                or approved_at < float(subject["prepared_at"]) - CLOCK_SKEW_SECONDS):
            raise ApprovalRefused("approval_expired")
        if self.key is not None:
            signature = approval.get("signature")
            wanted = sign_receipt(self.key, scope=scope, content_hash=expected, decision_id=decision_id,
                                  approved_by=approved_by, approved_at=approved_at)
            if not isinstance(signature, str) or not signature:
                raise ApprovalRefused("signed_approval_required")
            if not hmac.compare_digest(signature.encode("utf-8", "replace"), wanted.encode("ascii")):
                raise ApprovalRefused("approval_signature_invalid")
        if self.db.execute("SELECT 1 FROM vps_approval_uses WHERE decision_id=?", (decision_id,)).fetchone():
            raise ApprovalRefused("approval_already_used")
        checked = {"approved_by": approved_by, "decision_id": decision_id, "approved_at": float(approved_at),
                   "scope": scope, "content_hash": expected}
        # The action unit checks the same signature again, so it must be passed on.
        return checked if self.key is None else {**checked, "signature": approval["signature"]}

    def spend(self, approval: dict[str, Any]) -> None:
        """Record the decision as used. The primary key makes a concurrent second use fail."""
        if approval["decision_id"].startswith("policy:"):
            return  # No person decided; the change's own single-use state protects it.
        try:
            with self.db:
                self.db.execute("INSERT INTO vps_approval_uses VALUES(?,?,?,?,?)", (
                    approval["decision_id"], approval["scope"], approval["content_hash"], approval["approved_by"],
                    float(self.now())))
        except sqlite3.IntegrityError as exc:
            raise ApprovalRefused("approval_already_used") from exc


__all__ = ["ApprovalGate", "ApprovalRefused", "MAX_APPROVAL_AGE_SECONDS", "canonical", "configured_key", "content_hash", "read_key",
           "seal", "sign_receipt"]
