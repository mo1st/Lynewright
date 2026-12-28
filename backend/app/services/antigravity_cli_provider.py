"""Text provider that runs Google's Antigravity CLI (agy) in the protected runner.

The Google account is signed in from Settings: the runner shows Google's sign-in
link and takes the code the operator pastes back. The sign-in stays on the
runner volume; Lynewright never stores it. Every agent tool is denied by policy.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

from app.services.codex_provider import (
    CodexProviderError,
    _bridge_enabled,
    _bridge_generate,
    _bridge_request,
)


def _settings(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    selected = dict(settings or {})
    selected["provider"] = "antigravity"
    selected["protocol"] = "antigravity"
    selected["codex_runner_cli_backend"] = "antigravity"
    enabled = selected.get("antigravity_runner_enabled")
    if enabled is None:
        enabled = os.getenv("LYNEWRIGHT_ANTIGRAVITY_RUNNER_ENABLED", os.getenv("LYNEWRIGHT_CODEX_RUNNER_ENABLED", ""))
    selected["codex_runner_enabled"] = str(enabled).strip().lower() in {"1", "true", "yes", "on"}
    return selected


def _runner(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    selected = _settings(settings)
    if not _bridge_enabled(selected):
        raise CodexProviderError("The protected Antigravity runner is disabled.", failure_kind="configuration")
    return selected


class AntigravityCliProvider:
    @classmethod
    def is_enabled(cls, settings: dict[str, Any] | None = None) -> bool:
        return _bridge_enabled(_settings(settings))

    @classmethod
    def auth_status(cls, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), "/v1/antigravity/auth", timeout=10)

    @classmethod
    def begin_sign_in(cls, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), "/v1/antigravity/auth/begin", payload={}, timeout=30)

    @classmethod
    def sign_in_state(cls, flow_id: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), f"/v1/antigravity/auth/flow/{flow_id}", timeout=10)

    @classmethod
    def submit_code(cls, flow_id: str, code: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), "/v1/antigravity/auth/code",
                               payload={"flow_id": flow_id, "code": code}, timeout=100)

    @classmethod
    def sign_out(cls, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), "/v1/antigravity/auth/logout", payload={}, timeout=15)

    @classmethod
    def health(cls, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        selected = _runner(settings)
        started = time.monotonic()
        signed_in = bool(cls.auth_status(selected).get("logged_in"))
        return {
            "ok": signed_in,
            "enabled": True,
            "authenticated": signed_in,
            "account_status": "google_account" if signed_in else "signed_out",
            "mode": "antigravity_cli",
            "model": str(selected.get("model") or "Antigravity default")[:160],
            "error": None if signed_in else "Sign in to Antigravity in Settings.",
            "latency_ms": round((time.monotonic() - started) * 1000),
        }

    @classmethod
    def list_models(cls, settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        value = _bridge_request(_runner(settings), "/v1/antigravity/models", timeout=70)
        rows = value.get("models") if isinstance(value, dict) else None
        return [row for row in rows or [] if isinstance(row, dict) and row.get("id")]

    @classmethod
    def generate_structured(
        cls, *, settings: dict[str, Any], system_prompt: str, user_prompt: str,
        json_schema: dict[str, Any] | None, max_tokens: int, reasoning: str | None = None, cwd: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        selected = _runner(settings)
        content, usage = _bridge_generate(selected, system_prompt=system_prompt, user_prompt=user_prompt,
                                          json_schema=json_schema)
        _validate(content, json_schema)
        return content, usage


def _validate(content: str, schema: dict[str, Any] | None) -> None:
    if not isinstance(schema, dict):
        raise CodexProviderError("Antigravity structured output requires a JSON schema.", failure_kind="invalid_request")
    try:
        result = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise CodexProviderError("Antigravity returned invalid JSON.", failure_kind="invalid_output") from exc
    from jsonschema import Draft202012Validator

    errors = list(Draft202012Validator(schema).iter_errors(result))
    if errors:
        raise CodexProviderError(
            "Antigravity returned JSON that does not match the requested schema.", failure_kind="invalid_output",
            validation_errors=[{"path": ".".join(str(p) for p in e.path) or "(root)", "message": e.message[:160]} for e in errors[:5]],
        )
