"""Shared OAuth helpers for the operator CLI and the dashboard connect flow."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

_YOUTUBE_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
_META_SCOPES = (
    "pages_manage_posts", "pages_read_engagement", "pages_show_list",
    "instagram_basic", "instagram_content_publish",
)
# Extra Meta permissions to ask for at connect time, as a setting: names separated by spaces or commas,
# e.g. "publish_video pages_read_user_content" for live video. Unset means the base list only.
META_EXTRA_SCOPES_ENV = "LYNEWRIGHT_SOCIAL_META_EXTRA_SCOPES"
_SCOPE_NAME = re.compile(r"[a-z][a-z0-9_]{2,63}")
# Extra YouTube scopes to ask for at connect time, as a setting: full Google scope addresses separated by
# spaces or commas, e.g. "https://www.googleapis.com/auth/youtube.force-ssl" to manage playlists.
YOUTUBE_EXTRA_SCOPES_ENV = "LYNEWRIGHT_SOCIAL_YOUTUBE_EXTRA_SCOPES"
_YOUTUBE_SCOPE_NAME = re.compile(r"https://www\.googleapis\.com/auth/(?:youtube|yt-analytics)(?:\.[a-z][a-z-]{1,40})?")


def youtube_extra_scopes() -> tuple[str, ...]:
    """The extra YouTube scopes from the setting; anything that is not a YouTube scope address is ignored."""
    seen: list[str] = []
    for name in re.split(r"[\s,]+", str(os.getenv(YOUTUBE_EXTRA_SCOPES_ENV, ""))):
        if _YOUTUBE_SCOPE_NAME.fullmatch(name) and name not in _YOUTUBE_SCOPES and name not in seen:
            seen.append(name)
    return tuple(seen)


def meta_extra_scopes() -> tuple[str, ...]:
    """The extra permissions from the setting; names that are not plain permission words are ignored."""
    seen: list[str] = []
    for name in re.split(r"[\s,]+", str(os.getenv(META_EXTRA_SCOPES_ENV, ""))):
        if _SCOPE_NAME.fullmatch(name) and name not in _META_SCOPES and name not in seen:
            seen.append(name)
    return tuple(seen)


def _meta_granted_scopes(http: Any, user_token: str) -> tuple[str, ...] | None:
    """Ask Meta which permissions the person actually granted. None when the answer is unusable."""
    from app.services.social.adapters.meta_common import graph_url
    try:
        data = _json(http, "GET", graph_url("me/permissions"), params={"access_token": user_token}).get("data")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    granted = tuple(sorted({
        str(item["permission"]) for item in data
        if isinstance(item, dict) and item.get("status") == "granted"
        and isinstance(item.get("permission"), str) and _SCOPE_NAME.fullmatch(item["permission"])
    }))
    return granted or None


@dataclass(frozen=True)
class OAuthCandidate:
    remote_account_id: str
    name: str
    payload: dict[str, Any]
    token_expiry: float | None


@dataclass(frozen=True)
class OAuthExchange:
    candidates: tuple[OAuthCandidate, ...]
    scopes: tuple[str, ...]


def build_authorize_url(
    provider: str, client_id: str, redirect_uri: str, state: str,
    code_challenge: str | None = None, *, config_id: str | None = None,
) -> str:
    if provider == "youtube":
        params = {
            "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
            "scope": " ".join(_YOUTUBE_SCOPES + youtube_extra_scopes()), "access_type": "offline",
            # select_account shows the account / brand-channel picker every time.
            "prompt": "select_account consent", "state": state,
        }
        if code_challenge:
            params.update(code_challenge=code_challenge, code_challenge_method="S256")
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)
    if provider in {"facebook", "instagram"}:
        from app.services.social.adapters.meta_common import GRAPH_VERSION
        params = {"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "state": state}
        if config_id:
            # Facebook Login for Business: the configuration defines permissions and the asset picker.
            params.update(config_id=config_id, override_default_response_type="true")
        else:
            params["scope"] = " ".join(_META_SCOPES + meta_extra_scopes())
        return f"https://www.facebook.com/{GRAPH_VERSION}/dialog/oauth?" + urlencode(params)
    raise ValueError("Unknown social OAuth provider.")


def _json(http: Any, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    try:
        response = http.request(method, url, **kwargs)
        value = response.json()
        if not isinstance(value, dict) or int(response.status) >= 400:
            raise ValueError
        return value
    except Exception:
        raise RuntimeError("provider_request_failed") from None


def _meta_page_token_expiry(http: Any, page_token: str, client_id: str, client_secret: str,
                            fallback: float | None) -> float | None:
    """Ask Meta for the Page token's real expiry; 0 means it never expires.

    Best effort: if the check fails, keep the conservative fallback (the user token expiry).
    """
    from app.services.social.adapters.meta_common import graph_url
    try:
        data = _json(http, "GET", graph_url("debug_token"), params={
            "input_token": page_token, "access_token": f"{client_id}|{client_secret}",
        }).get("data")
        if not isinstance(data, dict) or data.get("is_valid") is not True:
            return fallback
        expires_at = data.get("expires_at")
        if expires_at in (0, "0"):
            return None
        return float(expires_at) if expires_at is not None else fallback
    except Exception:
        return fallback


def exchange_and_resolve(
    provider: str, code: str, client: dict[str, Any], redirect_uri: str, http: Any,
    remote_account_id: str | None = None, *, code_verifier: str | None = None,
) -> OAuthExchange:
    client_id = client.get("client_id") or client.get("app_id")
    client_secret = client.get("client_secret") or client.get("app_secret")
    if not isinstance(client_id, str) or not client_id or not isinstance(client_secret, str) or not client_secret:
        raise RuntimeError("client_credentials_invalid")

    if provider == "youtube":
        form = {
            "code": code, "client_id": client_id, "client_secret": client_secret,
            "redirect_uri": redirect_uri, "grant_type": "authorization_code",
        }
        if code_verifier:
            form["code_verifier"] = code_verifier
        tokens = _json(http, "POST", "https://oauth2.googleapis.com/token", headers={
            "Content-Type": "application/x-www-form-urlencoded",
        }, data=urlencode(form).encode("utf-8"))
        access_token, refresh_token = tokens.get("access_token"), tokens.get("refresh_token")
        if not isinstance(access_token, str) or not access_token or not isinstance(refresh_token, str) or not refresh_token:
            raise RuntimeError("token_exchange_failed")
        channel = _json(http, "GET", "https://www.googleapis.com/youtube/v3/channels", headers={
            "Authorization": f"Bearer {access_token}",
        }, params={"part": "id,snippet", "mine": "true"})
        items = channel.get("items") if isinstance(channel.get("items"), list) else []
        expiry = time.time() + float(tokens.get("expires_in", 3600))
        payload = {"access_token": access_token, "refresh_token": refresh_token, "expires_at": expiry}
        candidates = tuple(
            OAuthCandidate(str(item["id"]), str((item.get("snippet") or {}).get("title") or item["id"]), payload, expiry)
            for item in items if isinstance(item, dict) and item.get("id")
        )
        scopes = tuple(str(tokens.get("scope") or " ".join(_YOUTUBE_SCOPES)).split())
    elif provider in {"facebook", "instagram"}:
        from app.services.social.adapters.meta_common import graph_url
        tokens = _json(http, "GET", graph_url("oauth/access_token"), params={
            "client_id": client_id, "client_secret": client_secret,
            "redirect_uri": redirect_uri, "code": code,
        })
        user_token = tokens.get("access_token")
        if not isinstance(user_token, str) or not user_token:
            raise RuntimeError("token_exchange_failed")
        pages = _json(http, "GET", graph_url("me/accounts"), params={
            "fields": "id,name,access_token,instagram_business_account", "access_token": user_token,
        }).get("data", [])
        if not isinstance(pages, list):
            raise RuntimeError("provider_account_not_found")
        expiry = time.time() + float(tokens.get("expires_in", 0)) if tokens.get("expires_in") else None
        candidates_list: list[OAuthCandidate] = []
        for page in pages:
            if not isinstance(page, dict):
                continue
            if provider == "facebook" and page.get("id"):
                account_id = str(page["id"])
            elif provider == "instagram" and isinstance(page.get("instagram_business_account"), dict) and page["instagram_business_account"].get("id"):
                account_id = str(page["instagram_business_account"]["id"])
            else:
                continue
            page_token = page.get("access_token")
            if not isinstance(page_token, str) or not page_token:
                continue
            page_expiry = _meta_page_token_expiry(http, page_token, client_id, client_secret, expiry)
            payload = {
                "access_token": page_token, "user_access_token": user_token,
                "page_access_token": page_token, "expires_at": page_expiry,
                "user_token_expires_at": expiry, "login_flow": "facebook_login",
            }
            candidates_list.append(OAuthCandidate(account_id, str(page.get("name") or account_id), payload, page_expiry))
        candidates = tuple(candidates_list)
        scopes = _META_SCOPES
        if candidates and (meta_extra_scopes() or client.get("config_id")):
            # More than the base list may have been granted (extra permissions, or a Login for Business
            # configuration that defines its own). Record what Meta says was granted, never a guess.
            scopes = _meta_granted_scopes(http, user_token) or _META_SCOPES
    else:
        raise ValueError("Unknown social OAuth provider.")

    if remote_account_id:
        candidates = tuple(item for item in candidates if item.remote_account_id == remote_account_id)
        if not candidates:
            raise RuntimeError("requested_account_mismatch")
    if not candidates:
        raise RuntimeError("provider_account_not_found")
    return OAuthExchange(candidates=candidates, scopes=scopes)


def store_connection(
    db: Any, provider: str, brand_id: str, locale: str, account_id: str,
    payload: dict[str, Any], scopes: tuple[str, ...], *, token_expiry: float | None = None,
) -> str:
    from app.services.social.accounts import AccountRegistry, CredentialStore, SocialAccount

    AccountRegistry.ensure_schema(db)
    credentials = CredentialStore(db)
    credential_ref = credentials.put(payload)
    try:
        AccountRegistry(db).upsert(SocialAccount(
            account_key=f"{brand_id}:{locale}:{provider}", provider=provider,
            brand_id=brand_id, locale=locale, remote_account_id=account_id,
            credential_ref=credential_ref, scopes=scopes, token_expiry=token_expiry,
            connection_status="connected", last_verified_at=time.time(),
        ))
    except Exception:
        credentials.delete(credential_ref)
        raise
    return credential_ref


__all__ = [
    "OAuthCandidate", "OAuthExchange", "build_authorize_url",
    "exchange_and_resolve", "store_connection",
]
