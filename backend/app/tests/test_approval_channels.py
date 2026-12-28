"""Where a person is asked, what an assistant may see of it, and the dashboard's endpoints."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import mcp_server
from app.routers.interactions import router
from app.security import require_tenant_context, require_user
from app.services import approval_preferences as preferences, approval_tools, interaction_actions, mcp_human_approval as approvals
from app.services.platform_services import PlatformNotFoundError, PlatformStore
from app.tests.test_approval_lifecycle import (  # noqa: F401 (telegram is a fixture)
    PROJECT, SUBJECT, TENANT, TOOL, ask, change, database, later, legacy, person, row, telegram,
)


def app_prompt(action="accept", decision="approve", *, seconds=0.0):
    """An assistant's app that can show a question. ``seconds`` is how long its answer takes."""
    shown = []

    async def elicit(*, message, schema):
        shown.append(message)
        if seconds:
            await asyncio.sleep(seconds)
        return SimpleNamespace(action=action, data=SimpleNamespace(decision=decision, reason=""))
    return SimpleNamespace(shown=shown, elicit=elicit, session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))))


def choose(scope, channel, scope_id=""):
    """Straight into the store, for scopes that the dashboard would first look up."""
    with database() as db:
        db.execute("INSERT OR REPLACE INTO approval_preferences VALUES(?,?,?,?,?,?)", (TENANT, scope, scope_id, channel, time.time(), "admin"))


def connect_app(*grants):
    """One signed-in app with a new connection per sign-in."""
    from app.services.mcp_oauth import MCPOAuthService

    with database() as db:
        MCPOAuthService.ensure_schema(db)
        db.execute("INSERT INTO users(id,email,role,is_active,password_hash) VALUES(71,'owner@example.test','admin',1,'x')")
        db.execute("INSERT INTO tenant_memberships(tenant_id,user_id,role,is_active) VALUES(?,71,'admin',1)", (TENANT,))
        db.execute("INSERT INTO mcp_oauth_clients(client_id,client_name,redirect_uris_json,grant_types_json,response_types_json,"
                   "token_endpoint_auth_method) VALUES('app-1','Desk helper','[]','[]','[]','none')")
        for grant, actor in grants:
            db.execute("INSERT INTO mcp_oauth_grants(grant_id,actor_id,client_id,admin_user_id,approved_scopes_json) VALUES(?,?,'app-1',71,'[]')",
                       (grant, actor))


# ---- where the question goes


@pytest.mark.parametrize("stored,requested,expected", [
    ({}, "auto", ("auto", False)),
    ({}, "telegram", ("telegram", False)),
    ({"workspace": "telegram"}, "auto", ("telegram", False)),
    ({"workspace": "telegram", "project": "client"}, "auto", ("client", False)),
    ({"workspace": "telegram", "project": "client", "client": "telegram"}, "auto", ("telegram", False)),
    ({"workspace": "telegram", "client": "auto"}, "auto", ("telegram", False)),
    ({"workspace": "telegram"}, "client", ("client", False)),            # A plain choice may be set aside once.
    ({"workspace": "telegram_enforced"}, "client", ("telegram", True)),   # An enforced one never.
    ({"project": "telegram_enforced"}, "client", ("telegram", True)),
    ({"client": "telegram_enforced"}, "client", ("telegram", True)),
    ({"workspace": "telegram_enforced", "project": "client", "client": "client"}, "auto", ("telegram", True)),
])
def test_the_order_of_the_choices(telegram, stored, requested, expected):
    ids = {"workspace": "", "project": PROJECT, "client": "client-a"}
    for scope, channel in stored.items():
        choose(scope, channel, ids[scope])
    assert preferences.resolve_channel(places=[(TENANT, PROJECT)], client_id="client-a", requested=requested, tool_name=TOOL) == expected


def test_naming_another_project_does_not_avoid_an_enforced_one(telegram):
    choose("project", "telegram_enforced", "strict-project")
    where = {"places": [(TENANT, PROJECT)], "client_id": "client-a", "requested": "client",
             "project_ids": (PROJECT, "strict-project")}
    # This tool acts on the whole workspace; its project only picks the reviewer.
    assert preferences.resolve_channel(tool_name="social.publish.now", **where) == ("telegram", True)
    # This one reads its item from the project it names.
    assert preferences.resolve_channel(tool_name=TOOL, **where) == ("client", False)


def test_signing_in_again_does_not_avoid_an_enforced_choice(telegram):
    connect_app(("grant-1", "actor-1"), ("grant-2", "actor-2"))
    preferences.set_preference(tenant_id=TENANT, scope="client", scope_id="grant-1", channel="telegram_enforced", actor="admin")
    for actor in ("actor-1", "actor-2"):
        assert preferences.resolve_channel(places=[(TENANT, PROJECT)], client_id=actor, requested="client") == ("telegram", True)
    assert preferences.resolve_channel(places=[(TENANT, PROJECT)], client_id="client-a", requested="client") == ("client", False)


def test_an_unreadable_choice_is_an_error_not_a_free_choice(telegram):
    with database() as db:
        db.execute("DROP TABLE approval_preferences")
        db.execute("CREATE TABLE approval_preferences(broken TEXT)")
    with pytest.raises(Exception):
        ask(channel="client", context=app_prompt())


def test_an_enforced_question_is_never_shown_in_the_app_and_only_a_tap_counts(telegram):
    choose("workspace", "telegram_enforced")
    context = app_prompt()
    first = ask(channel="client", context=context)
    assert first["status"] == "awaiting_telegram_approval" and context.shown == [] and row(first["action_id"])["telegram_only"] == 1
    with pytest.raises(interaction_actions.ActionError, match="only be answered in Telegram"):
        interaction_actions.resolve_action_via_api(tenant_id=TENANT, action_id=first["action_id"], decision="approve", resolved_by="x")
    telegram.tap(first["action_id"])
    assert ask(channel="client", context=context)["approved_by"] == "telegram:lnk_a"


def test_enforcing_telegram_later_takes_the_dashboard_answer_back(telegram):
    action_id = ask()["action_id"]
    interaction_actions.resolve_action_via_api(tenant_id=TENANT, action_id=action_id, decision="approve", resolved_by="admin@example.test")
    assert ask()["approved_by"] == "dashboard:admin@example.test"
    choose("workspace", "telegram_enforced")
    again = ask()
    assert again["status"] == "awaiting_telegram_approval" and again["action_id"] != action_id


def test_a_question_that_waits_in_telegram_is_not_asked_a_second_time_in_the_app(telegram):
    ask()
    context = app_prompt()
    assert ask(channel="auto", context=context)["status"] == "awaiting_telegram_approval" and context.shown == []


# ---- an app that answers by itself


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_an_automatic_refusal_goes_to_telegram_and_is_nobodys_decision(telegram, action):
    result = ask(channel="auto", context=app_prompt(action))
    assert result["status"] == "awaiting_telegram_approval" and len(telegram.sent) == 1


def test_a_persons_own_refusal_in_the_app_still_counts(telegram, monkeypatch):
    monkeypatch.setattr(approvals, "_auto_decline_seconds", lambda: 0.05)
    assert ask(channel="auto", context=app_prompt("decline", seconds=0.2))["status"] == "declined"
    assert ask(channel="auto", context=app_prompt(decision="reject"))["status"] == "rejected"  # The form was filled in.
    assert telegram.sent == []


def test_an_automatic_refusal_without_telegram_says_what_happened(telegram):
    with database() as db:
        db.execute("UPDATE interaction_connections SET enabled=0")
    result = ask(channel="auto", context=app_prompt("decline"))
    assert result["status"] == "approval_unavailable" and "not counted as a refusal" in result["message"]


def test_an_automatic_refusal_never_closes_a_repair_plan(telegram, monkeypatch):
    from app.services.operator_remediation import OperatorRemediationService, change_plan_fingerprint
    from app.services.tool_models import CoreToolDefinition

    actor = person(granted_capabilities=frozenset({"system:diagnostics"}))
    plan = {"id": "plan-1", "project_id": PROJECT, "owner_client_id": actor.client_id, "status": "awaiting_approval", "actions": []}
    closed = []
    monkeypatch.setattr(OperatorRemediationService, "get_plan", lambda self, _id: dict(plan))
    monkeypatch.setattr(OperatorRemediationService, "resolve_approval", lambda self, *a, **k: closed.append(k))
    registry = mcp_server.MCPToolRegistry(PlatformStore())
    registry.register_tool(CoreToolDefinition(name="repairs.approve", capability="system:diagnostics", handler=lambda *_a: None))
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    result = asyncio.run(mcp_server._invoke_with_human_approval(registry, "repairs.approve", {
        "plan_id": "plan-1", "fingerprint": change_plan_fingerprint(plan), "project_id": PROJECT}, app_prompt("decline")))
    assert result["status"] == "awaiting_telegram_approval" and closed == []


# ---- what an assistant can do


def server(monkeypatch, actor):
    registry = mcp_server.MCPToolRegistry(PlatformStore())
    approval_tools.register_approval_tools(registry)
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    return lambda name, **arguments: asyncio.run(mcp_server._assistant_tool_callable(registry, name)(ctx=None, **arguments))


def test_no_tool_changes_the_choice_or_answers_a_question(telegram):
    mcp, registry = mcp_server.create_mcp_server(store=PlatformStore())
    names = {item.name for item in registry.definitions()}
    assert {name for name in names if name.startswith("approvals.") or "preference" in name} == {"approvals.list", "approvals.get"}
    for name in approval_tools.APPROVAL_TOOL_NAMES:
        definition = registry.get_definition(name)
        assert definition.read_only and not definition.destructive and definition.capability == "reviews:read"
    schema = mcp_server._assistant_tool_input_schema(registry.get_definition(TOOL))["properties"]["approval_channel"]
    assert schema["enum"] == ["auto", "client", "telegram"] and schema["default"] == "auto"


def test_an_assistant_sees_the_state_and_the_next_step_of_its_own_question(telegram, monkeypatch):
    call = server(monkeypatch, person())
    action_id = ask()["action_id"]
    waiting = call("approvals.get", action_id=action_id)
    assert waiting["state"] == "waiting" and waiting["next_tool"] == "approvals.get" and waiting["open_until"].endswith("Z")
    telegram.tap(action_id)
    approved = call("approvals.get", action_id=action_id)
    assert approved["state"] == "approved" and approved["next_tool"] == TOOL and approved["usable_until"] and TOOL in approved["next_step"]
    token = interaction_actions.claim_action(tenant_id=TENANT, action_id=action_id)
    assert call("approvals.get", action_id=action_id)["state"] == "in_use"
    interaction_actions.consume_action(action_id=action_id, token=token, outcome="done")
    used = call("approvals.get", action_id=action_id)
    assert used["state"] == "used" and used["next_tool"] is None and "Do not repeat it" in used["next_step"]

    refused_id = ask({"line_id": "other"})["action_id"]
    telegram.tap(refused_id, "reject")
    refused = call("approvals.get", action_id=refused_id)
    assert refused["state"] == "refused" and refused["reason"] == "" and refused["next_tool"] is None and refused["ask_again_after"]
    expired_id = ask({"line_id": "third"})["action_id"]
    later(expired_id, 1801)
    listed = call("approvals.list")
    assert {item["action_id"]: item["state"] for item in listed["approvals"]} == {
        action_id: "used", refused_id: "refused", expired_id: "expired"}
    assert "chat-" not in str(listed) and listed["waiting"] == 0


def test_an_assistant_never_sees_anybody_elses_question(telegram, monkeypatch):
    action_id = ask()["action_id"]
    old_id = legacy()
    mine, other = server(monkeypatch, person()), None
    assert [item["action_id"] for item in mine("approvals.list")["approvals"]] == [old_id, action_id]
    for stranger in (person("client-b"), person(tenant_id="ten_other"), person(project_ids=("another",)), person("")):
        other = server(monkeypatch, stranger)
        assert other("approvals.list")["approvals"] == []
        for item in (action_id, old_id, "iax_" + "0" * 16):
            with pytest.raises(PlatformNotFoundError, match="no approval request"):
                other("approvals.get", action_id=item)
    with database() as db:  # Another kind of question in the same table is no approval request.
        db.execute("UPDATE interaction_actions SET request_key='',client_id='',payload_ref='{\"approval_id\":\"a\"}' WHERE id=?", (action_id,))
    with pytest.raises(PlatformNotFoundError):
        server(monkeypatch, person())("approvals.get", action_id=action_id)


@pytest.mark.parametrize("name", ["approvals.get", "approvals.list"])
def test_a_tap_wakes_the_waiting_call_at_once(telegram, monkeypatch, name):
    call = server(monkeypatch, person())
    action_id, other_id = ask()["action_id"], ask({"line_id": "other"}, actor=person("client-b"))["action_id"]
    tapped = {}

    def tap():
        telegram.tap(other_id)  # Somebody else's answer must not end this wait.
        time.sleep(0.4)
        tapped["at"] = time.monotonic()
        telegram.tap(action_id)

    threading.Timer(0.3, tap).start()
    result = call(name, wait_seconds=20, **({"action_id": action_id} if name == "approvals.get" else {}))
    assert 0 <= time.monotonic() - tapped["at"] < 3
    found = result if name == "approvals.get" else result["approvals"][0]
    assert (found["action_id"], found["state"]) == (action_id, "approved")


def test_waiting_ends_by_itself_and_does_not_start_for_a_closed_question(telegram, monkeypatch):
    call = server(monkeypatch, person())
    action_id = ask()["action_id"]
    started = time.monotonic()
    assert call("approvals.get", action_id=action_id, wait_seconds=1)["state"] == "waiting"
    assert 0.9 < time.monotonic() - started < 5
    telegram.tap(action_id)
    started = time.monotonic()
    assert call("approvals.get", action_id=action_id, wait_seconds=20)["state"] == "approved"
    assert call("approvals.list", wait_seconds=20)["waiting"] == 0
    assert time.monotonic() - started < 5


def test_a_connection_that_ends_while_waiting_gets_no_answer(telegram, monkeypatch):
    registry = mcp_server.MCPToolRegistry(PlatformStore())
    approval_tools.register_approval_tools(registry)
    action_id, seen = ask()["action_id"], []

    def current_actor():
        seen.append(1)
        if len(seen) > 1:
            raise ValueError("Authentication required.")
        return person()
    monkeypatch.setattr(registry, "current_actor", current_actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    threading.Timer(0.3, lambda: telegram.tap(action_id)).start()
    with pytest.raises(ValueError, match="Authentication required"):
        asyncio.run(approval_tools.wait_for_answer(registry, "approvals.get", {"action_id": action_id, "wait_seconds": 20}))


# ---- the dashboard


@pytest.fixture
def api(telegram):
    application = FastAPI()
    application.include_router(router)
    who = {"role": "admin", "tenant_id": TENANT}
    application.dependency_overrides[require_tenant_context] = lambda: {"tenant_id": who["tenant_id"], "user_id": 71, "role": who["role"]}
    application.dependency_overrides[require_user] = lambda: {"id": 71, "email": "owner@example.test", "role": who["role"]}
    return SimpleNamespace(http=TestClient(application), who=who)


PREFERENCES, APPROVALS = "/api/interactions/approval-preferences", "/api/interactions/approvals"


def test_only_an_administrator_changes_the_choice(api):
    connect_app(("grant-1", "actor-1"), ("grant-2", "actor-2"))
    for role in ("viewer", "editor"):
        api.who["role"] = role
        assert api.http.get(PREFERENCES).status_code == 403
        assert api.http.put(PREFERENCES, json={"scope": "workspace", "channel": "client"}).status_code == 403
    api.who["role"] = "admin"
    before = api.http.get(PREFERENCES).json()
    assert before["workspace"]["channel"] is None and before["workspace"]["effective"] == "auto"
    assert [item["value"] for item in before["choices"]] == ["auto", "client", "telegram", "telegram_enforced"]
    assert before["times"] == {"approval_open_minutes": 30, "approval_use_minutes": 60, "approval_ask_again_minutes": 10,
                               "approval_auto_decline_seconds": 5}
    [connected] = [item for item in before["clients"] if item["kind"] == "app"]
    assert connected["name"] == "Desk helper" and sorted(connected["connection_ids"]) == ["grant-1", "grant-2"]
    after = api.http.put(PREFERENCES, json={"scope": "client", "scope_id": "grant-2", "channel": "telegram_enforced"}).json()
    [connected] = [item for item in after["clients"] if item["kind"] == "app"]
    assert connected["channel"] == "telegram_enforced" and connected["updated_by"] == "owner@example.test"
    assert preferences.resolve_channel(places=[(TENANT, PROJECT)], client_id="actor-1", requested="client") == ("telegram", True)
    api.http.put(PREFERENCES, json={"scope": "client", "scope_id": connected["id"], "channel": None})
    assert preferences.resolve_channel(places=[(TENANT, PROJECT)], client_id="actor-1", requested="client") == ("client", False)
    after = api.http.put(PREFERENCES, json={"scope": "project", "scope_id": PROJECT, "channel": "telegram"}).json()
    assert next(item for item in after["projects"] if item["id"] == PROJECT)["channel"] == "telegram"


@pytest.mark.parametrize("body,status", [
    ({"scope": "project", "scope_id": "nowhere", "channel": "client"}, 404), ({"scope": "client", "scope_id": "nobody", "channel": "client"}, 404),
    ({"scope": "client", "channel": "client"}, 404), ({"scope": "workspace", "channel": "email"}, 422), ({"scope": "everything", "channel": "auto"}, 422)])
def test_a_wrong_choice_is_refused(api, body, status):
    assert api.http.put(PREFERENCES, json=body).status_code == status


def test_an_administrator_answers_in_the_dashboard(api, telegram):
    action_id = ask()["action_id"]
    [item] = api.http.get(APPROVALS, params={"state": "waiting"}).json()
    assert item["id"] == action_id and item["can_answer_here"] and item["question"] == "Delete this line?" and "payload_ref" not in item
    api.who["role"] = "editor"
    assert api.http.post(f"{APPROVALS}/{action_id}/answer", json={"decision": "approve"}).status_code == 403
    assert api.http.post(f"/api/interactions/actions/{action_id}/resolve", json={"decision": "approve"}).status_code == 403
    api.who["role"] = "admin"
    api.who["tenant_id"] = "ten_other"
    assert api.http.post(f"{APPROVALS}/{action_id}/answer", json={"decision": "approve"}).status_code == 404
    api.who["tenant_id"] = TENANT
    answered = api.http.post(f"{APPROVALS}/{action_id}/answer", json={"decision": "approve"}).json()
    assert answered["state"] == "approved" and answered["answered_by"] == "owner@example.test"
    assert "Approved in the dashboard" in telegram.edited[0]
    assert api.http.post(f"{APPROVALS}/{action_id}/answer", json={"decision": "reject"}).status_code == 409
    assert ask()["approved_by"] == "dashboard:owner@example.test"
    assert api.http.get(APPROVALS, params={"state": "waiting"}).json() == []


def test_the_older_endpoint_cannot_pretend_to_be_somebody_else(api):
    action_id = ask()["action_id"]
    api.http.post(f"/api/interactions/actions/{action_id}/resolve", json={
        "decision": "reject", "note": "Not today.", "resolved_by": "telegram:lnk_a"})
    assert row(action_id)["resolved_by"] == "owner@example.test"
    assert ask()["reason"] == "Not today."


def test_a_server_change_and_a_late_answer_are_refused_in_the_dashboard(api):
    server_change = ask({"patch_id": "vpsp_" + "1" * 24, "content_hash": "d" * 64}, tool="vps.patch.promote")["action_id"]
    listed = {item["id"]: item for item in api.http.get(APPROVALS).json()}
    assert listed[server_change]["can_answer_here"] is False and "Telegram" in listed[server_change]["why_not"]
    refused = api.http.post(f"{APPROVALS}/{server_change}/answer", json={"decision": "approve"})
    assert refused.status_code == 422 and "only be answered in Telegram" in refused.json()["detail"]
    late = ask()["action_id"]
    later(late, 1801)
    assert api.http.post(f"{APPROVALS}/{late}/answer", json={"decision": "approve"}).status_code == 422
    assert row(late)["status"] == "expired"
