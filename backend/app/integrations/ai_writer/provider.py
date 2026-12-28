"""Structured AI generation inside Lynewright, with a long time budget.

Same input and output as the workspace-tools ``generate_json`` operation, so a
line stage can switch contracts without changing its templates. It runs in the
API process instead of a package runner, whose manifest caps every call at
150 seconds; long, high-effort generations need more.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from app.services.platform_services import PlatformValidationError


EXECUTION_BUDGET_SECONDS = 300  # default; admins change it in Settings > Limits
MAX_OUTPUT = 6000


class AiWriter:
    operation_schemas = {
        "generate_json": {
            "type": "object",
            "properties": {
                "instructions": {"type": "string", "minLength": 1, "maxLength": 16000},
                "context": {"type": "object"},
                "schema": {"type": "object"},
            },
            "required": ["instructions", "schema"],
            "additionalProperties": False,
            "caller_capability": "ai:use",
            "read_only": False,
            "risk_class": "SAFE_OPERATION",
            "description": "Generate one JSON document that matches the given schema with the configured AI provider. Same input and output as workspace-tools generate_json (document, artifacts[0], items[0]), with a long, admin-adjustable time budget (Settings > Limits, 300 seconds by default) for long or high-effort generations.",
        },
    }

    # Read by the host for providers that implement invoke_with_lifecycle.
    execution_timeout_seconds = EXECUTION_BUDGET_SECONDS
    # Replaces the budget above at call time (app.services.runtime_limits).
    execution_timeout_limit = "ai_writer_budget_seconds"

    def invoke_with_lifecycle(self, callback: Callable[[], Any], *_args: Any, **_kwargs: Any) -> Any:
        return callback()

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        if operation != "generate_json":
            raise PlatformValidationError("Unsupported AI writer operation.")
        instructions = payload.get("instructions")
        schema = payload.get("schema")
        context = payload.get("context", {})
        if not isinstance(instructions, str) or not instructions.strip():
            raise PlatformValidationError("instructions are required.")
        if not isinstance(schema, dict) or not isinstance(context, dict):
            raise PlatformValidationError("schema and context must be objects.")
        value = sdk.ai.generate_json(instructions=instructions, context=context, schema=schema, max_output=MAX_OUTPUT)
        body = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        media = sdk.media.upload_artifact(name="generated-document.json", content_type="application/json", body=body)
        return {
            "document": value,
            "artifacts": [{"artifact_id": media["media_id"], "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}],
            "items": [{"label": "Generated document", "media_id": media["media_id"]}],
        }


__all__ = ["AiWriter"]
