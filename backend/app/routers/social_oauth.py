"""Admin dashboard routes for direct social OAuth connections."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.config import get_settings
from app.security import require_admin_token
from app.services.platform_services import PlatformStore
from app.services.social.accounts import AccountRegistry, CredentialStore, disconnect_account, forget_account
from app.services.social.oauth_connect import (
    OAuthCandidate, build_authorize_url, exchange_and_resolve, store_connection,
)

router = APIRouter(tags=["social-oauth"])
_GROUP_PROVIDERS = {"meta": {"facebook", "instagram"}, "youtube": {"youtube"}}
_APP_REF_ENV = {
    "meta": "LYNEWRIGHT_SOCIAL_META_APP_CREDENTIAL_REF",
    "youtube": "LYNEWRIGHT_SOCIAL_YOUTUBE_CLIENT_CREDENTIAL_REF",
}
_BRAND_ID = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_LOCALE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}$")
_CONFIG_ID = re.compile(r"^[0-9]{5,32}$")
# Non-secret failure codes raised by oauth_connect; anything else maps to exchange_failed.
_EXCHANGE_REASONS = {
    "token_exchange_failed": "token_failed", "provider_request_failed": "provider_request_failed",
    "provider_account_not_found": "no_accounts", "requested_account_mismatch": "account_mismatch",
    "client_credentials_invalid": "app_unconfigured", "app_unconfigured": "app_unconfigured",
}


def _require_direct() -> None:
    if os.getenv("LYNEWRIGHT_SOCIAL_DIRECT") != "1":
        raise HTTPException(status_code=404, detail="Not found")


def _store() -> PlatformStore:
    return PlatformStore()


def _http_client() -> Any:
    from app.services.social.adapters.base import UrllibHttpClient
    return UrllibHttpClient()


def _ensure_schema(db: sqlite3.Connection) -> None:
    AccountRegistry.ensure_schema(db)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS social_oauth_apps (
            provider_group TEXT PRIMARY KEY,
            credential_ref TEXT NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS social_oauth_states (
            state_hash TEXT PRIMARY KEY,
            provider_group TEXT NOT NULL,
            provider TEXT NOT NULL,
            brand_id TEXT NOT NULL,
            locale TEXT NOT NULL,
            remote_account_id TEXT NOT NULL DEFAULT '',
            admin_user_id INTEGER NOT NULL,
            code_verifier_ciphertext TEXT,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            used_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_social_oauth_states_rate
            ON social_oauth_states(admin_user_id,created_at);
        CREATE TABLE IF NOT EXISTS social_oauth_pending (
            id TEXT PRIMARY KEY,
            provider_group TEXT NOT NULL,
            provider TEXT NOT NULL,
            brand_id TEXT NOT NULL,
            locale TEXT NOT NULL,
            admin_user_id INTEGER NOT NULL,
            payload_ciphertext TEXT NOT NULL,
            scopes_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_social_oauth_pending_expiry
            ON social_oauth_pending(expires_at);
        CREATE TABLE IF NOT EXISTS social_oauth_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_user_id INTEGER,
            action TEXT NOT NULL,
            provider TEXT NOT NULL,
            brand_id TEXT NOT NULL DEFAULT '',
            locale TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        """
    )


def _purge(db: sqlite3.Connection, now: float, *, keep_state_hash: str | None = None) -> None:
    with db:
        db.execute("DELETE FROM social_oauth_pending WHERE expires_at<=?", (now,))
        if keep_state_hash is None:
            db.execute("DELETE FROM social_oauth_states WHERE expires_at<=?", (now,))
        else:
            db.execute(
                "DELETE FROM social_oauth_states WHERE expires_at<=? AND state_hash<>?",
                (now, keep_state_hash),
            )


def _insert_audit(
    db: sqlite3.Connection, actor_id: int | None, action: str, provider: str,
    brand_id: str = "", locale: str = "", outcome: str = "processing",
) -> int:
    cursor = db.execute(
        "INSERT INTO social_oauth_audit(actor_user_id,action,provider,brand_id,locale,outcome,created_at) VALUES(?,?,?,?,?,?,?)",
        (actor_id, action, provider, brand_id, locale, outcome, time.time()),
    )
    return int(cursor.lastrowid)


def _audit(
    db: sqlite3.Connection, actor_id: int | None, action: str, provider: str,
    brand_id: str = "", locale: str = "", outcome: str = "processing",
) -> int:
    with db:
        return _insert_audit(db, actor_id, action, provider, brand_id, locale, outcome)


def _finish_audit(db: sqlite3.Connection, audit_id: int, outcome: str) -> None:
    with db:
        db.execute("UPDATE social_oauth_audit SET outcome=? WHERE id=?", (outcome, audit_id))


def _public_origin(*, require_https: bool) -> str:
    value = get_settings().public_url.strip()
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        raise ValueError("invalid_public_url") from None
    if (parsed.scheme.lower() not in {"http", "https"} or not host or parsed.username or parsed.password
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise ValueError("invalid_public_url")
    local_http = parsed.scheme.lower() == "http" and host in {"127.0.0.1", "localhost"}
    if require_https and parsed.scheme.lower() != "https" and not local_http:
        raise ValueError("https_required")
    netloc = f"{host}:{port}" if port is not None else host
    if ":" in host and not host.startswith("["):
        netloc = f"[{host}]:{port}" if port is not None else f"[{host}]"
    return urlunsplit((parsed.scheme.lower(), netloc, "", "", "")).rstrip("/")


def _redirect_uris() -> dict[str, str]:
    try:
        origin = _public_origin(require_https=False)
    except ValueError:
        origin = ""
    return {
        "meta": f"{origin}/api/social/oauth/meta/callback" if origin else "",
        "youtube": f"{origin}/api/social/oauth/youtube/callback" if origin else "",
    }


def _app_ref(db: sqlite3.Connection, group: str) -> tuple[str, float | None]:
    env_ref = os.getenv(_APP_REF_ENV[group], "").strip()
    if env_ref:
        row = db.execute(
            "SELECT updated_at FROM social_credentials WHERE credential_ref=?", (env_ref,),
        ).fetchone()
        return env_ref, float(row[0]) if row is not None else None
    row = db.execute(
        "SELECT credential_ref,updated_at FROM social_oauth_apps WHERE provider_group=?", (group,),
    ).fetchone()
    if row is None:
        return "", None
    return str(row[0]), float(row[1])


def _app_info(db: sqlite3.Connection, group: str) -> dict[str, Any]:
    credential_ref, updated_at = _app_ref(db, group)
    if not credential_ref:
        return {"configured": False, "client_id_hint": None, "updated_at": None, "config_id": None}
    try:
        payload = CredentialStore(db).get(credential_ref)
    except Exception:
        return {"configured": False, "client_id_hint": None, "updated_at": updated_at, "config_id": None}
    client_id = payload.get("client_id") or payload.get("app_id")
    client_secret = payload.get("client_secret") or payload.get("app_secret")
    configured = isinstance(client_id, str) and bool(client_id) and isinstance(client_secret, str) and bool(client_secret)
    return {
        "configured": configured,
        "client_id_hint": client_id[-4:] if configured else None,
        "updated_at": updated_at,
        "config_id": payload.get("config_id") if isinstance(payload.get("config_id"), str) else None,
    }


def _client(db: sqlite3.Connection, group: str) -> dict[str, Any] | None:
    credential_ref, _ = _app_ref(db, group)
    if not credential_ref:
        return None
    try:
        payload = CredentialStore(db).get(credential_ref)
    except Exception:
        return None
    client_id = payload.get("client_id") or payload.get("app_id")
    client_secret = payload.get("client_secret") or payload.get("app_secret")
    if not isinstance(client_id, str) or not client_id or not isinstance(client_secret, str) or not client_secret:
        return None
    config_id = payload.get("config_id")
    return {"client_id": client_id, "client_secret": client_secret,
            "config_id": config_id if isinstance(config_id, str) and config_id else None}


async def _json_object(request: Request) -> dict[str, Any]:
    try:
        value = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid_request") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="invalid_request")
    return value


def _redirect(result: str, **values: str) -> RedirectResponse:
    response = RedirectResponse("/settings/social?" + urlencode({"result": result, **values}), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _redirect_error(reason: str) -> RedirectResponse:
    return _redirect("error", reason=reason)


def _candidate_data(candidate: OAuthCandidate) -> dict[str, Any]:
    return {
        "remote_account_id": candidate.remote_account_id,
        "name": candidate.name,
        "payload": candidate.payload,
        "token_expiry": candidate.token_expiry,
    }


def _save_pending(
    db: sqlite3.Connection, *, group: str, provider: str, brand_id: str, locale: str,
    admin_id: int, candidates: tuple[OAuthCandidate, ...], scopes: tuple[str, ...], now: float,
) -> str:
    from app.services.secret_store import encrypt_secret

    pending_id = secrets.token_urlsafe(24)
    serialized = json.dumps({"candidates": [_candidate_data(item) for item in candidates]}, separators=(",", ":"))
    with db:
        db.execute(
            "INSERT INTO social_oauth_pending(id,provider_group,provider,brand_id,locale,admin_user_id,payload_ciphertext,scopes_json,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (pending_id, group, provider, brand_id, locale, admin_id, encrypt_secret(serialized),
             json.dumps(scopes), now, now + 600),
        )
    return pending_id


@router.get("/api/social/oauth/status", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
def social_oauth_status() -> dict[str, Any]:
    return {"enabled": True, "redirect_uris": _redirect_uris()}


@router.get("/api/social/apps/{group}", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
def get_social_app(group: str) -> dict[str, Any]:
    if group not in _GROUP_PROVIDERS:
        raise HTTPException(status_code=404, detail="Not found")
    with _store().connection() as db:
        _ensure_schema(db)
        return _app_info(db, group)


@router.put("/api/social/apps/{group}", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
async def put_social_app(group: str, request: Request) -> dict[str, Any]:
    if group not in _GROUP_PROVIDERS:
        raise HTTPException(status_code=404, detail="Not found")
    body = await _json_object(request)
    config_id = body.get("config_id", None)
    if config_id is not None and (group != "meta" or not isinstance(config_id, str)
                                  or (config_id.strip() and not _CONFIG_ID.fullmatch(config_id.strip()))):
        raise HTTPException(status_code=422, detail="invalid_config_id")
    config_id = config_id.strip() if isinstance(config_id, str) else None
    if set(body) == {"config_id"}:
        with _store().connection() as db:
            _ensure_schema(db)
            ref, _ = _app_ref(db, group)
            if not ref:
                raise HTTPException(status_code=409, detail="app_unconfigured")
            credentials = CredentialStore(db)
            payload = dict(credentials.get(ref))
            if config_id:
                payload["config_id"] = config_id
            else:
                payload.pop("config_id", None)
            credentials.replace(ref, payload)
            with db:
                db.execute("UPDATE social_oauth_apps SET updated_at=? WHERE provider_group=?", (time.time(), group))
            return _app_info(db, group)
    client_id, client_secret = body.get("client_id"), body.get("client_secret")
    if (set(body) - {"config_id"} != {"client_id", "client_secret"} or not isinstance(client_id, str) or not client_id.strip()
            or len(client_id) > 1024 or not isinstance(client_secret, str) or not client_secret.strip()
            or len(client_secret) > 4096):
        raise HTTPException(status_code=422, detail="invalid_app_credentials")
    client_id, client_secret = client_id.strip(), client_secret.strip()
    app_payload: dict[str, Any] = {"client_id": client_id, "client_secret": client_secret}
    if config_id:
        app_payload["config_id"] = config_id
    now = time.time()
    with _store().connection() as db:
        _ensure_schema(db)
        row = db.execute(
            "SELECT credential_ref FROM social_oauth_apps WHERE provider_group=?", (group,),
        ).fetchone()
        credentials = CredentialStore(db)
        if row is None:
            ref = credentials.put(app_payload)
            with db:
                db.execute(
                    "INSERT INTO social_oauth_apps(provider_group,credential_ref,updated_at) VALUES(?,?,?)",
                    (group, ref, now),
                )
        else:
            ref = str(row[0])
            if "config_id" not in body:
                try:
                    previous = credentials.get(ref).get("config_id")
                except Exception:
                    previous = None
                if isinstance(previous, str) and previous:
                    app_payload["config_id"] = previous
            try:
                credentials.replace(ref, app_payload)
            except KeyError:
                ref = credentials.put(app_payload)
            with db:
                db.execute(
                    "UPDATE social_oauth_apps SET credential_ref=?,updated_at=? WHERE provider_group=?",
                    (ref, now, group),
                )
        return _app_info(db, group)


@router.get("/api/social/accounts", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
def list_social_accounts() -> dict[str, Any]:
    from app.services.social.publisher_mode import PublisherMode

    with _store().connection() as db:
        _ensure_schema(db)
        PublisherMode.ensure_schema(db)
        modes = PublisherMode(db)
        accounts = AccountRegistry(db).list()
        return {"accounts": [{
            "brand_id": item.brand_id, "locale": item.locale, "provider": item.provider,
            "remote_account_id": item.remote_account_id, "status": item.connection_status,
            "token_expiry": item.token_expiry, "last_verified_at": item.last_verified_at,
            "publisher_mode": modes.get(item.account_key),
        } for item in accounts]}


@router.put("/api/social/accounts/{account_key}/mode", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
async def set_social_account_mode(
    account_key: str, request: Request, user: dict[str, Any] = Depends(require_admin_token),
) -> dict[str, Any]:
    """Switch one account between Buffer, direct and disabled publishing (admin, audited)."""
    from app.services.social.ledger import LedgerService
    from app.services.social.publisher_mode import PublisherMode

    body = await _json_object(request)
    mode = body.get("mode")
    actor_id = int(user.get("id", 0))
    if set(body) != {"mode"} or mode not in {"buffer", "direct", "disabled"}:
        raise HTTPException(status_code=422, detail="invalid_mode")
    with _store().connection() as db:
        _ensure_schema(db)
        PublisherMode.ensure_schema(db)
        LedgerService.ensure_schema(db)
        try:
            account = AccountRegistry(db).get(account_key)
        except KeyError:
            raise HTTPException(status_code=404, detail="account_not_found") from None
        if any(item.account_key == account_key for item in LedgerService(db).pending()):
            _audit(db, actor_id, "mode", account.provider, account.brand_id, account.locale, "publication_in_progress")
            raise HTTPException(status_code=409, detail="publication_in_progress")
        if mode == "direct" and account.connection_status != "connected":
            _audit(db, actor_id, "mode", account.provider, account.brand_id, account.locale, "not_connected")
            raise HTTPException(status_code=409, detail="account_not_connected")
        PublisherMode(db).set(account_key, mode, actor=f"admin:{actor_id}", reason="dashboard")
        _audit(db, actor_id, "mode", account.provider, account.brand_id, account.locale, f"mode_{mode}")
        return {"account_key": account_key, "publisher_mode": mode}


@router.delete("/api/social/accounts/{account_key}", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
def remove_social_account(account_key: str) -> dict[str, Any]:
    with _store().connection() as db:
        _ensure_schema(db)
        try:
            account = disconnect_account(db, account_key)
        except KeyError:
            raise HTTPException(status_code=404, detail="account_not_found") from None
        except RuntimeError as exc:
            if str(exc) == "publication_in_progress":
                raise HTTPException(status_code=409, detail="publication_in_progress") from None
            raise HTTPException(status_code=500, detail="disconnect_failed") from None
        return {"account_key": account.account_key, "status": "disconnected"}


@router.delete("/api/social/accounts/{account_key}/record", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
def forget_social_account(account_key: str) -> dict[str, Any]:
    """Remove a disconnected account from the list (disconnect it first)."""
    with _store().connection() as db:
        _ensure_schema(db)
        try:
            account = forget_account(db, account_key)
        except KeyError:
            raise HTTPException(status_code=404, detail="account_not_found") from None
        except RuntimeError as exc:
            if str(exc) in {"publication_in_progress", "account_not_disconnected"}:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            raise HTTPException(status_code=500, detail="remove_failed") from None
        return {"account_key": account.account_key, "status": "removed"}


@router.post("/api/social/oauth/{group}/start", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
async def start_social_oauth(group: str, request: Request, user: dict[str, Any] = Depends(require_admin_token)) -> dict[str, str]:
    if group not in _GROUP_PROVIDERS:
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            _audit(db, int(user.get("id", 0)), "start", "unknown", outcome="invalid_provider")
        raise HTTPException(status_code=404, detail="Not found")
    try:
        body = await _json_object(request)
    except HTTPException:
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            _audit(db, int(user.get("id", 0)), "start", group, outcome="invalid_request")
        raise
    provider = body.get("provider")
    brand_id = body.get("brand_id")
    locale = body.get("locale")
    remote_account_id = body.get("remote_account_id", "")
    admin_id = int(user.get("id", 0))
    if (not isinstance(provider, str) or provider not in _GROUP_PROVIDERS[group]
            or not isinstance(brand_id, str) or not _BRAND_ID.fullmatch(brand_id)
            or not isinstance(locale, str) or not _LOCALE.fullmatch(locale)
            or not isinstance(remote_account_id, str) or len(remote_account_id) > 256
            or set(body) - {"provider", "brand_id", "locale", "remote_account_id"}):
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            _audit(db, admin_id, "start", group, outcome="invalid_request")
        raise HTTPException(status_code=422, detail="invalid_request")

    now = time.time()
    state = ""
    authorize_url = ""
    failure: tuple[int, str] | None = None
    with _store().connection() as db:
        _ensure_schema(db)
        _purge(db, now)
        db.execute("BEGIN IMMEDIATE")
        try:
            count = int(db.execute(
                "SELECT COUNT(*) FROM social_oauth_audit WHERE action='start' AND actor_user_id=? AND created_at>=?",
                (admin_id, now - 600),
            ).fetchone()[0])
            if count >= 10:
                _insert_audit(db, admin_id, "start", provider, brand_id, locale, "rate_limited")
                failure = (429, "rate_limited")
            else:
                client = _client(db, group)
                if client is None:
                    _insert_audit(db, admin_id, "start", provider, brand_id, locale, "app_unconfigured")
                    failure = (409, "app_unconfigured")
                else:
                    try:
                        origin = _public_origin(require_https=True)
                    except ValueError as exc:
                        reason = str(exc) if str(exc) in {"invalid_public_url", "https_required"} else "invalid_public_url"
                        _insert_audit(db, admin_id, "start", provider, brand_id, locale, reason)
                        failure = (400, reason)
                    else:
                        redirect_uri = f"{origin}/api/social/oauth/{group}/callback"
                        state = secrets.token_urlsafe(32)
                        code_verifier = secrets.token_urlsafe(64) if group == "youtube" else ""
                        code_verifier_ciphertext = None
                        code_challenge = None
                        if code_verifier:
                            from app.services.secret_store import encrypt_secret
                            code_verifier_ciphertext = encrypt_secret(code_verifier)
                            code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).decode().rstrip("=")
                        try:
                            authorize_url = build_authorize_url(
                                provider, client["client_id"], redirect_uri, state, code_challenge,
                                config_id=client.get("config_id"),
                            )
                        except Exception:
                            _insert_audit(db, admin_id, "start", provider, brand_id, locale, "start_failed")
                            failure = (500, "start_failed")
                        else:
                            state_hash = hashlib.sha256(state.encode()).hexdigest()
                            db.execute(
                                "INSERT INTO social_oauth_states(state_hash,provider_group,provider,brand_id,locale,remote_account_id,admin_user_id,code_verifier_ciphertext,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                (state_hash, group, provider, brand_id, locale, remote_account_id, admin_id,
                                 code_verifier_ciphertext, now, now + 600),
                            )
                            _insert_audit(db, admin_id, "start", provider, brand_id, locale, "started")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    if failure:
        raise HTTPException(status_code=failure[0], detail=failure[1])
    return {"authorize_url": authorize_url}


@router.get("/api/social/oauth/{group}/callback", dependencies=[Depends(_require_direct)])
def social_oauth_callback(
    group: str, code: str | None = None, state: str | None = None, error: str | None = None,
):
    if group not in _GROUP_PROVIDERS:
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            _audit(db, None, "callback", "unknown", outcome="invalid_provider")
        return _redirect_error("invalid_provider")
    if not state or len(state) > 512:
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            _audit(db, None, "callback", group, outcome="unknown_state")
        return _redirect_error("unknown_state")
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    now = time.time()
    audit_id: int | None = None
    state_data: dict[str, Any] | None = None
    failure = ""
    with _store().connection() as db:
        _ensure_schema(db)
        _purge(db, now, keep_state_hash=state_hash)
        row = db.execute("SELECT * FROM social_oauth_states WHERE state_hash=?", (state_hash,)).fetchone()
        if row is None or str(row["provider_group"]) != group:
            _audit(db, None, "callback", group, outcome="unknown_state")
            failure = "unknown_state"
        elif float(row["expires_at"]) <= now:
            with db:
                db.execute("DELETE FROM social_oauth_states WHERE state_hash=?", (state_hash,))
            _audit(db, int(row["admin_user_id"]), "callback", str(row["provider"]), str(row["brand_id"]), str(row["locale"]), "expired_state")
            failure = "expired_state"
        elif row["used_at"] is not None:
            _audit(db, int(row["admin_user_id"]), "callback", str(row["provider"]), str(row["brand_id"]), str(row["locale"]), "used_state")
            failure = "used_state"
        else:
            with db:
                cursor = db.execute(
                    "UPDATE social_oauth_states SET used_at=? WHERE state_hash=? AND used_at IS NULL AND expires_at>?",
                    (now, state_hash, now),
                )
            if cursor.rowcount != 1:
                _audit(db, int(row["admin_user_id"]), "callback", str(row["provider"]), str(row["brand_id"]), str(row["locale"]), "used_state")
                failure = "used_state"
            else:
                actor_id = int(row["admin_user_id"])
                provider = str(row["provider"])
                brand_id, locale = str(row["brand_id"]), str(row["locale"])
                if error:
                    _audit(db, actor_id, "callback", provider, brand_id, locale, "provider_error")
                    failure = "provider_error"
                elif not code or len(code) > 4096:
                    _audit(db, actor_id, "callback", provider, brand_id, locale, "missing_code")
                    failure = "missing_code"
                else:
                    state_data = {
                        "actor_id": actor_id, "provider": provider, "group": group,
                        "brand_id": brand_id, "locale": locale,
                        "remote_account_id": str(row["remote_account_id"] or ""),
                        "code_verifier_ciphertext": row["code_verifier_ciphertext"],
                    }
                    audit_id = _audit(db, actor_id, "callback", provider, brand_id, locale, "processing")
    if failure:
        return _redirect_error(failure)
    assert state_data is not None and audit_id is not None and code is not None

    try:
        client: dict[str, Any] | None
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            client = _client(db, state_data["group"])
        if client is None:
            raise RuntimeError("app_unconfigured")
        from app.services.secret_store import decrypt_secret
        verifier = decrypt_secret(str(state_data["code_verifier_ciphertext"])) if state_data["code_verifier_ciphertext"] else None
        origin = _public_origin(require_https=True)
        redirect_uri = f"{origin}/api/social/oauth/{group}/callback"
        exchange = exchange_and_resolve(
            state_data["provider"], code, client, redirect_uri, _http_client(),
            state_data["remote_account_id"] or None, code_verifier=verifier,
        )
    except Exception as exc:
        reason = _EXCHANGE_REASONS.get(str(exc), "exchange_failed") if isinstance(exc, RuntimeError) else "exchange_failed"
        with _store().connection() as db:
            _ensure_schema(db)
            _finish_audit(db, audit_id, reason)
        return _redirect_error(reason)

    try:
        with _store().connection() as db:
            _ensure_schema(db)
            if len(exchange.candidates) == 1:
                candidate = exchange.candidates[0]
                store_connection(
                    db, state_data["provider"], state_data["brand_id"], state_data["locale"],
                    candidate.remote_account_id, candidate.payload, exchange.scopes,
                    token_expiry=candidate.token_expiry,
                )
                _finish_audit(db, audit_id, "connected")
                return _redirect("connected", account=state_data["provider"])
            pending_id = _save_pending(
                db, group=group, provider=state_data["provider"], brand_id=state_data["brand_id"],
                locale=state_data["locale"], admin_id=state_data["actor_id"],
                candidates=exchange.candidates, scopes=exchange.scopes, now=time.time(),
            )
            _finish_audit(db, audit_id, "choose")
            return _redirect("choose", pending=pending_id)
    except Exception:
        with _store().connection() as db:
            _ensure_schema(db)
            _finish_audit(db, audit_id, "storage_failed")
        return _redirect_error("storage_failed")


@router.get("/api/social/oauth/pending/{pending_id}", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
def get_social_pending(pending_id: str, user: dict[str, Any] = Depends(require_admin_token)) -> dict[str, Any]:
    with _store().connection() as db:
        _ensure_schema(db)
        _purge(db, time.time())
        row = db.execute(
            "SELECT payload_ciphertext FROM social_oauth_pending WHERE id=? AND admin_user_id=? AND expires_at>?",
            (pending_id, int(user.get("id", 0)), time.time()),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="pending_not_found")
        from app.services.secret_store import decrypt_secret
        payload = json.loads(decrypt_secret(str(row[0])))
        return {"candidates": [{
            "remote_account_id": str(item["remote_account_id"]), "name": str(item["name"]),
        } for item in payload["candidates"]]}


@router.post("/api/social/oauth/pending/{pending_id}/select", dependencies=[Depends(_require_direct), Depends(require_admin_token)])
async def select_social_pending(
    pending_id: str, request: Request, user: dict[str, Any] = Depends(require_admin_token),
) -> dict[str, Any]:
    try:
        body = await _json_object(request)
    except HTTPException:
        with _store().connection() as db:
            _ensure_schema(db)
            _purge(db, time.time())
            _audit(db, int(user.get("id", 0)), "select", "unknown", outcome="invalid_request")
        raise
    remote_account_id = body.get("remote_account_id")
    actor_id = int(user.get("id", 0))
    if set(body) != {"remote_account_id"} or not isinstance(remote_account_id, str) or not remote_account_id:
        with _store().connection() as db:
            _ensure_schema(db)
            _audit(db, actor_id, "select", "unknown", outcome="invalid_request")
        raise HTTPException(status_code=422, detail="invalid_request")
    now = time.time()
    with _store().connection() as db:
        _ensure_schema(db)
        _purge(db, now)
        row = db.execute(
            "SELECT * FROM social_oauth_pending WHERE id=? AND admin_user_id=? AND expires_at>?",
            (pending_id, actor_id, now),
        ).fetchone()
        if row is None:
            _audit(db, actor_id, "select", "unknown", outcome="pending_not_found")
            raise HTTPException(status_code=404, detail="pending_not_found")
        provider, brand_id, locale = str(row["provider"]), str(row["brand_id"]), str(row["locale"])
        audit_id = _audit(db, actor_id, "select", provider, brand_id, locale, "processing")
        try:
            from app.services.secret_store import decrypt_secret
            payload = json.loads(decrypt_secret(str(row["payload_ciphertext"])))
            selected = next((item for item in payload["candidates"] if item["remote_account_id"] == remote_account_id), None)
            if selected is None:
                _finish_audit(db, audit_id, "candidate_not_found")
                raise HTTPException(status_code=404, detail="candidate_not_found")
            candidate = OAuthCandidate(
                str(selected["remote_account_id"]), str(selected["name"]),
                dict(selected["payload"]), selected.get("token_expiry"),
            )
            scopes = tuple(json.loads(str(row["scopes_json"])))
            store_connection(
                db, provider, brand_id, locale, candidate.remote_account_id,
                candidate.payload, scopes, token_expiry=candidate.token_expiry,
            )
            with db:
                db.execute("DELETE FROM social_oauth_pending WHERE id=?", (pending_id,))
            _finish_audit(db, audit_id, "connected")
        except HTTPException:
            raise
        except Exception:
            _finish_audit(db, audit_id, "storage_failed")
            raise HTTPException(status_code=500, detail="storage_failed") from None
        return {"status": "connected", "provider": provider}


__all__ = ["router"]
