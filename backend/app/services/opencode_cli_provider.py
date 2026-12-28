"""Text provider that runs OpenCode CLI in the protected runner with operator API keys.

Keys never live in Lynewright's database: the dashboard hands each one to the
runner, which stores it on its private volume and only reports which providers
are configured.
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

OPENCODE_BUILTIN_PROVIDERS = (
    "opencode", "openrouter", "deepseek", "anthropic", "openai", "google", "groq", "mistral", "xai",
)


def _settings(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    selected = dict(settings or {})
    selected["provider"] = "opencode"
    selected["protocol"] = "opencode"
    selected["codex_runner_cli_backend"] = "opencode"
    enabled = selected.get("opencode_runner_enabled")
    if enabled is None:
        enabled = os.getenv("LYNEWRIGHT_OPENCODE_RUNNER_ENABLED", os.getenv("LYNEWRIGHT_CODEX_RUNNER_ENABLED", ""))
    selected["codex_runner_enabled"] = str(enabled).strip().lower() in {"1", "true", "yes", "on"}
    return selected


def _runner(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    selected = _settings(settings)
    if not _bridge_enabled(selected):
        raise CodexProviderError("The protected OpenCode runner is disabled.", failure_kind="configuration")
    return selected


class OpenCodeCliProvider:
    """Structured JSON through `opencode run`; tools are disabled inside the runner."""

    @classmethod
    def is_enabled(cls, settings: dict[str, Any] | None = None) -> bool:
        return _bridge_enabled(_settings(settings))

    @classmethod
    def providers(cls, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), "/v1/opencode/auth", timeout=10)

    @classmethod
    def save_key(cls, *, provider: str, api_key: str, base_url: str = "", models: list[str] | None = None,
                 settings: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"provider": provider, "api_key": api_key}
        if base_url:
            payload.update(base_url=base_url, models=list(models or []))
        return _bridge_request(_runner(settings), "/v1/opencode/keys", payload=payload, timeout=15)

    @classmethod
    def remove_key(cls, provider: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        return _bridge_request(_runner(settings), "/v1/opencode/keys/remove", payload={"provider": provider}, timeout=15)

    @classmethod
    def health(cls, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        selected = _runner(settings)
        started = time.monotonic()
        configured = [row.get("id") for row in (cls.providers(selected).get("providers") or []) if isinstance(row, dict)]
        model = str(selected.get("model") or "")
        ok = bool(configured) and "/" in model and model.split("/", 1)[0] in configured
        return {
            "ok": ok,
            "enabled": True,
            "authenticated": bool(configured),
            "account_status": "api_keys" if configured else "no_keys",
            "configured_providers": configured,
            "mode": "opencode_cli",
            "model": model[:160],
            "error": None if ok else (
                "Add an OpenCode provider key in Settings." if not configured
                else "Choose a model from a provider that has a key (provider/model)."
            ),
            "latency_ms": round((time.monotonic() - started) * 1000),
        }

    @classmethod
    def list_models(cls, settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        value = _bridge_request(_runner(settings), "/v1/opencode/models", timeout=70)
        rows = value.get("models") if isinstance(value, dict) else None
        return [row for row in rows or [] if isinstance(row, dict) and row.get("id")]

    @classmethod
    def generate_structured(
        cls,
        *,
        settings: dict[str, Any],
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any] | None,
        max_tokens: int,
        reasoning: str | None = None,
        cwd: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        selected = _runner(settings)
        content, usage = _bridge_generate(
            selected, system_prompt=system_prompt, user_prompt=user_prompt, json_schema=json_schema,
        )
        _validate_schema_output(content, json_schema)
        return content, usage


def _validate_schema_output(content: str, schema: dict[str, Any] | None) -> None:
    if not isinstance(schema, dict):
        raise CodexProviderError("OpenCode structured output requires a JSON schema.", failure_kind="invalid_request")
    try:
        result = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise CodexProviderError("OpenCode returned invalid JSON.", failure_kind="invalid_output") from exc
    from jsonschema import Draft202012Validator

    errors = sorted(Draft202012Validator(schema).iter_errors(result), key=lambda item: tuple(str(p) for p in item.path))
    if errors:
        details = [{"path": ".".join(str(p) for p in item.path) or "(root)", "message": item.message[:160]} for item in errors[:5]]
        raise CodexProviderError(
            "OpenCode returned JSON that does not match the requested schema.",
            failure_kind="invalid_output", validation_errors=details,
        )
