from __future__ import annotations

import json
import sqlite3
import time

from app.services.line_engine import ProductionLineEngine
from app.services.operator_diagnostics import default_component_registry, status_from_health
from app.services.capability_context import CapabilityInvocationContext
from app.services.integration_drafts import IntegrationDraftService, IntegrationDraftStore
from app.services.operation_trace import OperationTraceService
from app.services.platform_services import PlatformStore


def test_ai_provider_health_uses_provider_configuration_status(monkeypatch) -> None:
    from app.services.platform_services import AIService

    status = {"provider": "codex", "api_key_set": True, "providers": [{"api_key_set": False}]}
    monkeypatch.setattr(AIService, "get_provider_status", lambda self: status)
    health = default_component_registry().get("ai_providers").health_check
    assert health()["status"] == "healthy"
    status["api_key_set"] = False
    assert health()["status"] == "degraded"


def test_added_component_probes_are_scoped_and_disabled_features_are_distinguished(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "0")
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED", "0")
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    ProductionLineEngine(store, tenant_id="tenant-a")
    with store.connection() as connection:
        connection.execute(
            "INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,created_at,updated_at) VALUES('tenant-a','run-a','line','project-a','failed',0,0)"
        )
        connection.execute(
            "INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,created_at,updated_at) VALUES('tenant-a','run-b','line','project-b','failed',0,0)"
        )
        connection.execute(
            "INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,created_at,updated_at) VALUES('tenant-b','run-c','line','project-a','failed',0,0)"
        )

    registry = default_component_registry(store, tenant_id="tenant-a", project_id="project-a")
    added = {
        "source_acquisition", "source_build_workers", "source_runtime_workers",
        "integration_protocol", "package_deployments", "workflow_execution",
    }
    assert all(registry.get(component_id).health_check is not None for component_id in added)
    assert registry.get("source_build_workers").health_check()["status"] == "disabled"
    assert registry.get("source_runtime_workers").health_check()["status"] == "disabled"
    assert registry.get("workflow_execution").health_check()["runs_by_status"] == {"failed": 1}
    assert status_from_health({"status": "disabled"}) == "disabled"
    db.close()


def test_integration_protocol_probe_failures_are_reported_in_project_scope() -> None:
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    with store.connection() as connection:
        IntegrationDraftStore.ensure_schema(connection)
        connection.execute(
            "INSERT INTO integration_drafts(id,tenant_id,project_id,source_kind,source_ref,draft_kind,draft_json) VALUES(?,?,?,?,?,?,?)",
            ("draft-a", "tenant-a", "project-a", "catalogue", "ref", "integration_file", "{}"),
        )
    context = CapabilityInvocationContext.from_actor(
        tenant_id="tenant-a", actor_type="operator", actor_id="test", project_id="project-a",
        entry_point="test",
    )
    traces = OperationTraceService(store, tenant_id="tenant-a")
    traces.start(context, operation="integration_draft.probe", metadata={"draft_id": "draft-a"})
    traces.finish(context.trace_id, tenant_id="tenant-a", status="failed")

    project_registry = default_component_registry(store, tenant_id="tenant-a", project_id="project-a")
    other_project_registry = default_component_registry(store, tenant_id="tenant-a", project_id="project-b")
    assert project_registry.get("integration_protocol").health_check() == {
        "status": "degraded", "draft_count": 1, "successful_probes": 0, "failed_probes": 1,
    }
    assert other_project_registry.get("integration_protocol").health_check() == {
        "status": "unknown", "draft_count": 0, "successful_probes": 0, "failed_probes": 0,
    }
    db.close()


def test_integration_protocol_counts_enabled_drafts_only_when_probe_matches_revision() -> None:
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    draft = {"operations": [{"operation_id": "health", "enabled": True}]}
    with store.connection() as connection:
        IntegrationDraftStore.ensure_schema(connection)
        for draft_id, value, probe_hash in (
            ("enabled-current", draft, IntegrationDraftService._hash(draft)),
            ("enabled-stale", {"operations": []}, IntegrationDraftService._hash(draft)),
        ):
            connection.execute(
                """INSERT INTO integration_drafts
                   (id,tenant_id,project_id,source_kind,source_ref,draft_kind,draft_json,status,
                    probe_result_json,probe_operation_id,probe_draft_hash)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (draft_id, "tenant-a", "project-a", "catalogue", "ref", "integration_file",
                 json.dumps(value), "enabled", '{"status":"passed"}', "health", probe_hash),
            )

    registry = default_component_registry(store, tenant_id="tenant-a", project_id="project-a")
    assert registry.get("integration_protocol").health_check() == {
        "status": "healthy", "draft_count": 2, "successful_probes": 1, "failed_probes": 0,
    }
    db.close()


def _deployments_health(monkeypatch, rows):
    from app.services.integration_deployments import IntegrationDeployments

    monkeypatch.setenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "1")
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    with store.connection() as connection:
        IntegrationDeployments.schema(connection)
        for deployment_id, state, intent in rows:
            connection.execute(
                """INSERT INTO integration_deployments
                   (id,tenant_id,project_id,client_id,installation_id,integration_id,worker_id,
                    intent_json,intent_hash,snapshot_json,state,created_by,created_at,expires_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (deployment_id, "tenant-a", "project-a", "client", "inst", "integ", "worker",
                 intent, "hash", "{}", state, "test", 0, 0),
            )
    registry = default_component_registry(store, tenant_id="tenant-a", project_id="project-a")
    try:
        return registry.get("package_deployments").health_check()
    finally:
        db.close()


def _replaces(deployment_id: str) -> str:
    return json.dumps({"replaces_deployment_id": deployment_id})


def test_deployments_health_ignores_attention_deployment_replaced_by_ready_one(monkeypatch) -> None:
    health = _deployments_health(monkeypatch, [
        ("dep_old", "needs_attention", "{}"),
        ("dep_new", "ready", _replaces("dep_old")),
    ])
    assert health["status"] == "healthy"
    assert health["superseded"] == 1
    assert health["deployments_by_state"] == {"needs_attention": 1, "ready": 1}


def test_deployments_health_counts_unreplaced_attention_deployment(monkeypatch) -> None:
    health = _deployments_health(monkeypatch, [("dep_old", "needs_attention", "{}")])
    assert health["status"] == "degraded"
    assert health.get("superseded", 0) == 0


def test_deployments_health_counts_original_and_failed_replacement(monkeypatch) -> None:
    health = _deployments_health(monkeypatch, [
        ("dep_old", "needs_attention", "{}"),
        ("dep_new", "needs_attention", _replaces("dep_old")),
    ])
    assert health["status"] == "degraded"
    assert health.get("superseded", 0) == 0
    assert health["deployments_by_state"] == {"needs_attention": 2}


def test_deployments_health_survives_invalid_intent_json(monkeypatch) -> None:
    health = _deployments_health(monkeypatch, [
        ("dep_old", "failed", "{}"),
        ("dep_bad", "ready", "not json"),
        ("dep_list", "ready", "[1]"),
        ("dep_empty", "ready", ""),
    ])
    assert health["status"] == "degraded"
    assert health.get("superseded", 0) == 0


# ------------------------------------------------------- degraded means: something is wrong now

HOUR = 3600.0


def _workflow_health(runs, monkeypatch=None, hours: str = ""):
    """``runs``: (line, status, hours ago, archived)."""
    if hours:
        monkeypatch.setenv("LYNEWRIGHT_HEALTH_FAILURE_WINDOW_HOURS", hours)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    ProductionLineEngine(store, tenant_id="tenant-a")
    with store.connection() as connection:
        for number, (line, status, ago, archived) in enumerate(runs):
            when = time.time() - ago * HOUR
            connection.execute(
                "INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,created_at,updated_at,archived_at) "
                "VALUES('tenant-a',?,?,'project-a',?,?,?,?)",
                (f"run-{number}", line, status, when, when, "2027-01-01" if archived else None))
    try:
        return default_component_registry(store, tenant_id="tenant-a", project_id="project-a").get(
            "workflow_execution").health_check()
    finally:
        db.close()


def test_a_failure_that_a_later_run_made_good_is_not_a_problem_now() -> None:
    health = _workflow_health([("a", "failed", 5, False), ("a", "done", 2, False), ("b", "done", 1, False)])
    assert health["status"] == "healthy" and health["failing_lines"] == []
    assert health["runs_by_status"] == {"failed": 1, "done": 2}  # still told as information


def test_a_line_whose_newest_run_failed_is_a_problem_now_also_when_a_retry_was_cancelled_or_is_working() -> None:
    health = _workflow_health([("a", "done", 5, False), ("a", "failed", 2, False), ("a", "cancelled", 1, False),
                               ("a", "running", 0, False), ("b", "done", 1, False)])
    assert health["status"] == "degraded"
    assert [item["line_id"] for item in health["failing_lines"]] == ["a"]


def test_old_and_archived_failures_do_not_keep_the_system_degraded(monkeypatch) -> None:
    assert _workflow_health([("a", "failed", 30, False)])["status"] == "healthy"
    assert _workflow_health([("a", "failed", 1, True)])["status"] == "healthy"
    assert _workflow_health([("a", "failed", 30, False)], monkeypatch, "48")["status"] == "degraded"
    assert _workflow_health([])["status"] == "unknown"


def test_old_probe_and_source_failures_are_information_only() -> None:
    from app.services.source_acquisition_jobs import SourceAcquisitionJobStore

    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    with store.connection() as connection:
        IntegrationDraftStore.ensure_schema(connection)
        SourceAcquisitionJobStore.ensure_schema(connection)
        connection.execute("INSERT INTO runtime_jobs(id,job_type,payload_json,status) VALUES(1,'x','{}','failed')")
        connection.execute(
            "INSERT INTO integration_source_acquisition_jobs(runtime_job_id,tenant_id,project_id,draft_id,input_key,"
            "source_archive_sha256,lockfile_sha256,source_root) VALUES(1,'tenant-a','project-a','d','k','s','l','r')")
    context = CapabilityInvocationContext.from_actor(
        tenant_id="tenant-a", actor_type="operator", actor_id="test", project_id="project-a", entry_point="test")
    traces = OperationTraceService(store, tenant_id="tenant-a")
    traces.start(context, operation="integration_draft.probe", metadata={"draft_id": "d"})
    traces.finish(context.trace_id, tenant_id="tenant-a", status="failed")
    registry = default_component_registry(store, tenant_id="tenant-a", project_id="project-a")
    probes, sources = (registry.get(name).health_check for name in ("integration_protocol", "source_acquisition"))
    assert probes()["status"] == sources()["status"] == "degraded"
    with store.connection() as connection:
        connection.execute("UPDATE runtime_jobs SET updated_at=datetime('now','-2 days')")
        connection.execute("UPDATE platform_operation_traces SET completed_at=datetime('now','-2 days')")
    assert probes()["status"] == "unknown" and probes()["failed_probes"] == 1
    assert sources()["status"] == "healthy" and sources()["jobs_by_status"] == {"failed": 1}
    db.close()
