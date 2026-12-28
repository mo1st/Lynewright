"""Social account registry and encrypted provider credentials."""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable


_PROVIDERS = ("youtube", "facebook", "instagram")
# A language tag such as "en", "fr" or "pt-BR".
_LOCALE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")
_BRAND_ID = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_ACCOUNT_COLUMNS = (
    "account_key", "provider", "brand_id", "locale", "remote_account_id", "credential_ref",
    "scopes_json", "token_expiry", "connection_status", "last_verified_at",
)


@dataclass(frozen=True)
class SocialAccount:
    account_key: str
    provider: str
    brand_id: str
    locale: str
    remote_account_id: str
    credential_ref: str
    scopes: tuple[str, ...]
    token_expiry: float | None
    connection_status: str
    last_verified_at: float | None


def _brand(value: str) -> str:
    if not isinstance(value, str) or _BRAND_ID.fullmatch(value) is None:
        raise ValueError("Brand id must start with a letter and contain 2 to 32 lowercase letters, digits, '_' or '-'.")
    return value


def _account(row: sqlite3.Row | tuple[Any, ...] | None) -> SocialAccount | None:
    if row is None:
        return None
    values = dict(row) if hasattr(row, "keys") else dict(zip(_ACCOUNT_COLUMNS, row))
    scopes = json.loads(str(values["scopes_json"]))
    return SocialAccount(
        account_key=str(values["account_key"]), provider=str(values["provider"]),
        brand_id=str(values["brand_id"]), locale=str(values["locale"]),
        remote_account_id=str(values["remote_account_id"]), credential_ref=str(values["credential_ref"]),
        scopes=tuple(scopes), token_expiry=values["token_expiry"],
        connection_status=str(values["connection_status"]), last_verified_at=values["last_verified_at"],
    )


class AccountRegistry:
    def __init__(self, db: sqlite3.Connection, *, now: Callable[[], float] = time.time) -> None:
        self.db = db
        self.now = now

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS social_accounts (
                account_key TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                brand_id TEXT NOT NULL,
                locale TEXT NOT NULL,
                remote_account_id TEXT NOT NULL,
                credential_ref TEXT NOT NULL DEFAULT '',
                scopes_json TEXT NOT NULL DEFAULT '[]',
                token_expiry REAL,
                connection_status TEXT NOT NULL,
                last_verified_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(brand_id,locale,provider)
            );
            CREATE TABLE IF NOT EXISTS social_credentials (
                credential_ref TEXT PRIMARY KEY,
                ciphertext TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )

    @staticmethod
    def _validate(provider: str, brand_id: str, locale: str, account_key: str, status: str) -> None:
        _brand(brand_id)
        if provider not in _PROVIDERS:
            raise ValueError("Unknown social provider.")
        if not isinstance(locale, str) or not _LOCALE.fullmatch(locale):
            raise ValueError("Locale must be a language tag such as 'en' or 'pt-BR'.")
        if account_key != f"{brand_id}:{locale}:{provider}":
            raise ValueError("Account key must match '<brand>:<locale>:<provider>'.")
        if status not in {"connected", "needs_reconnect", "disconnected"}:
            raise ValueError("Unknown social account connection status.")

    def upsert(self, account: SocialAccount) -> None:
        self._validate(account.provider, account.brand_id, account.locale, account.account_key, account.connection_status)
        if not account.remote_account_id:
            raise ValueError("A remote account id is required.")
        if not isinstance(account.scopes, tuple) or any(not isinstance(scope, str) for scope in account.scopes):
            raise ValueError("Account scopes must be a tuple of strings.")
        now = float(self.now())
        with self.db:
            self.db.execute(
                """INSERT INTO social_accounts
               (account_key,provider,brand_id,locale,remote_account_id,credential_ref,scopes_json,
                token_expiry,connection_status,last_verified_at,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(account_key) DO UPDATE SET
                 provider=excluded.provider,brand_id=excluded.brand_id,locale=excluded.locale,
                 remote_account_id=excluded.remote_account_id,credential_ref=excluded.credential_ref,
                 scopes_json=excluded.scopes_json,token_expiry=excluded.token_expiry,
                 connection_status=excluded.connection_status,last_verified_at=excluded.last_verified_at,
                 updated_at=excluded.updated_at""",
                (
                    account.account_key, account.provider, account.brand_id, account.locale,
                    account.remote_account_id, account.credential_ref,
                    json.dumps(account.scopes, ensure_ascii=False, separators=(",", ":")),
                    account.token_expiry, account.connection_status, account.last_verified_at, now, now,
                ),
            )

    def get(self, account_key: str) -> SocialAccount:
        account = _account(self.db.execute(
            f"SELECT {','.join(_ACCOUNT_COLUMNS)} FROM social_accounts WHERE account_key=?", (account_key,),
        ).fetchone())
        if account is None:
            raise KeyError(account_key)
        return account

    def resolve(self, brand_id: str, locale: str) -> list[SocialAccount]:
        _brand(brand_id)
        if not isinstance(locale, str) or not _LOCALE.fullmatch(locale):
            raise ValueError("Locale must be a language tag such as 'en' or 'pt-BR'.")
        rows = self.db.execute(
            f"""SELECT {','.join(_ACCOUNT_COLUMNS)} FROM social_accounts
                WHERE brand_id=? AND locale=? AND connection_status='connected'
                ORDER BY CASE provider WHEN 'youtube' THEN 0 WHEN 'facebook' THEN 1 ELSE 2 END""",
            (brand_id, locale),
        ).fetchall()
        return [account for row in rows if (account := _account(row)) is not None]

    def list(self, *, brand_id: str | None = None) -> list[SocialAccount]:
        query = f"SELECT {','.join(_ACCOUNT_COLUMNS)} FROM social_accounts"
        params: tuple[Any, ...] = ()
        if brand_id is not None:
            _brand(brand_id)
            query += " WHERE brand_id=?"
            params = (brand_id,)
        query += " ORDER BY brand_id,locale,CASE provider WHEN 'youtube' THEN 0 WHEN 'facebook' THEN 1 ELSE 2 END"
        rows = self.db.execute(query, params).fetchall()
        return [account for row in rows if (account := _account(row)) is not None]

    def mark_status(self, account_key: str, status: str, *, verified_at: float | None = None) -> None:
        if status not in {"connected", "needs_reconnect", "disconnected"}:
            raise ValueError("Unknown social account connection status.")
        with self.db:
            cursor = self.db.execute(
                "UPDATE social_accounts SET connection_status=?,last_verified_at=COALESCE(?,last_verified_at),updated_at=? WHERE account_key=?",
                (status, verified_at, float(self.now()), account_key),
            )
            if cursor.rowcount == 0:
                raise KeyError(account_key)

    def record_login(self, account_key: str, works: bool) -> None:
        """Store what the provider clearly said about a login. A disconnected account stays disconnected."""
        now = float(self.now())
        with self.db:
            self.db.execute(
                """UPDATE social_accounts SET connection_status=?,last_verified_at=COALESCE(?,last_verified_at),updated_at=?
                   WHERE account_key=? AND connection_status<>'disconnected'""",
                ("connected" if works else "needs_reconnect", now if works else None, now, account_key),
            )


def check_login(accounts: AccountRegistry, adapter: Any, account: SocialAccount) -> dict[str, Any]:
    """Ask the provider whether this login works, and store the answer when it is a clear one.

    Only a working login and a refused one are stored. A network problem, a limit or a missing
    permission says nothing about the login itself, so those never change it.
    """
    if adapter is None:
        return {"state": "not_configured"}
    try:
        answer = adapter.health(account)
    except Exception as exc:
        answer = {"state": "error", "error": getattr(exc, "code", type(exc).__name__)}
    if isinstance(answer, dict):
        if answer.get("state") == "ok":
            accounts.record_login(account.account_key, True)
        elif answer.get("error") == "auth_expired":
            accounts.record_login(account.account_key, False)
    return answer


class CredentialStore:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    @staticmethod
    def _encode(payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            raise ValueError("Credential payload must be an object.")
        from app.services.secret_store import encrypt_secret
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return encrypt_secret(serialized)

    def put(self, payload: dict) -> str:
        credential_ref = "cred_" + uuid.uuid4().hex
        ciphertext = self._encode(payload)
        now = time.time()
        with self.db:
            self.db.execute(
                "INSERT INTO social_credentials(credential_ref,ciphertext,created_at,updated_at) VALUES(?,?,?,?)",
                (credential_ref, ciphertext, now, now),
            )
        return credential_ref

    def get(self, credential_ref: str) -> dict:
        row = self.db.execute(
            "SELECT ciphertext FROM social_credentials WHERE credential_ref=?", (credential_ref,),
        ).fetchone()
        if row is None:
            raise KeyError(credential_ref)
        from app.services.secret_store import decrypt_secret
        payload = json.loads(decrypt_secret(str(row[0])))
        if not isinstance(payload, dict):
            raise ValueError("Stored credential payload is invalid.")
        return payload

    def replace(self, credential_ref: str, payload: dict) -> None:
        with self.db:
            cursor = self.db.execute(
                "UPDATE social_credentials SET ciphertext=?,updated_at=? WHERE credential_ref=?",
                (self._encode(payload), time.time(), credential_ref),
            )
            if cursor.rowcount == 0:
                raise KeyError(credential_ref)

    def delete(self, credential_ref: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM social_credentials WHERE credential_ref=?", (credential_ref,))


def disconnect_account(db: sqlite3.Connection, account_key: str) -> SocialAccount:
    """Disconnect an account after confirming no direct publish is in progress."""
    from app.services.social.ledger import LedgerService

    AccountRegistry.ensure_schema(db)
    LedgerService.ensure_schema(db)
    account = AccountRegistry(db).get(account_key)
    if any(item.account_key == account_key and item.publisher == "direct" for item in LedgerService(db).pending()):
        raise RuntimeError("publication_in_progress")
    AccountRegistry(db).mark_status(account_key, "disconnected")
    CredentialStore(db).delete(account.credential_ref)
    return account


def forget_account(db: sqlite3.Connection, account_key: str) -> SocialAccount:
    """Remove a disconnected account from the list. Ledger and mode history stay (append-only)."""
    from app.services.social.ledger import LedgerService
    from app.services.social.publisher_mode import PublisherMode

    AccountRegistry.ensure_schema(db)
    LedgerService.ensure_schema(db)
    PublisherMode.ensure_schema(db)
    account = AccountRegistry(db).get(account_key)
    if account.connection_status != "disconnected":
        raise RuntimeError("account_not_disconnected")
    if any(item.account_key == account_key for item in LedgerService(db).pending()):
        raise RuntimeError("publication_in_progress")
    with db:
        db.execute("DELETE FROM social_credentials WHERE credential_ref=?", (account.credential_ref,))
        db.execute("DELETE FROM social_publisher_mode WHERE account_key=?", (account_key,))
        db.execute("DELETE FROM social_accounts WHERE account_key=? AND connection_status='disconnected'", (account_key,))
    return account


_APP_REF_ENV = {
    "meta": "LYNEWRIGHT_SOCIAL_META_APP_CREDENTIAL_REF",
    "youtube": "LYNEWRIGHT_SOCIAL_YOUTUBE_CLIENT_CREDENTIAL_REF",
}


def app_credential_ref(db: sqlite3.Connection, group: str) -> str:
    """Return the provider app credential ref: the env ref if set, else the one saved from the dashboard."""
    import os

    env_ref = os.getenv(_APP_REF_ENV[group], "").strip()
    if env_ref:
        return env_ref
    try:
        row = db.execute(
            "SELECT credential_ref FROM social_oauth_apps WHERE provider_group=?", (group,),
        ).fetchone()
    except sqlite3.OperationalError:
        return ""
    return str(row[0]) if row is not None else ""
