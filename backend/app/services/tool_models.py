"""Transport-neutral data model for the Lynewright Tool Runtime.

This module owns the vocabulary every tool caller shares — external MCP
agents, the internal Operator, and future transports. It deliberately has no
imports from ``mcp_server`` or any transport so both directions stay clean:

    MCP transport ─┐
                   ├─ CoreToolRuntime ─ platform services
    Operator ──────┘
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MAX_TOOL_INPUT_BYTES = 64 * 1024
# automation.preflight carries a whole line definition. The engine bounds the definition at
# 160 KiB of UTF-8; MCP measures ASCII-escaped JSON, where non-ASCII text can grow up to 3x
# (a 2-byte non-Latin letter becomes a 6-byte unicode escape), plus room for the other proposal fields.
MAX_AUTOMATION_PROPOSAL_INPUT_BYTES = 3 * 160 * 1024 + 16 * 1024


def automation_proposal_input_limit(definition_limit: int) -> int:
    """The same bound for a line definition size raised in Settings > Limits."""
    return max(MAX_AUTOMATION_PROPOSAL_INPUT_BYTES, 3 * int(definition_limit) + 16 * 1024)


MAX_SOURCE_PATCH_BYTES = 1_000_000
# A JSON escape can use six wire bytes for one source byte; reserve room for metadata.
MAX_MCP_REQUEST_BODY_BYTES = 6 * MAX_SOURCE_PATCH_BYTES + MAX_TOOL_INPUT_BYTES

# Shared risk classes used across the platform. The runtime records
# them as metadata; enforcement beyond capability checks belongs to the policy
# engine, which may tighten these values without a schema change.
RISK_CLASSES = frozenset({
    "READ_ONLY",
    "SAFE_OPERATION",
    "BOUNDED_CONFIG",
    "PUBLICATION",
    "MONEY_MOVING",
    "DESTRUCTIVE",
    "SECURITY_SENSITIVE",
})

# Conservative default for tools whose semantics the runtime cannot know
# (integration contributions): capability-checked, reversible-by-contract.
DEFAULT_RISK_CLASS = "SAFE_OPERATION"


@dataclass(frozen=True, slots=True)
class CoreToolDefinition:
    """One callable Lynewright tool with the metadata an agent needs.

    ``handler`` receives ``(actor, arguments)`` and returns any JSON-safe
    value. Everything except name/capability/handler is advisory metadata that
    transports may project (MCP annotations) or agents may use for planning.
    """

    name: str
    capability: str
    handler: Callable[[Any, dict[str, Any]], Any]
    description: str = ""
    read_only: bool = False
    destructive: bool = False
    risk_class: str = DEFAULT_RISK_CLASS
    input_schema: dict[str, Any] | None = None
    # Provider-neutral result contract.  These fields are optional so older
    # integrations remain callable, while new integrations can participate in
    # deterministic routing and typed bindings without a provider-specific
    # adapter.
    output_schema: dict[str, Any] | None = None
    input_semantics: dict[str, Any] | None = None
    output_semantics: dict[str, Any] | None = None
    completion_contract: dict[str, Any] | None = None
    artifact_contract: dict[str, Any] | None = None
    contract_status: str = "declared"
    source: str = "core"  # "core" | "integration"
    # Whether a successful transport response may explicitly declare that the
    # requested remote operation reached a terminal failure state.  This is
    # metadata, not a provider-specific rule; command tools such as cancel
    # can opt out because ``status=cancelled`` is their successful result.
    reports_terminal_state: bool = True

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("Tool definition requires a name.")
        if not self.capability:
            raise ValueError(f"Tool {self.name} requires a capability.")
        if self.risk_class not in RISK_CLASSES:
            raise ValueError(f"Tool {self.name} has unknown risk class {self.risk_class}.")
        if self.read_only and self.destructive:
            raise ValueError(f"Tool {self.name} cannot be both read-only and destructive.")
        if not callable(self.handler):
            raise ValueError(f"Tool {self.name} handler must be callable.")
        if self.contract_status not in {"declared", "verified", "deprecated"}:
            raise ValueError(f"Tool {self.name} has unknown contract status {self.contract_status}.")

    def metadata(self) -> dict[str, Any]:
        """Structured metadata safe to expose to any agent."""
        return {
            "name": self.name,
            "description": self.description,
            "capability": self.capability,
            "read_only": self.read_only,
            "destructive": self.destructive,
            "risk_class": self.risk_class,
            "input_schema": dict(self.input_schema) if self.input_schema else None,
            "output_schema": dict(self.output_schema) if self.output_schema else None,
            "input_semantics": dict(self.input_semantics) if self.input_semantics else None,
            "output_semantics": dict(self.output_semantics) if self.output_semantics else None,
            "completion_contract": dict(self.completion_contract) if self.completion_contract else None,
            "artifact_contract": dict(self.artifact_contract) if self.artifact_contract else None,
            "contract_status": self.contract_status,
            "source": self.source,
            "reports_terminal_state": self.reports_terminal_state,
        }


class ToolReply(str):
    """A text answer that may carry pictures, each as (image format, bytes).

    It is ordinary text for every transport; one that can show pictures sends them after the text.
    """

    pictures: tuple[tuple[str, bytes], ...]

    def __new__(cls, text: str, pictures: Any = ()) -> ToolReply:
        reply = super().__new__(cls, text)
        reply.pictures = tuple(pictures)
        return reply


# Backwards-compatible name for code that predated the runtime extraction.
MCPToolDefinition = CoreToolDefinition
