"""Admin-editable time limits: defaults, validation, call-time reads and admin-only API."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.database as database
from app.integrations.ai_writer.provider import AiWriter
from app.integrations.asset_search import provider as asset_provider
from app.routers.settings import router
from app.services import codex_provider, runtime_limits
from app.services.integration_contributions import _direct_timeout
from app.services.integration_execution import MAX_EXECUTION_SECONDS, IntegrationExecutionRunner
from app.services.platform_services import PlatformValidationError


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "limits.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_REDIS_URL", "")
    monkeypatch.delenv("LYNEWRIGHT_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_CODEX_STRUCTURED_TIMEOUT_SECONDS", raising=False)
    database.init_db()
    yield


def by_key(view):
    return {item["key"]: item for item in view["limits"]}


def test_defaults_apply_when_nothing_is_stored(db):
    view = by_key(runtime_limits.overview())
    assert view["ai_writer_budget_seconds"]["effective"] == 300
    assert view["ai_writer_budget_seconds"]["maximum"] == 1200
    assert view["codex_job_timeout_seconds"]["effective"] == 180
    assert view["asset_search_budget_seconds"]["effective"] == 150
    assert {item["key"] for item in runtime_limits.overview()["read_only"]} == {
        "workspace_tools_generate_json_seconds", "stage_output_bytes"}
    assert view["run_context_bytes"]["effective"] == 512 * 1024
    assert view["stage_stall_alert_minutes"]["effective"] == 15


def test_automation_payload_size_is_editable_from_16_kib_between_4_and_32_kib(db):
    item = by_key(runtime_limits.overview())["automation_payload_bytes"]
    assert (item["default"], item["minimum"], item["maximum"], item["unit"]) == (16384, 4096, 32768, "bytes")
    assert item["effective"] == 16384 and item["configured"] is None
    runtime_limits.update({"automation_payload_bytes": 24 * 1024}, actor="admin")
    assert runtime_limits.get_limit("automation_payload_bytes") == 24 * 1024


def test_run_context_size_is_editable(db):
    runtime_limits.update({"run_context_bytes": 1024 * 1024}, actor="admin")
    assert runtime_limits.get_limit("run_context_bytes") == 1024 * 1024


def test_env_value_is_the_cli_default(db, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_CODEX_STRUCTURED_TIMEOUT_SECONDS", "280")
    assert runtime_limits.get_limit("codex_job_timeout_seconds") == 280
    assert codex_provider._codex_job_default() == 280


def test_update_is_read_at_call_time_and_null_restores_default(db):
    runtime_limits.update({"ai_writer_budget_seconds": 900, "codex_job_timeout_seconds": 600}, actor="admin")
    assert runtime_limits.get_limit("ai_writer_budget_seconds") == 900
    assert codex_provider._codex_job_default() == 600
    view = runtime_limits.update({"codex_job_timeout_seconds": None}, actor="admin")
    assert by_key(view)["codex_job_timeout_seconds"]["configured"] is None
    assert runtime_limits.get_limit("codex_job_timeout_seconds") == 180
    assert view["updated_by"] == "admin"


@pytest.mark.parametrize("values, message", [
    ({"ai_writer_budget_seconds": 1201}, "between 60 and 1200"),
    ({"ai_writer_budget_seconds": 10}, "between 60 and 1200"),
    ({"ai_writer_budget_seconds": "600"}, "whole number"),
    ({"ai_writer_budget_seconds": True}, "whole number"),
    ({"codex_job_timeout_seconds": 290}, "below the AI writer step time"),
    ({"stage_output_bytes": 131072}, "read-only"),
    ({"run_context_bytes": 32768}, "between 65536 and 4194304"),
    ({"automation_payload_bytes": 2048}, "between 4096 and 32768"),
    ({"automation_payload_bytes": 65536}, "between 4096 and 32768"),
    ({}, "at least one"),
])
def test_invalid_updates_are_refused(db, values, message):
    with pytest.raises(PlatformValidationError, match=message):
        runtime_limits.update(values, actor="admin")
    assert runtime_limits.get_limit("ai_writer_budget_seconds") == 300


def test_lowering_ai_writer_below_cli_job_is_refused(db):
    runtime_limits.update({"ai_writer_budget_seconds": 900, "codex_job_timeout_seconds": 800}, actor="admin")
    with pytest.raises(PlatformValidationError, match="below the AI writer"):
        runtime_limits.update({"ai_writer_budget_seconds": 600}, actor="admin")


def test_env_default_above_budget_is_clamped_below_it(db, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_CODEX_STRUCTURED_TIMEOUT_SECONDS", "900")
    assert runtime_limits.get_limit("codex_job_timeout_seconds") == 280


def test_broken_row_falls_back_to_defaults(db):
    with database.get_connection() as conn:
        runtime_limits._schema(conn)
        conn.execute("INSERT INTO runtime_limits VALUES(1,'not json',0,'x')")
    assert runtime_limits.get_limit("ai_writer_budget_seconds") == 300


def test_direct_contribution_uses_the_editable_budget(db):
    contribution = SimpleNamespace(metadata={"execution_timeout_seconds": 300,
                                             "execution_timeout_limit": AiWriter.execution_timeout_limit})
    assert _direct_timeout(contribution) == 300
    runtime_limits.update({"ai_writer_budget_seconds": 720}, actor="admin")
    assert _direct_timeout(contribution) == 720
    assert _direct_timeout(SimpleNamespace(metadata={"execution_timeout_seconds": 45})) == 45
    assert _direct_timeout(SimpleNamespace(metadata={"execution_timeout_seconds": 45, "execution_timeout_limit": "nope"})) == 45


def test_execution_runner_accepts_editable_budgets_up_to_the_maximum():
    runner = IntegrationExecutionRunner()
    assert MAX_EXECUTION_SECONDS == max(field.maximum for field in runtime_limits.FIELDS if field.unit == "seconds")
    assert runner.run("probe", lambda: "ok", timeout_seconds=900) == "ok"
    with pytest.raises(PlatformValidationError):
        runner.run("probe", lambda: "ok", timeout_seconds=MAX_EXECUTION_SECONDS + 1)


def test_asset_search_time_follows_its_budget(db):
    assert asset_provider._search_seconds() == asset_provider.TIME_BUDGET_SECONDS
    runtime_limits.update({"asset_search_budget_seconds": 300}, actor="admin")
    assert asset_provider._search_seconds() == 265


@pytest.fixture
def client(db):
    admin = database.create_user("admin@example.test", "admin-password-current", "admin")
    viewer = database.create_user("viewer@example.test", "viewer-password-current", "viewer")
    application = FastAPI()
    application.include_router(router)
    with TestClient(application) as test_client:
        yield test_client, database.create_session(admin["id"]), database.create_session(viewer["id"])


def test_api_is_admin_only(client):
    test_client, admin, viewer = client
    assert test_client.get("/api/settings/runtime-limits", headers={"Authorization": f"Bearer {viewer}"}).status_code == 403
    assert test_client.put("/api/settings/runtime-limits", headers={"Authorization": f"Bearer {viewer}"},
                           json={"limits": {"ai_writer_budget_seconds": 900}}).status_code == 403
    assert runtime_limits.get_limit("ai_writer_budget_seconds") == 300
    ok = test_client.put("/api/settings/runtime-limits", headers={"Authorization": f"Bearer {admin}"},
                         json={"limits": {"ai_writer_budget_seconds": 900}})
    assert ok.status_code == 200
    assert by_key(ok.json())["ai_writer_budget_seconds"]["effective"] == 900
    bad = test_client.put("/api/settings/runtime-limits", headers={"Authorization": f"Bearer {admin}"},
                          json={"limits": {"ai_writer_budget_seconds": 5000}})
    assert bad.status_code == 400
