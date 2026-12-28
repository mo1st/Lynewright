"""Unified authentication and capability policy for external Lynewright adapters."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.platform_models import ClientCreateInput, ClientUpdateInput
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformStore,
    PlatformValidationError,
    _validated,
)


_LEGACY_PUBLIC_CAPABILITIES = frozenset({
    "system:read", "system:diagnostics",
    "projects:read", "projects:create", "projects:update", "projects:delete",
    "jobs:read", "jobs:create", "jobs:cancel", "jobs:retry",
    "media:read", "media:create", "media:delete",
    "ai:use", "ai:read-config", "ai:configure", "ai:test",
    "credentials:list", "credentials:status", "credentials:set", "credentials:delete", "credentials:use",
    "settings:read", "settings:write", "network:use", "events:publish",
    "storage:read", "storage:write", "mappings:read", "mappings:write",
    "sync:read", "sync:write",
    "sources:read", "sources:write", "research:read",
    "publishing:read", "publishing:write",
    # Read-only access to the user's connected-site workspace: crawl
    # inventory, first-party integration directory, and Lynewright-owned analytics rollups.
    "website:read",
    "lines:read", "runs:read", "runs:start", "runs:cancel", "runs:retry",
    "reviews:read", "reviews:decide",
    "mcp:client:use", "mcp:client:configure",
})
AUTOMATION_CAPABILITIES = frozenset({
    "automation:read", "automation:plan", "automation:provision", "automation:approve", "automation:activate",
    "automations:manage",
})
INTEGRATION_DISCOVERY_CAPABILITIES = frozenset({"integrations:discover", "connections:request-setup"})
INTEGRATION_INSTALL_CAPABILITIES = frozenset({"integrations:install", "integrations:deploy", "integrations:approve-deployment"})
VPS_SOCIAL_CAPABILITIES = frozenset({"vps:read", "vps:write", "vps:service", "social:read", "social:publish"})
PUBLIC_CAPABILITIES = _LEGACY_PUBLIC_CAPABILITIES | AUTOMATION_CAPABILITIES | INTEGRATION_DISCOVERY_CAPABILITIES | INTEGRATION_INSTALL_CAPABILITIES | VPS_SOCIAL_CAPABILITIES | frozenset({"lines:delete", "environments:create"})
RESERVED_CAPABILITIES = frozenset({
    "system:internal", "core-db:read", "core-db:write", "auth:internal",
    "capabilities:internal", "runtime:internal",
})
FULL_ACCESS_CAPABILITIES = _LEGACY_PUBLIC_CAPABILITIES
_ALL_CAPABILITIES = PUBLIC_CAPABILITIES | RESERVED_CAPABILITIES


@dataclass(frozen=True, slots=True)
class CapabilityActor:
    client_id: str
    name: str
    client_type: str
    permission_mode: str
    granted_capabilities: frozenset[str]
    enabled: bool = True
    internal: bool = False
    tenant_id: str = ""
    project_ids: tuple[str, ...] = ()
    on_behalf_of: str = ""
    # Opaque server-side authorization record identity, never a bearer token.
    authorization_id: str = ""

    @classmethod
    def platform_manager(cls) -> "CapabilityActor":
        """Internal-only actor used by authenticated platform administration."""
        return cls(
            client_id="internal-platform-manager", name="Platform Manager", client_type="internal",
            permission_mode="internal", granted_capabilities=frozenset({"capabilities:internal"}), internal=True,
        )


# publishing:read did not exist when every publishing operation was declared
# publishing:write, including pure reads. Existing tokens hold only the write
# grant, so a read capability that write does not imply would silently strip
# read access from every caller that has it today. This is deliberately a
# single named pair, not a generic write-implies-read graph: the platform has
# no such rule elsewhere, and inventing one for every capability family at
# once is a bigger change than this one narrow gap calls for.
# Approval scopes include only the read access needed to display the exact item
# before the human is asked. Other permission pairs remain independent.
_CAPABILITY_IMPLICATIONS: dict[str, str] = {
    "publishing:write": "publishing:read",
    "automation:approve": "automation:read",
    "integrations:approve-deployment": "integrations:deploy",
    "reviews:decide": "reviews:read",
    "lines:delete": "lines:read",
}


def _with_implied_capabilities(capabilities: frozenset[str]) -> frozenset[str]:
    implied = {
        target for held, target in _CAPABILITY_IMPLICATIONS.items() if held in capabilities
    }
    return capabilities | implied if implied else capabilities


def allowed_capabilities(actor: CapabilityActor) -> frozenset[str]:
    if not actor.enabled:
        return frozenset()
    if actor.internal:
        return _with_implied_capabilities(actor.granted_capabilities)
    if actor.permission_mode == "full":
        return FULL_ACCESS_CAPABILITIES
    if actor.permission_mode in {"restricted", "custom"}:
        return _with_implied_capabilities(actor.granted_capabilities & PUBLIC_CAPABILITIES)
    return frozenset()


def require_capability(actor: CapabilityActor, capability: str) -> None:
    if capability not in _ALL_CAPABILITIES:
        raise PlatformValidationError("Unknown capability.")
    if capability not in allowed_capabilities(actor):
        raise PlatformOperationError(missing_permission_message(actor, capability))


# What each permission is called wherever a person chooses or misses one: the
# consent page, the connection editor, assistant.context and refusals. The level
# decides which ready-made choice includes it: "read" only looks, "everyday" does
# the usual work, and "powerful" deletes, publishes, spends or changes the setup.
PERMISSION_AREAS: dict[str, tuple[str, str]] = {
    "ai": ("AI providers", "The AI models Lynewright uses and their settings."),
    "automation": ("Automation plans", "Plans for new workflows, and the rules that start them."),
    "automations": ("Scheduled automations", "Work that starts by itself."),
    "connections": ("Connections", "Drafts for connecting outside services."),
    "credentials": ("Stored keys", "Saved passwords and keys. Their contents are never shown."),
    "environments": ("Separate workspaces", "Empty workspaces for tests."),
    "events": ("Events", "Signals that other parts of Lynewright react to."),
    "integrations": ("Integrations", "Added software and services."),
    "jobs": ("Background jobs", "Background work and its results."),
    "lines": ("Production lines", "Your repeatable workflows."),
    "mappings": ("Mappings", "How outside tools are matched to Lynewright actions."),
    "mcp": ("Connected tool servers", "Outside tool servers that Lynewright can use."),
    "media": ("Media", "Images, videos and other produced files."),
    "network": ("Network", "Requests to addresses on the internet."),
    "projects": ("Projects", "Your projects and their names."),
    "publishing": ("Publishing", "Content sent to connected channels."),
    "research": ("Research", "Collected research."),
    "reviews": ("Reviews", "Items that wait for your decision."),
    "runs": ("Runs", "One pass of a production line, from start to finish."),
    "settings": ("Settings", "How Lynewright is set up."),
    "social": ("Social accounts", "Your connected social media accounts and the posts made on them."),
    "sources": ("Sources", "Material that runs work from."),
    "storage": ("Workspace files", "Files the assistant works on inside Lynewright."),
    "sync": ("Sync", "Data kept in step with other systems."),
    "system": ("System", "General information and health checks."),
    "vps": ("Server", "The computer that Lynewright runs on: its files, logs and services."),
    "website": ("Website", "Information about your connected site."),
}
PERMISSION_LEVELS = ("read", "everyday", "powerful")
PERMISSIONS: dict[str, tuple[str, str]] = {
    "ai:configure": ("Change AI provider settings", "powerful"),
    "ai:read-config": ("See AI provider settings", "read"),
    "ai:test": ("Test AI providers", "everyday"),
    "ai:use": ("Use AI models", "everyday"),
    "automation:activate": ("Turn on a production line, after you approve", "everyday"),
    "automation:approve": ("Ask you to approve plans and rule changes", "everyday"),
    "automation:plan": ("Write workflow plans", "everyday"),
    "automation:provision": ("Carry out plans you approved", "everyday"),
    "automation:read": ("See plans and start rules", "read"),
    "automations:manage": ("Manage scheduled work", "everyday"),
    "connections:request-setup": ("Prepare new connections and their source files", "everyday"),
    "credentials:delete": ("Delete stored keys", "powerful"),
    "credentials:list": ("See the names of stored keys", "read"),
    "credentials:set": ("Add or replace stored keys", "powerful"),
    "credentials:status": ("See whether stored keys work", "read"),
    "credentials:use": ("Use stored keys, without seeing them", "powerful"),
    "environments:create": ("Create a separate empty workspace and move there, after you approve", "powerful"),
    "events:publish": ("Send events", "everyday"),
    "integrations:approve-deployment": ("Ask you to approve starting added software", "powerful"),
    "integrations:deploy": ("Prepare and stop added software", "powerful"),
    "integrations:discover": ("See installed tools and search for new ones", "read"),
    "integrations:install": ("Add and turn on integrations, after you approve", "powerful"),
    "jobs:cancel": ("Stop background jobs", "everyday"),
    "jobs:create": ("Start background jobs", "everyday"),
    "jobs:read": ("See background jobs", "read"),
    "jobs:retry": ("Try failed background jobs again", "everyday"),
    "lines:delete": ("Delete a production line, after you approve", "powerful"),
    "lines:read": ("See production lines", "read"),
    "mappings:read": ("See mappings", "read"),
    "mappings:write": ("Change mappings", "powerful"),
    "mcp:client:configure": ("Set up connected tool servers", "powerful"),
    "mcp:client:use": ("Use connected tool servers", "everyday"),
    "media:create": ("Upload and create media", "everyday"),
    "media:delete": ("Delete media", "powerful"),
    "media:read": ("See and download media", "read"),
    "network:use": ("Send requests to the internet", "powerful"),
    "projects:create": ("Create projects", "everyday"),
    "projects:delete": ("Delete projects", "powerful"),
    "projects:read": ("See projects", "read"),
    "projects:update": ("Rename and change projects", "everyday"),
    "publishing:read": ("See published content", "read"),
    "publishing:write": ("Publish content", "powerful"),
    "research:read": ("See research", "read"),
    "reviews:decide": ("Ask you to accept or refuse an item", "everyday"),
    "reviews:read": ("See items that wait for you", "read"),
    "runs:cancel": ("Stop runs", "everyday"),
    "runs:read": ("See runs and their problems", "read"),
    "runs:retry": ("Try a failed step again, and pause or continue work", "everyday"),
    "runs:start": ("Start runs", "everyday"),
    "settings:read": ("See settings", "read"),
    "settings:write": ("Change settings", "powerful"),
    "social:publish": ("Post to social accounts and disconnect them, after you approve", "powerful"),
    "social:read": ("See social accounts and the state of posts", "read"),
    "sources:read": ("See source material", "read"),
    "sources:write": ("Add and change source material", "everyday"),
    "storage:read": ("See workspace files", "read"),
    "storage:write": ("Change workspace files", "everyday"),
    "sync:read": ("See sync data", "read"),
    "sync:write": ("Change sync data", "everyday"),
    "system:diagnostics": ("See health checks and repair suggestions", "read"),
    "system:read": ("See general information", "read"),
    "vps:read": ("Read files and logs on the server", "read"),
    "vps:service": ("Restart services on the server, after you approve", "powerful"),
    "vps:write": ("Change files on the server, after you approve", "powerful"),
    "website:read": ("See website information", "read"),
}
# (id, name, what it means, the levels it includes)
PERMISSION_PRESETS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("read_only", "Read only", "The assistant can look at everything and change nothing.", ("read",)),
    ("everyday", "Everyday work", "The assistant can start, stop and repair work and prepare changes. It cannot publish, "
     "delete lines or media, or change the server and the settings.", ("read", "everyday")),
    ("everything", "Everything", "The assistant can use every feature. Actions that need your approval still ask you first.",
     PERMISSION_LEVELS),
)
PERMISSION_LOCATION = "Settings > External assistants"


def permission_label(capability: str) -> str:
    return PERMISSIONS[capability][0] if capability in PERMISSIONS else capability


def permission_guide() -> dict[str, Any]:
    """Everything a page needs to show permissions, so no page keeps its own list."""
    areas: dict[str, list[dict[str, Any]]] = {}
    for scope in sorted(PUBLIC_CAPABILITIES):
        label, level = PERMISSIONS[scope]
        areas.setdefault(scope.split(":", 1)[0], []).append(
            {"id": scope, "label": label, "level": level, "read_only": level == "read"})
    return {
        "areas": [{"id": area, "label": PERMISSION_AREAS[area][0], "description": PERMISSION_AREAS[area][1],
                   "permissions": items} for area, items in areas.items()],
        "presets": [{"id": key, "label": label, "description": description,
                     "permissions": sorted(scope for scope in PUBLIC_CAPABILITIES if PERMISSIONS[scope][1] in levels)}
                    for key, label, description, levels in PERMISSION_PRESETS],
    }


def missing_permission_message(actor: CapabilityActor, capability: str) -> str:
    text = f'This connection is not authorized for this capability: "{permission_label(capability)}" ({capability}).'
    if actor.client_type != "mcp-oauth" and not actor.client_id.startswith("clt_"):
        return text  # Lynewright's own actors are not edited on the connections page.
    if capability not in PUBLIC_CAPABILITIES:
        return text
    return (f"{text} An administrator can add it in the Lynewright dashboard, {PERMISSION_LOCATION}, "
            "under the permissions of this connection. The assistant cannot add it itself.")


def missing_permissions(actor: CapabilityActor, definitions: Any) -> list[dict[str, Any]]:
    """The permissions this connection does not have, each with the tools it would unlock."""
    allowed = allowed_capabilities(actor)
    tools: dict[str, list[str]] = {}
    for definition in definitions:
        if definition.capability in PUBLIC_CAPABILITIES and definition.capability not in allowed:
            tools.setdefault(definition.capability, []).append(definition.name)
    return [{"permission": scope, "label": permission_label(scope), "unlocks": sorted(names)}
            for scope, names in sorted(tools.items())]


def _expiry(days: int | None) -> str | None:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat(timespec="seconds") if days else None


def _is_expired(row: sqlite3.Row) -> bool:
    value = row["expires_at"]
    if not value:
        return False
    try:
        return datetime.fromisoformat(str(value)) <= datetime.now(UTC)
    except (TypeError, ValueError):
        return True


def is_usable(row: sqlite3.Row) -> bool:
    """Whether a stored client may act right now: switched on and not past its end date."""
    return bool(row["enabled"]) and not _is_expired(row)


class ClientAuthorizationService:
    """Persists external client identities; external clients cannot self-administer."""

    def __init__(self, store: PlatformStore | None = None) -> None:
        self.store = store or PlatformStore()

    def list_clients(self, *, actor: CapabilityActor, tenant_id: str | None = None) -> list[dict[str, Any]]:
        self._require_manager(actor)
        with self.store.connection() as db:
            if tenant_id is None:
                rows = db.execute("SELECT * FROM platform_clients ORDER BY created_at,id").fetchall()
            else:
                rows = db.execute("SELECT * FROM platform_clients WHERE tenant_id=? ORDER BY created_at,id", (tenant_id,)).fetchall()
        return [self._public(row) for row in rows]

    def get_client(self, client_id: str, *, actor: CapabilityActor) -> dict[str, Any]:
        self._require_manager(actor)
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM platform_clients WHERE id=?", (client_id,)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Client not found.")
        return self._public(row)

    def delete_client(self, client_id: str, *, actor: CapabilityActor, tenant_id: str | None = None) -> None:
        self._require_manager(actor)
        with self.store.connection() as db, db:
            if tenant_id is None:
                cursor = db.execute("DELETE FROM platform_clients WHERE id=?", (client_id,))
            else:
                cursor = db.execute("DELETE FROM platform_clients WHERE id=? AND tenant_id=?", (client_id, tenant_id))
            if cursor.rowcount != 1:
                raise PlatformNotFoundError("Client not found.")

    def create_client(
        self, value: ClientCreateInput | dict[str, Any], *, actor: CapabilityActor,
        tenant_id: str = "ten_default", project_ids: list[str] | None = None,
        on_behalf_of: str = "", owner_user_id: int | None = None,
    ) -> dict[str, Any]:
        self._require_manager(actor)
        payload = value if isinstance(value, ClientCreateInput) else _validated(ClientCreateInput, value)
        grants = self._normalize_grants(payload.permission_mode, payload.granted_capabilities)
        client_id = f"clt_{secrets.token_hex(12)}"
        token = f"lwc_{secrets.token_urlsafe(32)}"
        try:
            with self.store.connection() as db, db:
                db.execute(
                    "INSERT INTO platform_clients (id,name,client_type,permission_mode,granted_capabilities_json,token_hash,tenant_id,project_ids_json,on_behalf_of,audience,owner_user_id,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (client_id, payload.name, payload.client_type, payload.permission_mode, json.dumps(sorted(grants)), self._token_hash(token), tenant_id, json.dumps(sorted(set(project_ids or payload.project_ids))), on_behalf_of, payload.audience, owner_user_id, _expiry(payload.expires_in_days)),
                )
        except sqlite3.IntegrityError as exc:
            raise PlatformConflictError("A client with that name already exists.") from exc
        return self.get_client(client_id, actor=actor) | {"access_token": token}

    def update_client(self, client_id: str, value: ClientUpdateInput | dict[str, Any], *, actor: CapabilityActor) -> dict[str, Any]:
        self._require_manager(actor)
        payload = value if isinstance(value, ClientUpdateInput) else _validated(ClientUpdateInput, value)
        with self.store.connection() as db, db:
            row = db.execute("SELECT * FROM platform_clients WHERE id=?", (client_id,)).fetchone()
            if row is None:
                raise PlatformNotFoundError("Client not found.")
            mode = payload.permission_mode or str(row["permission_mode"])
            existing_grants = json.loads(str(row["granted_capabilities_json"] or "[]"))
            grants = self._normalize_grants(mode, payload.granted_capabilities if payload.granted_capabilities is not None else existing_grants)
            fields, params = ["permission_mode=?", "granted_capabilities_json=?"], [mode, json.dumps(sorted(grants))]
            if payload.name is not None:
                fields.append("name=?")
                params.append(payload.name)
            if payload.enabled is not None:
                fields.append("enabled=?")
                params.append(int(payload.enabled))
            if payload.expires_in_days is not None:
                fields.append("expires_at=?")
                params.append(_expiry(payload.expires_in_days))
            try:
                db.execute(f"UPDATE platform_clients SET {', '.join(fields)},updated_at=CURRENT_TIMESTAMP WHERE id=?", (*params, client_id))
            except sqlite3.IntegrityError as exc:
                raise PlatformConflictError("A client with that name already exists.") from exc
        return self.get_client(client_id, actor=actor)

    def disable_clients_of(self, user_id: int, email: str, *, actor: CapabilityActor) -> int:
        """Turn off every key this person created. Keys from before owners were recorded match by email."""
        self._require_manager(actor)
        with self.store.connection() as db, db:
            return int(db.execute(
                "UPDATE platform_clients SET enabled=0,updated_at=CURRENT_TIMESTAMP WHERE enabled=1"
                " AND (owner_user_id=? OR (owner_user_id IS NULL AND on_behalf_of<>'' AND lower(on_behalf_of)=?))",
                (int(user_id), email.strip().lower()),
            ).rowcount)

    def authenticate(self, token: str, *, audience: str | None = None) -> CapabilityActor:
        if not token or not token.startswith("lwc_"):
            raise PlatformOperationError("Client authentication failed.")
        candidate_hash = self._token_hash(token)
        with self.store.connection() as db, db:
            row = db.execute("SELECT * FROM platform_clients WHERE token_hash=?", (candidate_hash,)).fetchone()
            if row is None or not is_usable(row) or (audience and str(row["audience"] or "mcp") != audience):
                raise PlatformOperationError("Client authentication failed.")
            db.execute("UPDATE platform_clients SET last_authenticated_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
        return CapabilityActor(
            client_id=str(row["id"]), name=str(row["name"]), client_type=str(row["client_type"]),
            permission_mode=str(row["permission_mode"]),
            granted_capabilities=frozenset(json.loads(str(row["granted_capabilities_json"] or "[]"))),
            tenant_id=str(row["tenant_id"] or "ten_default"),
            project_ids=tuple(json.loads(str(row["project_ids_json"] or "[]"))),
            on_behalf_of=str(row["on_behalf_of"] or ""),
        )

    def resolve_actor(self, client_id: str) -> CapabilityActor:
        """Resolve the current persisted policy after transport authentication."""
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM platform_clients WHERE id=?", (client_id,)).fetchone()
        if row is None or not is_usable(row):
            raise PlatformOperationError("Client authentication failed.")
        return CapabilityActor(
            client_id=str(row["id"]), name=str(row["name"]), client_type=str(row["client_type"]),
            permission_mode=str(row["permission_mode"]),
            granted_capabilities=frozenset(json.loads(str(row["granted_capabilities_json"] or "[]"))),
            tenant_id=str(row["tenant_id"] or "ten_default"),
            project_ids=tuple(json.loads(str(row["project_ids_json"] or "[]"))),
            on_behalf_of=str(row["on_behalf_of"] or ""),
        )

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_grants(mode: str, values: list[str]) -> frozenset[str]:
        candidate = frozenset(str(item) for item in values)
        unknown = candidate - PUBLIC_CAPABILITIES
        if unknown:
            raise PlatformValidationError("Only known public capabilities may be granted to an external client.")
        if mode == "full":
            if candidate:
                raise PlatformValidationError("Full Access clients do not accept custom capability grants.")
            return frozenset()
        if mode not in {"restricted", "custom"}:
            raise PlatformValidationError("Unsupported permission mode.")
        return candidate

    @staticmethod
    def _require_manager(actor: CapabilityActor) -> None:
        if not actor.internal or "capabilities:internal" not in actor.granted_capabilities:
            raise PlatformOperationError("Client records may only be managed by the platform administrator.")

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]), "name": str(row["name"]), "type": str(row["client_type"]),
            "audience": str(row["audience"] or "mcp"),
            "permission_mode": str(row["permission_mode"]),
            "granted_capabilities": json.loads(str(row["granted_capabilities_json"] or "[]")),
            "enabled": bool(row["enabled"]), "created_at": row["created_at"],
            "updated_at": row["updated_at"], "last_authenticated_at": row["last_authenticated_at"],
            "tenant_id": str(row["tenant_id"] or "ten_default"),
            "project_ids": json.loads(str(row["project_ids_json"] or "[]")),
            "on_behalf_of": str(row["on_behalf_of"] or ""),
            "expires_at": row["expires_at"], "expired": _is_expired(row),
        }
