from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from app.services.social.errors import SocialError

GRAPH_VERSION = "v27.0"
GRAPH_HOST = "graph.facebook.com"
INSTAGRAM_GRAPH_HOST = "graph.instagram.com"


def graph_url(path: str, *, host: str = GRAPH_HOST) -> str:
    return f"https://{host}/{GRAPH_VERSION}/{path.lstrip('/')}"


def path_segment(value: Any) -> str:
    return quote(str(value), safe="")


def _error(
    code: str, message: str, *, provider: str = "", retry_after: float | None = None
) -> SocialError:
    from app.services.social.errors import SocialError

    return SocialError(
        code,
        safe_text(message),
        provider=provider,
        retry_after=retry_after,
    )


def safe_text(value: Any) -> str:
    text = str(value or "Meta Graph API request failed.")
    try:
        from app.services.vps_access.redaction import redact_text

        redacted = redact_text(text)
        return redacted[0] if isinstance(redacted, tuple) else str(redacted)
    except ImportError:
        text = re.sub(
            r"(?i)(access_token|appsecret_proof|client_secret|video_url|token|secret)[\s=:]+[^&\s]+",
            r"\1=[REDACTED]",
            text,
        )
        text = re.sub(r"\b(?:EAA|EAAB|IGQV|IGA)[A-Za-z0-9_-]{12,}\b", "[REDACTED:meta-token]", text)
        return re.sub(r"https?://\S+", "[REDACTED:url]", text)


def credential_payload(credentials: Any, account: Any, *, provider: str) -> dict[str, Any]:
    try:
        payload = credentials.get(account.credential_ref)
    except Exception:
        raise _error("auth_expired", "Meta credentials are unavailable.", provider=provider) from None
    if not isinstance(payload, dict):
        raise _error("auth_expired", "Meta credentials are unavailable.", provider=provider)
    return payload


def credential_token(
    credentials: Any,
    account: Any,
    *,
    provider: str,
    now: Any = time.time,
    allow_expired: bool = False,
) -> tuple[str, dict[str, Any], float | None]:
    payload = credential_payload(credentials, account, provider=provider)
    login_flow = str(payload.get("login_flow", "facebook_login")).lower()
    if provider == "instagram" and login_flow in {"instagram", "instagram_login"}:
        candidates = ("instagram_user_access_token", "access_token", "page_access_token")
    else:
        candidates = ("page_access_token", "access_token", "instagram_user_access_token")
    token = next((payload.get(key) for key in candidates if payload.get(key)), None)
    if not isinstance(token, str):
        raise _error("auth_expired", "Meta access token is unavailable.", provider=provider)
    raw_expiry = payload.get("expires_at", getattr(account, "token_expiry", None))
    try:
        expiry = float(raw_expiry) if raw_expiry is not None else None
    except (TypeError, ValueError):
        raise _error("auth_expired", "Meta token expiry is invalid.", provider=provider) from None
    if expiry is not None and not math.isfinite(expiry):
        raise _error("auth_expired", "Meta token expiry is invalid.", provider=provider)
    if not allow_expired and expiry is not None and expiry <= now():
        raise _error("auth_expired", "Meta access token has expired.", provider=provider)
    return token, payload, expiry


def _app_secret(credentials: Any, app_secret_ref: str, *, provider: str) -> tuple[str, dict[str, Any]]:
    try:
        payload = credentials.get(app_secret_ref)
    except Exception:
        raise _error("invalid_request", "Meta app secret is unavailable.", provider=provider) from None
    if not isinstance(payload, dict):
        raise _error("invalid_request", "Meta app secret is unavailable.", provider=provider)
    secret = payload.get("app_secret") or payload.get("client_secret")
    if not isinstance(secret, str) or not secret:
        raise _error("invalid_request", "Meta app secret is unavailable.", provider=provider)
    return secret, payload


def appsecret_proof(token: str, app_secret: str) -> str:
    return hmac.new(app_secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def _response_json(resp: Any) -> dict[str, Any]:
    try:
        data = resp.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _headers(resp: Any) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in (getattr(resp, "headers", {}) or {}).items()}


def usage_headers(resp: Any) -> dict[str, Any]:
    headers = _headers(resp)
    result: dict[str, Any] = {}
    for name in ("X-App-Usage", "X-Business-Use-Case-Usage"):
        raw = headers.get(name.lower())
        if raw is None:
            continue
        try:
            result[name] = json.loads(raw)
        except (TypeError, ValueError):
            result[name] = safe_text(raw)
    return result


def _usage_values(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"call_count", "total_cputime", "total_time", "acc_id_util_pct"}:
                try:
                    yield float(item)
                except (TypeError, ValueError):
                    pass
            yield from _usage_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _usage_values(item)


def _usage_at_limit(resp: Any) -> bool:
    return any(value >= 95 for payload in usage_headers(resp).values() for value in _usage_values(payload))


def _retry_after(resp: Any) -> float | None:
    raw = _headers(resp).get("retry-after")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def map_meta_error(resp: Any, *, provider: str = "") -> SocialError:
    body = _response_json(resp)
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    try:
        code = int(error.get("code"))
    except (TypeError, ValueError):
        code = None
    try:
        subcode = int(error.get("error_subcode"))
    except (TypeError, ValueError):
        subcode = None
    status = int(getattr(resp, "status", 0) or 0)
    detail = error.get("message")
    if not detail:
        raw = getattr(resp, "body", b"")
        raw = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        detail = ("body: " + " ".join(raw.split())[:200]) if raw.strip() else "Meta Graph API request failed (empty body)."
    kind = str(error.get("type") or "")[:40]
    message = safe_text(
        f"Meta HTTP {status} code {code if code is not None else '-'}"
        f"/{subcode if subcode is not None else '-'}{(' ' + kind) if kind else ''}: {detail}"
    )[:400]
    retry_after = _retry_after(resp)

    if subcode in {459, 464}:
        return _error("account_challenge", message, provider=provider, retry_after=retry_after)
    if code == 190:
        return _error("auth_expired", message, provider=provider, retry_after=retry_after)
    if code == 368 or code == 10 or (code is not None and 200 <= code <= 299):
        return _error("permission_missing", message, provider=provider, retry_after=retry_after)
    if code == 9007:
        return _error("quota_exhausted", message, provider=provider, retry_after=retry_after)
    if (
        code in {4, 17, 32, 341, 613, 80001, 80002}
        or _usage_at_limit(resp)
        or re.search(r"\brate[- ]limit\b", message, re.I)
    ):
        return _error("rate_limited", message, provider=provider, retry_after=retry_after)
    if re.search(
        r"\b(?:quota|publishing|content|post)\s+limit\b.*\b(?:reached|exceeded|exhausted)\b|"
        r"\blimit\s+(?:has\s+been\s+)?reached\b",
        message,
        re.I,
    ):
        return _error("quota_exhausted", message, provider=provider, retry_after=retry_after)
    # Codes 1 and 2 are temporary whatever the HTTP status: https://developers.facebook.com/docs/graph-api/guides/error-handling
    if code in {1, 2} or 500 <= status <= 599:
        return _error("transient", message, provider=provider, retry_after=retry_after)
    return _error("invalid_request", message, provider=provider, retry_after=retry_after)


def meta_request(
    http: Any,
    credentials: Any,
    account: Any,
    app_secret_ref: str,
    method: str,
    url: str,
    *,
    provider: str,
    now: Any = time.time,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    data: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
    on_disconnect: str = "transient",
    token_override: str | None = None,
    authorization_scheme: str | None = None,
) -> Any:
    token = token_override or credential_token(credentials, account, provider=provider, now=now)[0]
    secret, _ = _app_secret(credentials, app_secret_ref, provider=provider)
    request_params = dict(params or {})
    request_params["appsecret_proof"] = appsecret_proof(token, secret)
    request_headers = dict(headers or {})
    if authorization_scheme:
        request_headers["Authorization"] = f"{authorization_scheme} {token}"
    else:
        request_params["access_token"] = token
    try:
        resp = http.request(
            method,
            url,
            headers=request_headers or None,
            params=request_params or None,
            json=json_body,
            data=data,
            timeout=timeout,
        )
    except Exception:
        raise _error(
            on_disconnect,
            "Meta request ended without a response.",
            provider=provider,
        ) from None
    body = _response_json(resp)
    if int(getattr(resp, "status", 0) or 0) >= 400 or isinstance(body.get("error"), dict):
        raise map_meta_error(resp, provider=provider)
    return resp


def step_result(**values: Any) -> Any:
    from app.services.social.adapters.base import StepResult

    return StepResult(**values)
