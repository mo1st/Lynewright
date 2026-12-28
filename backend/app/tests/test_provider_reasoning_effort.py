"""The provider profile's reasoning effort reaches every API protocol in its own form."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.services import ai_provider


def _capture(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any]) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def fake_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        sent.append({"url": url, "json": kwargs.get("json")})
        return httpx.Response(200, json=reply, request=httpx.Request(method, url))

    monkeypatch.setattr(ai_provider, "_request", fake_request)
    return sent


def _settings(provider: str, protocol: str, model: str, effort: str = "") -> dict[str, Any]:
    return {"provider": provider, "protocol": protocol, "model": model, "api_keys": {provider: "test-key"},
            "base_url": "", "reasoning_effort": effort}


def _call(settings: dict[str, Any], **kwargs: Any) -> str:
    return str(ai_provider._call_provider(settings=settings, system_prompt="sys", user_prompt="user",
                                          max_tokens=1000, **kwargs))


OPENAI_CHAT_REPLY = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
RESPONSES_REPLY = {"status": "completed", "output": [{"content": [{"type": "output_text", "text": "{}"}]}]}
ANTHROPIC_REPLY = {"stop_reason": "end_turn", "content": [
    {"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "{\"ok\": 1}"}]}
GEMINI_REPLY = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{}"}]}}]}


def test_openai_chat_sends_reasoning_effort_without_temperature(monkeypatch):
    sent = _capture(monkeypatch, OPENAI_CHAT_REPLY)
    _call(_settings("openai", "openai_chat", "o4-mini", "high"))
    body = sent[0]["json"]
    assert body["reasoning_effort"] == "high"
    assert "temperature" not in body


def test_openai_chat_without_effort_is_unchanged(monkeypatch):
    sent = _capture(monkeypatch, OPENAI_CHAT_REPLY)
    _call(_settings("openai", "openai_chat", "gpt-4.1"))
    body = sent[0]["json"]
    assert "reasoning_effort" not in body
    assert body["temperature"] == ai_provider.ANALYTICAL_TEMPERATURE


def test_openai_responses_maps_max_to_xhigh(monkeypatch):
    sent = _capture(monkeypatch, RESPONSES_REPLY)
    _call(_settings("openai", "openai_responses", "gpt-5", "max"))
    body = sent[0]["json"]
    assert body["reasoning"] == {"effort": "xhigh"}
    assert "temperature" not in body


def test_anthropic_effort_enables_thinking_and_reads_text_block(monkeypatch):
    sent = _capture(monkeypatch, ANTHROPIC_REPLY)
    text = _call(_settings("anthropic", "anthropic_messages", "claude-sonnet", "medium"))
    body = sent[0]["json"]
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 8_192}
    assert body["max_tokens"] == 1000 + 8_192
    assert "temperature" not in body
    assert json.loads(text) == {"ok": 1}


def test_anthropic_without_effort_is_unchanged(monkeypatch):
    sent = _capture(monkeypatch, {"stop_reason": "end_turn", "content": [{"type": "text", "text": "{}"}]})
    _call(_settings("anthropic", "anthropic_messages", "claude-sonnet"))
    body = sent[0]["json"]
    assert "thinking" not in body and body["max_tokens"] == 1000 and "temperature" in body


@pytest.mark.parametrize(("model", "effort", "config"), [
    ("gemini-3-pro", "low", {"thinkingLevel": "low"}),
    ("gemini-3-pro", "xhigh", {"thinkingLevel": "high"}),
    ("gemini-2.5-flash", "medium", {"thinkingBudget": 8_192}),
    ("gemini-2.5-pro", "max", {"thinkingBudget": -1}),
])
def test_gemini_profile_effort(monkeypatch, model, effort, config):
    sent = _capture(monkeypatch, GEMINI_REPLY)
    _call(_settings("gemini", "gemini_generate", model, effort))
    assert sent[0]["json"]["generationConfig"]["thinkingConfig"] == config


def test_gemini_call_level_still_wins(monkeypatch):
    sent = _capture(monkeypatch, GEMINI_REPLY)
    _call(_settings("gemini", "gemini_generate", "gemini-2.5-flash", "high"), thinking_level="low")
    assert sent[0]["json"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 1_024}


def test_unknown_effort_is_ignored(monkeypatch):
    sent = _capture(monkeypatch, OPENAI_CHAT_REPLY)
    _call(_settings("openai", "openai_chat", "gpt-4.1", "turbo"))
    assert "reasoning_effort" not in sent[0]["json"]
