"""Who counts as one visitor for the OAuth limits, and which app registrations are kept."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from mcp.server.auth.provider import RegistrationError

from app.services import client_address as address_module
from app.services import mcp_client_upkeep
from app.services.mcp_oauth import MCPOAuthRequestGuard
from app.tests.test_mcp_oauth import ISSUER, RESOURCE, approve, oauth_db, pending, register  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]


async def _accept(_scope, _receive, send) -> None:
    await send({"type": "http.response.start", "status": 201, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


class _CountingLimiter:
    def __init__(self) -> None:
        self.used: dict[tuple[str, str], int] = {}

    def consume(self, *, namespace: str, key: str, maximum: int, window_seconds: int) -> bool:
        self.used[(namespace, key)] = self.used.get((namespace, key), 0) + 1
        return self.used[(namespace, key)] <= maximum


@pytest.fixture()
def guard(monkeypatch):
    limiter = _CountingLimiter()
    monkeypatch.setattr("app.services.rate_limiter.get_rate_limiter", lambda: limiter)

    def build(*, trusted: str | None, peer: str = "10.89.0.5") -> TestClient:
        if trusted is None:
            monkeypatch.delenv("LYNEWRIGHT_TRUSTED_PROXY_HOSTS", raising=False)
        else:
            monkeypatch.setenv("LYNEWRIGHT_TRUSTED_PROXY_HOSTS", trusted)
        monkeypatch.setattr(address_module, "_cached", (0.0, "", frozenset()))
        app = MCPOAuthRequestGuard(_accept, issuer_url=ISSUER, resource_url=RESOURCE)
        return TestClient(app, client=(peer, 5000))

    return build


def _register_status(http: TestClient, visitor: str) -> int:
    return http.post("/register", json={}, headers={"X-Real-IP": visitor}).status_code


def test_one_busy_visitor_does_not_use_up_the_limit_of_another(guard) -> None:
    http = guard(trusted="10.89.0.5")
    assert [_register_status(http, "203.0.113.9") for _ in range(11)] == [201] * 10 + [429]
    assert _register_status(http, "198.51.100.7") == 201


def test_a_direct_caller_cannot_escape_the_limit_with_a_made_up_address(guard) -> None:
    http = guard(trusted="10.89.0.5", peer="10.89.0.77")
    assert [_register_status(http, f"203.0.113.{n}") for n in range(11)] == [201] * 10 + [429]


def test_without_the_proxy_setting_the_limit_still_holds_and_the_header_is_ignored(guard) -> None:
    http = guard(trusted=None)
    assert [_register_status(http, f"203.0.113.{n}") for n in range(11)] == [201] * 10 + [429]


def test_the_dashboard_proxy_sends_the_visitor_address_to_every_service() -> None:
    conf = (ROOT / "docker" / "dashboard.conf").read_text(encoding="utf-8")
    blocks = re.findall(r"location [^{]+\{([^}]*proxy_pass http://lynewright_(?:api|mcp)[^}]*)\}", conf)
    passed_on = [block for block in blocks if "/health" not in block]
    assert len(passed_on) >= 7
    for block in passed_on:
        assert "proxy_set_header X-Real-IP $remote_addr;" in block
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in block


def test_api_and_mcp_trust_the_same_proxy() -> None:
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    name = "LYNEWRIGHT_TRUSTED_PROXY_HOSTS"
    assert services["mcp"]["environment"][name] == services["api"]["environment"][name]


def _age(connect, client_id: str, days: float) -> None:
    db = connect()
    with db:
        db.execute(
            "UPDATE mcp_oauth_clients SET created_at=datetime('now', ?) WHERE client_id=?",
            (f"-{int(days * 86400)} seconds", client_id),
        )


def _names(connect) -> set[str]:
    return {row[0] for row in connect().execute("SELECT client_id FROM mcp_oauth_clients")}


def test_an_old_registration_nobody_connected_is_removed(oauth_db, monkeypatch) -> None:  # noqa: F811
    service, connect, _path, _opened = oauth_db
    monkeypatch.setenv("LYNEWRIGHT_MCP_UNUSED_APP_DAYS", "3")
    register(service, client_id="old-unused")
    register(service, client_id="young-unused")
    _age(connect, "old-unused", 4)
    _age(connect, "young-unused", 2)
    register(service, client_id="newcomer")
    assert _names(connect) == {"young-unused", "newcomer"}


def test_a_connected_app_and_one_waiting_for_an_answer_are_kept(oauth_db) -> None:  # noqa: F811
    service, connect, _path, _opened = oauth_db
    connected = register(service, client_id="connected")
    approve(service, pending(service, connected))
    ended = register(service, client_id="connection-ended")
    approve(service, pending(service, ended))
    asking = register(service, client_id="asking-now")
    pending(service, asking)
    grant = connect().execute("SELECT grant_id FROM mcp_oauth_grants WHERE client_id='connection-ended'").fetchone()[0]
    service.revoke_connection(grant, 1)
    for name in ("connected", "connection-ended", "asking-now"):
        _age(connect, name, 400)
    register(service, client_id="newcomer")
    assert _names(connect) == {"connected", "connection-ended", "asking-now", "newcomer"}


def test_a_flood_of_registrations_does_not_lock_a_real_app_out(oauth_db, monkeypatch) -> None:  # noqa: F811
    service, connect, _path, _opened = oauth_db
    monkeypatch.setenv("LYNEWRIGHT_MCP_MAX_REGISTERED_APPS", "10")
    for number in range(10):
        register(service, client_id=f"flood-{number}")
    # All of them are minutes old: a person may still be about to sign in.
    with pytest.raises(RegistrationError):
        register(service, client_id="too-many")
    for number in range(9):
        _age(connect, f"flood-{number}", 0.1)
    register(service, client_id="real-app")
    assert _names(connect) == {"flood-9", "real-app"}


def test_the_limit_never_removes_connected_apps(oauth_db, monkeypatch) -> None:  # noqa: F811
    service, connect, _path, _opened = oauth_db
    monkeypatch.setenv("LYNEWRIGHT_MCP_MAX_REGISTERED_APPS", "10")
    for number in range(10):
        client = register(service, client_id=f"app-{number}")
        approve(service, pending(service, client))
        _age(connect, f"app-{number}", 50)
    with pytest.raises(RegistrationError):
        register(service, client_id="one-more")
    assert len(_names(connect)) == 10


def test_one_clean_up_is_bounded(oauth_db, monkeypatch) -> None:  # noqa: F811
    service, connect, _path, _opened = oauth_db
    monkeypatch.setattr(mcp_client_upkeep, "_BATCH", 2)
    for number in range(4):
        register(service, client_id=f"old-{number}")
    for number in range(4):
        _age(connect, f"old-{number}", 30 - number)
    db = connect()
    with db:
        assert mcp_client_upkeep.remove_old(db) == 2
    assert _names(connect) == {"old-2", "old-3"}


def test_ending_one_persons_connections_leaves_the_others(oauth_db) -> None:  # noqa: F811
    service, connect, _path, _opened = oauth_db
    db = connect()
    with db:
        db.execute("INSERT OR IGNORE INTO users (id,email,role,is_active) VALUES (2,'two@example.test','admin',1)")
    approve(service, pending(service, register(service, client_id="mine")))
    approve(service, pending(service, register(service, client_id="theirs")))
    with db:
        db.execute("UPDATE mcp_oauth_grants SET admin_user_id=2 WHERE client_id='theirs'")
    assert service.revoke_all_grants(1) == 1
    live = [row[0] for row in connect().execute("SELECT client_id FROM mcp_oauth_grants WHERE revoked_at IS NULL")]
    assert live == ["theirs"]
    assert service.revoke_all_grants() == 1
