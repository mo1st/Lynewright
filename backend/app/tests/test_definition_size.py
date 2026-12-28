"""Line definitions have 160 KiB of headroom; unrelated engine bounds stay fixed."""
from __future__ import annotations

import json
import sqlite3

import pytest

from app.mcp_server import _validate_tool_input_size
from app.services import line_engine
from app.services.automation_plans import (
    _MAX_PREFLIGHT_RECEIPT_CHARS, issue_preflight_receipt, preflight_definition,
)
from app.services.line_engine import (
    _MAX_DEFINITION_BYTES, _MAX_JSON_BYTES, _encode, ProductionLineStore, validate_definition,
)
from app.services.platform_services import PlatformStore, PlatformValidationError
from app.services.tool_models import MAX_AUTOMATION_PROPOSAL_INPUT_BYTES, MAX_TOOL_INPUT_BYTES

OPERATIONS = {
    ("example.generic", "process"): {
        "schema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    },
}


def _size(value: dict) -> int:
    # The engine's own encoding (line_engine._encode), measured without applying a bound.
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def _definition(total_bytes: int) -> dict:
    definition = {"stages": [{
        "id": "work", "kind": "operation", "contract": "example.generic", "operation": "process",
        "args_template": {"value": ""},
    }]}
    overhead = _size(definition)
    definition["stages"][0]["args_template"]["value"] = "x" * (total_bytes - overhead)
    assert _size(definition) == total_bytes
    return definition


def _notify_definition(total_bytes: int, character: str = "x") -> dict:
    definition = {"stages": [{"id": "notice", "kind": "notify", "message_template": ""}]}
    remaining = total_bytes - _size(definition)
    char_bytes = len(character.encode("utf-8"))
    count, remainder = divmod(remaining, char_bytes)
    definition["stages"][0]["message_template"] = character * count + "x" * remainder
    assert _size(definition) == total_bytes
    return definition


def test_bounds_are_what_the_plan_says() -> None:
    assert _MAX_DEFINITION_BYTES == 160 * 1024
    assert _MAX_JSON_BYTES == 64 * 1024
    assert MAX_TOOL_INPUT_BYTES == 64 * 1024


def test_definition_at_150_kib_and_the_160_kib_limit_is_accepted() -> None:
    normalized = validate_definition(_definition(150 * 1024), operation_directory=OPERATIONS)
    assert normalized["stages"][0]["id"] == "work"
    validate_definition(_definition(_MAX_DEFINITION_BYTES), operation_directory=OPERATIONS)


def test_definition_at_161_kib_is_refused() -> None:
    with pytest.raises(PlatformValidationError, match="Line definition exceeds the 160 KiB limit"):
        validate_definition(_definition(161 * 1024), operation_directory=OPERATIONS)


def test_line_store_create_and_update_enforce_the_160_kib_boundary() -> None:
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    store = ProductionLineStore(PlatformStore(lambda: connection), tenant_id="definition-size")
    try:
        created = store.put_line(
            "large", name="Large", project_id="p", definition=_notify_definition(150 * 1024),
            enabled=False, actor_id="test", operation_directory=OPERATIONS,
        )
        assert _size(created["definition"]) == 150 * 1024
        with pytest.raises(PlatformValidationError, match="Line definition exceeds the 160 KiB limit"):
            store.put_line(
                "too-large", name="Too large", project_id="p", definition=_notify_definition(161 * 1024),
                enabled=False, actor_id="test", operation_directory=OPERATIONS,
            )

        updated = store.put_line(
            "large", name="Large", project_id="p", definition=_notify_definition(150 * 1024),
            enabled=False, actor_id="test", operation_directory=OPERATIONS,
        )
        assert updated["version"] == 2
        with pytest.raises(PlatformValidationError, match="Line definition exceeds the 160 KiB limit"):
            store.put_line(
                "large", name="Large", project_id="p", definition=_notify_definition(161 * 1024),
                enabled=False, actor_id="test", operation_directory=OPERATIONS,
            )
        assert store.get_line("large")["version"] == 2
    finally:
        connection.close()


def test_automation_preflight_accepts_150_kib_and_blocks_161_kib() -> None:
    accepted = preflight_definition(
        _notify_definition(150 * 1024), constraints={}, operation_directory=OPERATIONS,
        operation_actor=None, project_id="p",
    )
    assert accepted["status"] == "valid_definition"

    refused = preflight_definition(
        _notify_definition(161 * 1024), constraints={}, operation_directory=OPERATIONS,
        operation_actor=None, project_id="p",
    )
    assert refused["status"] == "blocked"
    assert "Line definition exceeds the 160 KiB limit" in refused["issues"][0]["message"]


def test_other_engine_values_keep_the_64_kib_bound() -> None:
    value = {"value": "x" * (64 * 1024)}
    for label in ("Stage output", "Event detail", "Stage operation arguments", "Run variables"):
        with pytest.raises(PlatformValidationError, match="exceeds the 64 KiB limit"):
            _encode(value, label)


def test_run_context_still_uses_its_own_setting(monkeypatch) -> None:
    monkeypatch.setattr(line_engine, "_run_context_limit", lambda: 1024)
    with pytest.raises(PlatformValidationError, match="Run context exceeds the 1 KiB limit"):
        _encode({"value": "x" * 2048}, "Run context")


def test_mcp_preflight_accepts_a_large_definition_other_tools_do_not() -> None:
    arguments = {"project_id": "p", "objective": "o", "line_name": "n", "definition": _notify_definition(150 * 1024)}
    _validate_tool_input_size("automation.preflight", arguments)
    for name in ("automation.plan", "runs.list", "reviews.decide"):
        with pytest.raises(PlatformValidationError, match=f"bounded input size limit of {MAX_TOOL_INPUT_BYTES:,} bytes"):
            _validate_tool_input_size(name, arguments)


def test_mcp_preflight_input_is_still_bounded() -> None:
    assert MAX_AUTOMATION_PROPOSAL_INPUT_BYTES == 3 * _MAX_DEFINITION_BYTES + 16 * 1024
    arguments = {"definition": {"value": "x" * MAX_AUTOMATION_PROPOSAL_INPUT_BYTES}}
    with pytest.raises(PlatformValidationError, match=f"bounded input size limit of {MAX_AUTOMATION_PROPOSAL_INPUT_BYTES:,} bytes"):
        _validate_tool_input_size("automation.preflight", arguments)


def test_mcp_preflight_allows_escaped_arabic_definition_at_the_engine_bound() -> None:
    # MCP measures ASCII-escaped JSON (\\uXXXX = 6 bytes for a 2-byte UTF-8 Arabic letter).
    arguments = {"definition": _notify_definition(_MAX_DEFINITION_BYTES, character="ع")}
    assert len(json.dumps(arguments, ensure_ascii=True).encode()) > MAX_TOOL_INPUT_BYTES
    _validate_tool_input_size("automation.preflight", arguments)


def test_largest_definition_still_fits_the_sealed_preflight_receipt(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_SECRET_KEY", "EXAMPLESECRET_" + "K" * 24)
    proposal = {
        "project_id": "p" * 160, "objective": "o" * 2_000, "line_name": "n" * 200,
        "definition": _notify_definition(_MAX_DEFINITION_BYTES), "constraints": {},
    }
    receipt = issue_preflight_receipt(proposal, tenant_id="t", client_id="c")
    assert len(receipt) <= _MAX_PREFLIGHT_RECEIPT_CHARS
    assert len(receipt) > 150_000
