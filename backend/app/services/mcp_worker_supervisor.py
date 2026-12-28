"""Resolve an isolated OAuth workspace's exact, owner-approved parent supervisor."""
from __future__ import annotations

from app.services.mcp_environments import oauth_owner_grant
from app.services.platform_services import PlatformOperationError
from app.services.tenant_schema import DEFAULT_TENANT_ID


def clean_environment_supervisor(store, actor, target_project_id: str) -> dict | None:
    if store is None:
        return None
    with store.connection() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone() is None:
            return None
        row = db.execute("SELECT source_tenant_id FROM mcp_clean_environments WHERE tenant_id=? AND project_id=?", (actor.tenant_id or DEFAULT_TENANT_ID, target_project_id)).fetchone()
        if row is None:
            return None
        grant = oauth_owner_grant(db, actor, "integrations:deploy")
        source_tenant_id = str(row["source_tenant_id"])
        if not db.execute("""SELECT 1 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id
            WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND m.role IN ('owner','admin') AND t.status='active'""", (source_tenant_id, grant["admin_user_id"])).fetchone():
            raise PlatformOperationError("The clean-workspace owner is no longer an administrator of its recorded source workspace.")
        workers = db.execute("SELECT id,name FROM deployment_workers WHERE tenant_id=? AND enabled=1 ORDER BY created_at DESC", (source_tenant_id,)).fetchall()
        if len(workers) != 1:
            raise PlatformOperationError("Clean-workspace setup requires exactly one enabled parent deployment worker.")
        from app.services.choice_channel import _telegram_target
        projects = db.execute("SELECT project_id,name FROM tenant_projects WHERE tenant_id=? AND status='active'", (source_tenant_id,)).fetchall()
        reviewers = [project for project in projects if _telegram_target(source_tenant_id, str(project["project_id"]))]
        if len(reviewers) > 1:
            raise PlatformOperationError("More than one parent project has a Telegram reviewer; administrator must select one review route.")
        review_project = reviewers[0] if reviewers else projects[0] if len(projects) == 1 else None
        if review_project is None:
            raise PlatformOperationError("A unique parent project is required to route clean-workspace approval.")
        return {
            "source_tenant_id": source_tenant_id,
            "source_project_id": str(review_project["project_id"]),
            "source_project_name": str(review_project["name"]),
            "has_telegram_reviewer": bool(reviewers),
            "source_worker_id": str(workers[0]["id"]),
            "source_worker_name": str(workers[0]["name"]),
            "target_tenant_id": str(actor.tenant_id or DEFAULT_TENANT_ID),
            "target_project_id": target_project_id,
        }
