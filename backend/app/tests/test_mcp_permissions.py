"""Naming a missing permission, and editing a connection's permissions from the dashboard only."""
from __future__ import annotations

import pytest

from app.models.mcp_oauth import MCPOAuthPermissionChange
from app.services.mcp_oauth import MCPOAuthError, is_read_capability
from app.services.platform_capabilities import (
    PERMISSION_AREAS, PERMISSION_LEVELS, PERMISSIONS, PUBLIC_CAPABILITIES, CapabilityActor,
    missing_permissions, permission_guide, require_capability,
)
from app.services.platform_services import PlatformOperationError
from app.tests.test_mcp_oauth import oauth_db, pending, register, run_oauth_method  # noqa: F401
from app.tests.test_mcp_oauth_router import router_setup  # noqa: F401
from app.tests.test_mcp_replace_connection import actor_of, connect_app, newest
from app.tests.test_mcp_sign_in_life import clock, renew, works, write  # noqa: F401


def change(service, scopes, *, current, user=1, confirm=True, grant=None):
    return service.change_permissions(grant or newest(service)["id"], user, MCPOAuthPermissionChange(
        scopes=scopes, current_scopes=current, confirm_writes=confirm))


def granted(service, tokens) -> set[str]:
    return set(actor_of(service, tokens).granted_capabilities)


def test_every_permission_has_a_name_an_area_and_a_level() -> None:
    assert set(PERMISSIONS) == PUBLIC_CAPABILITIES
    for scope, (label, level) in PERMISSIONS.items():
        assert label and label != scope and scope.split(":")[0] in PERMISSION_AREAS
        assert level in PERMISSION_LEVELS and (level == "read") == is_read_capability(scope)
    assert len({(scope.split(":")[0], label) for scope, (label, _level) in PERMISSIONS.items()}) == len(PERMISSIONS)
    guide = permission_guide()
    shown = [item["id"] for area in guide["areas"] for item in area["permissions"]]
    assert sorted(shown) == sorted(PUBLIC_CAPABILITIES)
    presets = {item["id"]: set(item["permissions"]) for item in guide["presets"]}
    assert presets["read_only"] < presets["everyday"] < presets["everything"] == PUBLIC_CAPABILITIES
    assert all(is_read_capability(scope) for scope in presets["read_only"])
    assert not {"vps:write", "vps:service", "social:publish", "publishing:write", "settings:write",
                "credentials:set", "lines:delete"} & presets["everyday"]
    assert {"vps:read", "social:read"} <= presets["read_only"]


def test_a_refusal_names_the_permission_and_where_to_add_it() -> None:
    actor = CapabilityActor(
        client_id="mcpactor_1", name="App", client_type="mcp-oauth", permission_mode="custom",
        granted_capabilities=frozenset({"system:read"}))
    with pytest.raises(PlatformOperationError) as refusal:
        require_capability(actor, "runs:start")
    text = refusal.value.message
    assert '"Start runs" (runs:start)' in text and "Settings > External assistants" in text and "administrator" in text
    line = CapabilityActor(
        client_id="line:1", name="Line", client_type="automation", permission_mode="custom", granted_capabilities=frozenset())
    with pytest.raises(PlatformOperationError) as refusal:
        require_capability(line, "runs:start")
    assert "External assistants" not in refusal.value.message


def test_missing_permissions_list_the_tools_they_unlock() -> None:
    class Definition:
        def __init__(self, name, capability):
            self.name, self.capability = name, capability

    actor = CapabilityActor(
        client_id="mcpactor_1", name="App", client_type="mcp-oauth", permission_mode="custom",
        granted_capabilities=frozenset({"reviews:decide"}))  # includes reviews:read
    assert missing_permissions(actor, [
        Definition("runs.start", "runs:start"), Definition("reviews.get", "reviews:read"),
        Definition("runs.release", "runs:retry"), Definition("lines.hold", "runs:retry"),
        Definition("hidden.internal", "system:internal"),
    ]) == [
        {"permission": "runs:retry", "label": "Try a failed step again, and pause or continue work",
         "unlocks": ["lines.hold", "runs.release"]},
        {"permission": "runs:start", "label": "Start runs", "unlocks": ["runs.start"]},
    ]


def test_assistant_context_lists_what_is_missing_and_when_the_sign_in_ends(monkeypatch) -> None:
    from app.tests.test_assistant_mcp_tools import _actor, _runtime

    runtime, store, _engine = _runtime(monkeypatch)

    class OAuth:
        @staticmethod
        def sign_in_status(actor):
            return {"signed_in_until": 0.0, "reconnect_by": 86400.0}

    actor = _actor()
    limited = CapabilityActor(
        client_id=actor.client_id, name=actor.name, client_type=actor.client_type, permission_mode="custom",
        granted_capabilities=frozenset({"system:read"}), tenant_id=actor.tenant_id, project_ids=actor.project_ids)
    context = runtime.invoke("assistant.context", limited, {})
    missing = {item["permission"]: item for item in context["missing_permissions"]}
    assert "runs.start" in missing["runs:start"]["unlocks"] and "system:read" not in missing
    assert "Settings > External assistants" in context["missing_permissions_note"]
    assert context["sign_in"] is None
    runtime.oauth_service = OAuth()
    assert runtime.invoke("assistant.context", limited, {})["sign_in"]["reconnect_by"] == "1970-01-02 00:00 UTC"
    store._connection_factory().close()


def test_removing_a_permission_works_on_the_next_call_and_survives_renewals(oauth_db) -> None:  # noqa: F811
    service, _connect, _, _ = oauth_db
    client = register(service)
    first_list = ["runs:read", "runs:start", "system:read"]
    tokens = connect_app(service, client, first_list)
    access = run_oauth_method(service.load_access_token(tokens.access_token))
    change(service, ["runs:read", "system:read"], current=first_list)
    # Even a request whose token was checked just before the change loses it.
    assert set(service.actor_for_access_token(access).granted_capabilities) == {"runs:read", "system:read"}
    # A client that always repeats its first list is not signed out by the removal.
    for _ in range(3):
        tokens = renew(service, client, tokens.refresh_token, first_list)
        assert tokens.scope == "runs:read system:read"
        assert granted(service, tokens) == {"runs:read", "system:read"}


def test_adding_a_permission_reaches_the_live_sign_in_and_stays(oauth_db) -> None:  # noqa: F811
    from mcp.server.auth.provider import TokenError

    service, _connect, _, _ = oauth_db
    client = register(service)
    tokens = connect_app(service, client, ["runs:read", "system:read"])
    change(service, ["runs:read", "runs:start", "system:read"], current=["runs:read", "system:read"])
    assert granted(service, tokens) == {"runs:read", "runs:start", "system:read"}
    for asked in (None, ["runs:read", "system:read"], ["runs:read", "system:read"]):
        tokens = renew(service, client, tokens.refresh_token, asked)
        assert "runs:start" in granted(service, tokens)
    # The client itself can still narrow, and still never widen.
    tokens = renew(service, client, tokens.refresh_token, ["runs:read"])
    assert granted(service, tokens) == {"runs:read"}
    with pytest.raises(TokenError):
        renew(service, client, tokens.refresh_token, ["runs:read", "runs:start"])
    assert granted(service, renew(service, client, tokens.refresh_token)) == {"runs:read"}


def test_a_repeated_renewal_never_brings_back_a_removed_permission(oauth_db) -> None:  # noqa: F811
    service, _connect, _, _ = oauth_db
    client = register(service)
    scopes = ["runs:read", "runs:start"]
    first = connect_app(service, client, scopes)
    renew(service, client, first.refresh_token)
    change(service, ["runs:read"], current=scopes)
    again = renew(service, client, first.refresh_token)
    assert again.scope == "runs:read" and granted(service, again) == {"runs:read"}


def test_editing_is_guarded_and_recorded(oauth_db) -> None:  # noqa: F811
    service, connect, _, _ = oauth_db
    write(connect, "INSERT INTO users (id,email,role,is_active) VALUES (2,'second@example.test','admin',1)")
    write(connect, "INSERT INTO users (id,email,role,is_active) VALUES (3,'member@example.test','member',1)")
    client = register(service)
    tokens = connect_app(service, client, ["system:read"])
    with pytest.raises(MCPOAuthError, match="administrator"):
        change(service, ["system:read", "runs:read"], current=["system:read"], user=3)
    with pytest.raises(MCPOAuthError, match="works for can add"):
        change(service, ["system:read", "runs:read"], current=["system:read"], user=2)
    with pytest.raises(MCPOAuthError, match="can change data"):
        change(service, ["system:read", "runs:start"], current=["system:read"], confirm=False)
    with pytest.raises(MCPOAuthError, match="supported"):
        change(service, ["system:read", "core-db:write"], current=["system:read"])
    with pytest.raises(MCPOAuthError, match="at least one"):
        change(service, [], current=["system:read"])
    assert granted(service, tokens) == {"system:read"}

    change(service, ["system:read", "runs:start"], current=["system:read"])
    # A page opened before a removal must not undo it.
    change(service, ["system:read"], current=["runs:start", "system:read"], user=2)
    with pytest.raises(MCPOAuthError) as stale:
        change(service, ["system:read", "runs:start", "runs:read"], current=["runs:start", "system:read"])
    assert stale.value.status_code == 409
    assert granted(service, tokens) == {"system:read"}
    history = service.connection_history(newest(service)["id"], 1)
    assert [(item["changed_by"], item["added"], item["removed"]) for item in history] == [
        ("second@example.test", [], ["runs:start"]), ("admin@example.test", ["runs:start"], [])]

    grant = newest(service)["id"]
    service.revoke_connection(grant, 1)
    with pytest.raises(MCPOAuthError, match="revoked"):
        change(service, ["system:read", "runs:read"], current=["system:read"], grant=grant)


def test_editing_rolls_back_when_it_cannot_be_recorded(oauth_db) -> None:  # noqa: F811
    import sqlite3

    service, connect, _, _ = oauth_db
    tokens = connect_app(service, register(service), ["system:read"])
    write(connect, """CREATE TRIGGER no_record BEFORE INSERT ON mcp_oauth_grant_changes
                      BEGIN SELECT RAISE(ABORT,'full'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        change(service, ["system:read", "runs:start"], current=["system:read"])
    assert granted(service, tokens) == {"system:read"}


def test_dashboard_routes_edit_permissions_but_no_assistant_can(router_setup, monkeypatch) -> None:  # noqa: F811
    import app.routers.mcp_oauth as oauth_router

    http, _db, service, _request_id = router_setup
    logged: list[dict] = []
    monkeypatch.setattr(oauth_router, "log_event", lambda **event: logged.append(event))
    client = service.get_client("router-test-client")
    from app.tests import test_mcp_oauth
    monkeypatch.setattr(test_mcp_oauth, "CALLBACK", "https://router-client.example.test/callback")
    monkeypatch.setattr(test_mcp_oauth, "RESOURCE", "https://app.example.test/mcp")
    tokens = connect_app(service, client, ["system:read"])
    grant = newest(service)["id"]
    path, body = f"/api/mcp-oauth/connections/{grant}/permissions", {
        "scopes": ["runs:start", "system:read"], "current_scopes": ["system:read"], "confirm_writes": True}
    # The assistant's own sign-in, the break-glass administrator and a member are all refused.
    for bearer, status in ((tokens.access_token, 401), (tokens.refresh_token, 401), ("synthetic-session", 401),
                           ("member-session", 403), ("", 401)):
        assert http.put(path, json=body, headers={"Authorization": f"Bearer {bearer}"}).status_code == status
    assert granted(service, tokens) == {"system:read"} and logged == []

    admin = {"Authorization": "Bearer admin-session"}
    changed = http.put(path, json=body, headers=admin)
    assert changed.status_code == 200, changed.text
    assert changed.json()["approved_scopes"] == ["runs:start", "system:read"]
    assert changed.json()["status"] == "signed_in" and changed.json()["can_add_permissions"] is True
    assert logged[0]["details"]["added"] == ["runs:start"] and logged[0]["level"] == "warning"
    assert http.put(path, json=body, headers=admin).status_code == 409
    history = http.get(f"/api/mcp-oauth/connections/{grant}/history", headers=admin).json()["changes"]
    assert history[0]["added"] == ["runs:start"] and history[0]["changed_by"] == "admin@example.test"
    guide = http.get("/api/mcp-oauth/permissions", headers=admin).json()
    assert {item["id"] for item in guide["presets"]} == {"read_only", "everyday", "everything"}
    assert http.get("/api/mcp-oauth/permissions", headers={"Authorization": "Bearer member-session"}).status_code == 403


def test_no_assistant_tool_reaches_the_connection_editor() -> None:
    import inspect

    from app import mcp_server
    from app.services import assistant_tools, core_tools

    for module in (mcp_server, assistant_tools, core_tools):
        assert "change_permissions" not in inspect.getsource(module)
