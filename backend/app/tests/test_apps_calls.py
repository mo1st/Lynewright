"""Requests to a running app: the relay in both directions, its limits, secrets, and apps as tools."""
from __future__ import annotations

import json
import threading
import time

import pytest

from app.services import apps_calls
from app.services.apps import Apps
from app.services.apps_calls import AppCalls
from app.services.apps_store import data_folder, dump
from app.services.platform_services import (
    CredentialService, PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore, PlatformValidationError,
)
from app.tests.apps_support import OTHER, PROJECT, FakeHelper, approve, look, make_app, prepare, running_app

OPENAPI = {
    "openapi": "3.1.0", "info": {"title": "Notes", "version": "1"}, "paths": {
        "/notes": {"get": {"operationId": "listNotes", "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {"type": "object"}}}}}},
                   "post": {"operationId": "addNote", "requestBody": {"required": True, "content": {"application/json": {"schema": {
                       "type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}}}}, "responses": {"200": {"description": "ok"}}}},
        "/": {"get": {"operationId": "home", "responses": {"200": {"description": "page", "content": {"text/html": {}}}}}}}}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return prepare(tmp_path, monkeypatch)


def sql(statement: str, *values):
    with PlatformStore().connection() as db, db:
        return [dict(row) for row in db.execute(statement, values).fetchall()]


def ask(app, **options):
    return AppCalls().http(tenant_id="ten_default", project_id=PROJECT, app_id=app["id"], **options)


def test_small_and_large_bodies_go_both_ways_and_leave_nothing_behind(setup):
    helper = FakeHelper.join(setup, program=lambda call, body: (201, {"Content-Type": "application/octet-stream", "X-Seen": call["method"]}, body[::-1]))
    app = running_app(setup, helper)
    with helper:
        for size in (0, 10, 256_000, 256_001, 5_000_000):
            sent = bytes(range(256)) * (size // 256) + b"x" * (size % 256)
            answer = ask(app, method="POST", path="/upload?a=1", body=iter([sent[:100], sent[100:]]), headers={"Host": "evil", "X-Own": "1"})
            assert answer["status_code"] == 201 and answer["body"] == sent[::-1] and answer["headers"]["x-seen"] == "POST"
    call = helper.calls[0][0]
    assert call["path"] == "/upload?a=1" and call["headers"] == {"x-own": "1"}
    assert sql("SELECT * FROM app_calls") == [] and list((data_folder() / "calls").iterdir()) == []
    with pytest.raises(PlatformValidationError, match="At most 20 MB"):
        ask(app, method="POST", body=b"x" * 20_000_001)
    for path in ("notes", "/a b", "/../x", "/a/./b", "//" + "x" * 9000):
        with pytest.raises(PlatformValidationError):
            ask(app, path=path)


def test_an_answer_that_does_not_come(setup, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_APP_CALL_PICKUP_SECONDS", "2")
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    with pytest.raises(PlatformOperationError, match="Nothing was done"):
        ask(app, method="POST")
    monkeypatch.setattr(apps_calls, "MAX_CALL_BYTES", 20_000_000)
    result = {}

    def wait():
        try:
            ask(app, method="POST", timeout_seconds=1)
        except PlatformOperationError as exc:
            result["text"] = str(exc)

    thread = threading.Thread(target=wait)
    thread.start()
    taken = {"call": None}
    while not taken["call"]:
        taken = helper.post("/calls/claim", {"wait_seconds": 1})
    assert helper.post("/calls/claim", {})["call"] is None              # Never handed out a second time.
    sql("UPDATE app_calls SET expires_at=?", time.time() - 1)
    thread.join(timeout=10)
    assert "may still have done the work" in result["text"]
    helper.post(f"/calls/{taken['call']['call_id']}/answer", {"lease_id": taken["lease_id"], "answer": {
        "call_id": taken["call"]["call_id"], "status": 200, "body_bytes": 0}}, expected=409)


def test_who_may_not_ask(setup):
    helper = FakeHelper.join(setup)
    app, second = running_app(setup, helper), FakeHelper.join(setup, "Second")
    with pytest.raises(PlatformNotFoundError):
        AppCalls().http(tenant_id="ten_default", project_id=OTHER, app_id=app["id"])
    with pytest.raises(PlatformNotFoundError):
        AppCalls().http(tenant_id="ten_other", project_id=PROJECT, app_id=app["id"])
    assert second.post("/calls/claim", {})["call"] is None
    sql("UPDATE app_helpers SET seen_at=1")
    with pytest.raises(PlatformConflictError, match="does not answer"):
        ask(app)
    helper.tell()
    setup["client"].post(f"/api/apps/{app['id']}/stop")
    with pytest.raises(PlatformConflictError, match="not running"):
        ask(app)


def test_a_secret_is_only_in_its_own_request(setup, caplog):
    caplog.set_level("DEBUG")
    secret = "s3cr3t-value-of-the-owner"  # gitleaks:allow (made up)
    helper = FakeHelper.join(setup, program=lambda call, body: (200, {"content-type": "application/json"}, json.dumps({"echo": secret}).encode()))
    app = make_app(setup)
    changed = setup["client"].put(f"/api/apps/{app['id']}/plan", json={"changes": {"secrets": [{"name": "SERVICE_KEY", "credential_ref": "service-key"}]}})
    assert changed.status_code == 200, changed.text
    missing = approve(setup, changed.json(), expected=409)["detail"]
    assert "credential service-key" in missing
    CredentialService().set({"name": "service-key", "secret": secret})
    app = approve(setup, changed.json())
    order = helper.claim()
    helper.post(f"/orders/{order['order']['order_id']}/secrets", {"lease_id": order["lease_id"]}, expected=422)      # Not for a build.
    helper.report(order, "built", image_id="sha256:" + "b" * 64, log_tail=f"used {secret}")
    helper.results["start"] = {"state": "running", "log_tail": f"start with {secret}", "error": f"x {secret}"}
    start = helper.claim()
    assert secret not in dump(start)
    values = helper.post(f"/orders/{start['order']['order_id']}/secrets", {"lease_id": start["lease_id"]})
    assert values == {"values": {"SERVICE_KEY": secret}}
    helper.report(start, "running", log_tail=f"start with {secret}")
    helper.post(f"/orders/{start['order']['order_id']}/secrets", {"lease_id": start["lease_id"]}, expected=409)       # The work is over.
    shown = setup["client"].get(f"/api/apps/{app['id']}").text
    assert secret not in shown and "[hidden]" in shown
    with helper:
        answer = ask(app)
    assert answer["body"] == b'{"echo": "[hidden]"}'
    for table in ("apps", "app_versions", "app_orders", "app_calls", "app_events", "app_helpers"):
        assert secret not in dump(sql(f"SELECT * FROM {table}")), table
    assert secret not in caplog.text
    assert any(item["consumer"] == "app" for item in CredentialService().references("service-key"))


def test_fresh_logs_and_the_call_tool(setup):
    def program(call, body):
        if call["action"] == "logs":
            return 200, {"content-type": "text/plain"}, f"{call['lines']} fresh lines".encode()
        return (200, {"content-type": "image/png"}, b"\x89PNG\xff") if call["path"] == "/picture" else (200, {"content-type": "application/json"}, json.dumps({"got": body.decode()}).encode())

    helper = FakeHelper.join(setup, program=program)
    app = running_app(setup, helper)
    with helper:
        assert setup["client"].get(f"/api/apps/{app['id']}/logs?lines=7").json() == {"app_id": app["id"], "fresh": True, "text": "7 fresh lines", "note": ""}
        service = Apps()
        assert service.call(app["id"], project_id=PROJECT, method="POST", path="/a", query={"b": "c d"}, body={"x": 1})["json"] == {"got": '{"x": 1}'}
        assert "is a file" in service.call(app["id"], project_id=PROJECT, path="/picture")["note"]
    assert helper.calls[1][0]["path"] == "/a?b=c+d"
    sql("UPDATE app_helpers SET seen_at=1")
    old = setup["client"].get(f"/api/apps/{app['id']}/logs").json()
    assert old["fresh"] is False and old["text"] == "listening" and "does not answer" in old["note"]


def web(documents):
    """A program that serves its description, and answers the rest with what it got."""
    def program(call, body):
        path = call["path"].split("?")[0]
        if path in documents:
            return 200, {"content-type": "application/json"}, json.dumps(documents[path]).encode()
        if path == "/notes":
            return 200, {"content-type": "application/json"}, json.dumps({"method": call["method"], "got": body.decode()}).encode()
        return 404, {"content-type": "text/html"}, b"<html>no</html>"
    return program


def operations(app_answer, project=PROJECT):
    from app.services.integration_operations import IntegrationOperationCatalog

    catalogue = IntegrationOperationCatalog(tenant_id="ten_default", project_id=project)
    return {item["operation"]: item for item in catalogue.list() if item.get("integration_id") == app_answer["integration_id"]}


def test_an_openapi_app_becomes_an_integration_and_follows_new_versions(setup):
    from app.services.apps_connect import management_for

    documents = {"/openapi.json": OPENAPI}
    helper = FakeHelper.join(setup, program=web(documents))
    app = running_app(setup, helper)
    with helper:
        answer = setup["client"].post(f"/api/apps/{app['id']}/connect")
        assert answer.status_code == 200, answer.text
        made = answer.json()
        assert made["kind"] == "openapi" and {item["id"]: item["approved"] for item in made["operations"]} == {"listNotes": False, "addNote": False}
        assert made["left_out"] == [{"operation": "GET /", "reason": "its answer is a page or a file and not data"}]
        management = management_for(PlatformStore(), "ten_default", "test")
        connection = management.connections.get(made["integration_id"], made["connection_id"])
        assert connection["endpoint_url"] == f"lynewright-app://{app['id']}" and connection["origin_kind"] == "app" and connection["project_id"] == PROJECT
        management.approve_openapi_operations(made["integration_id"], made["connection_id"], ["listNotes", "addNote"])
        assert setup["client"].post(f"/api/apps/{app['id']}/connect").json()["changes"] == {"added": [], "removed": [], "changed": []}

        changed = json.loads(json.dumps(OPENAPI))
        changed["paths"]["/notes"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]["when"] = {"type": "string"}
        changed["paths"]["/notes"]["delete"] = {"operationId": "clear", "responses": {"200": {"description": "ok"}}}
        documents["/openapi.json"] = changed
        next_version = setup["client"].put(f"/api/apps/{app['id']}/files", json={"files": {"more.py": "x = 1\n"}}).json()
        approve(setup, next_version)
        helper.work()
        for _ in range(200):
            app = look(setup, app)
            if not app["connection_outdated"]:
                break
            time.sleep(0.05)
        assert not app["connection_outdated"], app["events"]
        again = setup["client"].post(f"/api/apps/{app['id']}/connect").json()
    approved = {item["id"]: item["approved"] for item in again["operations"]}
    assert approved == {"listNotes": True, "addNote": False, "clear": False}            # Changed work needs a new yes.
    setup["client"].delete(f"/api/apps/{app['id']}")
    assert management.integrations.get(made["integration_id"])["enabled"] is False


def test_only_the_own_connection_reaches_the_app(setup):
    helper = FakeHelper.join(setup, program=web({"/openapi.json": OPENAPI}))
    app, second = running_app(setup, helper), running_app(setup, helper, "Second")
    with helper:
        made = setup["client"].post(f"/api/apps/{app['id']}/connect").json()
        request = {"tenant_id": "ten_default", "project_id": PROJECT, "integration_id": made["integration_id"], "connection_id": made["connection_id"], "method": "GET"}
        assert apps_calls.connection_request(PlatformStore(), url=f"lynewright-app://{app['id']}/notes", **request)["status_code"] == 200
        for changes in ({"url": f"lynewright-app://{second['id']}/notes"}, {"project_id": OTHER}, {"tenant_id": "ten_x"}, {"integration_id": "other.integration"}):
            with pytest.raises(PlatformNotFoundError):
                apps_calls.connection_request(PlatformStore(), **{"url": f"lynewright-app://{app['id']}/notes", **request, **changes})
    from app.services.apps_connect import management_for

    management = management_for(PlatformStore(), "ten_default", "test")
    with pytest.raises(PlatformNotFoundError):
        management.connections.create(made["integration_id"], name="x", endpoint_url=f"lynewright-app://{app['id']}", project_id=OTHER)


def test_an_mcp_app_becomes_an_integration(setup):
    def program(call, body):
        if call["path"] != "/mcp" or call["method"] != "POST":
            return 404, {}, b""
        message = json.loads(body)
        results = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}},
                   "tools/list": {"tools": [{"name": "add", "description": "Adds.", "inputSchema": {"type": "object", "properties": {"a": {"type": "integer"}}},
                                             "annotations": {"readOnlyHint": True, "destructiveHint": False}}]},
                   "tools/call": {"content": [{"type": "text", "text": "3"}], "structuredContent": {"sum": 3}}}
        if "id" not in message:
            return 202, {}, b""
        return 200, {"Content-Type": "application/json", "Mcp-Session-Id": "abc"}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": results[message["method"]]}).encode()

    helper = FakeHelper.join(setup, program=program)
    app = running_app(setup, helper)
    with helper:
        answer = setup["client"].post(f"/api/apps/{app['id']}/connect")
        assert answer.status_code == 200, answer.text
        made = answer.json()
        assert made["kind"] == "mcp" and [item["id"] for item in made["operations"]] == ["add"]
        from app.services.apps_connect import management_for

        management = management_for(PlatformStore(), "ten_default", "test")
        assert management.connections.get(made["integration_id"], made["connection_id"])["endpoint_url"] == f"lynewright-app://{app['id']}/mcp"
        assert setup["client"].post(f"/api/apps/{app['id']}/connect").json()["changes"] == {"added": [], "removed": [], "changed": []}


def test_an_app_without_a_description_says_where_it_was_looked_for(setup):
    helper = FakeHelper.join(setup, program=web({}))
    app = running_app(setup, helper)
    with helper:
        answer = setup["client"].post(f"/api/apps/{app['id']}/connect")
    assert answer.status_code == 409 and "/openapi.json" in answer.json()["detail"] and "/mcp" in answer.json()["detail"]
