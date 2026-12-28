"""A new sign-in that takes the place of an old connection, chosen by the signed-in owner."""
from __future__ import annotations

import pytest

from app.models.mcp_oauth import MCPOAuthDecision
from app.services.mcp_oauth import MCPOAuthError
from app.tests.test_mcp_oauth import (  # noqa: F401 - oauth_db is a fixture
    exchange, oauth_db, pending, register, run_oauth_method,
)
from app.tests.test_mcp_sign_in_life import DAY, clock, renew, scalar, works, write  # noqa: F401

SCOPES = ["runs:start", "system:read"]


def connect_app(service, client, scopes=SCOPES, *, replaces=None, user=1, asks=None):
    from urllib.parse import parse_qs, urlsplit

    request_id = pending(service, client, scopes=asks or scopes)
    redirect = service.decide(request_id, user, MCPOAuthDecision(
        approved=True, scopes=scopes, confirm_writes=True, replaces_connection_id=replaces))
    return exchange(service, client, parse_qs(urlsplit(redirect).query)["code"][0])[1]


def actor_of(service, tokens):
    return service.actor_for_access_token(run_oauth_method(service.load_access_token(tokens.access_token)))


def newest(service):
    return next(item for item in service.list_connections(1) if item["status"] == "signed_in")


def test_replacing_keeps_the_identity_and_ends_the_old_connection(oauth_db) -> None:
    service, connect, _, _ = oauth_db
    old_client = register(service)
    old = connect_app(service, old_client)
    identity = actor_of(service, old).client_id
    old_id = newest(service)["id"]
    # The application registered again, as it does after its sign-in ended.
    new_client = register(service, client_id="the-same-app-again")
    new = connect_app(service, new_client, replaces=old_id)

    assert actor_of(service, new).client_id == identity
    assert not works(service, old.access_token)
    assert renew(service, old_client, old.refresh_token) is None
    shown = {item["id"]: item for item in service.list_connections(1)}
    assert shown[old_id]["status"] == "replaced" and shown[old_id]["revoked_at"] is not None
    assert newest(service)["id"] != old_id
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_grants WHERE actor_id=?", identity) == 1
    history = service.connection_history(newest(service)["id"], 1)
    assert (history[0]["action"], history[0]["changed_by"]) == ("replaced", "admin@example.test")


def test_an_ended_sign_in_can_be_replaced_and_its_permissions_are_preselected(oauth_db, clock) -> None:  # noqa: F811
    service, _connect, _, _ = oauth_db
    client = register(service)
    identity = actor_of(service, connect_app(service, client)).client_id
    clock(31 * DAY)
    request_id = pending(service, client, scopes=["runs:start", "runs:read"])
    offered = service.request_details(request_id, 1)["replaceable_connections"]
    assert len(offered) == 1
    assert offered[0]["status"] == "signed_out"
    assert offered[0]["approved_scopes"] == SCOPES
    assert offered[0]["preselected_scopes"] == ["runs:start"]  # never more than this request asks for
    assert offered[0]["redirect_origins"] == ["https://client.example.test"]
    tokens = connect_app(service, client, replaces=offered[0]["id"])
    assert actor_of(service, tokens).client_id == identity


def test_the_same_name_never_replaces_by_itself(oauth_db) -> None:
    service, _connect, _, _ = oauth_db
    client = register(service)
    first = connect_app(service, client)
    second = connect_app(service, client)
    assert actor_of(service, first).client_id != actor_of(service, second).client_id
    details = service.request_details(pending(service, client), 1)
    assert details["default_scopes"] == ["system:read"]
    assert not any("suggested" in item for item in details["replaceable_connections"])


def test_only_an_own_unreplaced_connection_can_be_replaced(oauth_db) -> None:
    service, connect, _, _ = oauth_db
    write(connect, "INSERT INTO users (id,email,role,is_active) VALUES (2,'second@example.test','admin',1)")
    client = register(service)
    old = connect_app(service, client)
    old_id = newest(service)["id"]
    assert service.request_details(pending(service, client), 2)["replaceable_connections"] == []
    with pytest.raises(MCPOAuthError, match="own connections"):
        connect_app(service, client, replaces=old_id, user=2)
    with pytest.raises(MCPOAuthError, match="own connections"):
        connect_app(service, client, replaces="mcpgrant_" + "0" * 32)
    assert works(service, old.access_token)  # a refused choice changes nothing
    connect_app(service, client, replaces=old_id)
    with pytest.raises(MCPOAuthError, match="already replaced"):
        connect_app(service, client, replaces=old_id)


def test_a_refused_request_does_not_touch_the_old_connection(oauth_db) -> None:
    service, _connect, _, _ = oauth_db
    client = register(service)
    old = connect_app(service, client)
    service.decide(pending(service, client), 1, MCPOAuthDecision(
        approved=False, replaces_connection_id=newest(service)["id"]))
    assert works(service, old.access_token)
    with pytest.raises(MCPOAuthError, match="write access"):
        service.decide(pending(service, client, scopes=SCOPES), 1, MCPOAuthDecision(
            approved=True, scopes=SCOPES, replaces_connection_id=newest(service)["id"]))
    assert works(service, old.access_token)


def test_an_unused_code_of_the_old_connection_dies_with_it(oauth_db) -> None:
    from mcp.server.auth.provider import TokenError
    from app.tests.test_mcp_oauth import approve

    service, _connect, _, _ = oauth_db
    client = register(service)
    _, code = approve(service, pending(service, client))
    waiting = service.list_connections(1)[0]["id"]
    connect_app(service, client, replaces=waiting)
    loaded = run_oauth_method(service.load_authorization_code(client, code))
    with pytest.raises(TokenError, match="no longer active"):
        run_oauth_method(service.exchange_authorization_code(client, loaded))


def test_a_replacement_never_crosses_an_isolated_workspace(oauth_db) -> None:
    from app.services.mcp_environments import connection_environment, ensure_schema

    service, connect, _, _ = oauth_db
    client = register(service)
    connect_app(service, client)
    old_id = newest(service)["id"]
    db = connect()
    ensure_schema(db)
    db.execute("INSERT INTO mcp_clean_environments VALUES (?,'clean','clean-project','original','Test','human:1',0)", (old_id,))
    db.commit()
    other = register(service, client_id="other-app")
    assert service.request_details(pending(service, other), 1)["replaceable_connections"] == []
    with pytest.raises(MCPOAuthError, match="different workspaces"):
        connect_app(service, other, replaces=old_id)
    # The same application stays in its workspace, and the binding follows the new connection.
    request_id = pending(service, client, scopes=SCOPES)
    service.decide(request_id, 1, MCPOAuthDecision(
        approved=True, scopes=SCOPES, confirm_writes=True, replaces_connection_id=old_id))
    bound = db.execute("SELECT grant_id FROM mcp_clean_environments").fetchone()[0]
    assert bound != old_id
    assert db.execute("SELECT revoked_at FROM mcp_oauth_grants WHERE grant_id=?", (bound,)).fetchone()[0] is None
    assert connection_environment(db, str(client.client_id), 1) == {"clean"}
    db.close()
