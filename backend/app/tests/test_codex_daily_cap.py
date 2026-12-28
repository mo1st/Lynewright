"""Lynewright's own daily Codex call budget: default, Settings > Limits value, integration override, failure text."""
from __future__ import annotations

import pytest

import app.database as database
from app.services import ai_provider, codex_usage, runtime_limits
from app.services.platform_services import PlatformValidationError
from app.services.run_failure_channel import explain_failure, is_technical_failure


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "cap.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_REDIS_URL", "")
    database.init_db()
    # The publishing integration is not installed here: no override.
    monkeypatch.setattr(codex_usage.IntegrationRuntimeSettingsResolver, "runtime_config", lambda self, _id: {})
    yield


def test_default_codex_text_budget_is_400_and_other_buckets_are_unchanged(db):
    codex = codex_usage.usage_status("codex")
    assert (codex["text_cap"], codex["image_cap"]) == (400, 40)
    assert codex_usage.usage_status("gemini_cli")["text_cap"] == 60
    item = {entry["key"]: entry for entry in runtime_limits.overview()["limits"]}["codex_daily_text_calls"]
    assert (item["default"], item["minimum"], item["maximum"], item["unit"]) == (400, 0, 10000, "calls")
    assert item["configured"] is None and item["effective"] == 400


def test_settings_limit_changes_the_budget_at_call_time(db):
    runtime_limits.update({"codex_daily_text_calls": 2}, actor="admin")
    assert codex_usage.usage_status()["text_cap"] == 2
    codex_usage.reserve_call("text", "a")
    codex_usage.reserve_call("text", "b")
    codex_usage.reserve_call("text", "a")  # the same job submitted twice costs once
    with pytest.raises(codex_usage.CodexUsageLimitError) as caught:
        codex_usage.reserve_call("text", "c")
    assert caught.value.failure_kind == "daily_cap"
    assert str(caught.value).startswith(
        "Lynewright's own daily Codex limit was reached: 2 text calls per UTC day (resets 00:00 UTC).")
    assert "Settings > Limits" in str(caught.value)
    # Raising it again lets the next call through without a restart.
    runtime_limits.update({"codex_daily_text_calls": 3}, actor="admin")
    codex_usage.reserve_call("text", "c")
    assert codex_usage.usage_status()["text_calls"] == 3
    # null restores the code default.
    runtime_limits.update({"codex_daily_text_calls": None}, actor="admin")
    assert codex_usage.usage_status()["text_cap"] == 400


@pytest.mark.parametrize("value", [-1, 10001, "500", True])
def test_out_of_range_budget_is_refused(db, value):
    with pytest.raises(PlatformValidationError):
        runtime_limits.update({"codex_daily_text_calls": value}, actor="admin")


def test_installed_integration_setting_still_takes_precedence(db, monkeypatch):
    runtime_limits.update({"codex_daily_text_calls": 50}, actor="admin")
    monkeypatch.setattr(codex_usage.IntegrationRuntimeSettingsResolver, "runtime_config",
                        lambda self, _id: {"codex_daily_text_calls": 1, "gemini_daily_text_calls": 7})
    assert codex_usage.usage_status("codex")["text_cap"] == 1
    assert codex_usage.usage_status("gemini_cli")["text_cap"] == 7
    codex_usage.reserve_call("text", "only")
    with pytest.raises(codex_usage.CodexUsageLimitError, match="1 text calls per UTC day"):
        codex_usage.reserve_call("text", "second")


def test_gemini_and_image_caps_name_their_own_bucket(db):
    assert codex_usage.daily_cap_message("gemini_cli", "text", 60).startswith(
        "Lynewright's own daily Gemini CLI limit was reached: 60 text calls per UTC day (resets 00:00 UTC).")
    assert "Settings > Limits" not in codex_usage.daily_cap_message("codex", "images", 40)


def test_exhausted_chain_names_each_provider_reason(db, monkeypatch):
    runtime_limits.update({"codex_daily_text_calls": 0}, actor="admin")
    settings = {
        "provider": "codex", "profile_name": "Codex", "codex_enabled": True, "codex_runner_enabled": True,
        "fallback_chain": [{"provider": "mock", "profile_name": "Backup"}],
    }
    with pytest.raises(ai_provider.AiProviderError) as caught:
        ai_provider.generate_ai_json(settings=settings, system_prompt="s", user_prompt="u",
                                     json_schema={"type": "object"})
    message = str(caught.value)
    assert caught.value.context["failure_kind"] == "provider_chain_exhausted"
    assert message.startswith("All configured AI providers failed; deterministic fallback is active. Attempts: "
                              "Codex (daily_cap): Lynewright's own daily Codex limit was reached: 0 text calls per UTC day")
    assert "Backup (not_configured): No API key is configured for Backup." in message
    cause, suggestion = explain_failure(message)
    assert "own daily AI call budget" in cause and "Settings > Limits" in suggestion
    assert not is_technical_failure(message)


def test_exhausted_chain_with_timeouts_is_still_not_retried_automatically():
    message = "All configured AI providers failed; deterministic fallback is active." + ai_provider._attempts_summary([
        {"profile_name": "Codex", "failure_kind": "timeout", "error": "Codex runner timed out after 280 s."},
        {"profile_name": "Gemini", "failure_kind": "provider_error", "error": "x" * 500},
    ])
    assert "Codex (timeout): Codex runner timed out after 280 s." in message
    assert "Gemini (provider_error): " + "x" * 197 + "..." in message
    assert not is_technical_failure(message)
    assert ai_provider._attempts_summary([]) == ""
