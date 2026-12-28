"""Runner-side OpenCode helpers: key storage, config, event parsing, and failed-job retry."""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "account"))
    monkeypatch.setenv("LYNEWRIGHT_CODEX_RUNNER_TOKEN", "t" * 40)
    spec = importlib.util.spec_from_file_location("runner_server", Path(__file__).with_name("server.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["runner_server"] = module
    spec.loader.exec_module(module)
    return module


def test_builtin_key_goes_to_opencode_auth_store_only(server, tmp_path):
    public = server.oc_save_key({"provider": "openrouter", "api_key": "sk-or-123456789"})  # gitleaks:allow
    assert public == {"providers": [{"id": "openrouter", "kind": "builtin", "base_url": "", "models": []}]}
    auth = tmp_path / "opencode" / "data" / "opencode" / "auth.json"
    assert json.loads(auth.read_text()) == {"openrouter": {"type": "api", "key": "sk-or-123456789"}}  # gitleaks:allow
    assert stat.S_IMODE(os.stat(auth).st_mode) == 0o600
    assert "sk-or" not in json.dumps(public)


def test_custom_provider_needs_https_and_models(server):
    with pytest.raises(ValueError):
        server.oc_save_key({"provider": "myhost", "api_key": "k" * 12, "base_url": "http://x.example/v1", "models": ["m"]})
    with pytest.raises(ValueError):
        server.oc_save_key({"provider": "myhost", "api_key": "k" * 12, "base_url": "https://x.example/v1", "models": []})
    server.oc_save_key({"provider": "myhost", "api_key": "k" * 12, "base_url": "https://x.example/v1", "models": ["m1"]})
    env = server.oc_config(server.ROOT, "SYSTEM")
    config = json.loads((server.ROOT / "opencode.json").read_text())
    assert config["provider"]["myhost"]["options"]["apiKey"] == "{env:LW_OC_KEY_MYHOST}"
    assert env["LW_OC_KEY_MYHOST"] == "k" * 12
    assert config["agent"]["lynewright"]["tools"] == {"*": False}
    assert config["agent"]["lynewright"]["prompt"] == "SYSTEM"


def test_remove_key(server):
    server.oc_save_key({"provider": "deepseek", "api_key": "sk-1234567890"})  # gitleaks:allow
    assert server.oc_remove_key({"provider": "deepseek"}) == {"providers": []}


def test_result_parsing_takes_text_and_strips_fences(server, tmp_path):
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"type": "step_start", "part": {}},
        {"type": "text", "part": {"type": "text", "text": "```json\n{\"a\": "}},
        {"type": "text", "part": {"type": "text", "text": "\"ok\"}\n```"}},
        {"type": "step_finish", "part": {"tokens": {"input": 5, "output": 3}}},
    ]))
    value, tokens = server.oc_result(tmp_path)
    assert value == {"a": "ok"} and tokens == {"input": 5, "output": 3}


def test_error_event_becomes_readable_failure(server, tmp_path):
    (tmp_path / "events.jsonl").write_text(json.dumps(
        {"type": "error", "error": {"name": "APIError", "data": {"message": "Invalid API key"}}}))
    with pytest.raises(ValueError, match="Invalid API key"):
        server.oc_result(tmp_path)


def test_model_must_have_a_key(server, tmp_path):
    with pytest.raises(ValueError, match="No key"):
        server.oc_work(tmp_path, {"cli_model": "anthropic/claude", "system_prompt": "s", "user_prompt": "u",
                                  "json_schema": {"type": "object"}}, 30)


def test_antigravity_settings_deny_every_tool(server):
    server.ag_prepare()
    settings = json.loads((server.AG / ".gemini" / "antigravity-cli" / "settings.json").read_text())
    assert settings["toolPermission"] == "strict" and settings["allowNonWorkspaceAccess"] is False
    for rule in ("read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "command(*)", "mcp(*)"):
        assert rule in settings["permissions"]["deny"]


def test_antigravity_result_prefers_structured_output(server, tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "ignored",
                                                       "structured_output": {"a": "ok"}, "usage": {"total_tokens": 9}}))
    assert server.ag_result(tmp_path) == ({"a": "ok"}, {"total_tokens": 9})
    (tmp_path / "result.json").write_text(json.dumps({"status": "SUCCESS", "response": "```json\n{\"a\": 1}\n```"}))
    assert server.ag_result(tmp_path)[0] == {"a": 1}
    (tmp_path / "result.json").write_text(json.dumps({"status": "ERROR", "error": "authentication required"}))
    with pytest.raises(ValueError, match="authentication required"):
        server.ag_result(tmp_path)


def test_antigravity_code_is_validated_and_needs_a_flow(server):
    with pytest.raises(ValueError, match="exactly"):
        server.ag_code({"flow_id": "x", "code": "bad code with spaces"})
    with pytest.raises(ValueError, match="no longer waiting"):
        server.ag_code({"flow_id": "missing", "code": "4/0AbCdEfGh123"})


def test_antigravity_job_needs_sign_in(server, tmp_path):
    with pytest.raises(ValueError, match="Sign in"):
        server.ag_work(tmp_path, {"cli_model": "", "system_prompt": "s", "user_prompt": "u", "json_schema": {}}, 30)
