from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services.core_tools import CoreToolRuntime
from app.services.platform_services import PlatformStore
from app.services.social.accounts import AccountRegistry, SocialAccount
from app.services.social.content_package import VideoRef
from app.services.social.ledger import LedgerService
from app.services.social.publisher_mode import PublisherMode
from app.services.social.tools import register_social_tools


def _package() -> dict[str, Any]:
    return {
        "brand_id": "main", "locale": "es", "content_id": "content-1",
        "variant_id": "v1", "approved": True,
        "video": {"media_id": "media-1", "sha256": "a" * 64, "bytes": 17,
                   "mime": "video/mp4", "duration_s": 10, "width": 1080, "height": 1920},
        "metadata": {
            "youtube": {"title": "title", "description": "", "tags": []},
            "instagram": {"caption": "caption"},
            "facebook": {"title": "title", "description": "description"},
        },
    }


class _FakeOrchestrator:
    def __init__(self) -> None:
        secret_output = {
            "url": "https://private.example/signed?access_token=secret",
            "credential_ref": "cred-sensitive-ref", "host": "C:\\Private\\project\\video.mp4",
            "payload": b"private-bytes",
        }
        self.adapters = {
            platform: SimpleNamespace(
                health=lambda _account, value=secret_output: value,
                quotas=lambda _account, value=secret_output: value,
            )
            for platform in ("youtube", "facebook", "instagram")
        }
        self.delivery = SimpleNamespace(
            source=lambda _media_id: SimpleNamespace(_path="C:\\Private\\project\\video.mp4", sha256="a" * 64),
        )
        self.publish_calls = 0
        self.retry_calls = 0

    def _check_expiring(self, _account: Any) -> None:
        return None

    def prepare(self, _package: Any) -> dict[str, Any]:
        return {"health": "https://private.example/signed", "credential_ref": "cred-sensitive-ref",
                "path": "C:\\Private\\project\\video.mp4", "payload": b"private-bytes"}

    def reconcile(self, _entry_id: str | None) -> dict[str, Any]:
        return {"entries": [{"url": "https://private.example/signed", "path": "C:\\Private\\project\\video.mp4",
                             "payload": b"private-bytes"}]}

    def status(self, _content_id: str, _variant_id: str | None = None) -> dict[str, Any]:
        return {"entries": [{"url": "https://private.example/signed", "credential_ref": "cred-sensitive-ref",
                             "path": "C:\\Private\\project\\video.mp4", "payload": b"private-bytes"}]}

    def publish_now(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self.publish_calls += 1
        return {"status": "complete"}

    def retry_safe(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        self.retry_calls += 1
        return {"status": "retried"}


def test_social_tools_are_model_safe_and_mutations_wait_for_approval(tmp_path: Path, monkeypatch) -> None:
    db = sqlite3.connect(tmp_path / "social-tools.sqlite3", timeout=20)
    store = PlatformStore(connection_factory=lambda: db)
    runtime = CoreToolRuntime(store=store)
    accounts, ledger, modes = AccountRegistry(db), LedgerService(db), PublisherMode(db)
    AccountRegistry.ensure_schema(db)
    LedgerService.ensure_schema(db)
    PublisherMode.ensure_schema(db)
    account = SocialAccount(
        account_key="main:es:youtube", provider="youtube", brand_id="main", locale="es",
        remote_account_id="remote-1", credential_ref="cred-sensitive-ref", scopes=("upload",),
        token_expiry=None, connection_status="connected", last_verified_at=None,
    )
    accounts.upsert(account)
    modes.set(account.account_key, "direct", actor="operator", reason="test")
    ledger.prepare(
        content_id="content-1", variant_id="v1", platform="youtube", account_key=account.account_key,
        publisher="direct", media_hash="a" * 64, metadata_hash="b" * 64,
    )
    fake = _FakeOrchestrator()
    monkeypatch.setattr(
        "app.services.social.tools._services",
        lambda *_args: (accounts, ledger, modes, object(), fake),
    )
    monkeypatch.setattr(
        "app.services.social.media_preflight.preflight",
        lambda *_args, **_kwargs: SimpleNamespace(
            ok=True, platform_ok={"youtube": True}, problems=[],
            probe={"url": "https://private.example/probe", "path": "C:\\Private\\probe.mp4", "payload": b"private-bytes"},
        ),
    )
    register_social_tools(runtime, direct_enabled=True)
    actor = SimpleNamespace(name="tester", client_id="client-1", tenant_id="ten_default", project_ids=("project-1",))
    inputs = {
        "social.accounts.list": {},
        "social.accounts.connect_status": {},
        "social.accounts.health": {},
        "social.media.preflight": {"media_id": "media-1", "expected_sha256": "a" * 64, "platforms": ["youtube"]},
        "social.publish.status": {"content_id": "content-1"},
        "social.quotas.inspect": {},
        "social.publish.prepare": {"package": _package()},
        "social.publish.now": {"content_id": "content-1", "variant_id": "v1"},
        "social.publish.reconcile": {},
        "social.publish.retry_safe": {"entry_id": "not-used"},
        "social.accounts.disconnect": {"account_key": account.account_key},
        "social.publisher_mode.set": {"account_key": account.account_key, "mode": "disabled", "reason": "test"},
    }

    results = {
        name: runtime.get_definition(name).handler(actor, args)
        for name, args in inputs.items()
    }
    encoded = json.dumps(results, ensure_ascii=False)

    assert set(results) == set(inputs)
    assert "https://" not in encoded
    assert "cred-sensitive-ref" not in encoded
    assert "C:\\Private" not in encoded
    assert "private-bytes" not in encoded
    assert results["social.publish.now"]["status"] == "awaiting_approval"
    assert results["social.publish.retry_safe"]["status"] == "awaiting_approval"
    assert results["social.accounts.disconnect"]["status"] == "awaiting_approval"
    assert results["social.publisher_mode.set"]["status"] == "awaiting_approval"
    assert fake.publish_calls == fake.retry_calls == 0
    db.close()
