"""A dead social login is stored when the provider clearly refuses it, and never for another reason."""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.core_tools import CoreToolRuntime
from app.services.platform_services import PlatformStore
from app.services.social.accounts import AccountRegistry, CredentialStore
from app.services.social.adapters import youtube
from app.services.social.adapters.base import StepResult
from app.services.social.errors import SocialError
from app.services.social.orchestrator import PublishOrchestrator
from app.services.social.tools import register_social_tools
from app.tests.test_social_orchestrator import _package, harness  # noqa: F401

DAY = 86_400.0
KEY = "main:es:youtube"


def _status(accounts: AccountRegistry, key: str = KEY) -> str:
    return accounts.get(key).connection_status


def _approve(orchestrator: PublishOrchestrator) -> dict[str, Any]:
    return {"decision": "approve", "approved_by": "operator", "decision_id": "d", "approved_at": 1000,
            "scope": "social.publish.now:content-1:v1",
            "approval_subject": orchestrator.approval_subject("content-1", "v1")}


@pytest.fixture()
def health(harness, monkeypatch):  # noqa: F811
    db, accounts, ledger, modes, _, adapters, add, build = harness
    add(("youtube",))
    runtime = CoreToolRuntime(store=PlatformStore(connection_factory=lambda: db))
    monkeypatch.setattr("app.services.social.tools._services",
                        lambda *_a: (accounts, ledger, modes, object(), build()))
    register_social_tools(runtime, direct_enabled=True)
    actor = SimpleNamespace(name="t", client_id="c", tenant_id="ten_default", project_ids=("project-1",))

    def call(answer: Any) -> dict[str, Any]:
        def ask(_account: Any) -> Any:
            if isinstance(answer, Exception):
                raise answer
            return answer
        adapters["youtube"].health = ask
        return runtime.get_definition("social.accounts.health").handler(actor, {})["accounts"][0]

    return SimpleNamespace(call=call, accounts=accounts)


def test_a_refused_login_is_stored_and_a_working_one_puts_it_back(health) -> None:
    result = health.call(SocialError("auth_expired", "Reconnect."))
    assert result["health"] == {"state": "error", "error": "auth_expired"}
    assert result["account"]["connection_status"] == "needs_reconnect" == _status(health.accounts)
    assert health.accounts.get(KEY).last_verified_at is None
    result = health.call({"state": "ok"})
    assert result["account"]["connection_status"] == "connected" == _status(health.accounts)
    assert health.accounts.get(KEY).last_verified_at


@pytest.mark.parametrize("answer", [
    SocialError("transient", "No network."), SocialError("rate_limited", "Later."),
    SocialError("permission_missing", "No."), OSError("down"),
    {"state": "needs_reconnect", "error": "transient"}, {"state": "needs_reconnect", "missing_scopes": ["x"]},
])
def test_an_unclear_answer_changes_nothing(health, answer) -> None:
    health.call(answer)
    assert _status(health.accounts) == "connected"
    health.accounts.record_login(KEY, False)
    health.call(answer)
    assert _status(health.accounts) == "needs_reconnect"


def test_a_disconnected_account_stays_disconnected(health) -> None:
    health.accounts.mark_status(KEY, "disconnected")
    health.call({"state": "ok"})
    health.call(SocialError("auth_expired", "x"))
    assert _status(health.accounts) == "disconnected"


def test_a_login_refused_while_publishing_is_stored_and_later_posts_still_say_so(harness) -> None:  # noqa: F811
    _, accounts, _, _, _, adapters, add, build = harness
    add(("youtube", "instagram"))
    adapters["youtube"].start_result = SocialError("auth_expired", "Reconnect.")
    orchestrator = build()
    orchestrator.prepare(_package())
    states = {item["platform"]: item["state"] for item in orchestrator.publish_now(
        "content-1", "v1", approval=_approve(orchestrator))["entries"]}
    assert states["youtube"] == "needs_review" and states["instagram"] == "confirmed"
    assert _status(accounts) == "needs_reconnect" and _status(accounts, "main:es:instagram") == "connected"

    # The next post is not silently sent without this platform.
    later = orchestrator.prepare(_package("content-2"))
    assert "youtube" not in later["missing_platforms"]
    assert {item["platform"] for item in later["entries"]} == {"youtube", "instagram"}
    # And when the login works again, publishing itself puts the account back.
    adapters["youtube"].start_result = StepResult("processing", remote_upload_id="upload-1")
    entry = next(item for item in later["entries"] if item["platform"] == "youtube")
    orchestrator.start_entry(entry["entry_id"])
    assert _status(accounts) == "connected"


def test_other_publish_errors_and_a_missing_provider_app_do_not_touch_the_login(harness) -> None:  # noqa: F811
    _, accounts, _, _, _, adapters, add, build = harness
    add(("youtube",))
    adapters["youtube"].start_result = SocialError("permission_missing", "No.")
    orchestrator = build()
    entry = orchestrator.prepare(_package(), services=["youtube"])["entries"][0]
    orchestrator.start_entry(entry["entry_id"])
    assert _status(accounts) == "connected"
    entry = orchestrator.prepare(_package("content-2"), services=["youtube"])["entries"][0]
    adapters.clear()
    assert orchestrator.start_entry(entry["entry_id"])["state"] == "needs_review"
    assert _status(accounts) == "connected"


@pytest.mark.parametrize(("payload", "alerts"), [
    ({"access_token": "a", "refresh_token": "r"}, 0), ({"page_access_token": "p"}, 1), (None, 1)])
def test_a_login_that_renews_itself_is_not_reported_as_running_out(harness, payload, alerts: int) -> None:  # noqa: F811
    db, accounts, _, _, _, _, add, build = harness
    add(("youtube",))
    ref = CredentialStore(db).put(payload) if payload else "cred_gone"
    accounts.upsert(replace(accounts.get(KEY), credential_ref=ref, token_expiry=1_000.0 + DAY))
    sent: list[dict[str, Any]] = []
    orchestrator = build()
    orchestrator.alert = lambda **event: sent.append(event)
    orchestrator._check_expiring(accounts.get(KEY))
    assert [item["event"] for item in sent] == ["social.token_expiring"] * alerts


class _Web:
    def __init__(self, answer: Any) -> None:
        self.answer = answer

    def request(self, *_a: Any, **_k: Any) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _reply(status: int, body: dict[str, Any]) -> Any:
    return SimpleNamespace(status=status, headers={}, body=json.dumps(body).encode(), json=lambda: body)


class _Secrets(dict):
    def replace(self, ref: str, payload: Any) -> None:
        self[ref] = payload


@pytest.mark.parametrize(("answer", "code"), [
    (OSError("no route"), "transient"), (_reply(503, {}), "transient"), (_reply(429, {}), "transient"),
    (_reply(400, {"error": "invalid_grant"}), "auth_expired")])
def test_not_reaching_google_is_not_a_dead_login(answer, code: str) -> None:
    secrets = _Secrets(cred={"access_token": "a", "refresh_token": "r", "expires_at": 0},
                       app={"client_id": "i", "client_secret": "s"})
    adapter = youtube.YouTubeAdapter(_Web(answer), secrets, client_id_ref="app")
    with pytest.raises(SocialError) as raised:
        adapter.health(SimpleNamespace(credential_ref="cred", scopes=(youtube._UPLOAD_SCOPE, youtube._READ_SCOPE)))
    assert raised.value.code == code and raised.value.retryable is (code == "transient")
