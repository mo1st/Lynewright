"""Sign-in limits, the notice for a new address, and disconnecting a person's AI apps."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.database as database
import app.routers.auth as auth_router
from app.services import notification_gateway, sign_in_watch
from app.services.client_address import visitor_key
from app.services.mcp_oauth import MCPOAuthService
from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService
from app.services.platform_services import PlatformOperationError, PlatformStore
from app.services.rate_limiter import MemoryRateLimiter

PASSWORD = "owner-password-current"
HOME, AWAY = "203.0.113.9", "198.51.100.7"
MANAGER = CapabilityActor.platform_manager()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "sign-in.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_REDIS_URL", "")
    monkeypatch.delenv("LYNEWRIGHT_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_IP", "1000")
    monkeypatch.setenv("LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_ACCOUNT", "3")
    monkeypatch.setenv("LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_ACCOUNT_TOTAL", "8")
    limiter = MemoryRateLimiter()
    monkeypatch.setattr(auth_router, "get_rate_limiter", lambda: limiter)
    database.init_db()
    owner = database.create_user("owner@example.test", PASSWORD, "admin")
    sent: list[dict] = []

    async def send(**kwargs):
        sent.append(kwargs)
        return {"results": [{"status": "sent"}]}

    monkeypatch.setattr(notification_gateway, "send_notification", send)
    monkeypatch.setattr(sign_in_watch, "_projects", lambda _tenant: ["project-one", "project-two"])
    app = FastAPI()
    app.include_router(auth_router.router)

    def sign_in(address: str, password: str = PASSWORD, email: str = "owner@example.test"):
        monkeypatch.setattr(auth_router, "client_address", lambda _request: address)
        return http.post("/api/auth/login", json={"email": email, "password": password})

    with TestClient(app) as http:
        yield {"http": http, "owner": owner, "sent": sent, "sign_in": sign_in}


def test_wrong_guesses_from_one_address_do_not_lock_the_person_out_elsewhere(world) -> None:
    assert [world["sign_in"](AWAY, "wrong").status_code for _ in range(4)] == [401, 401, 401, 429]
    assert world["sign_in"](HOME).status_code == 200


def test_guessing_from_many_addresses_still_meets_a_ceiling(world) -> None:
    answers = [world["sign_in"](f"198.51.100.{n}", "wrong").status_code for n in range(10)]
    assert answers == [401] * 8 + [429] * 2


def test_the_ceiling_does_not_stop_the_person_at_an_address_they_use(world) -> None:
    assert world["sign_in"](HOME).status_code == 200
    for n in range(12):
        world["sign_in"](f"198.51.100.{n}", "wrong")
    assert world["sign_in"](AWAY).status_code == 429
    assert world["sign_in"](HOME).status_code == 200


def test_every_failed_sign_in_reads_the_same(world) -> None:
    database.create_user("off@example.test", PASSWORD, "viewer")
    database.set_user_active(database.get_user_by_email("off@example.test")["id"], False)
    answers = [
        world["sign_in"](HOME, "wrong"),
        world["sign_in"](HOME, email="off@example.test"),
        world["sign_in"](HOME, email="nobody@example.test"),
    ]
    assert {answer.status_code for answer in answers} == {401}
    assert {answer.json()["detail"] for answer in answers} == {"Invalid email or password."}
    with sqlite3.connect(database.get_db_path()) as db:
        logged = " ".join(row[0] for row in db.execute("SELECT details_json FROM application_logs"))
    assert "account_inactive" in logged and "no_such_account" in logged and "bad_password" in logged


def test_a_new_address_sends_one_short_notice(world) -> None:
    world["sign_in"](HOME)
    world["sent"].clear()
    world["sign_in"](HOME)
    assert world["sent"] == []
    world["sign_in"](AWAY, "wrong")
    assert world["sent"] == [], "a failed sign-in is not a sign-in"
    world["sign_in"](AWAY)
    assert len(world["sent"]) == 1, "one notice, not one per project"
    notice = world["sent"][0]
    assert notice["project_id"] == "project-one" and notice["event_class"] == "security"
    assert notice["title"] == "New sign-in"
    assert notice["body"] == (
        f"owner@example.test signed in from {AWAY}, an address not used before.\n"
        "If this was not you, change the password in Account and disconnect your AI apps."
    )


def test_the_first_remembered_address_is_not_called_a_new_place(world) -> None:
    world["sign_in"](HOME)
    body = world["sent"][0]["body"]
    assert "not used before" not in body and "From now on" in body and "If this was not you" in body


def test_the_notice_can_be_switched_off_but_stays_in_the_log(world, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_SIGN_IN_NOTICE_ENABLED", "0")
    assert world["sign_in"](AWAY).status_code == 200
    assert world["sent"] == []
    with sqlite3.connect(database.get_db_path()) as db:
        messages = [row[0] for row in db.execute("SELECT message FROM application_logs")]
    assert any("signed in from a new address" in message for message in messages)


def test_a_failing_notice_never_blocks_the_sign_in(world, monkeypatch) -> None:
    async def broken(**_kwargs):
        raise RuntimeError("channel is down")

    monkeypatch.setattr(notification_gateway, "send_notification", broken)
    assert world["sign_in"](AWAY).status_code == 200
    with sqlite3.connect(database.get_db_path()) as db:
        messages = [row[0] for row in db.execute("SELECT message FROM application_logs WHERE level='warning'")]
    assert any("could not be sent" in message for message in messages)


def test_an_address_is_forgotten_after_its_time(world, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_SIGN_IN_ADDRESS_MEMORY_DAYS", "30")
    world["sign_in"](HOME)
    with sqlite3.connect(database.get_db_path()) as db:
        db.execute("UPDATE sign_in_addresses SET last_seen_at=datetime('now','-31 days')")
    world["sent"].clear()
    assert not sign_in_watch.is_known("owner@example.test", HOME)
    world["sign_in"](HOME)
    assert len(world["sent"]) == 1


def test_the_notice_looks_for_a_project_that_can_reach_a_person(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(notification_gateway, "list_routes", lambda **_: [
        {"project_id": "other", "event_class": "critical"}, {"project_id": "chosen", "event_class": "security"},
    ])
    monkeypatch.setattr("app.services.interaction_conversations.list_conversations", lambda **_: [
        {"project_id": "linked"}, {"project_id": "chosen"}, {"project_id": "linked"},
    ])
    assert sign_in_watch._projects({"id": "ten_default"}) == ["chosen", "linked"]


def test_an_ipv6_visitor_is_one_visitor() -> None:
    assert visitor_key("2001:db8:1:2::1") == visitor_key("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert visitor_key("2001:db8:1:3::1") != visitor_key("2001:db8:1:2::1")
    assert visitor_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert visitor_key("unknown") == "unknown"


# --------------------------------------------------------------- AI apps


def _key(name: str, **extra) -> dict:
    owner = {key: extra.pop(key) for key in ("on_behalf_of", "owner_user_id") if key in extra}
    return ClientAuthorizationService().create_client(
        {"name": name, "permission_mode": "restricted", "granted_capabilities": ["system:read"], **extra},
        actor=MANAGER, project_ids=["demo-project"], **owner,
    )


def _works(token: str) -> bool:
    try:
        ClientAuthorizationService().authenticate(token)
    except PlatformOperationError:
        return False
    return True


@pytest.fixture()
def apps(world):
    owner_id = int(world["owner"]["id"])
    other = database.create_user("other@example.test", PASSWORD, "admin")
    keys = {
        "mine": _key("mine", owner_user_id=owner_id, on_behalf_of="previous-email@example.test"),
        "mine-from-before": _key("mine-from-before", on_behalf_of="Owner@example.test"),
        "theirs": _key("theirs", owner_user_id=int(other["id"]), on_behalf_of="owner@example.test"),
        "system": _key("system", on_behalf_of="system administrator"),
    }
    store = PlatformStore()
    MCPOAuthService(store, issuer_url="http://127.0.0.1:8000/", resource_url="http://127.0.0.1:8000/mcp").revoke_all_grants()
    with store.connection() as db, db:
        for grant, user_id in (("mcpgrant_1", owner_id), ("mcpgrant_2", int(other["id"]))):
            db.execute(
                "INSERT INTO mcp_oauth_grants(grant_id,actor_id,client_id,admin_user_id,approved_scopes_json)"
                " VALUES(?,?,?,?,'[]')", (grant, grant, "app", user_id),
            )

    def state() -> tuple[list[str], list[str]]:
        with store.connection() as db:
            grants = [row[0] for row in db.execute("SELECT grant_id FROM mcp_oauth_grants WHERE revoked_at IS NULL ORDER BY 1")]
        return grants, [name for name, key in keys.items() if _works(key["access_token"])]

    return {**world, "state": state, "token": database.create_session(owner_id)}


EVERYTHING = (["mcpgrant_1", "mcpgrant_2"], ["mine", "mine-from-before", "theirs", "system"])
ONLY_OTHERS = (["mcpgrant_2"], ["theirs", "system"])


def test_a_password_change_leaves_apps_alone_unless_asked(apps) -> None:
    headers = {"Authorization": f"Bearer {apps['token']}"}
    body = {"current_password": PASSWORD, "new_password": "owner-password-second"}
    assert apps["http"].post("/api/auth/me/password", headers=headers, json=body).json() == {"changed": True}
    assert apps["state"]() == EVERYTHING

    body = {"current_password": "owner-password-second", "new_password": "owner-password-third", "disconnect_apps": True}
    answer = apps["http"].post("/api/auth/me/password", headers=headers, json=body)
    assert answer.json() == {"changed": True, "apps_disconnected": 3}
    assert apps["state"]() == ONLY_OTHERS


def test_a_wrong_current_password_disconnects_nothing(apps) -> None:
    answer = apps["http"].post(
        "/api/auth/me/password", headers={"Authorization": f"Bearer {apps['token']}"},
        json={"current_password": "wrong", "new_password": "owner-password-second", "disconnect_apps": True},
    )
    assert answer.status_code == 400
    assert apps["state"]() == EVERYTHING


def test_signing_out_everywhere_can_disconnect_apps_too(apps) -> None:
    headers = {"Authorization": f"Bearer {apps['token']}"}
    assert apps["http"].post("/api/auth/logout-all?keep_current=true", headers=headers).status_code == 204
    assert apps["state"]() == EVERYTHING
    answer = apps["http"].post("/api/auth/logout-all?disconnect_apps=true", headers=headers)
    assert answer.status_code == 204 and answer.headers["X-Apps-Disconnected"] == "3"
    assert apps["state"]() == ONLY_OTHERS


def test_an_access_key_can_have_an_end_date(world) -> None:
    service = ClientAuthorizationService()
    forever, limited = _key("forever"), _key("limited", expires_in_days=30)
    assert forever["expires_at"] is None and forever["expired"] is False
    assert limited["expires_at"] and limited["expired"] is False
    assert _works(forever["access_token"]) and _works(limited["access_token"])

    with sqlite3.connect(database.get_db_path()) as db:
        db.execute("UPDATE platform_clients SET expires_at='2020-01-01T00:00:00+00:00' WHERE name='limited'")
    assert not _works(limited["access_token"])
    with pytest.raises(PlatformOperationError):
        service.resolve_actor(limited["id"])
    assert service.get_client(limited["id"], actor=MANAGER)["expired"] is True

    service.update_client(limited["id"], {"expires_in_days": 5}, actor=MANAGER)
    assert _works(limited["access_token"])
    assert service.update_client(limited["id"], {"expires_in_days": 0}, actor=MANAGER)["expires_at"] is None


def test_an_existing_database_gains_the_new_columns(tmp_path) -> None:
    path = tmp_path / "before.sqlite3"
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE platform_clients (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, client_type TEXT NOT NULL, permission_mode TEXT NOT NULL,
        granted_capabilities_json TEXT NOT NULL DEFAULT '[]', token_hash TEXT NOT NULL UNIQUE,
        enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_authenticated_at TEXT,
        tenant_id TEXT NOT NULL DEFAULT 'ten_default', project_ids_json TEXT NOT NULL DEFAULT '[]',
        on_behalf_of TEXT NOT NULL DEFAULT '', audience TEXT NOT NULL DEFAULT 'mcp')""")
    hashed = ClientAuthorizationService._token_hash("lwc_before")
    insert = "INSERT INTO platform_clients(id,name,client_type,permission_mode,token_hash) VALUES(?,?,'mcp','full',?)"
    db.execute(insert, ("clt_before", "before", hashed))
    db.commit()
    service = ClientAuthorizationService(PlatformStore(lambda: db))
    assert service.authenticate("lwc_before").client_id == "clt_before"
    # The previous release writes without the new columns.
    db.execute(insert, ("clt_after", "after", "x"))
    assert json.loads(json.dumps(service.get_client("clt_after", actor=MANAGER)))["expires_at"] is None
    db.close()
