"""Fresh tenant workspaces bound to one explicitly approved OAuth grant."""
from __future__ import annotations

import secrets
import time
import json

from app.services.mcp_human_approval import current_human_approval
from app.services.platform_capabilities import require_capability
from app.services.platform_services import PlatformOperationError, PlatformValidationError
from app.services.tenant_schema import new_tenant_id


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS mcp_clean_environments (
        grant_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL UNIQUE,
        project_id TEXT NOT NULL UNIQUE, source_tenant_id TEXT NOT NULL,
        name TEXT NOT NULL, approved_by TEXT NOT NULL, created_at REAL NOT NULL)""")


def environment_for_grant(db, grant_id: str, user_id: int):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone() is None:
        return None
    rows = db.execute("""SELECT e.* FROM mcp_clean_environments e
        JOIN mcp_oauth_grants original ON original.grant_id=e.grant_id
        JOIN mcp_oauth_grants current ON current.client_id=original.client_id
            AND current.admin_user_id=original.admin_user_id
        WHERE current.grant_id=? AND current.admin_user_id=?""", (grant_id, user_id)).fetchall()
    if len(rows) > 1:
        raise PlatformOperationError("This OAuth connection has ambiguous environment bindings; administrator inspection is required.")
    return rows[0] if rows else None


def bound_tenant(db, grant_id: str, user_id: int) -> str | None:
    row = environment_for_grant(db, grant_id, user_id)
    if row is None:
        return None
    member = db.execute("""SELECT 1 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id
        WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND t.status='active'""",
        (row["tenant_id"], user_id)).fetchone()
    if member is None:
        raise PlatformOperationError("The isolated environment is no longer authorized.")
    return str(row["tenant_id"])


def reusable_environment_grant(db, client_id: str, user_id: int, approved: set[str]):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone() is None:
        return None
    row = db.execute("""SELECT g.* FROM mcp_oauth_grants g
        JOIN mcp_clean_environments e ON e.grant_id=g.grant_id
        WHERE g.client_id=? AND g.admin_user_id=? AND g.revoked_at IS NULL""", (client_id,user_id)).fetchone()
    if row is None or set(json.loads(row['approved_scopes_json'])) != approved:
        return None
    bound_tenant(db,row['grant_id'],user_id)
    return row


def connection_environment(db, client_id: str, user_id: int) -> frozenset[str]:
    """The isolated workspaces that every connection of this application and person works in."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone() is None:
        return frozenset()
    return frozenset(str(row[0]) for row in db.execute("""SELECT e.tenant_id FROM mcp_clean_environments e
        JOIN mcp_oauth_grants g ON g.grant_id=e.grant_id WHERE g.client_id=? AND g.admin_user_id=?""",
        (client_id, user_id)).fetchall())


def move_environment(db, old_grant_id: str, new_grant_id: str) -> None:
    """A connection that replaces another one of the same application keeps its isolated workspace."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone() is not None:
        db.execute("UPDATE mcp_clean_environments SET grant_id=? WHERE grant_id=?", (new_grant_id, old_grant_id))


def oauth_owner_grant(db, actor, capability: str):
    require_capability(actor, capability)
    if actor.client_type != 'mcp-oauth' or not actor.authorization_id:
        raise PlatformOperationError('A user-authorized OAuth connection is required.')
    now = time.time()
    grant = db.execute("""SELECT g.grant_id,g.admin_user_id,g.approved_scopes_json,a.scopes_json
        FROM mcp_oauth_access_tokens a JOIN mcp_oauth_grants g ON g.grant_id=a.grant_id
        JOIN mcp_oauth_refresh_families f ON f.family_id=a.family_id
        JOIN mcp_oauth_clients c ON c.client_id=g.client_id JOIN users u ON u.id=g.admin_user_id
        JOIN tenant_memberships m ON m.user_id=u.id AND m.tenant_id=?
        WHERE a.token_hash=? AND g.actor_id=? AND a.revoked_at_epoch IS NULL
        AND a.expires_at_epoch>? AND g.revoked_at IS NULL AND f.revoked_at_epoch IS NULL
        AND f.expires_at_epoch>? AND c.disabled_at IS NULL AND u.is_active=1 AND u.role='admin'
        AND m.is_active=1 AND m.role IN ('owner','admin')""",
        (actor.tenant_id,actor.authorization_id,actor.client_id,now,now)).fetchone()
    if grant is None:
        raise PlatformOperationError('An active workspace owner OAuth authorization is required.')
    if capability not in set(json.loads(grant['approved_scopes_json'])) & set(json.loads(grant['scopes_json'])):
        raise PlatformOperationError('The required OAuth permission was revoked.')
    return grant


def create_environment(store, actor, *, name: str):
    require_capability(actor, "environments:create")
    if actor.client_type != "mcp-oauth" or not actor.authorization_id:
        raise PlatformOperationError("Isolated environments require a user-authorized OAuth connection.")
    if not isinstance(name, str) or name != name.strip() or not 1 <= len(name) <= 100 or any(ord(c) < 32 for c in name):
        raise PlatformValidationError("Environment name must contain 1 to 100 printable characters.")
    approval = current_human_approval() or {}
    if approval.get("decision") != "approve" or approval.get("approval_subject") != {"name": name, "source_tenant_id": actor.tenant_id}:
        raise PlatformOperationError("Creation requires human approval for this exact environment and connection scope.")
    with store.connection() as db:
        ensure_schema(db)
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        try:
            now = time.time()
            grant = oauth_owner_grant(db,actor,'environments:create')
            existing = environment_for_grant(db, grant["grant_id"], grant["admin_user_id"])
            if existing:
                if existing["name"] != name:
                    raise PlatformOperationError("This connection already owns an isolated environment. Use a separate OAuth connection for another.")
                bound_tenant(db, grant["grant_id"], grant["admin_user_id"])
                db.commit()
                return environment_result(dict(existing), created=False)
            member = db.execute("""SELECT 1 FROM tenant_memberships WHERE tenant_id=? AND user_id=?
                AND is_active=1 AND role IN ('owner','admin')""", (actor.tenant_id, grant["admin_user_id"])).fetchone()
            if member is None:
                raise PlatformOperationError("An active workspace owner or administrator is required.")
            tenant_id = new_tenant_id()
            project_id = "prj_" + secrets.token_hex(8)
            db.execute("INSERT INTO tenants(id,slug,name) VALUES (?,?,?)", (tenant_id, "clean-" + secrets.token_hex(12), name))
            db.execute("INSERT INTO tenant_projects(project_id,tenant_id,name) VALUES (?,?,'Default Project')", (project_id, tenant_id))
            db.execute("INSERT INTO tenant_memberships(tenant_id,user_id,role) VALUES (?,?,'owner')", (tenant_id, grant["admin_user_id"]))
            record = dict(grant_id=grant["grant_id"], tenant_id=tenant_id, project_id=project_id,
                          source_tenant_id=actor.tenant_id, name=name, approved_by=str(approval.get("approved_by") or actor.client_id), created_at=now)
            db.execute("INSERT INTO mcp_clean_environments VALUES (:grant_id,:tenant_id,:project_id,:source_tenant_id,:name,:approved_by,:created_at)", record)
            db.commit()
            return environment_result(record, created=True)
        except BaseException:
            db.rollback()
            raise


def environment_result(record, *, created):
    return {"status": "created" if created else "already_exists", "tenant_id": record["tenant_id"],
            "default_project_id": record["project_id"], "name": record["name"],
            "isolation": "tenant", "connection_scope": "This OAuth application for this user accesses only this environment, including after renewed consent; reconnect is not required.",
            "copied_from_source": False,
            "limitations": ["Shared application processes, database server and VPS hardware; not a security sandbox.",
                            "No integrations, workflow data, credentials, AI configuration, deployment workers or Telegram links are copied.",
                            "Server-wide bootstrap capabilities and catalogue may remain visible; discover actual readiness before installation.",
                            "Worker enrollment, AI configuration and approval-channel setup must be available before an end-to-end installation test."],
            "next_action": "Call assistant.context, then discover installed operations and worker readiness. Report missing bootstrap capabilities honestly."}
