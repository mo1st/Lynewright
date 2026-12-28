"""Durable state and idempotency for social publication attempts."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from app.services.social.errors import SocialError


STATES = ("prepared", "uploading", "processing", "publish_requested", "confirmed", "failed", "needs_review", "unknown")
_TRANSITIONS = {
    "prepared": {"uploading", "failed", "needs_review"},
    # Reconcile may find the post of an upload whose end was never recorded.
    "uploading": {"processing", "publish_requested", "confirmed", "failed", "needs_review", "unknown"},
    "processing": {"publish_requested", "confirmed", "failed", "needs_review", "unknown"},
    "publish_requested": {"confirmed", "processing", "failed", "needs_review", "unknown"},
    "unknown": {"confirmed", "processing", "needs_review", "failed"},
    # Reconcile goes on with a reviewed entry once the provider shows the post; transition()
    # still requires a remote post id and verified=True for "confirmed".
    "needs_review": {"prepared", "processing", "confirmed"},
    "confirmed": set(),
    "failed": set(),
}
_ENTRY_COLUMNS = (
    "entry_id", "content_id", "variant_id", "platform", "account_key", "publisher",
    "media_hash", "metadata_hash", "idempotency_key", "remote_upload_id", "remote_post_id",
    "state", "attempts", "last_error", "verified_at", "created_at", "updated_at",
)
# Longer than the longest single provider call (900 s); the holder renews it while it works, so a
# stopped process blocks its account no longer than this.
LOCK_SECONDS = 1200.0


class IllegalTransition(Exception):
    pass


class DuplicatePublication(Exception):
    pass


@dataclass
class LedgerEntry:
    entry_id: str
    content_id: str
    variant_id: str
    platform: str
    account_key: str
    publisher: str
    media_hash: str
    metadata_hash: str
    idempotency_key: str
    remote_upload_id: str | None
    remote_post_id: str | None
    state: str
    attempts: int
    last_error: dict[str, Any] | None
    verified_at: float | None
    created_at: float
    updated_at: float


@contextmanager
def _immediate(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _mapping(row: sqlite3.Row | tuple[Any, ...] | None, columns: tuple[str, ...]) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row) if hasattr(row, "keys") else dict(zip(columns, row))


def _entry(row: sqlite3.Row | tuple[Any, ...] | None) -> LedgerEntry | None:
    value = _mapping(row, _ENTRY_COLUMNS)
    if value is None:
        return None
    raw_error = value["last_error"]
    return LedgerEntry(
        entry_id=str(value["entry_id"]), content_id=str(value["content_id"]),
        variant_id=str(value["variant_id"]), platform=str(value["platform"]),
        account_key=str(value["account_key"]), publisher=str(value["publisher"]),
        media_hash=str(value["media_hash"]), metadata_hash=str(value["metadata_hash"]),
        idempotency_key=str(value["idempotency_key"]),
        remote_upload_id=value["remote_upload_id"], remote_post_id=value["remote_post_id"],
        state=str(value["state"]), attempts=int(value["attempts"]),
        last_error=json.loads(raw_error) if raw_error else None,
        verified_at=float(value["verified_at"]) if value["verified_at"] is not None else None,
        created_at=float(value["created_at"]),
        updated_at=float(value["updated_at"]),
    )


class LedgerService:
    def __init__(self, db: sqlite3.Connection, *, now: Callable[[], float] = time.time) -> None:
        self.db = db
        self.now = now
        self._lock_holders: dict[str, str] = {}

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS social_ledger (
                entry_id TEXT PRIMARY KEY,
                content_id TEXT NOT NULL,
                variant_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                account_key TEXT NOT NULL,
                publisher TEXT NOT NULL,
                media_hash TEXT NOT NULL,
                metadata_hash TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                remote_upload_id TEXT,
                remote_post_id TEXT,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error JSON,
                verified_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                UNIQUE(content_id,variant_id,platform,account_key)
            );
            CREATE INDEX IF NOT EXISTS idx_social_ledger_state ON social_ledger(state,created_at);
            CREATE TABLE IF NOT EXISTS social_ledger_events (
                entry_id TEXT NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                at REAL NOT NULL,
                detail_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_social_ledger_events_entry ON social_ledger_events(entry_id);
            CREATE TRIGGER IF NOT EXISTS social_ledger_events_no_update
                BEFORE UPDATE ON social_ledger_events BEGIN
                    SELECT RAISE(ABORT,'social ledger events are append-only');
                END;
            CREATE TRIGGER IF NOT EXISTS social_ledger_events_no_delete
                BEFORE DELETE ON social_ledger_events BEGIN
                    SELECT RAISE(ABORT,'social ledger events are append-only');
                END;
            CREATE TABLE IF NOT EXISTS social_account_locks (
                account_key TEXT PRIMARY KEY,
                holder TEXT NOT NULL,
                expires_at REAL NOT NULL
            );
            """
        )

    @staticmethod
    def make_idempotency_key(content_id: str, variant_id: str, platform: str, account_key: str, media_hash: str) -> str:
        source = "|".join((content_id, variant_id, platform, account_key, media_hash))
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    def prepare(
        self,
        *,
        content_id: str,
        variant_id: str,
        platform: str,
        account_key: str,
        publisher: str,
        media_hash: str,
        metadata_hash: str,
    ) -> LedgerEntry:
        if platform not in {"youtube", "facebook", "instagram"}:
            raise ValueError("Unknown social platform.")
        if publisher not in {"direct", "buffer"}:
            raise ValueError("Publisher must be 'direct' or 'buffer'.")
        identity = (content_id, variant_id, platform, account_key)
        key = self.make_idempotency_key(*identity, media_hash)
        select_entry = f"SELECT {','.join(_ENTRY_COLUMNS)} FROM social_ledger "
        with _immediate(self.db):
            existing = _entry(self.db.execute(
                select_entry + "WHERE content_id=? AND variant_id=? AND platform=? AND account_key=?",
                identity,
            ).fetchone())
            if existing is not None:
                if existing.publisher != publisher and "buffer" in {existing.publisher, publisher}:
                    raise DuplicatePublication("Buffer and direct publishing cannot target the same variant and account.")
                if existing.idempotency_key != key:
                    raise DuplicatePublication("A publication already exists for this content variant and account.")
                return existing
            by_key = _entry(self.db.execute(select_entry + "WHERE idempotency_key=?", (key,)).fetchone())
            if by_key is not None:
                raise DuplicatePublication("The idempotency key already belongs to another publication.")
            now = float(self.now())
            entry = LedgerEntry(
                entry_id="pub_" + uuid.uuid4().hex, content_id=content_id, variant_id=variant_id,
                platform=platform, account_key=account_key, publisher=publisher,
                media_hash=media_hash, metadata_hash=metadata_hash, idempotency_key=key,
                remote_upload_id=None, remote_post_id=None, state="prepared", attempts=0,
                last_error=None, verified_at=None, created_at=now, updated_at=now,
            )
            values = [getattr(entry, column) for column in _ENTRY_COLUMNS]
            self.db.execute(
                f"INSERT INTO social_ledger ({','.join(_ENTRY_COLUMNS)}) VALUES ({','.join('?' for _ in _ENTRY_COLUMNS)})",
                values,
            )
            self.db.execute(
                "INSERT INTO social_ledger_events(entry_id,from_state,to_state,at,detail_json) VALUES(?,NULL,'prepared',?,'{}')",
                (entry.entry_id, now),
            )
            return entry

    def get(self, entry_id: str) -> LedgerEntry:
        row = _entry(self.db.execute(
            f"SELECT {','.join(_ENTRY_COLUMNS)} FROM social_ledger WHERE entry_id=?", (entry_id,),
        ).fetchone())
        if row is None:
            raise KeyError(entry_id)
        return row

    def find_same_media(
        self, *, platform: str, account_key: str, media_hash: str, exclude_content_id: str,
        since: float | None = None,
    ) -> list[LedgerEntry]:
        """Entries for the same video bytes on the same account under another publication that may
        already be public: a post id, a publish requested/confirmed/unknown, an upload in flight, or
        any YouTube upload. Failed entries and unpublished Meta containers do not count."""
        query = (
            f"SELECT {','.join(_ENTRY_COLUMNS)} FROM social_ledger WHERE platform=? AND account_key=?"
            " AND media_hash=? AND content_id<>? ORDER BY created_at,entry_id"
        )
        rows = self.db.execute(query, (platform, account_key, media_hash, exclude_content_id)).fetchall()
        entries = [entry for entry in (_entry(row) for row in rows) if entry is not None]
        def may_exist_remotely(entry: LedgerEntry) -> bool:
            # Uploads made before the account's current connection went to whatever channel/page
            # was connected then (for example a different YouTube channel), so they do not count.
            if since is not None and entry.created_at < since:
                return False
            if entry.state == "failed":
                return False
            if entry.remote_post_id or entry.state in {"publish_requested", "confirmed", "unknown", "uploading"}:
                return True
            # A YouTube upload is a video as soon as it exists, and a Facebook Reel is published by
            # its upload's finish step. An Instagram container is not public until media_publish,
            # and abandoned containers expire on their own.
            return platform in {"youtube", "facebook"} and bool(entry.remote_upload_id)

        return [entry for entry in entries if may_exist_remotely(entry)]

    def other_posts(self, entry: LedgerEntry) -> frozenset[str]:
        """The ids the platform gave to the other publications of this account."""
        rows = self.db.execute(
            "SELECT remote_upload_id,remote_post_id FROM social_ledger WHERE account_key=? AND entry_id<>?",
            (entry.account_key, entry.entry_id),
        ).fetchall()
        return frozenset(str(value) for row in rows for value in row if value)

    def find(self, *, content_id: str, variant_id: str | None = None) -> list[LedgerEntry]:
        query = f"SELECT {','.join(_ENTRY_COLUMNS)} FROM social_ledger WHERE content_id=?"
        params: tuple[Any, ...] = (content_id,)
        if variant_id is not None:
            query += " AND variant_id=?"
            params += (variant_id,)
        query += " ORDER BY created_at,entry_id"
        entries = [_entry(row) for row in self.db.execute(query, params).fetchall()]
        return [entry for entry in entries if entry is not None]

    def transition(
        self,
        entry_id: str,
        to_state: str,
        *,
        remote_upload_id: str | None = None,
        remote_post_id: str | None = None,
        error: dict[str, Any] | None = None,
        verified: bool = False,
    ) -> LedgerEntry:
        """Move an entry to its next state. An empty remote_upload_id forgets the stored one."""
        with _immediate(self.db):
            current = self.get(entry_id)
            # shortcut: transition has no caller authorization signal; add one if the ledger must enforce reconcile and operator-retry gates.
            if to_state not in STATES or to_state not in _TRANSITIONS.get(current.state, set()):
                raise IllegalTransition(f"Cannot transition social publication from {current.state!r} to {to_state!r}.")
            next_remote_post_id = remote_post_id if remote_post_id is not None else current.remote_post_id
            if to_state == "confirmed" and (not next_remote_post_id or verified is not True):
                raise IllegalTransition("A confirmed publication requires a remote post id and verified=True.")
            now = float(self.now())
            safe_error = self._safe_error(error) if error is not None else None
            # Progress answers an earlier error; every other change keeps it as the reason.
            kept_error = None if to_state in {"processing", "publish_requested", "confirmed"} else current.last_error
            last_error = safe_error if error is not None else kept_error
            self.db.execute(
                """UPDATE social_ledger SET remote_upload_id=?,remote_post_id=?,state=?,last_error=?,
                   verified_at=?,updated_at=? WHERE entry_id=?""",
                (
                    (remote_upload_id if remote_upload_id is not None else current.remote_upload_id) or None,
                    next_remote_post_id, to_state,
                    json.dumps(last_error, sort_keys=True, ensure_ascii=False, separators=(",", ":")) if last_error is not None else None,
                    now if verified else current.verified_at, now, entry_id,
                ),
            )
            detail = {"error": safe_error} if safe_error is not None else {}
            self.db.execute(
                "INSERT INTO social_ledger_events(entry_id,from_state,to_state,at,detail_json) VALUES(?,?,?,?,?)",
                (entry_id, current.state, to_state, now, json.dumps(detail, sort_keys=True, separators=(",", ":"))),
            )
            return self.get(entry_id)

    @staticmethod
    def _safe_error(error: dict[str, Any]) -> dict[str, str]:
        if not isinstance(error, dict):
            raise ValueError("Social ledger errors must be objects.")
        code = str(error.get("code") or "unknown")
        return {"code": code, "message": str(SocialError(code, str(error.get("message") or "")).to_safe_dict()["message"])}

    def record_error(self, entry_id: str, error: dict[str, Any]) -> LedgerEntry:
        """Store why an entry does not move on. Its state and its time of change stay as they are."""
        safe_error = self._safe_error(error)
        with _immediate(self.db):
            self.db.execute(
                "UPDATE social_ledger SET last_error=? WHERE entry_id=? AND state NOT IN ('confirmed','failed')",
                (json.dumps(safe_error, sort_keys=True, ensure_ascii=False, separators=(",", ":")), entry_id),
            )
            return self.get(entry_id)

    def keep_upload(self, entry_id: str, remote_upload_id: str) -> LedgerEntry:
        """Store the provider's id of a running upload before its end is known."""
        with _immediate(self.db):
            if not self.db.execute(
                "UPDATE social_ledger SET remote_upload_id=?,updated_at=? WHERE entry_id=? AND state='uploading'",
                (remote_upload_id, float(self.now()), entry_id),
            ).rowcount:
                raise IllegalTransition("Another call changed this publication during its upload.")
            return self.get(entry_id)

    def starts(self, entry_id: str) -> int:
        """How often this entry was started; one start may hold several attempts."""
        return int(self.db.execute(
            "SELECT COUNT(*) FROM social_ledger_events WHERE entry_id=? AND from_state='prepared' AND to_state='uploading'",
            (entry_id,),
        ).fetchone()[0])

    def bump_attempt(self, entry_id: str) -> LedgerEntry:
        with _immediate(self.db):
            current = self.get(entry_id)
            self.db.execute(
                "UPDATE social_ledger SET attempts=attempts+1,updated_at=? WHERE entry_id=?",
                (float(self.now()), entry_id),
            )
            return self.get(current.entry_id)

    @contextmanager
    def lock(self, account_key: str) -> Iterator[None]:
        holder = uuid.uuid4().hex
        with _immediate(self.db):
            now = float(self.now())
            row = self.db.execute(
                "SELECT expires_at FROM social_account_locks WHERE account_key=?", (account_key,),
            ).fetchone()
            expires_at = float(row[0]) if row is not None else None
            if expires_at is not None and expires_at > now:
                raise SocialError("rate_limited", "Another publication currently holds this account lock.", retry_after=expires_at - now)
            if expires_at is None:
                self.db.execute(
                    "INSERT INTO social_account_locks(account_key,holder,expires_at) VALUES(?,?,?)",
                    (account_key, holder, now + LOCK_SECONDS),
                )
            else:
                self.db.execute(
                    "UPDATE social_account_locks SET holder=?,expires_at=? WHERE account_key=?",
                    (holder, now + LOCK_SECONDS, account_key),
                )
        self._lock_holders[account_key] = holder
        try:
            yield
        finally:
            if self._lock_holders.get(account_key) == holder:
                del self._lock_holders[account_key]
            with _immediate(self.db):
                self.db.execute(
                    "DELETE FROM social_account_locks WHERE account_key=? AND holder=?",
                    (account_key, holder),
                )

    def renew_lock(self, account_key: str) -> None:
        """Keep the lock this ledger holds for another full period; stop once another call has taken it over."""
        holder = self._lock_holders.get(account_key)
        if holder is None:
            return
        with _immediate(self.db):
            kept = self.db.execute(
                "UPDATE social_account_locks SET expires_at=? WHERE account_key=? AND holder=?",
                (float(self.now()) + LOCK_SECONDS, account_key, holder),
            ).rowcount
        if not kept:
            raise SocialError("rate_limited", "Another publication took over this account lock.", retryable=False)

    def pending(self) -> list[LedgerEntry]:
        rows = self.db.execute(
            f"SELECT {','.join(_ENTRY_COLUMNS)} FROM social_ledger WHERE state NOT IN ('confirmed','failed') ORDER BY created_at,entry_id",
        ).fetchall()
        entries = [_entry(row) for row in rows]
        return [entry for entry in entries if entry is not None]


def connection_started_at(db: sqlite3.Connection, account_key: str) -> float | None:
    """When the account's current credential was created (its latest Connect)."""
    try:
        row = db.execute(
            "SELECT c.created_at FROM social_accounts a JOIN social_credentials c"
            " ON c.credential_ref=a.credential_ref WHERE a.account_key=?",
            (account_key,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return float(row[0]) if row is not None and row[0] is not None else None
