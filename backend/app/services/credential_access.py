"""Who may name a stored credential.

Stored credentials belong to the whole server, not to a workspace. An administrator of the server may use each of them.
Anybody else may name one only in a workspace for which such an administrator allowed exactly this credential. Every place
that keeps the name of a credential for later use asks here: connections of integrations and plans of apps. An app is asked
about once more before the value leaves the server.

The role inside a workspace says nothing about this. Its owner may be no more than a guest on the server.
"""
from __future__ import annotations

from collections.abc import Iterable
import sqlite3
from typing import Any

from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformStore, PlatformValidationError


class CredentialNotAllowed(PlatformOperationError):
    """Says the same whether the credential exists or not, so that nobody can find out names here."""


def refused(names: Iterable[str]) -> CredentialNotAllowed:
    return CredentialNotAllowed(f"This workspace may not use the credential {', '.join(sorted(names))}. "
                                "An administrator of this server can allow it under Settings > Credentials.")


def not_allowed(db: sqlite3.Connection, tenant_id: str, names: Iterable[str]) -> list[str]:
    """Those of the names that nobody allowed for this workspace."""
    wanted = sorted({str(name) for name in names if name})
    allowed = {str(row[0]) for row in db.execute(
        f"SELECT credential_name FROM platform_credential_workspaces WHERE tenant_id=? AND credential_name IN ({','.join('?' * len(wanted))})",
        (str(tenant_id), *wanted)).fetchall()} if wanted else set()
    return [name for name in wanted if name not in allowed]


def require_credentials(db: sqlite3.Connection, tenant_id: str, names: Iterable[str], *, server_admin: bool) -> None:
    """Refuse before anything else is said about these credentials."""
    if not server_admin and (missing := not_allowed(db, tenant_id, names)):
        raise refused(missing)


def named_credentials(value: Any) -> set[str]:
    """Every ``credential_ref`` in a configuration, at any depth, for example the one that checks a webhook."""
    if isinstance(value, dict):
        own = {str(value["credential_ref"])} if isinstance(value.get("credential_ref"), str) and value["credential_ref"] else set()
        return own.union(*(named_credentials(item) for item in value.values()))
    return set().union(*(named_credentials(item) for item in value)) if isinstance(value, list) else set()


def is_server_admin(context: dict[str, Any]) -> bool:
    """For a request of the dashboard: the role of the person on this server, not the one in the workspace."""
    return context.get("server_admin") is True


def acts_for_server_admin(store: PlatformStore, actor: Any) -> bool:
    """For an assistant: whether the person who connected it is an active administrator of this server at this moment."""
    if actor.internal:
        return True
    with store.connection() as db:
        if actor.client_type == "mcp-oauth":
            return db.execute("""SELECT 1 FROM mcp_oauth_grants g JOIN users u ON u.id=g.admin_user_id
                                 WHERE g.actor_id=? AND g.revoked_at IS NULL AND u.is_active=1 AND u.role='admin' LIMIT 1""",
                              (actor.client_id,)).fetchone() is not None
        row = db.execute("SELECT owner_user_id,on_behalf_of FROM platform_clients WHERE id=? AND enabled=1", (actor.client_id,)).fetchone()
        if row is None:
            return False
        # Only an administrator can make such a key. Without an owner it is from before owners were recorded, or was
        # made with the administrator token; then an address that belongs to somebody decides.
        person = (db.execute("SELECT role,is_active FROM users WHERE id=?", (row["owner_user_id"],)) if row["owner_user_id"] is not None else
                  db.execute("SELECT role,is_active FROM users WHERE lower(email)=?", (str(row["on_behalf_of"] or "").strip().lower(),))).fetchone()
        if person is None:
            return row["owner_user_id"] is None
        return bool(person["is_active"]) and person["role"] == "admin"


# ---- what an administrator decides


def workspaces_of(store: PlatformStore, name: str) -> list[dict[str, Any]]:
    """All active workspaces, and whether each may use this credential."""
    with store.connection() as db:
        _require_stored(db, name)
        return [{"id": str(row["id"]), "name": str(row["name"]), "allowed": bool(row["allowed"])} for row in db.execute(
            """SELECT t.id,t.name,EXISTS(SELECT 1 FROM platform_credential_workspaces w WHERE w.tenant_id=t.id AND w.credential_name=?) allowed
               FROM tenants t WHERE t.status='active' ORDER BY t.created_at,t.id""", (name,)).fetchall()]


def allow_workspaces(store: PlatformStore, name: str, tenant_ids: list[str], *, actor: str) -> list[dict[str, Any]]:
    """Replace the list of workspaces that may name this credential themselves."""
    with store.connection() as db, db:
        db.execute("BEGIN IMMEDIATE")
        _require_stored(db, name)
        known = {str(row[0]) for row in db.execute("SELECT id FROM tenants WHERE status='active'").fetchall()}
        if set(tenant_ids) - known:
            raise PlatformValidationError("There is no such workspace.")
        db.execute("DELETE FROM platform_credential_workspaces WHERE credential_name=?", (name,))
        db.executemany("INSERT INTO platform_credential_workspaces(credential_name,tenant_id,allowed_by) VALUES(?,?,?)",
                       [(name, tenant_id, actor) for tenant_id in sorted(set(tenant_ids))])
    return workspaces_of(store, name)


def _require_stored(db: sqlite3.Connection, name: str) -> None:
    if db.execute("SELECT 1 FROM platform_credentials WHERE name=?", (name,)).fetchone() is None:
        raise PlatformNotFoundError("Credential not found.")
