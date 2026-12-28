from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.services.social.accounts import AccountRegistry, CredentialStore, SocialAccount
from app.services.social.errors import SocialError
from app.services.social.publisher_mode import PublisherMode
from app.tests.test_social_login_status import _Secrets, _Web, _reply


@pytest.fixture
def social_db(tmp_path: Path):
    db = sqlite3.connect(tmp_path / "social-accounts.sqlite3")
    AccountRegistry.ensure_schema(db)
    PublisherMode.ensure_schema(db)
    yield db
    db.close()


def _account(
    provider: str = "youtube", *, locale: str = "es", brand_id: str = "main",
    status: str = "connected", credential_ref: str = "cred_test",
) -> SocialAccount:
    return SocialAccount(
        account_key=f"{brand_id}:{locale}:{provider}", provider=provider, brand_id=brand_id,
        locale=locale, remote_account_id=f"remote-{provider}", credential_ref=credential_ref,
        scopes=("publish", "read"), token_expiry=2_000.0,
        connection_status=status, last_verified_at=1_000.0,
    )


def test_registry_validates_keys_lists_and_resolves_connected_accounts(social_db) -> None:
    clock = [10.0]
    registry = AccountRegistry(social_db, now=lambda: clock[0])
    registry.upsert(_account("instagram"))
    registry.upsert(_account("facebook"))
    registry.upsert(_account("youtube"))
    registry.upsert(_account("facebook", locale="en", status="needs_reconnect"))
    resolved = registry.resolve("main", "es")
    assert [account.provider for account in resolved] == ["youtube", "facebook", "instagram"]
    assert [account.provider for account in registry.resolve("main", "en")] == []
    assert len(registry.list(brand_id="main")) == 4

    registry.mark_status("main:es:youtube", "needs_reconnect", verified_at=20.0)
    assert registry.get("main:es:youtube").last_verified_at == 20.0
    assert [account.provider for account in registry.resolve("main", "es")] == ["facebook", "instagram"]
    clock[0] = 30.0
    registry.mark_status("main:es:youtube", "connected")
    assert registry.get("main:es:youtube").last_verified_at == 20.0


@pytest.mark.parametrize(
    "account",
    [
        _account("tiktok"),
        _account("youtube", locale="not a language"),
        _account("youtube", brand_id="1main"),
        SocialAccount("wrong:key", "youtube", "main", "es", "remote", "cred", (), None, "connected", None),
    ],
)
def test_registry_rejects_invalid_provider_locale_brand_or_key(social_db, account: SocialAccount) -> None:
    with pytest.raises(ValueError):
        AccountRegistry(social_db).upsert(account)


def test_credential_store_encrypts_and_round_trips_tokens(social_db) -> None:
    store = CredentialStore(social_db)
    payload = {"access_token": "EAAB-secret-access-token", "refresh_token": "ya29.secret-refresh-token", "expires_at": 4_000}
    reference = store.put(payload)
    ciphertext = social_db.execute(
        "SELECT ciphertext FROM social_credentials WHERE credential_ref=?", (reference,),
    ).fetchone()[0]
    assert "EAAB-secret-access-token" not in ciphertext
    assert "ya29.secret-refresh-token" not in ciphertext
    assert store.get(reference) == payload

    store.replace(reference, {"access_token": "rotated-token"})
    assert store.get(reference) == {"access_token": "rotated-token"}
    account = _account(credential_ref=reference)
    assert "EAAB-secret-access-token" not in repr(account)


def test_error_safe_dict_redacts_meta_and_google_tokens() -> None:
    error = SocialError(
        "auth_expired", "Rejected EAAB-secret-value and ya29.google-secret-value", provider="facebook",
    ).to_safe_dict()
    assert error["provider"] == "facebook"
    assert "EAAB-secret-value" not in error["message"]
    assert "ya29.google-secret-value" not in error["message"]
    assert "[REDACTED" in error["message"]
    assert set(error) == {"code", "message", "provider", "retry_after"}


def test_social_error_uses_contract_retry_defaults() -> None:
    assert SocialError("transient", "Temporary failure").retryable is True
    assert SocialError("auth_expired", "Reconnect required").retryable is False
    assert SocialError("auth_expired", "Retry explicitly", retryable=True).retryable is True


def test_publisher_mode_defaults_and_audits_changes(social_db) -> None:
    modes = PublisherMode(social_db)
    account_key = "main:es:youtube"
    assert modes.get(account_key) == "buffer"
    modes.set(account_key, "direct", actor="operator-1", reason="approved migration")
    assert modes.get(account_key) == "direct"
    history = social_db.execute(
        "SELECT account_key,mode,actor,reason FROM social_publisher_mode_history ORDER BY id",
    ).fetchall()
    assert history == [(account_key, "direct", "operator-1", "approved migration")]
    with pytest.raises(ValueError):
        modes.set(account_key, "manual", actor="operator-1", reason="invalid")
    assert modes.get(account_key) == "direct"


def test_forget_account_removes_only_disconnected_accounts(social_db) -> None:
    from app.services.social.accounts import forget_account

    registry = AccountRegistry(social_db)
    registry.upsert(_account("facebook", locale="en"))
    PublisherMode(social_db).set("main:en:facebook", "direct", actor="operator-1", reason="test")
    with pytest.raises(RuntimeError, match="account_not_disconnected"):
        forget_account(social_db, "main:en:facebook")
    registry.mark_status("main:en:facebook", "disconnected")
    assert forget_account(social_db, "main:en:facebook").account_key == "main:en:facebook"
    with pytest.raises(KeyError):
        registry.get("main:en:facebook")
    assert PublisherMode(social_db).get("main:en:facebook") == "buffer"
    history = social_db.execute("SELECT COUNT(*) FROM social_publisher_mode_history").fetchone()[0]
    assert history == 1
    with pytest.raises(KeyError):
        forget_account(social_db, "main:en:facebook")


@pytest.mark.parametrize(("answer", "code"), [
    (OSError("no route"), "transient"),
    (_reply(400, {"error": {"code": 190, "message": "bad token"}}), "auth_expired")])
def test_not_reaching_meta_is_not_a_dead_login(answer, code: str) -> None:
    from types import SimpleNamespace

    from app.services.social.adapters.facebook_reels import FacebookReelsAdapter

    secrets = _Secrets(cred={"access_token": "p", "page_access_token": "p", "expires_at": 10,
                             "user_access_token": "u", "user_token_expires_at": 864_000.0},
                       app={"app_id": "i", "app_secret": "s"})
    adapter = FacebookReelsAdapter(_Web(answer), secrets, app_secret_ref="app", now=lambda: 86_400.0)
    account = SimpleNamespace(credential_ref="cred", scopes=(), remote_account_id="page-1", token_expiry=None)
    assert adapter.health(account)["error"] == code
