"""What an assistant sends is checked against the published schema, over the real MCP transport."""
from __future__ import annotations

import copy
import json
import sqlite3
from contextlib import contextmanager
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from app.services.line_engine import ProductionLineEngine
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformStore, PlatformValidationError
from app.services.tool_arguments import check_arguments

TENANT = "ten_wire_test"
PROJECT = "wire-project"
CAPABILITIES = [
    "lines:read", "runs:read", "runs:start", "runs:cancel", "runs:retry", "reviews:read", "reviews:decide",
    "automation:read", "automation:plan", "automation:provision", "automation:approve", "automation:activate",
    "lines:delete", "integrations:discover", "sources:read", "media:read",
]


class Wire:
    """Calls tools the way a connected assistant does."""

    def __init__(self, http: TestClient, headers: dict[str, str], engine: ProductionLineEngine, store: PlatformStore) -> None:
        self.http, self.headers, self.engine, self.store = http, headers, engine, store

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        from app.tests.test_mcp_oauth_transport import _rpc_response

        response = self.http.post("/mcp", headers=self.headers, json={"jsonrpc": "2.0", "id": 9, "method": method, "params": params})
        assert response.status_code == 200, response.text
        return _rpc_response(response)["result"]

    def raw(self, name: str, **arguments: Any) -> dict[str, Any]:
        return self.rpc("tools/call", {"name": name, "arguments": arguments})

    def text(self, name: str, **arguments: Any) -> str:
        result = self.raw(name, **arguments)
        assert not result.get("isError"), result
        assert len(result["content"]) == 1
        return result["content"][0]["text"]

    def call(self, name: str, **arguments: Any) -> Any:
        return json.loads(self.text(name, **arguments))

    def refused(self, name: str, **arguments: Any) -> str:
        result = self.raw(name, **arguments)
        assert result.get("isError"), result
        return result["content"][0]["text"]


@contextmanager
def connected(monkeypatch):
    for name in ("LYNEWRIGHT_PLUGINS", "LYNEWRIGHT_MCP_PLUGINS"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)

    def check_project(*, tenant_id: str, project_id: str) -> dict[str, str]:
        if tenant_id != TENANT or project_id != PROJECT:
            raise ValueError("Project not found.")
        return {"tenant_id": tenant_id, "project_id": project_id}

    monkeypatch.setattr("app.services.assistant_tools.require_project_in_tenant", check_project)
    from app.mcp_server import create_mcp_server

    mcp, registry = create_mcp_server(store, max_tool_calls_per_minute=10_000)
    client = registry.clients.create_client(
        {"name": "Wire assistant", "permission_mode": "custom", "granted_capabilities": CAPABILITIES},
        actor=CapabilityActor.platform_manager(), tenant_id=TENANT, project_ids=[PROJECT])
    headers = {"Authorization": f"Bearer {client['access_token']}", "Accept": "application/json, text/event-stream"}
    with TestClient(mcp.streamable_http_app(), base_url="http://127.0.0.1:8000") as http:
        started = http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
        headers["Mcp-Session-Id"] = started.headers["mcp-session-id"]
        yield Wire(http, headers, ProductionLineEngine(store=store, tenant_id=TENANT), store)
    db.close()


@pytest.fixture()
def wire(monkeypatch):
    with connected(monkeypatch) as opened:
        opened.engine.db.put_line(
            "review-line", name="Review line", project_id=PROJECT, enabled=True, actor_id="admin", operation_directory=set(),
            definition={"review_by": "dashboard_or_assistant", "stages": [
                {"id": "check", "kind": "gate:review", "items_template": [{"id": "one", "title": "{{run.vars.topic}}"}]}]})
        yield opened


def test_a_misspelled_argument_is_refused_and_starts_nothing(wire) -> None:
    text = wire.refused("runs.start", line_id="review-line", variables={"topic": "x"})
    assert "Unknown argument 'variables'" in text and "vars" in text and "Nothing was done." in text
    assert "line_id" in text and "allow_missing" in text  # everything that is allowed is listed
    assert wire.engine.list_run_ids(project_id=PROJECT) == []


def test_wrong_values_name_what_is_allowed_and_never_repeat_the_value(wire) -> None:
    text = wire.refused("runs.list", status="sk-abcdefghijklmnop-finished")
    assert "'status' must be one of: queued, running, waiting, done, done_with_errors, failed, rejected, cancelled." in text
    assert "sk-abc" not in text
    assert "'limit' must be at most 100." in wire.refused("runs.list", limit=500)
    assert "Missing argument 'run_id'" in wire.refused("runs.get")
    assert "lines.list" in wire.refused("runs.start")  # says where the id comes from
    assert "'include[0]' must be one of: vars, outputs, timeline." in wire.refused("runs.get", run_id="r", include=["secrets"])
    assert "'vars' must be an object." in wire.refused("runs.start", line_id="review-line", vars=["topic"])


def test_forms_that_clients_already_send_keep_working(wire) -> None:
    started = wire.call("runs.start", line_id="review-line", vars='{"topic": "from text"}', continue_from_run_id=None,
                        continue_from_stage="", verbose="false", automation_id="")
    run = wire.engine.get_run(started["job_id"])
    assert run["context"]["vars"]["topic"] == "from text"
    assert len(wire.call("runs.list", limit="5", status=None, line_id=None)["items"]) == 1
    assert len(wire.call("runs.list", limit=5.0)["items"]) == 1


def test_replies_are_one_compact_json_text(wire) -> None:
    text = wire.text("lines.list")
    assert "\n" not in text and '": ' not in text
    assert json.loads(text)["items"][0]["id"] == "review-line"


def test_a_failing_handler_still_answers_with_its_own_message(wire) -> None:
    assert "not found" in wire.refused("lines.get", line_id="no-such-line")


NESTED = {
    "type": "object", "additionalProperties": False, "required": ["items"], "properties": {
        "items": {"type": "array", "minItems": 1, "items": {
            "type": "object", "additionalProperties": False, "required": ["path"],
            "properties": {"path": {"type": "string"}, "size": {"type": "integer", "minimum": 1}, "note": {"type": "string"}}}},
        "on": {"type": "boolean"}, "free": {"type": "object"}, "kind": {"type": "string", "enum": ["a", "b"]},
        "either": {"type": ["string", "null"]},
    },
}


def test_nested_objects_follow_the_same_rules() -> None:
    assert check_arguments("t", NESTED, {
        "items": '[{"path": "a", "size": "3", "note": null}]', "on": "yes", "free": {"x": None}, "kind": None, "either": None,
    }) == {"items": [{"path": "a", "size": 3}], "on": True, "free": {"x": None}, "either": None}
    with pytest.raises(PlatformValidationError, match=r"Unknown field 'pth' in items\[0\]\. Did you mean 'path'\?"):
        check_arguments("t", NESTED, {"items": [{"path": "a", "pth": "b"}]})
    with pytest.raises(PlatformValidationError, match=r"'items\[0\]\.size' must be at least 1"):
        check_arguments("t", NESTED, {"items": [{"path": "a", "size": 0}]})
    with pytest.raises(PlatformValidationError, match="'items' must have at least 1 entries; it has 0"):
        check_arguments("t", NESTED, {"items": []})
    assert check_arguments("t", None, {"anything": 1}) == {"anything": 1}
    with pytest.raises(PlatformValidationError, match="takes no arguments"):
        check_arguments("t", {"type": "object", "additionalProperties": False}, {"x": 1})


def _all_tools(monkeypatch) -> dict[str, dict[str, Any]]:
    """Every tool, the optional server and publishing ones included, as they go on the wire."""
    for name, value in {
        "PLUGINS": "", "MCP_PLUGINS": "", "MCP_OAUTH_ENABLED": "0", "VPS_MODE": "managed", "VPS_POLICY": "policy.json",
        "VPS_READER_SOCKET": "/run/r.sock", "VPS_WRITER_SOCKET": "/run/w.sock", "VPS_SANDBOX_SOCKET": "/run/s.sock",
        "VPS_ACTIONS_SOCKET": "/run/a.sock",
    }.items():
        monkeypatch.setenv(f"LYNEWRIGHT_{name}", value)
    from app.mcp_server import _ASSISTANT_TOOL_NAMES, create_mcp_server

    mcp, _registry = create_mcp_server()
    return {tool.name: tool for tool in mcp._tool_manager.list_tools() if tool.name in _ASSISTANT_TOOL_NAMES}


def test_every_argument_is_described_and_every_schema_is_strict_and_valid(monkeypatch) -> None:
    tools = _all_tools(monkeypatch)
    assert len(tools) > 100
    for name, tool in tools.items():
        Draft202012Validator.check_schema(tool.parameters)
        assert tool.parameters.get("additionalProperties") is False, name
        for argument, schema in tool.parameters.get("properties", {}).items():
            text = str(schema.get("description") or "")
            assert text, f"{name}: {argument} has no description"
            if schema.get("default") is not None:  # The server fills it in, so it must pass the check itself. null counts as absent.
                assert Draft202012Validator(schema).is_valid(schema["default"]), f"{name}: {argument}"


def test_the_check_refuses_nothing_that_a_handler_accepts(monkeypatch) -> None:
    """Some schemas were stricter than their handlers, which did no harm while nobody checked them."""
    tools = _all_tools(monkeypatch)
    long_url = {"source_kind": "openapi_url", "url": "https://example.test/" + "a" * 900}
    assert check_arguments("integrations.create_draft", tools["integrations.create_draft"].parameters, long_url) == long_url
    purpose = {"line_id": "x", "approval_purpose": "why " * 200}  # shortened later, not refused
    assert check_arguments("automation.activate", tools["automation.activate"].parameters, purpose) == purpose


def test_the_tool_list_stays_small(monkeypatch) -> None:
    """Every connected assistant reads the whole list; before the descriptions it was 198,474 bytes."""
    listed = json.dumps([{"name": tool.name, "description": tool.description, "inputSchema": tool.parameters, "_meta": tool.meta}
                         for tool in _all_tools(monkeypatch).values()], ensure_ascii=False, separators=(",", ":"))
    assert len(listed.encode("utf-8")) < 160_000
    assert '"input_schema"' not in listed  # The schema is not sent a second time inside _meta.


def test_an_edit_reaches_its_tool_exactly_as_it_was_sent(monkeypatch) -> None:
    """In an edit, null, "" and spaces are the content itself, not an argument that was left out."""
    tools = _all_tools(monkeypatch)
    edits = [{"path": "/stages/a/guard", "value": None}, {"path": "/stages/a/text", "old_text": "  gone ", "new_text": ""},
             {"path": "/stages/b", "remove": True}, {"path": "/limits/-", "value": {"note": None, "text": "", "kept": "حرف"}}]
    for name, request in {
        "automation.preflight": {"objective": "x", "base_line_id": "l", "base_definition_sha256": "a" * 64, "edits": edits},
        "automation.save_rule": {"automation_id": "oam_" + "a" * 24, "expected_hash": "a" * 64, "edits": edits},
    }.items():
        assert check_arguments(name, tools[name].parameters, copy.deepcopy(request)) == request, name
        assert check_arguments(name, tools[name].parameters, {**request, "definition" if name.endswith("preflight") else "rule": None}) == request
