from __future__ import annotations

import io
import importlib.util
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "tools" / "social_connect.py"
_SPEC = importlib.util.spec_from_file_location("social_connect", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
_OAuthCallback = _MODULE._OAuthCallback


def _handler(path: str):
    handler = object.__new__(_OAuthCallback)
    handler.server = SimpleNamespace(oauth_state="expected-state", oauth_result=None)
    handler.path = path
    handler.wfile = io.BytesIO()
    responses = []
    headers = []
    handler.send_response = responses.append
    handler.send_header = lambda *value: headers.append(value)
    handler.end_headers = lambda: None
    return handler, responses, headers


def test_loopback_oauth_callback_checks_state_before_accepting_code() -> None:
    accepted, accepted_status, _accepted_headers = _handler(
        "/callback?code=authorization-code&state=expected-state",
    )
    accepted.do_GET()
    assert accepted.server.oauth_result == {"code": "authorization-code", "error": ""}
    assert accepted_status == [200]

    rejected, rejected_status, _rejected_headers = _handler(
        "/callback?code=authorization-code&state=attacker-state",
    )
    rejected.do_GET()
    assert rejected.server.oauth_result == {"error": "state_mismatch"}
    assert rejected_status == [400]
    assert "authorization-code" not in rejected.wfile.getvalue().decode()


def test_loopback_connector_uses_shared_oauth_helpers(tmp_path, monkeypatch) -> None:
    from app.services.social import oauth_connect
    from app.services.social.accounts import AccountRegistry, CredentialStore
    from app.services.social.oauth_connect import OAuthCandidate, OAuthExchange

    monkeypatch.setenv("LYNEWRIGHT_SECRET_KEY", "test-social-oauth-secret-key-long-enough")
    db = sqlite3.connect(tmp_path / "cli-social.sqlite3", check_same_thread=False)
    db.row_factory = sqlite3.Row
    AccountRegistry.ensure_schema(db)
    app_ref = CredentialStore(db).put({"client_id": "client-1", "client_secret": "client-secret"})

    class Store:
        @contextmanager
        def connection(self):
            yield db

    monkeypatch.setattr("app.services.platform_services.PlatformStore", Store)
    monkeypatch.setattr("app.services.social.adapters.base.UrllibHttpClient", lambda: object())
    monkeypatch.setattr(_MODULE, "_callback", lambda state, port, url: ("authorization-code", f"http://127.0.0.1:{port}/callback"))
    calls = {}

    def authorize(provider, client_id, redirect_uri, state, code_challenge=None):
        calls["authorize"] = (provider, client_id, redirect_uri, state, code_challenge)
        return "https://provider.example/authorize"

    def exchange(provider, code, client, redirect_uri, http, remote_account_id, *, code_verifier=None):
        calls["exchange"] = (provider, code, client["client_id"], redirect_uri, remote_account_id)
        return OAuthExchange((OAuthCandidate("channel-1", "Channel", {"access_token": "token"}, 123.0),), ("scope",))

    monkeypatch.setattr(oauth_connect, "build_authorize_url", authorize)
    monkeypatch.setattr(oauth_connect, "exchange_and_resolve", exchange)
    monkeypatch.setattr(oauth_connect, "store_connection", lambda *args, **kwargs: "account-credential-ref")
    result = _MODULE.connect(SimpleNamespace(
        provider="youtube", client_credential_ref=app_ref, port=8765,
        brand_id="main", locale="es", remote_account_id="",
    ))
    assert result == "account-credential-ref"
    assert calls["authorize"][:3] == ("youtube", "client-1", "http://127.0.0.1:8765/callback")
    assert calls["exchange"] == ("youtube", "authorization-code", "client-1", "http://127.0.0.1:8765/callback", None)
    db.close()
