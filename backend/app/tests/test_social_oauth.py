from __future__ import annotations

import base64
import hashlib
import json
import logging
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import social_oauth
from app.security import require_admin_token
from app.services.social.accounts import AccountRegistry, CredentialStore
from app.services.social.adapters.base import UrllibHttpClient
from app.services.vps_access.redaction import redact_text
from app.middleware.request_logging import MediaAccessLogFilter


class _Store:
    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row

    def connection(self):
        from contextlib import contextmanager

        @contextmanager
        def opened():
            yield self.db
        return opened()


class _Response:
    status = 200
    headers: dict[str, str] = {}

    def __init__(self, body: dict):
        self.body = body

    def json(self):
        return self.body


class _Http:
    def __init__(self, *responses: dict):
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError("Unexpected provider request")
        return _Response(self.responses.pop(0))


@pytest.fixture
def oauth(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_DIRECT", "1")
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "https://app.example.com")
    monkeypatch.setenv("LYNEWRIGHT_SECRET_KEY", "test-social-oauth-secret-key-long-enough")
    store = _Store()
    monkeypatch.setattr(social_oauth, "_store", lambda: store)
    # The bare test app does not run the production lifespan hook.
    from app.middleware.request_logging import configure_media_access_log_redaction
    configure_media_access_log_redaction()
    app = FastAPI()
    app.include_router(social_oauth.router)
    app.dependency_overrides[require_admin_token] = lambda: {"id": 17, "role": "admin"}
    client = TestClient(app, follow_redirects=False)
    return client, store


def _save_app(client: TestClient, group: str = "youtube") -> dict:
    response = client.put(f"/api/social/apps/{group}", json={
        "client_id": "CLIENT_ID_SENTINEL_1234",
        "client_secret": "APP_SECRET_SENTINEL_987654",
    })
    assert response.status_code == 200
    return response.json()


def _start(client: TestClient, provider: str = "youtube", brand_id: str = "main", locale: str = "es"):
    group = "youtube" if provider == "youtube" else "meta"
    response = client.post(f"/api/social/oauth/{group}/start", json={
        "provider": provider, "brand_id": brand_id, "locale": locale,
    })
    assert response.status_code == 200, response.text
    authorize_url = response.json()["authorize_url"]
    return authorize_url, parse_qs(urlsplit(authorize_url).query)


def _counts(store: _Store) -> tuple[int, int, int]:
    db = store.db
    return tuple(int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]) for table in (
        "social_accounts", "social_oauth_pending", "social_credentials",
    ))


def _audit_text(store: _Store) -> str:
    rows = store.db.execute(
        "SELECT actor_user_id,action,provider,brand_id,locale,outcome,created_at FROM social_oauth_audit",
    ).fetchall()
    return json.dumps([dict(row) for row in rows])


def _assert_no_leaks(response, *sentinels: str) -> None:
    material = response.text + str(response.headers.get("location", ""))
    assert all(value not in material for value in sentinels)


def test_start_uses_https_redirects_scopes_pkce_and_only_stores_state_hash(oauth):
    client, store = oauth
    _save_app(client, "youtube")
    _, params = _start(client)

    assert params["redirect_uri"] == ["https://app.example.com/api/social/oauth/youtube/callback"]
    assert set(params["scope"][0].split()) == {
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    }
    state = params["state"][0]
    assert params["code_challenge_method"] == ["S256"]
    row = store.db.execute("SELECT * FROM social_oauth_states").fetchone()
    assert row["state_hash"] == hashlib.sha256(state.encode()).hexdigest()
    assert state not in json.dumps(dict(row))
    from app.services.secret_store import decrypt_secret
    verifier = decrypt_secret(row["code_verifier_ciphertext"])
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert params["code_challenge"] == [challenge]

    _save_app(client, "meta")
    _, meta_params = _start(client, "facebook")
    assert meta_params["redirect_uri"] == ["https://app.example.com/api/social/oauth/meta/callback"]
    assert set(meta_params["scope"][0].split()) == {
        "pages_manage_posts", "pages_read_engagement", "pages_show_list",
        "instagram_basic", "instagram_content_publish",
    }
    assert "code_challenge" not in meta_params


@pytest.mark.parametrize(
    ("case", "query", "reason"),
    [
        ("unknown", {"code": "AUTH_CODE_SENTINEL", "state": "not-a-state"}, "unknown_state"),
        ("provider_error", {"error": "access_denied"}, "provider_error"),
        ("missing_code", {}, "missing_code"),
    ],
)
def test_callback_rejects_unknown_error_and_missing_code_without_storing(oauth, case, query, reason):
    client, store = oauth
    if case != "unknown":
        _save_app(client)
        _, params = _start(client)
        query = {**query, "state": params["state"][0]}
    response = client.get("/api/social/oauth/youtube/callback", params=query)
    assert response.status_code == 303
    assert f"reason={reason}" in response.headers["location"]
    _assert_no_leaks(response, "AUTH_CODE_SENTINEL", "APP_SECRET_SENTINEL", "YT_ACCESS_SENTINEL")
    assert _counts(store)[0:2] == (0, 0)


@pytest.mark.parametrize("kind", ["expired", "used"])
def test_callback_rejects_expired_and_reused_state_without_storing(oauth, kind):
    client, store = oauth
    _save_app(client)
    _, params = _start(client)
    state = params["state"][0]
    with store.db:
        if kind == "expired":
            store.db.execute("UPDATE social_oauth_states SET expires_at=0")
        else:
            store.db.execute("UPDATE social_oauth_states SET used_at=1")
    response = client.get("/api/social/oauth/youtube/callback", params={"code": "AUTH_CODE_SENTINEL", "state": state})
    expected = "expired_state" if kind == "expired" else "used_state"
    assert response.status_code == 303
    assert f"reason={expected}" in response.headers["location"]
    _assert_no_leaks(response, "AUTH_CODE_SENTINEL", state, "APP_SECRET_SENTINEL")
    assert _counts(store)[0:2] == (0, 0)


def test_callback_with_one_candidate_stores_encrypted_account_and_redacts_sentinels(oauth, monkeypatch, caplog):
    client, store = oauth
    _save_app(client)
    _, params = _start(client)
    state = params["state"][0]
    code = "AUTH_CODE_SENTINEL"
    access_token = "YT_ACCESS_SENTINEL_private_value"
    refresh_token = "YT_REFRESH_SENTINEL_private_value"
    fake = _Http(
        {"access_token": access_token, "refresh_token": refresh_token, "expires_in": 3600},
        {"items": [{"id": "channel-42", "snippet": {"title": "My account"}}]},
    )
    monkeypatch.setattr(social_oauth, "_http_client", lambda: fake)
    with caplog.at_level(logging.DEBUG):
        response = client.get("/api/social/oauth/youtube/callback", params={"code": code, "state": state})

    assert response.status_code == 303
    assert response.headers["location"].endswith("/settings/social?result=connected&account=youtube")
    _assert_no_leaks(response, code, state, access_token, refresh_token, "APP_SECRET_SENTINEL")
    accounts = AccountRegistry(store.db).list()
    assert len(accounts) == 1
    assert accounts[0].remote_account_id == "channel-42"
    assert accounts[0].connection_status == "connected"
    credential = CredentialStore(store.db).get(accounts[0].credential_ref)
    assert credential["access_token"] == access_token
    assert credential["refresh_token"] == refresh_token
    cipher = store.db.execute("SELECT ciphertext FROM social_credentials WHERE credential_ref=?", (accounts[0].credential_ref,)).fetchone()[0]
    assert access_token not in cipher and refresh_token not in cipher
    assert all(value not in _audit_text(store) for value in (code, state, access_token, refresh_token, "APP_SECRET_SENTINEL"))
    assert all(value not in caplog.text for value in (code, state, access_token, refresh_token, "APP_SECRET_SENTINEL"))


def test_meta_multiple_pages_are_encrypted_until_admin_selects_one(oauth, monkeypatch):
    client, store = oauth
    _save_app(client, "meta")
    _, params = _start(client, "facebook")
    user_token = "META_USER_TOKEN_SENTINEL_private"
    page_token_1 = "META_PAGE_ONE_TOKEN_SENTINEL"
    page_token_2 = "META_PAGE_TWO_TOKEN_SENTINEL"
    fake = _Http(
        {"access_token": user_token, "expires_in": 3600},
        {"data": [
            {"id": "page-1", "name": "North Page", "access_token": page_token_1},
            {"id": "page-2", "name": "South Page", "access_token": page_token_2},
        ]},
    )
    monkeypatch.setattr(social_oauth, "_http_client", lambda: fake)
    callback = client.get("/api/social/oauth/meta/callback", params={"code": "AUTH_CODE_SENTINEL", "state": params["state"][0]})
    assert callback.status_code == 303
    assert "result=choose" in callback.headers["location"]
    assert all(value not in callback.headers["location"] for value in (user_token, page_token_1, page_token_2, "AUTH_CODE_SENTINEL", params["state"][0]))
    pending_id = parse_qs(urlsplit(callback.headers["location"]).query)["pending"][0]
    row = store.db.execute("SELECT payload_ciphertext FROM social_oauth_pending WHERE id=?", (pending_id,)).fetchone()
    assert row is not None and all(token not in row[0] for token in (user_token, page_token_1, page_token_2))

    app = client.app
    app.dependency_overrides[require_admin_token] = lambda: {"id": 18, "role": "admin"}
    assert client.get(f"/api/social/oauth/pending/{pending_id}").status_code == 404
    app.dependency_overrides[require_admin_token] = lambda: {"id": 17, "role": "admin"}
    choices = client.get(f"/api/social/oauth/pending/{pending_id}")
    assert choices.json() == {"candidates": [
        {"remote_account_id": "page-1", "name": "North Page"},
        {"remote_account_id": "page-2", "name": "South Page"},
    ]}
    assert all(token not in choices.text for token in (user_token, page_token_1, page_token_2))
    selected = client.post(f"/api/social/oauth/pending/{pending_id}/select", json={"remote_account_id": "page-2"})
    assert selected.status_code == 200
    assert selected.json() == {"status": "connected", "provider": "facebook"}
    accounts = AccountRegistry(store.db).list()
    assert len(accounts) == 1 and accounts[0].remote_account_id == "page-2"
    assert CredentialStore(store.db).get(accounts[0].credential_ref)["page_access_token"] == page_token_2
    assert store.db.execute("SELECT COUNT(*) FROM social_oauth_pending").fetchone()[0] == 0


def test_app_credentials_are_write_only_and_environment_ref_wins(oauth, monkeypatch):
    client, store = oauth
    saved = _save_app(client, "meta")
    assert saved == {"configured": True, "client_id_hint": "1234", "updated_at": saved["updated_at"], "config_id": None}
    assert "APP_SECRET_SENTINEL" not in json.dumps(saved)
    read = client.get("/api/social/apps/meta")
    assert read.status_code == 200
    assert "APP_SECRET_SENTINEL" not in read.text and "CLIENT_ID_SENTINEL" not in read.text
    stored_ref = store.db.execute("SELECT credential_ref FROM social_oauth_apps WHERE provider_group='meta'").fetchone()[0]
    env_ref = CredentialStore(store.db).put({"client_id": "ENV_CLIENT_9876", "client_secret": "ENV_SECRET_SENTINEL"})
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_META_APP_CREDENTIAL_REF", env_ref)
    env_read = client.get("/api/social/apps/meta")
    assert env_read.json()["client_id_hint"] == "9876"
    assert env_read.json()["updated_at"] is not None
    assert "ENV_SECRET_SENTINEL" not in env_read.text
    assert store.db.execute("SELECT credential_ref FROM social_oauth_apps WHERE provider_group='meta'").fetchone()[0] == stored_ref
    authorize_url, _params = _start(client, "instagram")
    assert "ENV_CLIENT_9876" in authorize_url
    assert "ENV_SECRET_SENTINEL" not in authorize_url


def test_public_url_requires_https_except_localhost(oauth, monkeypatch):
    client, _store = oauth
    _save_app(client)
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "http://social.example.test")
    response = client.post("/api/social/oauth/youtube/start", json={
        "provider": "youtube", "brand_id": "main", "locale": "es",
    })
    assert response.status_code == 400 and response.json()["detail"] == "https_required"
    assert "state" not in response.text and "secret" not in response.text
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "http://localhost:8000")
    local = client.post("/api/social/oauth/youtube/start", json={
        "provider": "youtube", "brand_id": "main", "locale": "es",
    })
    assert local.status_code == 200
    local_params = parse_qs(urlsplit(local.json()["authorize_url"]).query)
    assert local_params["redirect_uri"] == ["http://localhost:8000/api/social/oauth/youtube/callback"]


def test_start_is_limited_to_ten_per_admin_per_ten_minutes(oauth):
    client, _store = oauth
    _save_app(client)
    for _ in range(10):
        assert client.post("/api/social/oauth/youtube/start", json={
            "provider": "youtube", "brand_id": "main", "locale": "es",
        }).status_code == 200
    limited = client.post("/api/social/oauth/youtube/start", json={
        "provider": "youtube", "brand_id": "main", "locale": "es",
    })
    assert limited.status_code == 429
    assert limited.json()["detail"] == "rate_limited"


def test_oauth_routes_are_404_when_direct_feature_is_disabled(oauth, monkeypatch):
    client, _store = oauth
    monkeypatch.delenv("LYNEWRIGHT_SOCIAL_DIRECT", raising=False)
    client.app.dependency_overrides[require_admin_token] = lambda: pytest.fail("disabled routes must be hidden before admin auth")
    assert client.get("/api/social/oauth/status").status_code == 404
    assert client.get("/api/social/apps/meta").status_code == 404
    assert client.get("/api/social/accounts").status_code == 404
    assert client.delete("/api/social/accounts/main%3Aar%3Ayoutube").status_code == 404
    assert client.post("/api/social/oauth/meta/start", json={}).status_code == 404
    assert client.get("/api/social/oauth/meta/callback", params={"code": "sentinel", "state": "sentinel"}).status_code == 404
    assert client.get("/api/social/oauth/pending/pending-id").status_code == 404
    assert client.post("/api/social/oauth/pending/pending-id/select", json={}).status_code == 404


def test_invalid_oauth_provider_attempts_are_audited(oauth):
    client, store = oauth
    start = client.post("/api/social/oauth/other/start", json={})
    callback = client.get("/api/social/oauth/other/callback")
    assert start.status_code == 404
    assert callback.status_code == 303
    rows = store.db.execute("SELECT action,provider,outcome FROM social_oauth_audit ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [
        ("start", "unknown", "invalid_provider"),
        ("callback", "unknown", "invalid_provider"),
    ]


def test_oauth_query_values_are_removed_from_uvicorn_access_logs():
    code = "AUTH_CODE_SENTINEL"
    state = "OAUTH_STATE_SENTINEL"
    path = f"/api/social/oauth/meta/callback?code={code}&state={state}"
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s - \"%s %s %s\" %s", (
        "127.0.0.1", "GET", path, "HTTP/1.1", 303,
    ), None)
    assert MediaAccessLogFilter().filter(record)
    assert code not in record.getMessage()
    assert state not in record.getMessage()


def test_redaction_helper_does_not_echo_sensitive_key_values():
    value, _count = redact_text("client_secret=APP_SECRET_SENTINEL access_token=YT_ACCESS_SENTINEL")
    assert "APP_SECRET_SENTINEL" not in value
    assert "YT_ACCESS_SENTINEL" not in value


def test_meta_config_id_replaces_scope_and_survives_credential_replace(oauth):
    client, store = oauth
    _save_app(client, "meta")
    assert client.put("/api/social/apps/meta", json={"config_id": "abc"}).status_code == 422
    assert client.put("/api/social/apps/youtube", json={"config_id": "1234567890"}).status_code == 422
    saved = client.put("/api/social/apps/meta", json={"config_id": "1234567890123"})
    assert saved.status_code == 200 and saved.json()["config_id"] == "1234567890123"
    assert "APP_SECRET_SENTINEL" not in saved.text
    _, params = _start(client, "facebook")
    assert params["config_id"] == ["1234567890123"]
    assert params["override_default_response_type"] == ["true"]
    assert "scope" not in params
    _save_app(client, "meta")
    assert client.get("/api/social/apps/meta").json()["config_id"] == "1234567890123"
    cleared = client.put("/api/social/apps/meta", json={"config_id": ""})
    assert cleared.json()["config_id"] is None
    _, params = _start(client, "instagram")
    assert "config_id" not in params and "pages_show_list" in params["scope"][0]


def test_meta_callback_with_no_pages_reports_no_accounts(oauth, monkeypatch):
    client, store = oauth
    _save_app(client, "meta")
    _, params = _start(client, "facebook")
    fake = _Http({"access_token": "META_USER_TOKEN_SENTINEL_x", "expires_in": 3600}, {"data": []})
    monkeypatch.setattr(social_oauth, "_http_client", lambda: fake)
    callback = client.get("/api/social/oauth/meta/callback", params={"code": "AUTH_CODE_SENTINEL", "state": params["state"][0]})
    assert callback.status_code == 303
    assert callback.headers["location"].endswith("result=error&reason=no_accounts")
    assert _counts(store)[:2] == (0, 0)
    assert "no_accounts" in _audit_text(store)
    _assert_no_leaks(callback, "META_USER_TOKEN_SENTINEL_x", "AUTH_CODE_SENTINEL", params["state"][0])


def test_meta_page_token_that_never_expires_is_stored_without_expiry(oauth, monkeypatch):
    client, store = oauth
    _save_app(client, "meta")
    _, params = _start(client, "facebook")
    fake = _Http(
        {"access_token": "META_USER_TOKEN_SENTINEL_y", "expires_in": 5_184_000},
        {"data": [{"id": "page-9", "name": "Main page", "access_token": "META_PAGE_TOKEN_SENTINEL_y"}]},
        {"data": {"is_valid": True, "expires_at": 0}},
    )
    monkeypatch.setattr(social_oauth, "_http_client", lambda: fake)
    callback = client.get("/api/social/oauth/meta/callback", params={"code": "AUTH_CODE_SENTINEL", "state": params["state"][0]})
    assert callback.headers["location"].endswith("result=connected&account=facebook")
    account = AccountRegistry(store.db).get("main:es:facebook")
    assert account.token_expiry is None
    payload = CredentialStore(store.db).get(account.credential_ref)
    assert payload["expires_at"] is None and payload["page_access_token"] == "META_PAGE_TOKEN_SENTINEL_y"
    assert payload["user_token_expires_at"] is not None
    assert fake.calls[-1][1].endswith("/debug_token")
    _assert_no_leaks(callback, "META_PAGE_TOKEN_SENTINEL_y", "APP_SECRET_SENTINEL")


def test_admin_switches_publisher_mode_with_audit(oauth):
    client, store = oauth
    from app.services.social.accounts import SocialAccount
    from app.services.social.publisher_mode import PublisherMode
    AccountRegistry.ensure_schema(store.db)
    ref = CredentialStore(store.db).put({"access_token": "TOKEN_SENTINEL_MODE"})
    AccountRegistry(store.db).upsert(SocialAccount(
        account_key="main:es:youtube", provider="youtube", brand_id="main", locale="es",
        remote_account_id="channel-1", credential_ref=ref, scopes=("x",), token_expiry=None,
        connection_status="connected", last_verified_at=None,
    ))
    listed = client.get("/api/social/accounts").json()["accounts"]
    assert listed[0]["publisher_mode"] == "buffer"
    assert client.put("/api/social/accounts/main:es:youtube/mode", json={"mode": "x"}).status_code == 422
    assert client.put("/api/social/accounts/missing:es:youtube/mode", json={"mode": "direct"}).status_code == 404
    changed = client.put("/api/social/accounts/main:es:youtube/mode", json={"mode": "direct"})
    assert changed.status_code == 200 and changed.json()["publisher_mode"] == "direct"
    assert PublisherMode(store.db).get("main:es:youtube") == "direct"
    history = store.db.execute("SELECT actor,mode FROM social_publisher_mode_history").fetchall()
    assert [tuple(row) for row in history] == [("admin:17", "direct")]
    assert "mode_direct" in _audit_text(store)
    assert "TOKEN_SENTINEL_MODE" not in changed.text
    assert client.get("/api/social/accounts").json()["accounts"][0]["publisher_mode"] == "direct"


def test_app_credential_ref_prefers_env_then_dashboard_row(oauth, monkeypatch):
    client, store = oauth
    from app.services.social.accounts import app_credential_ref
    assert app_credential_ref(store.db, "meta") == ""
    _save_app(client, "meta")
    saved = store.db.execute("SELECT credential_ref FROM social_oauth_apps WHERE provider_group='meta'").fetchone()[0]
    assert app_credential_ref(store.db, "meta") == saved
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_META_APP_CREDENTIAL_REF", "env-ref")
    assert app_credential_ref(store.db, "meta") == "env-ref"


def test_meta_extra_scopes_setting_is_requested_and_bad_names_are_ignored(oauth, monkeypatch):
    client, _ = oauth
    _save_app(client, "meta")
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_META_EXTRA_SCOPES", "publish_video, pages_read_user_content pages_show_list Bad-Name x")
    _, params = _start(client, "facebook")
    assert params["scope"][0].split() == [
        "pages_manage_posts", "pages_read_engagement", "pages_show_list",
        "instagram_basic", "instagram_content_publish", "publish_video", "pages_read_user_content",
    ]


def test_youtube_extra_scopes_setting_is_requested_and_other_addresses_are_ignored(oauth, monkeypatch):
    client, _ = oauth
    _save_app(client, "youtube")
    monkeypatch.setenv(
        "LYNEWRIGHT_SOCIAL_YOUTUBE_EXTRA_SCOPES",
        "https://www.googleapis.com/auth/youtube.force-ssl, https://www.googleapis.com/auth/youtube.upload "
        "https://www.googleapis.com/auth/drive https://evil.example/auth/youtube pages_show_list "
        "https://www.googleapis.com/auth/yt-analytics.readonly https://www.googleapis.com/auth/yt-analyticsx "
        "https://www.googleapis.com/auth/youtubepartner-channel-audit",
    )
    _, params = _start(client)
    assert params["scope"][0].split() == [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/yt-analytics.readonly",
    ]


def _meta_connect(client, monkeypatch, *answers):
    _, params = _start(client, "facebook", brand_id="second-brand", locale="en")
    fake = _Http(
        {"access_token": "META_USER_TOKEN_SENTINEL_z", "expires_in": 5_184_000},
        {"data": [{"id": "page-7", "name": "Front desk", "access_token": "META_PAGE_TOKEN_SENTINEL_z"}]},
        {"data": {"is_valid": True, "expires_at": 0}},
        *answers,
    )
    monkeypatch.setattr(social_oauth, "_http_client", lambda: fake)
    callback = client.get("/api/social/oauth/meta/callback", params={"code": "AUTH_CODE_SENTINEL", "state": params["state"][0]})
    assert callback.headers["location"].endswith("result=connected&account=facebook")
    _assert_no_leaks(callback, "META_PAGE_TOKEN_SENTINEL_z", "META_USER_TOKEN_SENTINEL_z")
    return fake


def test_meta_connection_records_the_permissions_meta_says_were_granted(oauth, monkeypatch):
    client, store = oauth
    _save_app(client, "meta")
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_META_EXTRA_SCOPES", "publish_video pages_read_user_content")
    fake = _meta_connect(client, monkeypatch, {"data": [
        {"permission": "pages_show_list", "status": "granted"},
        {"permission": "publish_video", "status": "granted"},
        {"permission": "pages_read_user_content", "status": "declined"},
        {"permission": "Not A Name", "status": "granted"},
    ]})
    assert fake.calls[-1][1].endswith("/me/permissions")
    assert AccountRegistry(store.db).get("second-brand:en:facebook").scopes == ("pages_show_list", "publish_video")


def test_meta_connection_keeps_the_base_list_when_the_granted_list_cannot_be_read(oauth, monkeypatch):
    client, store = oauth
    _save_app(client, "meta")
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_META_EXTRA_SCOPES", "publish_video")
    _meta_connect(client, monkeypatch)          # no answer left for the permissions question
    scopes = AccountRegistry(store.db).get("second-brand:en:facebook").scopes
    assert "publish_video" not in scopes and "pages_manage_posts" in scopes


def test_meta_connection_without_the_setting_asks_nothing_extra(oauth, monkeypatch):
    client, store = oauth
    _save_app(client, "meta")
    fake = _meta_connect(client, monkeypatch)
    assert fake.calls[-1][1].endswith("/debug_token")
    assert "publish_video" not in AccountRegistry(store.db).get("second-brand:en:facebook").scopes
