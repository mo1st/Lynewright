"""OpenCode profiles run through the protected runner with the right backend, model and effort."""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.services import ai_provider, codex_provider
from app.services.codex_provider import CodexProviderError

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["a"], "properties": {"a": {"type": "string"}}}


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_bridge(settings: dict[str, Any], path: str, *, payload: dict[str, Any] | None = None, timeout: float = 30.0):
        calls.append({"path": path, "payload": payload, "config": codex_provider._runner_config(settings),
                      "backend": codex_provider._runner_cli_backend(settings)})
        if path == "/v1/codex/structured":
            return {"job_id": "cs_test", "state": "queued"}
        if path.startswith("/v1/codex/structured/"):
            return {"state": "completed", "result": {"a": "ok"}, "model": "openrouter/x"}
        if path == "/v1/opencode/auth":
            return {"providers": [{"id": "openrouter", "kind": "builtin", "base_url": "", "models": []}]}
        raise AssertionError(path)

    def no_quota(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("OpenCode must not reserve account-backed CLI quota")

    monkeypatch.setattr(codex_provider, "_bridge_request", fake_bridge)
    monkeypatch.setattr(codex_provider, "_reserve_usage", no_quota)
    monkeypatch.setenv("LYNEWRIGHT_CODEX_RUNNER_ENABLED", "1")
    from app.services import opencode_cli_provider
    monkeypatch.setattr(opencode_cli_provider, "_bridge_request", fake_bridge)
    return calls


def _profile(effort: str = "") -> dict[str, Any]:
    return {"provider": "opencode", "protocol": "opencode", "model": "openrouter/deepseek/deepseek-chat",
            "reasoning_effort": effort, "cli_api_key": "must-not-travel"}


def test_opencode_job_uses_opencode_backend_model_and_effort(runner):
    text = ai_provider._call_provider(settings=_profile("high"), system_prompt="s", user_prompt="u",
                                      max_tokens=500, json_schema=SCHEMA)
    assert json.loads(str(text)) == {"a": "ok"}
    create = next(call for call in runner if call["path"] == "/v1/codex/structured")
    assert create["backend"] == "opencode"
    assert create["config"]["cli_model"] == "openrouter/deepseek/deepseek-chat"
    assert create["config"]["cli_reasoning_effort"] == "high"
    assert "cli_api_key" not in create["config"]


def test_opencode_without_effort_sends_none(runner):
    ai_provider._call_provider(settings=_profile(), system_prompt="s", user_prompt="u", max_tokens=500, json_schema=SCHEMA)
    create = next(call for call in runner if call["path"] == "/v1/codex/structured")
    assert "cli_reasoning_effort" not in create["config"]


def test_opencode_is_keyless_in_lynewright(runner):
    assert ai_provider.selected_api_key(_profile()) == ""
    assert ai_provider.provider_base_url(_profile()) == "opencode://protected-runner"


def test_opencode_health_reports_missing_provider_key(runner):
    from app.services.opencode_cli_provider import OpenCodeCliProvider
    ok = OpenCodeCliProvider.health(_profile())
    assert ok["ok"] is True and ok["configured_providers"] == ["openrouter"]
    other = dict(_profile(), model="anthropic/claude-sonnet")
    assert OpenCodeCliProvider.health(other)["ok"] is False


def test_opencode_rejects_pictures():
    with pytest.raises(ai_provider.AiProviderError):
        ai_provider.describe_image_json(_profile(), prompt="p", image_bytes=b"x", mime="image/png", json_schema=SCHEMA)


def test_codex_profile_still_reserves_quota_and_uses_codex(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(codex_provider, "_reserve_usage", lambda *a, **k: seen.append(k.get("provider", "")))
    monkeypatch.setattr(codex_provider, "_bridge_request", lambda s, p, **k: (
        {"job_id": "cs_x", "state": "queued"} if p == "/v1/codex/structured" else {"state": "completed", "result": {"a": "ok"}}))
    monkeypatch.setenv("LYNEWRIGHT_CODEX_RUNNER_ENABLED", "1")
    settings = {"provider": "codex", "protocol": "codex", "model": "gpt-6-luna", "codex_runner_enabled": True}
    assert codex_provider._runner_cli_backend(settings) == "codex"
    codex_provider._bridge_generate(settings, system_prompt="s", user_prompt="u", json_schema=SCHEMA)
    assert seen == ["codex"]


def test_antigravity_job_uses_antigravity_backend_without_quota(runner):
    profile = {"provider": "antigravity", "protocol": "antigravity", "model": "gemini-3.8-flash-medium",
               "reasoning_effort": "low", "cli_api_key": "must-not-travel"}
    text = ai_provider._call_provider(settings=profile, system_prompt="s", user_prompt="u", max_tokens=500, json_schema=SCHEMA)
    assert json.loads(str(text)) == {"a": "ok"}
    create = next(call for call in runner if call["path"] == "/v1/codex/structured")
    assert create["backend"] == "antigravity"
    assert create["config"]["cli_model"] == "gemini-3.8-flash-medium"
    assert create["config"]["cli_reasoning_effort"] == "low"
    assert "cli_api_key" not in create["config"]
    assert ai_provider.provider_base_url(profile) == "antigravity://protected-runner"
