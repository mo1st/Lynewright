"""The default project an administrator chooses, and how replies name it."""
from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.database as database
from app.routers import tenants as tenants_router
from app.services import tenancy
from app.services.assistant_tools import _project
from app.services.core_tools import CoreToolRuntime
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformNotFoundError, PlatformStore, ProjectService
from app.services.tenant_schema import DEFAULT_PROJECT_ID, DEFAULT_TENANT_ID, init_tenant_schema
from app.services.tool_models import CoreToolDefinition


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "projects.sqlite3"))
    monkeypatch.delenv("LYNEWRIGHT_ADMIN_TOKEN", raising=False)
    database.init_db()
    for name in ("studio", "lab"):
        tenancy.create_tenant_project(tenant_id=DEFAULT_TENANT_ID, name=name, project_id=name)


def actor(*projects: str) -> CapabilityActor:
    return CapabilityActor(
        client_id="app", name="App", client_type="mcp-oauth", permission_mode="custom",
        granted_capabilities=frozenset({"system:read"}), tenant_id=DEFAULT_TENANT_ID, project_ids=projects)


def test_the_chosen_project_is_used_by_every_lookup(workspace) -> None:
    everything = (DEFAULT_PROJECT_ID, "studio", "lab")
    assert tenancy.default_project_for_tenant(DEFAULT_TENANT_ID) == DEFAULT_PROJECT_ID  # unset: the oldest, as before
    assert _project(actor(*everything)) == (DEFAULT_TENANT_ID, DEFAULT_PROJECT_ID)
    tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id="studio")
    assert tenancy.default_project_for_tenant(DEFAULT_TENANT_ID) == "studio"
    assert _project(actor(*everything))[1] == "studio"
    assert tenancy.list_user_tenants(0, synthetic=True)[0]["default_project_id"] == "studio"
    user = database.create_user("owner@example.test", "a-long-test-password", "admin")
    assert tenancy.list_user_tenants(int(user["id"]))[0]["default_project_id"] == "studio"
    from app.services.operator_dispatch import default_project_for_notification
    assert default_project_for_notification(DEFAULT_TENANT_ID, None) == "studio"
    from app.services.social.tools import _platform_project
    assert _platform_project(actor(*everything)) == "studio"
    # An explicit project always wins.
    assert _project(actor(*everything), "lab")[1] == "lab"


def test_the_default_never_leaves_the_callers_grant(workspace) -> None:
    tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id="studio")
    assert _project(actor("lab", DEFAULT_PROJECT_ID))[1] == DEFAULT_PROJECT_ID
    assert _project(actor("lab"))[1] == "lab"
    with pytest.raises(PlatformNotFoundError):
        _project(actor())
    with pytest.raises(ValueError):
        tenancy.default_project_for_tenant(DEFAULT_TENANT_ID, allowed=[])


def test_an_archived_or_foreign_choice_falls_back(workspace) -> None:
    tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id="studio")
    ProjectService(tenant_id=DEFAULT_TENANT_ID).delete("studio", confirm_project_id="studio")
    assert tenancy.default_project_for_tenant(DEFAULT_TENANT_ID) == DEFAULT_PROJECT_ID
    other = tenancy.create_tenant(name="Other", slug="other", creator_user_id=None)
    with pytest.raises(ValueError):
        tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id=other["default_project_id"])
    with pytest.raises(ValueError):
        tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id="studio")  # archived
    tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id=None)


def test_a_reply_that_used_the_default_names_the_project(workspace) -> None:
    runtime = CoreToolRuntime(store=PlatformStore())
    runtime.register_tool(CoreToolDefinition(
        name="test.where", capability="system:read", description="Test.", read_only=True, risk_class="READ_ONLY",
        handler=lambda caller, args: {"items": [], "seen": _project(caller, args.get("project_id", ""))[1]},
        input_schema={"type": "object", "properties": {"project_id": {"type": "string"}}}))
    tenancy.set_default_project(tenant_id=DEFAULT_TENANT_ID, project_id="studio")
    caller = actor(DEFAULT_PROJECT_ID, "studio")
    assert runtime.invoke("test.where", caller, {}) == {
        "items": [], "seen": "studio", "default_project_used": {"project_id": "studio", "name": "studio"}}
    assert runtime.invoke("test.where", caller, {"project_id": "studio"}) == {"items": [], "seen": "studio"}


def test_the_dashboard_route_needs_a_workspace_administrator(workspace, monkeypatch) -> None:
    api = FastAPI()
    api.include_router(tenants_router.router)
    context = {"tenant_id": DEFAULT_TENANT_ID, "user_id": 7, "role": "editor"}
    from app.security import require_tenant_context, require_user
    api.dependency_overrides[require_tenant_context] = lambda: context
    api.dependency_overrides[require_user] = lambda: {"id": 0, "synthetic": True}
    http, path = TestClient(api), f"/api/tenants/{DEFAULT_TENANT_ID}/default-project"
    assert http.put(path, json={"project_id": "studio"}).status_code == 403
    context["role"] = "admin"
    assert http.put(path, json={"project_id": "studio"}).json() == {
        "default_project_id": "studio", "preferred_project_id": "studio"}
    shown = http.get("/api/tenants").json()[0]
    assert (shown["default_project_id"], shown["preferred_project_id"]) == ("studio", "studio")
    assert http.put("/api/tenants/ten_other/default-project", json={"project_id": "studio"}).status_code == 404
    assert http.put(path, json={"project_id": "nowhere"}).status_code == 404
    assert http.put(path, json={}).status_code == 422
    assert http.put(path, json={"project_id": None}).json()["default_project_id"] == DEFAULT_PROJECT_ID


def test_the_previous_release_reads_the_changed_table_correctly(workspace) -> None:
    """After a rollback its own query must still find a default; a column of the same name would hide it."""
    with sqlite3.connect(database.get_db_path()) as db:
        db.row_factory = sqlite3.Row
        init_tenant_schema(db)  # repeating the migration is harmless
        row = dict(db.execute(
            """SELECT t.*, 'owner' AS role, (SELECT tp.project_id FROM tenant_projects tp
                 WHERE tp.tenant_id = t.id AND tp.status = 'active'
                 ORDER BY tp.created_at, tp.project_id LIMIT 1) AS default_project_id FROM tenants t""").fetchone())
    assert row["default_project_id"] == DEFAULT_PROJECT_ID
