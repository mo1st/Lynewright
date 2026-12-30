"""Tables, settings and small shared parts of the apps service (see docs/architecture/apps.md)."""
from __future__ import annotations

from collections.abc import Iterable
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Any

from execution_contracts.apps import AppCommand, AppHelperCapabilities, AppPlan

from app.config import get_settings
from app.services.platform_services import (
    CredentialService, PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore,
    PlatformValidationError,
)

# Every number that bounds apps: environment name -> (default, smallest, largest). All are read at call time.
SETTINGS: dict[str, tuple[int, int, int]] = {
    "LYNEWRIGHT_APP_KEEP_VERSIONS": (3, 1, 50),
    "LYNEWRIGHT_APPS_PER_PROJECT": (20, 0, 10_000),
    "LYNEWRIGHT_APPS_TOTAL": (100, 0, 100_000),
    "LYNEWRIGHT_APP_MAX_MEMORY_MB": (4096, 64, 65_536),
    "LYNEWRIGHT_APP_MAX_CPU_MILLIS": (4000, 100, 16_000),
    "LYNEWRIGHT_APP_MAX_DATA_MB": (10_240, 0, 1_048_576),
    "LYNEWRIGHT_APPS_PROJECT_MEMORY_MB": (8192, 64, 1_048_576),
    "LYNEWRIGHT_APPS_TOTAL_MEMORY_MB": (32_768, 64, 10_485_760),
    # One app may take at most this part of the memory that a computer offers for apps.
    "LYNEWRIGHT_APP_COMPUTER_SHARE_PERCENT": (75, 1, 100),
    "LYNEWRIGHT_APP_MIN_FREE_DISK_MB": (2048, 0, 1_048_576),
    "LYNEWRIGHT_APP_COMPUTER_SILENT_SECONDS": (120, 20, 86_400),
    "LYNEWRIGHT_APP_LEASE_SECONDS": (120, 15, 3600),
    "LYNEWRIGHT_APP_ORDER_ATTEMPTS": (3, 1, 20),
    "LYNEWRIGHT_APP_SOURCE_PROJECT_MB": (1000, 1, 1_000_000),
    "LYNEWRIGHT_APP_SOURCE_TOTAL_MB": (5000, 1, 10_000_000),
    "LYNEWRIGHT_APP_FILES_MAX": (400, 1, 10_000),
    "LYNEWRIGHT_APP_FILES_MAX_KB": (4000, 1, 20_000),
    "LYNEWRIGHT_APP_CALL_TIMEOUT_SECONDS": (120, 1, 300),
    "LYNEWRIGHT_APP_CALL_PICKUP_SECONDS": (20, 1, 300),
    "LYNEWRIGHT_APP_CALLS_PER_APP": (16, 1, 1000),
    "LYNEWRIGHT_APP_CALLS_PER_HELPER": (64, 1, 10_000),
    "LYNEWRIGHT_APP_TICKET_SECONDS": (60, 5, 3600),
    "LYNEWRIGHT_APP_SESSION_SECONDS": (28_800, 60, 2_592_000),
    "LYNEWRIGHT_APP_COMPUTER_CODE_SECONDS": (900, 60, 86_400),
    "LYNEWRIGHT_APP_EVENTS_KEPT": (200, 10, 100_000),
}
APPS_ENABLED = "LYNEWRIGHT_APPS_ENABLED"
RUNNING_STATES = frozenset({"starting", "running", "unhealthy", "waiting_to_restart"})
DRAFT_STATES = frozenset({"draft", "waiting_for_approval"})
WORKING_STATES = frozenset({"queued", "building", "built"})
NO_HELPER = "Connect a computer that can run apps."


def setting(name: str) -> int:
    default, smallest, largest = SETTINGS[name]
    try:
        value = int(os.getenv(name, "").strip() or default)
    except ValueError:
        value = default
    return max(smallest, min(largest, value))


def apps_enabled() -> bool:
    return os.getenv(APPS_ENABLED, "1").strip().lower() not in {"0", "false", "no", "off"}


def require_enabled() -> None:
    if not apps_enabled():
        raise PlatformOperationError(f"Apps are switched off on this server ({APPS_ENABLED}=0).")


def new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(12)


def data_folder() -> Path:
    """Managed files of apps: source archives and the large parts of calls."""
    return get_settings().database_path.resolve().parent / "apps"


_TABLES = """
CREATE TABLE IF NOT EXISTS apps (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
    slug TEXT NOT NULL, name TEXT NOT NULL, about TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL, desired TEXT NOT NULL DEFAULT 'running',
    current_version TEXT, helper_id TEXT, open_mode TEXT NOT NULL DEFAULT 'private',
    integration_id TEXT, connected_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, removed_at REAL,
    UNIQUE (tenant_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_apps_project ON apps(tenant_id, project_id, removed_at);
CREATE INDEX IF NOT EXISTS idx_apps_helper ON apps(helper_id);
CREATE TABLE IF NOT EXISTS app_versions (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, app_id TEXT NOT NULL,
    number INTEGER NOT NULL, plan_json TEXT NOT NULL DEFAULT '', plan_sha256 TEXT NOT NULL DEFAULT '',
    plan_edited INTEGER NOT NULL DEFAULT 0, notes_json TEXT NOT NULL DEFAULT '{}',
    source_path TEXT NOT NULL, source_sha256 TEXT NOT NULL, source_bytes INTEGER NOT NULL,
    source_commit TEXT NOT NULL DEFAULT '', commands_json TEXT NOT NULL DEFAULT '[]', help_sha256 TEXT NOT NULL DEFAULT '',
    image_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
    approved_by TEXT, approved_at REAL, error_code TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
    log_tail TEXT NOT NULL DEFAULT '', restarts INTEGER NOT NULL DEFAULT 0, memory_mb INTEGER, cpu_percent REAL,
    observed_at REAL, created_at REAL NOT NULL,
    -- What was changed by hand since Lynewright worked it out, and the computer that an administrator let have the credentials.
    changed_json TEXT NOT NULL DEFAULT '{}', credentials_for TEXT NOT NULL DEFAULT '',
    -- What each command did when the version was approved, or when it was read from the help text of the approved program.
    approved_commands_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (app_id, number)
);
CREATE INDEX IF NOT EXISTS idx_app_versions_source ON app_versions(source_sha256);
CREATE TABLE IF NOT EXISTS app_orders (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
    app_id TEXT NOT NULL, version_id TEXT NOT NULL, helper_id TEXT NOT NULL, action TEXT NOT NULL,
    state TEXT NOT NULL, lease_id TEXT, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
    remove_data INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_app_orders_helper ON app_orders(helper_id, state);
CREATE INDEX IF NOT EXISTS idx_app_orders_app ON app_orders(app_id, state);
CREATE TABLE IF NOT EXISTS app_calls (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
    app_id TEXT NOT NULL, helper_id TEXT NOT NULL, state TEXT NOT NULL, lease_id TEXT,
    call_json TEXT NOT NULL DEFAULT '', answer_json TEXT NOT NULL DEFAULT '',
    body_path TEXT NOT NULL DEFAULT '', answer_path TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL, taken_at REAL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_calls_helper ON app_calls(helper_id, state);
CREATE TABLE IF NOT EXISTS app_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
    app_id TEXT NOT NULL, kind TEXT NOT NULL, detail_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_events_app ON app_events(app_id, id);
CREATE TABLE IF NOT EXISTS app_helpers (
    helper_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT '',
    capabilities_json TEXT NOT NULL DEFAULT '', received_at REAL, seen_at REAL
);
CREATE TABLE IF NOT EXISTS app_helper_codes (
    code_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, name TEXT NOT NULL,
    created_by TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS app_tickets (
    ticket_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, app_id TEXT NOT NULL,
    opened_by TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL
);
"""
APP_TABLES = ("app_versions", "app_orders", "app_calls", "app_events", "app_tickets")


def ensure_schema(db: sqlite3.Connection) -> None:
    from app.services.integration_deployments import IntegrationDeployments

    if db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('app_tickets','deployment_workers')").fetchone()[0] == 2:
        return
    IntegrationDeployments.schema(db)
    db.executescript(_TABLES)
    db.commit()


def dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def load(text: Any, default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def add_event(db: sqlite3.Connection, app: Any, kind: str, **detail: Any) -> None:
    db.execute("INSERT INTO app_events(tenant_id,project_id,app_id,kind,detail_json,created_at) VALUES(?,?,?,?,?,?)",
               (app["tenant_id"], app["project_id"], app["id"], kind, dump(detail), time.time()))
    db.execute("""DELETE FROM app_events WHERE app_id=? AND id <= (
        SELECT id FROM app_events WHERE app_id=? ORDER BY id DESC LIMIT 1 OFFSET ?)""",
               (app["id"], app["id"], setting("LYNEWRIGHT_APP_EVENTS_KEPT")))


def app_row(db: sqlite3.Connection, app_id: str, *, tenant_id: str, project_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM apps WHERE id=? AND tenant_id=? AND project_id=? AND removed_at IS NULL",
                     (str(app_id), tenant_id, project_id)).fetchone()
    if row is None:
        raise PlatformNotFoundError("There is no such app in this project.")
    return row


def version_row(db: sqlite3.Connection, app_id: str, version_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM app_versions WHERE id=? AND app_id=?", (str(version_id or ""), app_id)).fetchone()
    if row is None:
        raise PlatformNotFoundError("This version does not belong to the app.")
    return row


def newest_version(db: sqlite3.Connection, app_id: str) -> sqlite3.Row:
    return db.execute("SELECT * FROM app_versions WHERE app_id=? ORDER BY number DESC LIMIT 1", (app_id,)).fetchone()


def plan_of(version: Any) -> AppPlan | None:
    return AppPlan.model_validate_json(version["plan_json"]) if version["plan_json"] else None


def commands_of(version: Any) -> list[AppCommand]:
    return [AppCommand.model_validate(item) for item in load(version["commands_json"], [])]


def command_hashes(commands: Iterable[AppCommand]) -> dict[str, str]:
    """What each offered command does, by its ID. Only explanations are left out."""
    def bare(specs: dict[str, Any]) -> dict[str, Any]:
        return {name: {key: value for key, value in spec.items() if key not in {"description", "title"}} if isinstance(spec, dict) else spec
                for name, spec in specs.items()}

    return {item.id: hashlib.sha256(json.dumps(
        [item.argv, bare(item.params), bare(item.inputs), item.outputs, item.limits], sort_keys=True).encode()).hexdigest()
        for item in commands if item.enabled}


def commands_sha256(version: Any) -> str:
    """The commands of a version as they were shown to a person. Nothing while it has none."""
    commands = load(version["commands_json"], [])
    return hashlib.sha256(json.dumps(commands, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest() if commands else ""


def changed_commands(version: Any) -> list[str]:
    """Commands that do something else now than when the version was approved, or came later."""
    if version["approved_at"] is None:
        return []
    approved = load(version["approved_commands_json"], {})
    return sorted(name for name, digest in command_hashes(commands_of(version)).items() if approved.get(name) != digest)


def sync_state(db: sqlite3.Connection, app_id: str) -> str:
    """The state of an app is the state of the version in use, or of the newest one while none is."""
    row = db.execute("SELECT state,current_version FROM apps WHERE id=?", (app_id,)).fetchone()
    version = (db.execute("SELECT state FROM app_versions WHERE id=?", (row["current_version"],)).fetchone()
               if row["current_version"] else None) or newest_version(db, app_id)
    state = str(version["state"])
    # "built" is a moment between two orders, not something a person needs to know.
    state = "starting" if state == "built" else state
    if state != row["state"]:
        db.execute("UPDATE apps SET state=?,updated_at=? WHERE id=?", (state, time.time(), app_id))
    return state


def secret_values(store: PlatformStore, plan: AppPlan | None) -> dict[str, str]:
    """The stored credentials a plan names. Read for one request or one redaction and never kept."""
    values: dict[str, str] = {}
    for item in plan.secrets if plan else []:
        def take(secret: str, name: str = item.name) -> None:
            values[name] = secret
        try:
            CredentialService(store).use(item.credential_ref, take)
        except PlatformNotFoundError as exc:
            raise PlatformConflictError(
                f"The stored credential {item.credential_ref} is missing. Add it under Settings > Credentials.") from exc
    return values


def known_secrets(store: PlatformStore, plan: AppPlan | None) -> list[str]:
    """Values to blank out of what comes back. A credential that is gone meanwhile cannot be looked for."""
    found: list[str] = []
    for item in plan.secrets if plan else []:
        try:
            CredentialService(store).use(item.credential_ref, lambda secret: found.append(secret))
        except PlatformNotFoundError:
            continue
    return sorted((value for value in found if len(value) >= 4), key=len, reverse=True)


def redact(text: str, values: Iterable[str]) -> str:
    from app.services.integration_file import IntegrationFileService

    for value in values:
        text = text.replace(value, "[hidden]")
        for line in value.splitlines():
            if len(line.strip()) >= 8:
                text = text.replace(line.strip(), "[hidden]")
    return IntegrationFileService.redact_untrusted_text(text)


# ---- helpers as rows


def capabilities_of(row: Any) -> AppHelperCapabilities | None:
    try:
        return AppHelperCapabilities.model_validate_json(row["capabilities_json"]) if row["capabilities_json"] else None
    except ValueError:
        return None


def helper_rows(db: sqlite3.Connection, tenant_id: str) -> list[sqlite3.Row]:
    return db.execute(
        """SELECT w.id,w.name,w.enabled,w.created_at,h.project_id,h.capabilities_json,h.received_at,h.seen_at
           FROM app_helpers h JOIN deployment_workers w ON w.id=h.helper_id AND w.tenant_id=h.tenant_id
           WHERE h.tenant_id=? AND w.enabled=1 ORDER BY w.created_at,w.id""", (tenant_id,)).fetchall()


def is_silent(row: Any, now: float | None = None) -> bool:
    return float(row["seen_at"] or 0) < (now or time.time()) - setting("LYNEWRIGHT_APP_COMPUTER_SILENT_SECONDS")


def promised_memory(db: sqlite3.Connection, where: str, values: tuple[Any, ...], *, except_app: str = "") -> int:
    """Memory of all approved apps that are meant to run, whether or not they are up at this moment."""
    total = 0
    for row in db.execute(
        f"""SELECT a.id,(SELECT v.plan_json FROM app_versions v WHERE v.app_id=a.id AND v.approved_at IS NOT NULL
                         AND v.plan_json<>'' AND v.state<>'failed' ORDER BY v.number DESC LIMIT 1) plan
            FROM apps a WHERE a.removed_at IS NULL AND a.desired='running' AND a.id<>? AND {where}""",
        (except_app, *values)).fetchall():
        plan = load(row["plan"], {})
        if plan:
            total += int((plan.get("limits") or {}).get("memory_mb") or 0)
    return total


def clean_text(value: Any, *, label: str, largest: int, required: bool = False) -> str:
    text = str(value or "").strip()
    if len(text) > largest or any(ord(letter) < 32 and letter not in "\n\t" for letter in text):
        raise PlatformValidationError(f"{label} must be plain text of at most {largest} letters.")
    if required and not text:
        raise PlatformValidationError(f"{label} is missing.")
    return text


def slug_for(db: sqlite3.Connection, tenant_id: str, name: str) -> str:
    """A host name for the app: letters and digits of its name, with a number when it is taken."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    base = base if re.match(r"[a-z]", base) else f"app-{base}".strip("-")
    base = (base[:32].rstrip("-") or "app").ljust(3, "x")
    for number in range(1, 10_000):
        slug = base if number == 1 else f"{base}-{number}"
        if db.execute("SELECT 1 FROM apps WHERE tenant_id=? AND slug=?", (tenant_id, slug)).fetchone() is None:
            return slug
    raise PlatformConflictError("Choose another name for the app.")
