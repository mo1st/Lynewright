"""HTTP routes the dashboard uses to manage scheduled line automations."""
from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import operator as operator_router
from app.services import operator_automation as oa
from app.services.platform_services import PlatformNotFoundError, PlatformStore


class _Lines:
    def __init__(self, *_a, **_k):
        pass

    def get_line(self, line_id):
        if line_id == "missing":
            raise PlatformNotFoundError("Production line not found.")
        return {"enabled": line_id != "off"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    path = tmp_path / "automations.sqlite"

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    monkeypatch.setattr("app.services.line_engine.ProductionLineStore", _Lines)
    monkeypatch.setattr(
        operator_router, "_automation_service",
        lambda tenant_id: oa.OperatorAutomationService(store, tenant_id=tenant_id, metric_resolvers={}),
    )
    app = FastAPI()
    app.include_router(operator_router.router)
    context = {"tenant_id": "tenant_a"}
    app.dependency_overrides[operator_router._READ] = lambda: context
    app.dependency_overrides[operator_router._WRITE] = lambda: context
    return TestClient(app)


def _body(**overrides):
    body = {
        "name": "Daily main line",
        "trigger_type": "schedule",
        "trigger_config": {"kind": "daily", "time": "06:00", "timezone": "America/New_York"},
        "action": {"line_id": "line_1", "payload": {"topic_key": "daily-{{due_date}}", "at": "{{due_at}}"}},
        "enabled": True,
    }
    body.update(overrides)
    return body


def test_create_list_get_and_next_due(client):
    created = client.post("/api/operator/automations", json=_body())
    assert created.status_code == 201, created.text
    automation = created.json()
    assert automation["action"] == {"line_id": "line_1", "payload": {"topic_key": "daily-{{due_date}}", "at": "{{due_at}}"}}
    assert automation["next_due_at_epoch"] > 0
    listed = client.get("/api/operator/automations").json()["automations"]
    assert [item["id"] for item in listed] == [automation["id"]]
    assert client.get(f"/api/operator/automations/{automation['id']}").json()["name"] == "Daily main line"


@pytest.mark.parametrize("override, fragment", [
    ({"action": {"line_id": "line_1", "payload": {"k": "{{due_day}}"}}}, "due_day"),
    ({"action": {"line_id": "off", "payload": {}}}, "disabled"),
    ({"trigger_config": {"kind": "daily", "time": "06:00", "timezone": "Mars/Base"}}, ""),
    ({"objective_template": "also an objective"}, "exactly one"),
])
def test_create_rejects_invalid_input(client, override, fragment):
    response = client.post("/api/operator/automations", json=_body(**override))
    assert response.status_code == 400
    assert fragment in response.json()["detail"]


def test_create_for_unknown_line_is_not_found(client):
    response = client.post("/api/operator/automations", json=_body(action={"line_id": "missing", "payload": {}}))
    assert response.status_code == 404


def test_edit_disable_weekly_and_delete(client):
    automation_id = client.post("/api/operator/automations", json=_body()).json()["id"]
    patched = client.patch(f"/api/operator/automations/{automation_id}", json={
        "enabled": False,
        "trigger_config": {"kind": "weekly", "days": ["mon", "fri"], "time": "07:30", "timezone": "America/New_York"},
        "action": {"line_id": "line_1", "payload": {"topic_key": "weekly-{{triggered_at}}"}},
    })
    assert patched.status_code == 200, patched.text
    value = patched.json()
    assert value["enabled"] is False
    assert value["trigger_config"]["kind"] == "weekly"
    assert value["action"]["payload"] == {"topic_key": "weekly-{{triggered_at}}"}

    assert client.get(f"/api/operator/automations/{automation_id}/firings").json() == {"firings": []}

    assert client.delete(f"/api/operator/automations/{automation_id}").status_code == 204
    assert client.get(f"/api/operator/automations/{automation_id}").status_code == 404
    assert client.get(f"/api/operator/automations/{automation_id}/firings").status_code == 404
    assert client.delete(f"/api/operator/automations/{automation_id}").status_code == 404


def test_firings_are_listed_newest_first(client):
    automation_id = client.post("/api/operator/automations", json=_body()).json()["id"]
    service = operator_router._automation_service("tenant_a")
    automation = service.get(automation_id)
    service._record_firing(automation, "schedule:1", "dispatched", reason="", request_id="lrun_1")
    firings = client.get(f"/api/operator/automations/{automation_id}/firings?limit=5").json()["firings"]
    assert [(f["trigger_identity"], f["status"], f["request_id"]) for f in firings] == [("schedule:1", "dispatched", "lrun_1")]


def test_automations_are_tenant_scoped(client):
    automation_id = client.post("/api/operator/automations", json=_body()).json()["id"]
    client.app.dependency_overrides[operator_router._READ] = lambda: {"tenant_id": "tenant_b"}
    assert client.get(f"/api/operator/automations/{automation_id}").status_code == 404
    assert client.get("/api/operator/automations").json() == {"automations": []}


def test_guard_round_trip_and_removal(client):
    guard = {"decide": {"line_id": "line_2", "path": "stages.check.output.go"}}
    created = client.post("/api/operator/automations", json=_body(guard=guard))
    assert created.status_code == 201, created.text
    saved = created.json()["guard"]["decide"]
    assert saved["line_id"] == "line_2" and saved["op"] == "eq" and saved["value"] is True and saved["timeout_seconds"] == 900
    automation_id = created.json()["id"]
    renamed = client.patch(f"/api/operator/automations/{automation_id}", json={"name": "Renamed"})
    assert renamed.json()["guard"]["decide"]["line_id"] == "line_2"          # untouched when not sent
    cleared = client.patch(f"/api/operator/automations/{automation_id}", json={"guard": None})
    assert cleared.status_code == 200 and cleared.json()["guard"] is None
    bad = client.post("/api/operator/automations", json=_body(guard={"decide": {"line_id": "line_2", "path": "nope"}}))
    assert bad.status_code in {400, 422} and "guard.decide.path" in bad.text
    off = client.post("/api/operator/automations", json=_body(guard={"decide": {"line_id": "off", "path": "status"}}))
    assert off.status_code in {400, 422} and "decider line is disabled" in off.text


def test_metrics_and_firing_summaries(client):
    assert client.get("/api/operator/automations/metrics").json() == {"metrics": []}       # this fixture has no resolvers
    created = client.post("/api/operator/automations", json=_body()).json()
    service = operator_router._automation_service("tenant_a")
    automation = service.get(created["id"])
    assert service._reserve_firing(automation, "schedule:1")
    service._mark_firing(automation, "schedule:1", oa.FIRING_SKIPPED_GUARD, reason="guard_not_met: runs.active_count is 2, wanted eq 0")
    [firing] = client.get(f"/api/operator/automations/{created['id']}/firings").json()["firings"]
    assert firing["summary"] == "Not started: the guard conditions did not hold (runs.active_count is 2, wanted eq 0)."
    assert firing["detail"] == {}
