"""Where a person is asked: inside the assistant's app, or in Telegram.

An administrator chooses per connected assistant, per project, and for the whole workspace. The
choice is stored here and changed only through the dashboard API. No assistant tool writes it, and
an enforced choice cannot be set aside by the argument an assistant sends with its call.
"""
from __future__ import annotations

import time
from contextlib import closing
from typing import Any, Iterable

from app.database import get_connection, init_db
from app.services.interaction_schema import init_interaction_schema
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError

AUTO = "auto"
CLIENT = "client"
TELEGRAM = "telegram"
TELEGRAM_ENFORCED = "telegram_enforced"
SCOPES = ("workspace", "project", "client")

CHOICES: tuple[dict[str, str], ...] = (
    {"value": AUTO, "label": "Automatic",
     "description": "Ask inside the assistant's app. If the app cannot show the question, or refuses it by itself, ask in Telegram."},
    {"value": CLIENT, "label": "In the assistant's app",
     "description": "Ask inside the assistant's app first. An assistant can still choose Telegram for one question."},
    {"value": TELEGRAM, "label": "In Telegram",
     "description": "Ask in Telegram. An assistant can still choose its own app for one question."},
    {"value": TELEGRAM_ENFORCED, "label": "Only in Telegram",
     "description": "Only a tap in Telegram counts. No assistant can choose another way."},
)
CHANNELS = tuple(item["value"] for item in CHOICES)

# These read their item from the project they name, so that project's own choice is the one that counts.
# Every other approval works on the whole workspace or on a server, and its project_id only picks the
# reviewer. There, the strictest choice among the projects the assistant can name applies.
PROJECT_BOUND_TOOLS = frozenset({
    "apps.approve", "apps.delete", "apps.call", "ideas.accept",
    "automation.activate", "automation.authorize", "automation.delete_rule", "automation.promote",
    "automation.rollback_promotion", "automation.save_rule", "deployments.approve", "deployments.enable",
    "lines.delete", "repairs.approve", "reviews.close_superseded", "reviews.decide",
    "source_builds.approve", "source_runtimes.approve", "source_runtimes.verify_candidate", "source_storage.cleanup",
})


def _has_table(db: Any, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _client_ids(db: Any, client_id: str) -> list[str]:
    """The connection's own id and, for a signed-in app, the app's id, which stays the same after a new sign-in."""
    found = [client_id]
    if client_id and _has_table(db, "mcp_oauth_grants"):
        row = db.execute("SELECT client_id FROM mcp_oauth_grants WHERE actor_id=?", (client_id,)).fetchone()
        if row is not None:
            found.append(str(row[0]))
    return found


def resolve_channel(*, places: Iterable[tuple[str, str]], client_id: str, requested: str = AUTO,
                    tool_name: str = "", project_ids: Iterable[str] = ()) -> tuple[str, bool]:
    """The channel for one question, and whether only Telegram may answer it.

    ``places`` lists the (workspace, project) pairs the request belongs to. Order: an enforced choice
    anywhere, then what the assistant asked for, then its own, the project's and the workspace's choice.
    A database error is raised, never read as "no choice was made".
    """
    if requested not in {AUTO, CLIENT, TELEGRAM}:
        raise ValueError("Approval channel must be auto, client or telegram.")
    pairs = [(str(tenant or ""), str(project or "")) for tenant, project in places]
    with closing(get_connection()) as db:
        if not _has_table(db, "approval_preferences"):
            return requested, False
        clients = _client_ids(db, client_id)
        named: list[tuple[str, str, str]] = []
        named += [(tenant, "client", item) for tenant, _ in pairs for item in clients]
        named += [(tenant, "project", project) for tenant, project in pairs]
        named += [(tenant, "workspace", "") for tenant, _ in pairs]
        strict = [] if tool_name in PROJECT_BOUND_TOOLS else [
            (tenant, "project", str(project)) for tenant, _ in pairs for project in project_ids]
        stored = {
            (str(row[0]), str(row[1]), str(row[2])): str(row[3])
            for tenant in {tenant for tenant, _ in pairs}
            for row in db.execute(
                "SELECT tenant_id,scope,scope_id,channel FROM approval_preferences WHERE tenant_id=?", (tenant,)).fetchall()
        }
    if any(stored.get(key) == TELEGRAM_ENFORCED for key in [*named, *strict]):
        return TELEGRAM, True
    if requested != AUTO:
        return requested, False
    return next((stored[key] for key in named if stored.get(key, AUTO) != AUTO), AUTO), False


# ---- dashboard


def client_names(client_ids: Iterable[str]) -> dict[str, str]:
    """The name a person gave or saw for each assistant that asked something."""
    found: dict[str, str] = {}
    with closing(get_connection()) as db:
        for client_id in {str(item) for item in client_ids if item}:
            for table, sql in (
                ("platform_clients", "SELECT name FROM platform_clients WHERE id=?"),
                ("mcp_oauth_grants", "SELECT c.client_name FROM mcp_oauth_grants g JOIN mcp_oauth_clients c "
                                     "ON c.client_id=g.client_id WHERE g.actor_id=?"),
            ):
                row = db.execute(sql, (client_id,)).fetchone() if _has_table(db, table) else None
                if row is not None and row[0]:
                    found[client_id] = str(row[0])
                    break
    return found


def _signed_in_apps(db: Any, tenant_id: str) -> list[dict[str, Any]]:
    """Connected apps of this workspace, one entry per app even after several sign-ins."""
    if not _has_table(db, "mcp_oauth_grants"):
        return []
    from app.services.mcp_environments import bound_tenant
    from app.services.platform_services import PlatformOperationError
    from app.services.tenant_schema import default_tenant_for_user

    apps: dict[str, dict[str, Any]] = {}
    for row in db.execute(
        """SELECT g.grant_id,g.actor_id,g.client_id,g.admin_user_id,c.client_name FROM mcp_oauth_grants g
           JOIN mcp_oauth_clients c ON c.client_id=g.client_id
           WHERE g.revoked_at IS NULL ORDER BY g.created_at DESC,g.grant_id"""
    ).fetchall():
        try:
            home = bound_tenant(db, str(row["grant_id"]), int(row["admin_user_id"]))
        except PlatformOperationError:
            continue
        if str(home or default_tenant_for_user(db, int(row["admin_user_id"])) or "") != tenant_id:
            continue
        app = apps.setdefault(str(row["client_id"]), {
            "id": str(row["client_id"]), "name": str(row["client_name"]), "kind": "app", "connection_ids": [], "_actors": []})
        app["connection_ids"].append(str(row["grant_id"]))
        app["_actors"].append(str(row["actor_id"]))
    return list(apps.values())


def _clients(db: Any, tenant_id: str) -> list[dict[str, Any]]:
    tokens = [
        {"id": str(row["id"]), "name": str(row["name"]), "kind": "token", "connection_ids": [str(row["id"])], "_actors": []}
        for row in db.execute(
            "SELECT id,name FROM platform_clients WHERE tenant_id=? AND enabled=1 ORDER BY created_at,id", (tenant_id,)).fetchall()
    ] if _has_table(db, "platform_clients") else []
    return [*_signed_in_apps(db, tenant_id), *tokens]


def _projects(db: Any, tenant_id: str) -> list[dict[str, Any]]:
    return [{"id": str(row["project_id"]), "name": str(row["name"])} for row in db.execute(
        "SELECT project_id,name FROM tenant_projects WHERE tenant_id=? AND status='active' ORDER BY created_at,project_id",
        (tenant_id,)).fetchall()]


def overview(tenant_id: str) -> dict[str, Any]:
    """Every choice and what it applies to. ``channel`` is None where nothing was chosen."""
    from app.services import runtime_limits
    from app.services.choice_channel import has_linked_chat

    init_db()
    with closing(get_connection()) as db:
        init_interaction_schema(db)
        stored = {(str(row["scope"]), str(row["scope_id"])): dict(row) for row in db.execute(
            "SELECT * FROM approval_preferences WHERE tenant_id=?", (tenant_id,)).fetchall()}
        clients, projects = _clients(db, tenant_id), _projects(db, tenant_id)

    def chosen(scope: str, scope_id: str) -> dict[str, Any]:
        row = stored.get((scope, scope_id)) or {}
        return {"channel": row.get("channel"), "updated_at": row.get("updated_at"), "updated_by": row.get("updated_by")}

    return {
        "choices": [dict(item) for item in CHOICES],
        "workspace": {**chosen("workspace", ""), "effective": (chosen("workspace", "")["channel"] or AUTO)},
        "projects": [{**item, **chosen("project", item["id"]),
                      "telegram_ready": has_linked_chat(tenant_id=tenant_id, project_id=item["id"])} for item in projects],
        "clients": [{**{key: value for key, value in item.items() if key != "_actors"}, **chosen("client", item["id"])}
                    for item in clients],
        "times": {key: runtime_limits.get_limit(key) for key in (
            runtime_limits.APPROVAL_OPEN_MINUTES, runtime_limits.APPROVAL_USE_MINUTES,
            runtime_limits.APPROVAL_ASK_AGAIN_MINUTES, runtime_limits.APPROVAL_AUTO_DECLINE_SECONDS)},
    }


def set_preference(*, tenant_id: str, scope: str, scope_id: str, channel: str | None, actor: str) -> dict[str, Any]:
    """Store one choice, or remove it with ``channel=None``. Called only for a signed-in administrator."""
    if scope not in SCOPES:
        raise PlatformValidationError("Choose the workspace, a project or an assistant.")
    if channel is not None and channel not in CHANNELS:
        raise PlatformValidationError("Choose one of: " + ", ".join(CHANNELS) + ".")
    init_db()
    with closing(get_connection()) as db:
        init_interaction_schema(db)
        target = ""
        if scope == "project":
            target = next((item["id"] for item in _projects(db, tenant_id) if item["id"] == scope_id), "")
        elif scope == "client":
            target = next((item["id"] for item in _clients(db, tenant_id)
                           if scope_id and scope_id in {item["id"], *item["connection_ids"], *item["_actors"]}), "")
        if scope != "workspace" and not target:
            raise PlatformNotFoundError("That project was not found." if scope == "project" else "That assistant is not connected.")
        with db:
            if channel is None:
                db.execute("DELETE FROM approval_preferences WHERE tenant_id=? AND scope=? AND scope_id=?", (tenant_id, scope, target))
            else:
                db.execute("""INSERT INTO approval_preferences VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id,scope,scope_id)
                              DO UPDATE SET channel=excluded.channel,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",
                           (tenant_id, scope, target, channel, time.time(), str(actor)[:200]))
    return overview(tenant_id)


__all__ = ["AUTO", "CHANNELS", "CHOICES", "CLIENT", "PROJECT_BOUND_TOOLS", "SCOPES", "TELEGRAM", "TELEGRAM_ENFORCED",
           "client_names", "overview", "resolve_channel", "set_preference"]
