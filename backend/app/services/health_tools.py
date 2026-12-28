"""MCP tool ``health.status``: is Lynewright all right, and what needs a person?

Read-only, from the state the health watch has stored; it never starts a check itself. Settings
and muting stay in the dashboard, so an assistant cannot silence a warning.
"""
from __future__ import annotations

from typing import Any

from app.services.health_watch import health_status
from app.services.platform_capabilities import CapabilityActor
from app.services.tenant_schema import DEFAULT_TENANT_ID

HEALTH_TOOL_NAMES = frozenset({"health.status"})


def register_health_tools(runtime: Any) -> None:
    def status(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        return health_status(
            str(actor.tenant_id or DEFAULT_TENANT_ID), project_ids=actor.project_ids,
            verbose=args.get("verbose") is True, store=runtime.store,
        )

    from app.services.assistant_tools import _tool

    _tool(
        runtime, "health.status", "system:read",
        "Is everything working? Read-only state of the health watch: needs_you lists each problem in plain words with its "
        "meaning and what to do, notes lists lines on hold and runs waiting for a person, checks lists what is watched "
        "(tools, rules, AI limits, disk, database, sign-ins, messages, backup). Call it first when something did not happen "
        "or the user asks whether all is well. refs holds the ids to use with the other tools. It repairs nothing.",
        status, {"type": "object", "additionalProperties": False, "properties": {
            "verbose": {"type": "boolean", "default": False, "description": "Also list every watched item of each check."}}},
        read_only=True)


__all__ = ["HEALTH_TOOL_NAMES", "register_health_tools"]
