from __future__ import annotations
from contextlib import closing

import secrets
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Collection, Iterator

from app.database import get_connection, init_db
from app.services.tenant_schema import (
    DEFAULT_PROJECT_ID,
    DEFAULT_TENANT_ID,
    TENANT_ROLES,
    new_tenant_id,
    normalize_tenant_slug,
)


# The project an administrator chose comes first; without one, or once it is archived,
# the oldest active project is used, as before.
_DEFAULT_PROJECT_ORDER = "COALESCE(tp.project_id = home.preferred_project_id, 0) DESC, tp.created_at, tp.project_id"
_DEFAULT_PROJECT_USED: ContextVar[list[dict[str, str]] | None] = ContextVar("default_project_used", default=None)


def row_to_tenant(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def list_user_tenants(user_id: int, *, synthetic: bool = False) -> list[dict[str, Any]]:
    init_db()
    with closing(get_connection()) as db, db:
        if synthetic:
            rows = db.execute(
                f"""SELECT t.*, 'owner' AS role,
                          (SELECT tp.project_id FROM tenant_projects tp
                           JOIN tenants home ON home.id = tp.tenant_id
                           WHERE tp.tenant_id = t.id AND tp.status = 'active'
                           ORDER BY {_DEFAULT_PROJECT_ORDER} LIMIT 1) AS default_project_id
                   FROM tenants t
                   WHERE t.status = 'active' ORDER BY t.created_at, t.id"""
            ).fetchall()
        else:
            rows = db.execute(
                f"""SELECT t.*, tm.role,
                          (SELECT tp.project_id FROM tenant_projects tp
                           JOIN tenants home ON home.id = tp.tenant_id
                           WHERE tp.tenant_id = t.id AND tp.status = 'active'
                           ORDER BY {_DEFAULT_PROJECT_ORDER} LIMIT 1) AS default_project_id
                   FROM tenants t
                   JOIN tenant_memberships tm ON tm.tenant_id = t.id
                   WHERE tm.user_id = ? AND tm.is_active = 1 AND t.status = 'active'
                   ORDER BY t.created_at, t.id""",
                (user_id,),
            ).fetchall()
    return [dict(row) for row in rows]


def create_tenant(*, name: str, slug: str, creator_user_id: int | None) -> dict[str, Any]:
    init_db()
    normalized_slug = normalize_tenant_slug(slug or name)
    if not normalized_slug:
        raise ValueError("A valid tenant name or slug is required.")
    tenant_id = new_tenant_id()
    project_id = f"prj_{secrets.token_hex(8)}"
    with closing(get_connection()) as db, db:
        try:
            db.execute(
                "INSERT INTO tenants (id, slug, name) VALUES (?, ?, ?)",
                (tenant_id, normalized_slug, name.strip()),
            )
            db.execute(
                """INSERT INTO tenant_projects (project_id, tenant_id, name)
                   VALUES (?, ?, 'Default Project')""",
                (project_id, tenant_id),
            )
            if creator_user_id and creator_user_id > 0:
                db.execute(
                    """INSERT INTO tenant_memberships (tenant_id, user_id, role)
                       VALUES (?, ?, 'owner')""",
                    (tenant_id, creator_user_id),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Tenant slug already exists.") from exc
        row = db.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    result = dict(row)
    result["role"] = "owner"
    result["default_project_id"] = project_id
    return result


def list_tenant_projects(tenant_id: str) -> list[dict[str, Any]]:
    init_db()
    with closing(get_connection()) as db, db:
        rows = db.execute(
            """SELECT * FROM tenant_projects
               WHERE tenant_id = ? AND status = 'active'
               ORDER BY created_at, project_id""",
            (tenant_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def create_tenant_project(*, tenant_id: str, name: str, project_id: str | None = None) -> dict[str, Any]:
    init_db()
    candidate = (project_id or f"prj_{secrets.token_hex(8)}").strip()
    if not candidate or len(candidate) > 100:
        raise ValueError("Invalid project id.")
    with closing(get_connection()) as db, db:
        try:
            db.execute(
                """INSERT INTO tenant_projects (project_id, tenant_id, name)
                   VALUES (?, ?, ?)""",
                (candidate, tenant_id, name.strip() or candidate),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("Project id or project name already exists.") from exc
        row = db.execute(
            "SELECT * FROM tenant_projects WHERE tenant_id = ? AND project_id = ?",
            (tenant_id, candidate),
        ).fetchone()
    return dict(row)


def get_membership(*, tenant_id: str, user_id: int) -> dict[str, Any] | None:
    init_db()
    with closing(get_connection()) as db, db:
        row = db.execute(
            """SELECT tm.*, t.name AS tenant_name, t.slug AS tenant_slug
               FROM tenant_memberships tm
               JOIN tenants t ON t.id = tm.tenant_id
               WHERE tm.tenant_id = ? AND tm.user_id = ?
                 AND tm.is_active = 1 AND t.status = 'active'""",
            (tenant_id, user_id),
        ).fetchone()
    return dict(row) if row else None


def resolve_actor_role(db: sqlite3.Connection, *, tenant_id: str, user_id: int) -> str:
    """Resolve the tenant role an autonomous (scheduled/triggered/objective) run executes with.

    Autonomous paths have no request context, so the role comes from the run's creator
    rather than an assumed default. A creator who no longer holds an active membership
    drops to the least privileged role instead of inheriting elevated rights. User id 0
    is the synthetic development/break-glass admin, which already operates as owner.
    """
    if not user_id:
        return "owner"
    row = db.execute(
        """SELECT tm.role FROM tenant_memberships tm
           JOIN tenants t ON t.id = tm.tenant_id
           WHERE tm.tenant_id = ? AND tm.user_id = ?
             AND tm.is_active = 1 AND t.status = 'active'""",
        (tenant_id, user_id),
    ).fetchone()
    return str(row["role"]) if row else "viewer"


def tenant_exists(tenant_id: str) -> bool:
    init_db()
    with closing(get_connection()) as db, db:
        return db.execute(
            "SELECT 1 FROM tenants WHERE id = ? AND status = 'active'", (tenant_id,)
        ).fetchone() is not None


def require_project_in_tenant(*, tenant_id: str, project_id: str) -> dict[str, Any]:
    init_db()
    with closing(get_connection()) as db, db:
        row = db.execute(
            """SELECT * FROM tenant_projects
               WHERE tenant_id = ? AND project_id = ? AND status = 'active'""",
            (tenant_id, project_id),
        ).fetchone()
    if row is None:
        raise ValueError("Project not found in the active tenant.")
    return dict(row)


def default_project_for_tenant(tenant_id: str, *, allowed: Collection[str] | None = None) -> str:
    """The project used when a request names none, never outside ``allowed`` when that is given."""
    init_db()
    with closing(get_connection()) as db:
        rows = db.execute(
            f"""SELECT tp.project_id FROM tenant_projects tp LEFT JOIN tenants home ON home.id = tp.tenant_id
               WHERE tp.tenant_id = ? AND tp.status = 'active' ORDER BY {_DEFAULT_PROJECT_ORDER}""",
            (tenant_id,),
        ).fetchall()
    projects = [str(row[0]) for row in rows if allowed is None or str(row[0]) in allowed]
    if projects:
        return projects[0]
    if tenant_id == DEFAULT_TENANT_ID and allowed is None:
        return DEFAULT_PROJECT_ID
    raise ValueError("The tenant has no active project.")


def set_default_project(*, tenant_id: str, project_id: str | None) -> dict[str, Any]:
    """Choose the project for requests that name none; None goes back to the oldest one."""
    if project_id is not None:
        require_project_in_tenant(tenant_id=tenant_id, project_id=project_id)
    init_db()
    with closing(get_connection()) as db, db:
        updated = db.execute(
            "UPDATE tenants SET preferred_project_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'active'",
            (project_id, tenant_id),
        )
        if updated.rowcount != 1:
            raise ValueError("Tenant not found.")
    return {"default_project_id": default_project_for_tenant(tenant_id), "preferred_project_id": project_id}


@contextmanager
def watch_default_project() -> Iterator[list[dict[str, str]]]:
    """Collect the projects that were filled in by default while a request is handled."""
    used: list[dict[str, str]] = []
    token = _DEFAULT_PROJECT_USED.set(used)
    try:
        yield used
    finally:
        _DEFAULT_PROJECT_USED.reset(token)


def note_default_project(project: dict[str, Any]) -> None:
    used = _DEFAULT_PROJECT_USED.get()
    if used is not None:
        used.append({"project_id": str(project["project_id"]), "name": str(project.get("name") or "")})
