from __future__ import annotations

import asyncio

import pytest

from app.mcp_server import (
    MCPToolRegistry, _ASSISTANT_TOOL_NAMES, _HUMAN_APPROVAL_TOOL_NAMES,
    _invoke_with_human_approval, _tool_visible_to_actor,
)
from app.services.core_tools import CoreToolRuntime
from app.services.mcp_human_approval import bind_human_approval, current_human_approval
from app.services.platform_capabilities import (
    FULL_ACCESS_CAPABILITIES, CapabilityActor, PUBLIC_CAPABILITIES, allowed_capabilities,
)
from app.services.platform_services import PlatformStore
from app.services.tool_models import CoreToolDefinition


def _schema_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _schema_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _schema_keys(item)
from app.services.vps_social_registration import VPS_SOCIAL_GATED_TOOLS, register_vps_social_tools


SOCIAL_READ_TOOLS = {
    "social.accounts.list", "social.accounts.connect_status", "social.accounts.health",
    "social.media.preflight", "social.publish.status", "social.quotas.inspect",
}
SOCIAL_WRITE_TOOLS = {
    "social.publish.prepare", "social.publish.now", "social.publish.reconcile",
    "social.publish.retry_safe", "social.accounts.disconnect", "social.publisher_mode.set",
}
VPS_READ_TOOLS = {
    "vps.projects.list", "vps.files.list", "vps.files.read", "vps.files.search", "vps.logs.tail",
    "vps.services.inspect", "vps.resources.snapshot",
}


def test_disabled_flags_register_no_feature_tools(monkeypatch) -> None:
    monkeypatch.delenv("LYNEWRIGHT_SOCIAL_DIRECT", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_VPS_POLICY", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_VPS_READER_SOCKET", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_VPS_MODE", raising=False)
    runtime = CoreToolRuntime()

    register_vps_social_tools(runtime)

    assert not runtime.definitions()


def test_reader_socket_registers_only_vps_reads(monkeypatch) -> None:
    monkeypatch.delenv("LYNEWRIGHT_SOCIAL_DIRECT", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_VPS_MODE", raising=False)
    monkeypatch.setenv("LYNEWRIGHT_VPS_READER_SOCKET", "/run/lw-vps-reader/reader.sock")
    runtime = CoreToolRuntime()

    register_vps_social_tools(runtime)

    assert {tool.name for tool in runtime.definitions()} == VPS_READ_TOOLS


def test_social_flag_registers_social_tools_without_vps(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_DIRECT", "1")
    monkeypatch.delenv("LYNEWRIGHT_VPS_READER_SOCKET", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_VPS_MODE", raising=False)
    runtime = CoreToolRuntime()

    register_vps_social_tools(runtime)

    assert {tool.name for tool in runtime.definitions()} == SOCIAL_READ_TOOLS | SOCIAL_WRITE_TOOLS


def test_no_feature_env_vars_keep_upgrade_v2_tool_list(monkeypatch) -> None:
    for name in ("LYNEWRIGHT_VPS_READER_SOCKET", "LYNEWRIGHT_VPS_MODE", "LYNEWRIGHT_VPS_POLICY", "LYNEWRIGHT_SOCIAL_DIRECT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LYNEWRIGHT_MCP_PLUGINS", "")
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")

    baseline = MCPToolRegistry()
    from app.services.assistant_tools import register_assistant_tools
    from app.services.approval_tools import register_approval_tools
    from app.services.media_tools import register_media_tools
    from app.services.workspace_tools import register_workspace_tools
    from app.services.workspace_exports import register_workspace_export
    from app.services.helpdesk import register_helpdesk

    register_assistant_tools(baseline, include_automation=True)
    register_approval_tools(baseline)
    register_media_tools(baseline)
    register_workspace_tools(baseline)
    register_workspace_export(baseline)
    register_helpdesk(baseline)

    from app.mcp_server import create_mcp_server
    mcp, registry = create_mcp_server(store=baseline.store)
    baseline_names = {tool.name for tool in baseline.definitions()}
    assert {tool.name for tool in registry.definitions()} == baseline_names
    assert {tool.name for tool in mcp._tool_manager.list_tools()} == baseline_names


def test_enabled_registration_capabilities_and_mcp_approval_routing(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_DIRECT", "1")
    monkeypatch.setenv("LYNEWRIGHT_VPS_READER_SOCKET", "/run/lw-vps-reader/reader.sock")
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "readonly")
    runtime = CoreToolRuntime()

    register_vps_social_tools(runtime)

    names = {tool.name for tool in runtime.definitions()}
    assert names == SOCIAL_READ_TOOLS | SOCIAL_WRITE_TOOLS | VPS_READ_TOOLS
    assert not any(name.startswith(("vps.patch.", "vps.service.")) for name in names)
    assert names <= _ASSISTANT_TOOL_NAMES
    assert {"vps:read", "social:read", "social:publish"} <= PUBLIC_CAPABILITIES
    assert not (FULL_ACCESS_CAPABILITIES & {"vps:read", "social:read", "social:publish"})

    full_actor = CapabilityActor(
        client_id="full", name="Full", client_type="mcp", permission_mode="full",
        granted_capabilities=frozenset(),
    )
    custom_actor = CapabilityActor(
        client_id="custom", name="Custom", client_type="mcp", permission_mode="custom",
        granted_capabilities=frozenset({"vps:read", "social:read"}),
    )
    full = {item["name"]: item["authorized"] for item in runtime.list_definitions(full_actor)}
    custom = {item["name"]: item["authorized"] for item in runtime.list_definitions(custom_actor)}

    assert not full["vps.projects.list"] and not full["social.accounts.list"]
    assert custom["vps.projects.list"] and custom["social.accounts.list"]
    assert not custom["social.publish.prepare"]
    assert {"vps:read", "social:read"} <= allowed_capabilities(custom_actor)
    assert not any(
        _tool_visible_to_actor(type("Tool", (), {"meta": {"capability": item.capability}})(), full_actor)
        for item in runtime.definitions()
    )
    assert all(
        key not in {"command", "argv", "shell"}
        for item in runtime.definitions()
        for key in _schema_keys(item.input_schema)
    )
    path_tools = {
        item.name for item in runtime.definitions()
        if "path" in set(_schema_keys(item.input_schema))
    }
    assert path_tools == {"vps.files.read"}


def test_vps_mode_rejects_values_other_than_readonly(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "patch")
    runtime = CoreToolRuntime()
    with pytest.raises(RuntimeError, match="unset or 'readonly'"):
        register_vps_social_tools(runtime)
    assert not runtime.definitions()


def test_mcp_refuses_if_approved_subject_changes_before_execution(monkeypatch) -> None:
    actor = CapabilityActor(
        client_id="custom", name="Custom", client_type="mcp", permission_mode="custom",
        granted_capabilities=frozenset({"social:publish"}), tenant_id="ten_default", project_ids=("project-1",),
    )
    registry = MCPToolRegistry(store=PlatformStore(connection_factory=lambda: __import__("sqlite3").connect(":memory:")))
    registry.register_tool(CoreToolDefinition(
        name="social.publisher_mode.set", capability="social:publish", handler=lambda *_args: {"status": "updated"},
    ))
    registry.current_actor = lambda: actor
    registry.consume_actor_call = lambda _actor: None
    invoked = []

    async def invoke_current(*args, **kwargs):
        invoked.append((args, kwargs))

    registry.invoke_current = invoke_current
    monkeypatch.setattr("app.services.assistant_tools._project", lambda _actor, _requested="": ("ten_default", "project-1"))
    monkeypatch.setattr("app.services.mcp_worker_supervisor.clean_environment_supervisor", lambda *_args: None)
    calls = []

    def approval_details(_runtime, _name, _args):
        calls.append(True)
        return "social.publisher_mode:main:es:youtube:disabled", {"version": len(calls)}

    async def request_approval(**_kwargs):
        return {"status": "approved", "decision": "approve", "approved_by": "reviewer", "action_id": "act-1"}

    monkeypatch.setattr("app.services.vps_social_registration.approval_details", approval_details)
    monkeypatch.setattr("app.mcp_server.request_human_approval", request_approval)

    with pytest.raises(ValueError, match="approved target changed"):
        asyncio.run(_invoke_with_human_approval(
            registry, "social.publisher_mode.set",
            {"account_key": "main:es:youtube", "mode": "disabled", "reason": "maintenance"},
            None,
        ))

    assert len(calls) == 2
    assert invoked == []


def test_mcp_preserves_human_rejection_for_review_tools() -> None:
    actor = CapabilityActor(
        client_id="custom", name="Custom", client_type="mcp", permission_mode="custom",
        granted_capabilities=frozenset({"reviews:decide"}),
    )
    registry = MCPToolRegistry()
    registry.current_actor = lambda: actor
    registry.consume_actor_call = lambda _actor: None
    registry.register_tool(CoreToolDefinition(
        name="reviews.decide", capability="reviews:decide",
        handler=lambda *_args: current_human_approval(), destructive=True, risk_class="DESTRUCTIVE",
    ))

    with bind_human_approval({"decision": "reject", "reason": "Not ready."}):
        result = asyncio.run(registry.invoke_current("reviews.decide", {}))

    assert result == {"decision": "reject", "reason": "Not ready."}
