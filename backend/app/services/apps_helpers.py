"""The computers that run apps: how they join, which one is chosen, the work they take and what they report.

A helper calls the server and signs in with the token of a deployment worker. It is trusted with the apps
that were given to it and with nothing else: every request is checked against its own identity.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any
import uuid

from execution_contracts.apps import AppCommand, AppHelperCapabilities, AppOrder, AppPlan, AppReport, AppWanted, AppWantedAnswer

from app.services import apps_sources
from app.services.apps_store import (
    APP_TABLES, NO_HELPER, RUNNING_STATES, add_event, capabilities_of, clean_text, command_hashes, dump, ensure_schema,
    helper_rows, is_silent, known_secrets, load, new_id, plan_of, promised_memory, redact, require_enabled, secret_values,
    setting, sync_state, version_row,
)
from app.services.credential_access import not_allowed, refused
from app.services.integration_deployments import DISABLED_WORKERS
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError, build_revision,
)
from app.services.work_watch import pending_probe, signal_change

# What a waiting claim is woken for; the claims themselves decide what is handed out.
ORDER_PROBE = pending_probe("SELECT helper_id AS key,id AS token FROM app_orders WHERE state='queued' ORDER BY id", DISABLED_WORKERS)
# The helper says so when it lost the values that it never writes down, for example after a restart of the computer.
NEEDS_SECRETS = "secrets_needed"
IMAGE_MISSING = "image_missing"
_SEEN_EVERY = 10.0
# Nobody can say later whether the person behind an assistant may still open an app, so its links last for a shorter time.
_ASSISTANT_SESSION_SECONDS = 3600
_FINAL = {"build": {"built", "failed"}, "start": {"running", "stopped", "failed"}, "restart": {"running", "stopped", "failed"},
          "stop": {"stopped", "failed"}, "remove": {"removed", "failed"}}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _may_open(db: sqlite3.Connection, tenant_id: str, person: str) -> bool:
    """Whether someone who opened a private app (``user:<number>``) still belongs to its people. Others cannot be looked up."""
    kind, _, number = person.partition(":")
    if kind != "user" or not (number.isascii() and number.isdigit()) or len(number) > 18:
        return True
    return db.execute("""SELECT 1 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id JOIN users u ON u.id=m.user_id
                         WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND t.status='active' AND u.is_active=1""",
                      (tenant_id, int(number))).fetchone() is not None


def _when(moment: Any) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(moment))) if moment else "never"


# ---- choosing


def shortcomings(db: sqlite3.Connection, row: Any, plan: AppPlan | None = None, *, app_id: str = "") -> list[str]:
    """Why this computer cannot take work now, in plain words. Empty when it can."""
    capabilities = capabilities_of(row)
    if capabilities is None:
        return ["it is not set up completely yet"]
    if is_silent(row):
        return [f"it has not answered since {_when(row['seen_at'])}"]
    if not capabilities.ready:
        return list(capabilities.problems) or ["it could not prove that its limits work"]
    found: list[str] = []
    used = promised_memory(db, "a.helper_id=?", (row["id"],), except_app=app_id)
    here = db.execute("SELECT COUNT(*) FROM apps WHERE helper_id=? AND removed_at IS NULL AND desired='running' AND id<>?",
                      (row["id"], app_id)).fetchone()[0]
    if int(here) >= capabilities.max_apps:
        found.append(f"it already runs {capabilities.max_apps} apps")
    if capabilities.disk_free_mb < setting("LYNEWRIGHT_APP_MIN_FREE_DISK_MB"):
        found.append(f"its disk is nearly full ({capabilities.disk_free_mb} MB free)")
    if plan is not None:
        share = capabilities.memory_mb * setting("LYNEWRIGHT_APP_COMPUTER_SHARE_PERCENT") // 100
        if plan.limits.memory_mb > share:
            found.append(f"the app wants {plan.limits.memory_mb} MB of memory and one app may use at most {share} MB there")
        elif plan.limits.memory_mb > capabilities.memory_mb - used:
            found.append(f"only {max(0, capabilities.memory_mb - used)} MB of its memory are free and the app wants {plan.limits.memory_mb} MB")
        if plan.limits.build_memory_mb > capabilities.memory_mb:
            found.append(f"building the app wants {plan.limits.build_memory_mb} MB of memory and it has {capabilities.memory_mb} MB")
        if plan.limits.cpu_millis > capabilities.cpu_millis:
            found.append("the app wants more processor time than it has")
        if plan.limits.build_disk_mb > capabilities.disk_free_mb:
            found.append(f"building the app wants {plan.limits.build_disk_mb} MB of disk space and {capabilities.disk_free_mb} MB are free")
    return found


def serves(row: Any, project_id: str) -> bool:
    """A computer runs the apps of the project that it was connected for, or of the whole workspace."""
    return not row["project_id"] or not project_id or row["project_id"] == project_id


def choose(db: sqlite3.Connection, app: Any, plan: AppPlan) -> str:
    """The computer for this app. It stays where its data is; a new one goes where most memory is free."""
    everywhere = helper_rows(db, app["tenant_id"])
    rows = [row for row in everywhere if serves(row, app["project_id"])]
    own = next((row for row in rows if row["id"] == app["helper_id"]), None)
    candidates = [own] if own is not None else rows
    problems: list[str] = []
    fitting: list[tuple[int, str]] = []
    for row in candidates:
        found = shortcomings(db, row, plan, app_id=app["id"])
        if found:
            problems.append(f"{row['name']}: {'; '.join(found)}.")
        else:
            free = capabilities_of(row).memory_mb - promised_memory(db, "a.helper_id=?", (row["id"],), except_app=app["id"])
            fitting.append((-free, str(row["id"])))
    if fitting:
        return min(fitting)[1]
    if own is not None:
        raise PlatformConflictError(f"The computer that holds this app cannot take it now. {problems[0]}")
    raise PlatformConflictError(" ".join([NO_HELPER, *(problems or [
        "The connected ones belong to other projects. An administrator adds one for this project under Apps > Computers." if everywhere else
        "None is connected yet. An administrator adds one under Apps > Computers."])]))


# ---- orders


def add_order(db: sqlite3.Connection, app: Any, version: Any, action: str, *, helper_id: str, remove_data: bool = False) -> str:
    order_id = new_id("apo_")
    db.execute("""INSERT INTO app_orders(id,tenant_id,project_id,app_id,version_id,helper_id,action,state,remove_data,created_at)
                  VALUES(?,?,?,?,?,?,?,'queued',?,?)""",
               (order_id, app["tenant_id"], app["project_id"], app["id"], version["id"], helper_id, action, int(remove_data), time.time()))
    return order_id


def cancel_orders(db: sqlite3.Connection, app_id: str, *, version_id: str = "", actions: tuple[str, ...] = ()) -> int:
    """A helper that works on a cancelled order learns it from its next lease request and stops."""
    names = f" AND action IN ({','.join('?' * len(actions))})" if actions else ""
    return db.execute(
        f"""UPDATE app_orders SET state='failed',lease_id=NULL,finished_at=? WHERE app_id=? AND state IN ('queued','taken')
            AND (?='' OR version_id=?){names}""", (time.time(), app_id, version_id, version_id, *actions)).rowcount


def purge(db: sqlite3.Connection, app_id: str) -> None:
    """Forget an app completely, with its source files."""
    hashes = [row[0] for row in db.execute("SELECT source_sha256 FROM app_versions WHERE app_id=?", (app_id,)).fetchall()]
    for table in APP_TABLES:
        db.execute(f"DELETE FROM {table} WHERE app_id=?", (app_id,))
    db.execute("DELETE FROM apps WHERE id=?", (app_id,))
    apps_sources.drop_unused(db, *hashes)


def prune_versions(db: sqlite3.Connection, app: Any) -> None:
    """Keep the version in use, what is in work, and the newest finished ones."""
    keep = setting("LYNEWRIGHT_APP_KEEP_VERSIONS")
    current = db.execute("SELECT current_version FROM apps WHERE id=?", (app["id"],)).fetchone()[0]
    rows = db.execute("SELECT id,state,source_sha256 FROM app_versions WHERE app_id=? ORDER BY number DESC", (app["id"],)).fetchall()
    settled = [row for row in rows if row["id"] != current and row["state"] in {"stopped", "failed"}]
    gone = settled[max(0, keep - 1):]
    for row in gone:
        db.execute("DELETE FROM app_orders WHERE version_id=?", (row["id"],))
        db.execute("DELETE FROM app_versions WHERE id=?", (row["id"],))
    apps_sources.drop_unused(db, *(row["source_sha256"] for row in gone))


def let_go(db: sqlite3.Connection, helper_id: str) -> None:
    """The apps of a computer that was taken out. They stay here, approved, and can be built on another one."""
    db.execute("UPDATE app_orders SET state='failed',lease_id=NULL,finished_at=? WHERE helper_id=? AND state IN ('queued','taken')",
               (time.time(), helper_id))
    for app in db.execute("SELECT * FROM apps WHERE helper_id=?", (helper_id,)).fetchall():
        if app["removed_at"] is not None:
            purge(db, app["id"])
            continue
        db.execute("""UPDATE app_versions SET state='failed',error_code='helper_removed',image_id='',
                      error='The computer that ran this app was removed.' WHERE app_id=? AND approved_at IS NOT NULL""", (app["id"],))
        add_event(db, app, "helper_removed")
        sync_state(db, app["id"])


class AppHelpers:
    def __init__(self, store: PlatformStore | None = None) -> None:
        self.store = store or PlatformStore()

    # ---- joining

    def enrol_code(self, *, tenant_id: str, project_id: str, name: str, actor: str) -> dict[str, Any]:
        """A code that works once and for a short time, so that no lasting token lands in a command history.

        Without a ``project_id`` the computer runs the apps of every project of the workspace.
        """
        require_enabled()
        label, now = clean_text(name, label="The name of the computer", largest=100, required=True), time.time()
        code, life = secrets.token_urlsafe(24), setting("LYNEWRIGHT_APP_COMPUTER_CODE_SECONDS")
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("DELETE FROM app_helper_codes WHERE expires_at<?", (now,))
                db.execute("INSERT INTO app_helper_codes VALUES(?,?,?,?,?,?,?)",
                           (_hash(code), tenant_id, project_id, label, actor, now, now + life))
        return {"code": code, "name": label, "expires_at": now + life}

    def enrol(self, code: str) -> dict[str, Any]:
        require_enabled()
        token, helper_id, now = "dwt_" + secrets.token_urlsafe(40), "dw_" + uuid.uuid4().hex, time.time()
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM app_helper_codes WHERE code_hash=?", (_hash(str(code)),)).fetchone()
                if row is None or row["expires_at"] < now:
                    raise PlatformNotFoundError("This code was used already or is too old. Ask for a new one under Apps > Computers.")
                db.execute("DELETE FROM app_helper_codes WHERE code_hash=?", (row["code_hash"],))
                db.execute("INSERT INTO deployment_workers(id,tenant_id,name,token_hash,base_image,created_at) VALUES(?,?,?,?,'',?)",
                           (helper_id, row["tenant_id"], row["name"], _hash(token), now))
                db.execute("INSERT INTO app_helpers(helper_id,tenant_id,project_id) VALUES(?,?,?)",
                           (helper_id, row["tenant_id"], row["project_id"]))
        return {"token": token, "helper_id": helper_id}

    def authenticate(self, token: str) -> dict[str, str]:
        require_enabled()
        with self.store.connection() as db:
            ensure_schema(db)
            # Workers that deploy integrations have the same kind of token. Only one that joined as a computer for apps counts here.
            row = db.execute("""SELECT w.id,w.tenant_id,h.seen_at FROM deployment_workers w JOIN app_helpers h ON h.helper_id=w.id AND h.tenant_id=w.tenant_id
                                WHERE w.token_hash=? AND w.enabled=1""", (_hash(str(token)),)).fetchone()
            if row is None:
                raise PlatformNotFoundError("The sign-in of this computer is not valid.")
            if row["seen_at"] is not None and row["seen_at"] < time.time() - _SEEN_EVERY:
                with db:
                    db.execute("UPDATE app_helpers SET seen_at=? WHERE helper_id=?", (time.time(), row["id"]))
                    db.execute("UPDATE deployment_workers SET last_seen=? WHERE id=?", (time.time(), row["id"]))
        return {"id": str(row["id"]), "tenant_id": str(row["tenant_id"])}

    def revoke(self, helper_id: str, *, tenant_id: str) -> dict[str, Any]:
        """Take a computer out. Apps that were on it can be started again on another one, without their data."""
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM app_helpers WHERE helper_id=? AND tenant_id=?", (helper_id, tenant_id)).fetchone() is None:
                    raise PlatformNotFoundError("There is no such computer.")
                db.execute("UPDATE deployment_workers SET enabled=0 WHERE id=? AND tenant_id=?", (helper_id, tenant_id))
                let_go(db, helper_id)
        signal_change(self.store)
        return {"helper_id": helper_id, "removed": True}

    def list(self, *, tenant_id: str, project_id: str = "") -> list[dict[str, Any]]:
        with self.store.connection() as db:
            ensure_schema(db)
            result = []
            for row in helper_rows(db, tenant_id):
                capabilities = capabilities_of(row)
                problems = shortcomings(db, row) if serves(row, project_id) else ["it was connected for another project"]
                result.append({
                    "helper_id": row["id"], "name": row["name"], "ready": not problems, "problems": problems,
                    "connected": capabilities is not None and not is_silent(row), "seen_at": row["seen_at"],
                    "platform": capabilities.platform if capabilities else "",
                    "apps": int(db.execute("SELECT COUNT(*) FROM apps WHERE helper_id=? AND removed_at IS NULL", (row["id"],)).fetchone()[0]),
                    "running_apps": capabilities.running_apps if capabilities else 0,
                    "max_apps": capabilities.max_apps if capabilities else 0,
                    "memory_mb": capabilities.memory_mb if capabilities else 0,
                    "memory_used_mb": capabilities.memory_used_mb if capabilities else 0,
                    "memory_promised_mb": promised_memory(db, "a.helper_id=?", (row["id"],)),
                    "cpu_millis": capabilities.cpu_millis if capabilities else 0,
                    "disk_free_mb": capabilities.disk_free_mb if capabilities else 0,
                    "opens_apps": bool(capabilities and capabilities.open_base),
                })
        return result

    # ---- what the helper asks for

    def capabilities(self, identity: dict[str, str], report: AppHelperCapabilities) -> dict[str, bool]:
        if report.helper_id != identity["id"]:
            raise PlatformValidationError("The report names another computer.")
        now = time.time()
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("UPDATE app_helpers SET capabilities_json=?,received_at=?,seen_at=? WHERE helper_id=? AND tenant_id=?",
                           (report.model_dump_json(), now, now, identity["id"], identity["tenant_id"]))
        return {"accepted": True}

    def claim_order(self, identity: dict[str, str]) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connection() as db:
            ensure_schema(db)
            # An idle look only reads: no write lock unless there is something to hand out or to take back.
            if db.execute("SELECT 1 FROM app_orders WHERE helper_id=? AND (state='queued' OR (state='taken' AND lease_until<?)) LIMIT 1",
                          (identity["id"], now)).fetchone() is None:
                return None
            with db:
                db.execute("BEGIN IMMEDIATE")
                settle_orders(db, helper_id=identity["id"])
                for row in db.execute(
                    """SELECT o.* FROM app_orders o WHERE o.helper_id=? AND o.state='queued' AND NOT EXISTS (
                         SELECT 1 FROM app_orders t WHERE t.app_id=o.app_id AND t.state='taken' AND (t.version_id=o.version_id OR o.action='remove'))
                       ORDER BY o.created_at,o.rowid""", (identity["id"],)).fetchall():
                    try:
                        order = _order(db, row)
                    except (ValueError, PlatformNotFoundError):
                        fail_order(db, row, "order_not_valid", "The recorded plan could not be read. Create the app again.")
                        continue
                    lease, until = secrets.token_hex(24), now + setting("LYNEWRIGHT_APP_LEASE_SECONDS")
                    db.execute("UPDATE app_orders SET state='taken',lease_id=?,lease_until=?,attempts=attempts+1 WHERE id=?",
                               (lease, until, row["id"]))
                    return {"order": order.model_dump(mode="json"), "lease_id": lease, "lease_until": until}
        return None

    @staticmethod
    def _taken(db: sqlite3.Connection, identity: dict[str, str], order_id: str, lease_id: str) -> Any:
        row = db.execute("SELECT * FROM app_orders WHERE id=? AND helper_id=? AND state='taken'", (order_id, identity["id"])).fetchone()
        return row if row is not None and hmac.compare_digest(str(row["lease_id"] or ""), str(lease_id or "")) else None

    def _require_taken(self, db: sqlite3.Connection, identity: dict[str, str], order_id: str, lease_id: str) -> Any:
        ensure_schema(db)
        row = self._taken(db, identity, order_id, lease_id)
        if row is None or row["lease_until"] < time.time():
            raise PlatformConflictError("This work was cancelled or given out again.")
        return row

    def lease(self, identity: dict[str, str], order_id: str, lease_id: str) -> dict[str, Any]:
        until = time.time() + setting("LYNEWRIGHT_APP_LEASE_SECONDS")
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                active = self._taken(db, identity, order_id, lease_id) is not None and db.execute(
                    "UPDATE app_orders SET lease_until=? WHERE id=? AND lease_id=? AND state='taken'", (until, order_id, lease_id)).rowcount == 1
        return {"active": active, "lease_until": until if active else 0}

    def source(self, identity: dict[str, str], order_id: str, lease_id: str) -> tuple[Path, str]:
        with self.store.connection() as db:
            order = self._require_taken(db, identity, order_id, lease_id)
            version = version_row(db, order["app_id"], order["version_id"])
        path = apps_sources.source_path(version["source_sha256"])
        if order["action"] != "build" or not path.is_file():
            raise PlatformNotFoundError("The source files are not available for this work.")
        return path, str(version["source_sha256"])

    def secrets(self, identity: dict[str, str], order_id: str, lease_id: str) -> dict[str, dict[str, str]]:
        with self.store.connection() as db:
            order = self._require_taken(db, identity, order_id, lease_id)
            if order["action"] not in {"start", "restart"}:
                raise PlatformValidationError("Secrets are given only when an app starts.")
            version = version_row(db, order["app_id"], order["version_id"])
            plan = plan_of(version)
            # Asked once more at the last moment: the permission of the workspace may have been taken back since the approval.
            closed = not_allowed(db, identity["tenant_id"], [item.credential_ref for item in plan.secrets]) if plan is not None else []
            if closed and version["credentials_for"] != identity["id"]:
                raise refused(closed)
        return {"values": secret_values(self.store, plan)}

    def wanted(self, identity: dict[str, str], visitors: list[str] | None = None) -> dict[str, Any]:
        """What should run on this computer, who may open it, and the images it may still need."""
        with self.store.connection() as db:
            ensure_schema(db)
            found = []
            for row in db.execute(
                """SELECT a.id app_id,a.slug,a.desired,a.open_mode,v.id version_id,v.image_id,v.plan_sha256 FROM apps a JOIN app_versions v ON v.id=a.current_version
                   WHERE a.helper_id=? AND a.tenant_id=? AND a.removed_at IS NULL AND v.image_id<>'' AND v.approved_at IS NOT NULL""",
                (identity["id"], identity["tenant_id"])).fetchall():
                images = [item[0] for item in db.execute(
                    "SELECT DISTINCT image_id FROM app_versions WHERE app_id=? AND image_id<>'' ORDER BY number DESC", (row["app_id"],)).fetchall()]
                found.append(AppWanted(keep_images=images, **{
                    key: row[key] for key in ("app_id", "version_id", "image_id", "plan_sha256", "desired", "slug", "open_mode")}))
            gone = [person for person in dict.fromkeys(visitors or []) if not _may_open(db, identity["tenant_id"], person)]
        return AppWantedAnswer(apps=found, gone=gone).model_dump(mode="json")

    # ---- reports

    def report(self, identity: dict[str, str], reports: list[AppReport], lease_id: str = "") -> dict[str, int]:
        prepared = [(item, self._readable(identity, item)) for item in reports]
        recorded = 0
        with self.store.connection() as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                for report, extra in prepared:
                    recorded += bool(extra is not None and self._record(db, identity, report, lease_id, extra))
        signal_change(self.store)
        for report, extra in prepared:
            if extra is not None and extra.get("follow"):
                self._follow(report.app_id)
        return {"recorded": recorded}

    def _follow(self, app_id: str) -> None:
        """A connected app has a new version: read its description again, outside this request of the helper."""
        def work() -> None:
            from app.services.apps_connect import AppConnections

            with self.store.connection() as db:
                app = db.execute("SELECT * FROM apps WHERE id=? AND removed_at IS NULL", (app_id,)).fetchone()
            if app is None:
                return
            try:
                AppConnections(self.store, tenant_id=app["tenant_id"], actor="app update").connect(
                    app_id, project_id=app["project_id"], refresh=True)
            except Exception as exc:  # The app runs; only its tools are older. The history says so.
                with self.store.connection() as db, db:
                    add_event(db, app, "connect_failed", error=str(exc)[:300])

        threading.Thread(target=work, name=f"app-connect-{app_id}", daemon=True).start()

    def _readable(self, identity: dict[str, str], report: AppReport) -> dict[str, Any] | None:
        """Everything slow or secret happens before the database is locked: known values are blanked out here."""
        with self.store.connection() as db:
            ensure_schema(db)
            row = db.execute("""SELECT v.*,a.slug FROM app_versions v JOIN apps a ON a.id=v.app_id
                                WHERE v.id=? AND a.id=? AND a.helper_id=? AND a.tenant_id=?""",
                             (report.version_id, report.app_id, identity["id"], identity["tenant_id"])).fetchone()
            before = db.execute("""SELECT * FROM app_versions WHERE app_id=? AND help_sha256<>'' AND id<>?
                                   ORDER BY number DESC LIMIT 1""", (report.app_id, report.version_id)).fetchone() if row else None
        if row is None:
            return None
        plan = plan_of(row)
        hidden = known_secrets(self.store, plan) if report.log_tail or report.error or report.help_text else []
        extra: dict[str, Any] = {"log_tail": redact(report.log_tail, hidden), "error": redact(report.error, hidden)}
        if report.state == "built" and plan is not None and plan.kind == "command" and row["commands_json"] == "[]":
            text = redact(report.help_text, hidden)
            extra["help_sha256"] = _hash(text)
            same = before is not None and before["help_sha256"] == extra["help_sha256"]
            if same and _credential_names(plan) <= _credential_names(plan_of(before)):
                # The program still describes itself in the same words, so corrections by a person stay.
                extra["commands"] = load(before["commands_json"], [])
            else:
                extra["commands"], extra["commands_error"] = _commands(str(row["slug"]), text)
                if same and not extra["commands_error"] and extra["commands"] != load(before["commands_json"], []):
                    # Nobody saw the corrections with the approval of this version, however many versions ago they were made.
                    # So they do not get credentials that they did not have already.
                    extra["commands_error"] = "This version receives more credentials, so its commands were read anew. Corrections have to be made again."
        return extra

    def _record(self, db: sqlite3.Connection, identity: dict[str, str], report: AppReport, lease_id: str, extra: dict[str, Any]) -> bool:
        app = db.execute("SELECT * FROM apps WHERE id=? AND helper_id=? AND tenant_id=?",
                         (report.app_id, identity["id"], identity["tenant_id"])).fetchone()
        version = db.execute("SELECT * FROM app_versions WHERE id=? AND app_id=?", (report.version_id, report.app_id)).fetchone()
        if app is None or version is None:
            return False
        order = None
        if report.order_id:
            order = self._taken(db, identity, report.order_id, lease_id)
            if order is None or order["version_id"] != version["id"]:
                return False
        elif (app["current_version"] != version["id"] or not version["image_id"] or version["approved_at"] is None
              or report.state not in RUNNING_STATES | {"stopped", "failed"} or report.observed_at < float(version["observed_at"] or 0)
              or db.execute("SELECT 1 FROM app_orders WHERE version_id=? AND state='taken'", (version["id"],)).fetchone()):
            # Without an order only the version in use can change, and only between the states of a finished build.
            return False
        if order is not None and order["action"] == "remove":
            if report.state == "removed" or (report.state == "failed" and order["attempts"] >= setting("LYNEWRIGHT_APP_ORDER_ATTEMPTS")):
                purge(db, app["id"])
            elif report.state == "failed":
                db.execute("UPDATE app_orders SET state='queued',lease_id=NULL,lease_until=NULL WHERE id=?", (order["id"],))
            return True
        state = report.state
        error_code, error = report.error_code, extra["error"]
        if state == "built" and not report.image_id:
            state, error_code, error = "failed", IMAGE_MISSING, "The build ended without a result."
        if state == "removed":
            return False
        fields: dict[str, Any] = {
            "state": state, "error_code": error_code, "error": error, "restarts": report.restarts, "memory_mb": report.memory_mb,
            "cpu_percent": report.cpu_percent, "observed_at": report.observed_at,
        }
        if extra["log_tail"]:
            fields["log_tail"] = extra["log_tail"]
        if state == "built":
            fields["image_id"] = report.image_id
        if "commands" in extra:
            fields["commands_json"], fields["help_sha256"] = dump(extra["commands"]), extra["help_sha256"]
            fields["approved_commands_json"] = dump(command_hashes(AppCommand.model_validate(item) for item in extra["commands"]))
        db.execute(f"UPDATE app_versions SET {','.join(f'{key}=?' for key in fields)} WHERE id=?", (*fields.values(), version["id"]))
        if state != version["state"]:
            add_event(db, app, state, version=version["number"], **({"step": report.step} if report.step else {}),
                      **({"error_code": error_code} if error_code else {}), **({"error": error[:300]} if error else {}),
                      **({"note": extra["commands_error"]} if extra.get("commands_error") else {}))
        if order is not None and state in _FINAL[order["action"]]:
            self._finish(db, app, version, order, state)
            extra["follow"] = bool(app["integration_id"] and state == "running" and app["current_version"] != version["id"])
        elif order is None and error_code == NEEDS_SECRETS and app["desired"] == "running" and db.execute(
                "SELECT 1 FROM app_orders WHERE app_id=? AND state='queued' AND action IN ('start','restart')", (app["id"],)).fetchone() is None:
            add_order(db, app, version, "start", helper_id=app["helper_id"])
        if state == "failed" and error_code == IMAGE_MISSING:
            # The finished program is gone from that computer, so the next start builds the approved version again.
            db.execute("UPDATE app_versions SET image_id='' WHERE id=?", (version["id"],))
        sync_state(db, app["id"])
        return True

    def _finish(self, db: sqlite3.Connection, app: Any, version: Any, order: Any, state: str) -> None:
        db.execute("UPDATE app_orders SET state=?,lease_id=NULL,finished_at=? WHERE id=?",
                   ("failed" if state == "failed" else "done", time.time(), order["id"]))
        if state == "failed" and order["action"] in {"build", "start"} and app["current_version"] not in {None, version["id"]}:
            add_event(db, app, "kept_previous", version=version["number"])
        if order["action"] == "build" and state == "built":
            if app["current_version"] is None:
                db.execute("UPDATE apps SET current_version=? WHERE id=?", (version["id"], app["id"]))
            if app["desired"] == "running":
                add_order(db, app, version, "start", helper_id=app["helper_id"])
            else:
                db.execute("UPDATE app_versions SET state='stopped' WHERE id=?", (version["id"],))
        elif order["action"] in {"start", "restart"} and state in {"running", "stopped"}:
            if app["current_version"] != version["id"]:
                db.execute("UPDATE app_versions SET state='stopped' WHERE id=? AND state<>'failed'", (app["current_version"],))
                db.execute("UPDATE apps SET current_version=? WHERE id=?", (version["id"], app["id"]))
                add_event(db, app, "replaced", version=version["number"])
            prune_versions(db, app)

    # ---- opening in a browser

    def check_ticket(self, identity: dict[str, str], *, slug: str, ticket: str) -> dict[str, Any]:
        """One ticket opens one app once. A public app needs none; the helper asks here for that too."""
        refused = {"allowed": False, "session_seconds": 0, "app_id": ""}
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                app = db.execute("SELECT * FROM apps WHERE slug=? AND tenant_id=? AND helper_id=? AND removed_at IS NULL",
                                 (slug, identity["tenant_id"], identity["id"])).fetchone()
                if app is None or app["open_mode"] == "closed":
                    return refused
                allowed, person, seconds = app["open_mode"] == "public", "", setting("LYNEWRIGHT_APP_SESSION_SECONDS")
                if ticket:
                    found = db.execute("DELETE FROM app_tickets WHERE ticket_hash=? AND app_id=? AND expires_at>=? RETURNING opened_by",
                                       (_hash(ticket), app["id"], time.time())).fetchone()
                    allowed = allowed or found is not None
                    person = found["opened_by"][:200] if found is not None else ""
                    if person and not person.startswith("user:"):
                        seconds = min(seconds, _ASSISTANT_SESSION_SECONDS)
        return {"allowed": True, "session_seconds": seconds, "app_id": app["id"], "person": person} if allowed else refused


def _credential_names(plan: AppPlan | None) -> set[str]:
    return {item.credential_ref for item in plan.secrets} if plan is not None else set()


def _commands(program: str, help_text: str) -> tuple[list[dict[str, Any]], str]:
    from app.services import app_wrappers

    try:
        found = app_wrappers.commands_from_help(program, help_text)
        return [item.model_dump(mode="json") for item in found][:64], "" if found else "The program did not describe itself."
    except Exception:  # A strange help text must never make a finished build fail.
        return [], "What the program says about itself could not be understood. Its commands can be added by hand."


def _order(db: sqlite3.Connection, row: Any) -> AppOrder:
    app = db.execute("SELECT * FROM apps WHERE id=?", (row["app_id"],)).fetchone()
    version = version_row(db, row["app_id"], row["version_id"])
    plan = plan_of(version)
    if app is None or plan is None:
        raise ValueError("The plan is gone.")
    return AppOrder(
        order_id=row["id"], action=row["action"], app_id=app["id"], version_id=version["id"], project_id=app["project_id"],
        slug=app["slug"], plan=plan, plan_sha256=version["plan_sha256"], source_sha256=version["source_sha256"],
        source_bytes=version["source_bytes"], image_id=version["image_id"], remove_data=bool(row["remove_data"]))


def fail_order(db: sqlite3.Connection, order: Any, code: str, message: str) -> None:
    db.execute("UPDATE app_orders SET state='failed',lease_id=NULL,finished_at=? WHERE id=?", (time.time(), order["id"]))
    app = db.execute("SELECT * FROM apps WHERE id=?", (order["app_id"],)).fetchone()
    if app is None or order["action"] == "remove":
        return
    db.execute("UPDATE app_versions SET state='failed',error_code=?,error=? WHERE id=?", (code, message, order["version_id"]))
    add_event(db, app, "failed", error_code=code, error=message)
    sync_state(db, app["id"])


def settle_orders(db: sqlite3.Connection, *, helper_id: str) -> None:
    """Work whose helper stopped renewing its lease is given out again, but a build that never ends is not."""
    for row in db.execute("SELECT * FROM app_orders WHERE helper_id=? AND state='taken' AND lease_until<?",
                          (helper_id, time.time())).fetchall():
        if row["action"] in {"build", "start", "restart"} and row["attempts"] >= setting("LYNEWRIGHT_APP_ORDER_ATTEMPTS"):
            fail_order(db, row, "helper_lost", "The computer stopped in the middle of this work several times. Look at its memory and disk, then try again.")
        else:
            db.execute("UPDATE app_orders SET state='queued',lease_id=NULL,lease_until=NULL WHERE id=?", (row["id"],))


# Works from any folder, also on a computer that has no Lynewright.
SETUP_COMMAND = ("curl -fsSL https://raw.githubusercontent.com/mo1st/Lynewright/{version}/apphelper/setup.sh"
                 " | {archive}sh -s -- --server {server} --code {code}")
ARCHIVE_SETTING = "LYNEWRIGHT_ARCHIVE_URL=https://github.com/mo1st/Lynewright/archive/{version}.tar.gz "


def setup_command(code: str) -> str:
    """One line for the new computer. LYNEWRIGHT_APP_COMPUTER_COMMAND can replace it; {server} and {code} are filled in.

    The script and the program come from exactly the commit that this server was built from, so both sides fit together and
    a later change of the main branch reaches nobody by surprise. A server that does not know its commit takes the main branch.
    """
    from app.config import get_settings

    revision = build_revision()
    usual = SETUP_COMMAND.replace("{archive}", ARCHIVE_SETTING if revision else "").replace("{version}", revision or "main")
    template = os.getenv("LYNEWRIGHT_APP_COMPUTER_COMMAND", "").strip() or usual
    return template.replace("{server}", get_settings().public_url.rstrip("/")).replace("{code}", code)
