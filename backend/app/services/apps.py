"""Apps: programs that Lynewright sets up, builds and runs in their own containers.

This service decides and records. It never touches a container; the helper does, and only what a person
approved here: the exact plan and the exact source files. See docs/architecture/apps.md.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlencode

from pydantic import ValidationError

from execution_contracts.apps import AppCommand, AppPlan, plan_sha256

from app.services import apps_sources
from app.services.apps_calls import AppCalls
from app.services.apps_helpers import AppHelpers, add_order, cancel_orders, choose, purge
from app.services.apps_store import (
    DRAFT_STATES, NO_HELPER, RUNNING_STATES, WORKING_STATES, add_event, app_row, apps_enabled, capabilities_of, changed_commands, clean_text,
    command_hashes, commands_of, commands_sha256, dump, ensure_schema, helper_rows, is_silent, load, new_id, newest_version, plan_of, promised_memory, require_enabled,
    setting, slug_for, sync_state, version_row,
)
from app.services.apps_words import change_words, changed_parts, command_lines, fitted, merged_changes, plan_details
from app.services.credential_access import not_allowed, refused, require_credentials
from app.services.integration_install_policy import current_install_policy
from app.services.platform_services import (
    CredentialService, PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformServiceError, PlatformStore,
    PlatformValidationError,
)
from app.services.work_watch import signal_change

OPEN_MODES = ("private", "public", "closed")
# What a person can say about files that do not make it clear themselves (see app_setup.inspect_source).
ANSWERS = frozenset({"root", "language", "start", "kind", "port", "version", "functions"})
STATE_WORDS = {
    "draft": "Not complete yet: something about its setup is still open.", "waiting_for_approval": "Waits for your approval.",
    "queued": "Approved. Waits for the computer that builds it.", "building": "Is being built.", "built": "Is built.",
    "starting": "Is starting.", "running": "Runs.", "stopped": "Is stopped.", "failed": "Did not work.",
    "unhealthy": "Runs, but does not answer as it should.", "waiting_to_restart": "Ended by itself and is started again soon.",
}
_MAX_CALL_TEXT = 60_000


def _setup() -> Any:
    from app.services import app_setup

    return app_setup


def _sentences(plan: AppPlan) -> list[str]:
    return [str(item) for item in _setup().explain_plan(plan)]


def _starter_of(app: Any) -> str:
    return str(app["source_ref"]) if app["source_kind"] == "starter" else ""


def _starter_speaks(starter: str) -> dict[str, str]:
    from app.services import ideas_starters

    try:
        return ideas_starters.starter_speaks(starter) if starter else {}
    except PlatformNotFoundError:     # An app stays usable when a later release has no such starter.
        return {}


def _plain(value: Any) -> Any:
    """Questions and alternatives come from the setup as text, dictionaries or models."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if hasattr(value, "__dataclass_fields__"):
        return {name: _plain(getattr(value, name)) for name in value.__dataclass_fields__}
    return value


def plan_problems(plan: AppPlan) -> list[str]:
    """Where a plan asks for more than this server allows for one app."""
    return [f"The app wants {wanted} {unit} of {what}; at most {allowed} {unit} are allowed here." for wanted, allowed, unit, what in (
        (plan.limits.memory_mb, setting("LYNEWRIGHT_APP_MAX_MEMORY_MB"), "MB", "memory"),
        (plan.limits.cpu_millis, setting("LYNEWRIGHT_APP_MAX_CPU_MILLIS"), "thousandths", "processor time"),
        (plan.limits.data_mb, setting("LYNEWRIGHT_APP_MAX_DATA_MB"), "MB", "stored data"),
    ) if wanted > allowed]


def _own_commands(version: Any) -> str:
    """Commands that a person or an assistant wrote go on with the next version. Those from the help text are read again."""
    return "[]" if version["help_sha256"] else version["commands_json"]


def _credentials(plan: AppPlan | None) -> set[str]:
    return {item.credential_ref for item in plan.secrets} if plan is not None else set()


class Apps:
    """``server_admin``: the person behind the request administers the whole server and so may name any stored credential."""

    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str = "ten_default", server_admin: bool = False) -> None:
        self.store, self.tenant_id, self.server_admin = store or PlatformStore(), tenant_id, server_admin is True

    # ---- reading

    @staticmethod
    def languages() -> list[dict[str, str]]:
        return [{"id": item.id, "name": item.name, "notes": item.notes}
                for item in sorted(_setup().load_recipes().values(), key=lambda item: item.name.lower())]

    def list(self, *, project_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            ensure_schema(db)
            rows = db.execute("SELECT * FROM apps WHERE tenant_id=? AND project_id=? AND removed_at IS NULL ORDER BY created_at DESC,id",
                              (self.tenant_id, project_id)).fetchall()
            helpers = {row["id"]: row for row in helper_rows(db, self.tenant_id)}
            apps = [self._summary(db, row, helpers) for row in rows]
        return {"enabled": apps_enabled(), "apps": apps, "limits": {
            "apps": setting("LYNEWRIGHT_APPS_PER_PROJECT"), "memory_mb": setting("LYNEWRIGHT_APPS_PROJECT_MEMORY_MB")}}

    def get(self, app_id: str, *, project_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            ensure_schema(db)
            row = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            helpers = {item["id"]: item for item in helper_rows(db, self.tenant_id)}
            versions = [self._version(row, item) | {"runs_on": self._runs_on(db, row, item)} for item in
                        db.execute("SELECT * FROM app_versions WHERE app_id=? ORDER BY number DESC", (app_id,)).fetchall()]
            events = db.execute("SELECT kind,detail_json,created_at FROM app_events WHERE app_id=? ORDER BY id DESC LIMIT 50", (app_id,)).fetchall()
            return self._summary(db, row, helpers) | {
                "versions": versions,
                "events": [{"kind": item["kind"], "detail": load(item["detail_json"], {}), "at": item["created_at"]} for item in events],
            }

    def _summary(self, db: sqlite3.Connection, row: Any, helpers: dict[str, Any]) -> dict[str, Any]:
        newest = newest_version(db, row["id"])
        current = db.execute("SELECT * FROM app_versions WHERE id=?", (row["current_version"],)).fetchone() if row["current_version"] else None
        plan = load((current or newest)["plan_json"], {})
        helper = helpers.get(row["helper_id"])
        state, text = row["state"], STATE_WORDS.get(row["state"], row["state"])
        silent = helper is not None and is_silent(helper)
        if silent and state in RUNNING_STATES | {"building"}:
            # The last report is old, so nobody knows. It is shown at once and goes away with the next report.
            state, text = "unhealthy", "The computer that runs it does not answer. Check that it is switched on and connected."
        elif state == "failed" and (current or newest)["error"]:
            text = f"{text} {str((current or newest)['error'])[:300]}"
        connected = load(row["connected_json"], {})
        capabilities = capabilities_of(helper) if helper is not None else None
        return {
            "id": row["id"], "slug": row["slug"], "name": row["name"], "about": row["about"],
            "source": {"kind": row["source_kind"], "ref": row["source_ref"]}, "state": state, "state_text": text,
            "desired": row["desired"], "kind": plan.get("kind", ""), "language": plan.get("language", ""), "speaks": plan.get("speaks", ""),
            "current_version": {"id": current["id"], "number": current["number"]} if current is not None else None,
            "next_version": {"id": newest["id"], "number": newest["number"], "state": newest["state"]}
                if current is None or newest["number"] > current["number"] else None,
            "helper": {"id": helper["id"], "name": helper["name"], "connected": not silent} if helper is not None else None,
            "open_mode": row["open_mode"], "can_open": bool(
                state in {"running", "unhealthy"} and not silent and row["open_mode"] != "closed" and capabilities is not None
                and capabilities.open_base and plan.get("kind") == "service" and plan.get("speaks") != "none"),
            "integration_id": row["integration_id"], "connection_outdated": bool(
                row["integration_id"] and (connected.get("version_id") != row["current_version"] or current is not None and connected.get("commands", {})
                                           != (command_hashes(commands_of(current)) if plan.get("kind") == "command" else {}))),
            "memory_mb": current["memory_mb"] if current is not None else None, "cpu_percent": current["cpu_percent"] if current is not None else None,
            "restarts": current["restarts"] if current is not None else 0, "observed_at": current["observed_at"] if current is not None else None,
            "created_by": row["created_by"], "created_at": row["created_at"], "updated_at": row["updated_at"],
        }

    @staticmethod
    def _runs_on(db: sqlite3.Connection, app: Any, version: Any) -> dict[str, str] | None:
        """The computer that a yes would choose now. It belongs to the question, so the yes names it again."""
        plan = plan_of(version)
        if plan is None or version["state"] not in DRAFT_STATES:
            return None
        try:
            helper_id = choose(db, app, plan)
        except PlatformConflictError:
            return None     # The approval says why.
        return {"id": helper_id, "name": db.execute("SELECT name FROM deployment_workers WHERE id=?", (helper_id,)).fetchone()["name"]}

    @staticmethod
    def _version(app: Any, row: Any) -> dict[str, Any]:
        plan, notes = plan_of(row), load(row["notes_json"], {})
        problems = plan_problems(plan) if plan is not None else []
        return {
            "id": row["id"], "number": row["number"], "state": row["state"], "in_use": row["id"] == app["current_version"],
            "plan": plan.model_dump(mode="json") if plan is not None else None, "plan_sha256": row["plan_sha256"],
            "explain": notes.get("explain", []), "questions": notes.get("questions", []), "warnings": notes.get("warnings", []),
            "alternatives": notes.get("alternatives", []), "draft": notes.get("draft", {}) if plan is None else {}, "problems": problems,
            "source_sha256": row["source_sha256"], "source_bytes": row["source_bytes"], "source_commit": row["source_commit"],
            "commands": load(row["commands_json"], []), "commands_sha256": commands_sha256(row), "changed_commands": changed_commands(row),
            "command_lines": command_lines(plan, commands_of(row), most=64, limit=4000) if plan is not None and plan.kind == "command" else [], "image_id": row["image_id"],
            "can_approve": row["state"] in DRAFT_STATES and plan is not None and not problems,
            "can_start": row["approved_at"] is not None and row["state"] in {"stopped", "failed"},
            "approved_by": row["approved_by"], "approved_at": row["approved_at"], "error_code": row["error_code"], "error": row["error"],
            "log_tail": row["log_tail"], "created_at": row["created_at"],
        }

    # ---- making and changing a draft

    def create(self, *, project_id: str, name: str, source: dict[str, Any], about: str = "", actor: str, http: Any = None) -> dict[str, Any]:
        require_enabled()
        label = clean_text(name, label="The name", largest=80, required=True)
        purpose = clean_text(about, label="The description", largest=2000)
        if not isinstance(source, dict) or source.get("kind") not in {"github", "starter", "files"}:
            raise PlatformValidationError("Say where the app comes from: github, starter or files.")
        kind = str(source["kind"])
        self._require_policy(kind)
        self._require_place(project_id)
        archive, reference = self._fetch(kind, source, http)
        notes, plan = self._inspect(archive, starter=reference if kind == "starter" else "")
        app_id, now = new_id("app_"), time.time()
        try:
            with self.store.connection() as db:
                ensure_schema(db)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    self._require_place(project_id, db)
                    apps_sources.require_room(db, archive, tenant_id=self.tenant_id, project_id=project_id)
                    app = {"id": app_id, "tenant_id": self.tenant_id, "project_id": project_id}
                    db.execute("""INSERT INTO apps(id,tenant_id,project_id,slug,name,about,source_kind,source_ref,state,created_by,created_at,updated_at)
                                  VALUES(?,?,?,?,?,?,?,?,'draft',?,?,?)""",
                               (app_id, self.tenant_id, project_id, slug_for(db, self.tenant_id, label), label, purpose, kind, reference, actor, now, now))
                    self._add_version(db, app, archive, plan, notes, commit=archive.commit)
                    add_event(db, app, "created", by=actor, source=kind)
                    self._require_stored(archive)
        except BaseException:
            self._drop(archive)
            raise
        return self.get(app_id, project_id=project_id)

    def _fetch(self, kind: str, source: dict[str, Any], http: Any) -> tuple[apps_sources.Archive, str]:
        allowed = {"github": {"url", "ref"}, "starter": {"id", "answers"}, "files": {"files"}}[kind] | {"kind"}
        if extra := sorted(set(source) - allowed):
            raise PlatformValidationError(f"{extra[0]} does not belong to an app from {kind}.")
        if kind == "github":
            return apps_sources.from_github(str(source.get("url") or ""), str(source.get("ref") or ""), http=http)
        if kind == "files":
            return apps_sources.from_files(source.get("files")), ""
        from app.services import ideas_starters

        starter = clean_text(source.get("id"), label="The starter", largest=80, required=True)
        answers = source.get("answers") or {}
        if not isinstance(answers, dict):
            raise PlatformValidationError("The answers are a list of names and values.")
        return apps_sources.from_files(ideas_starters.starter_files(starter, answers)), starter

    @classmethod
    def _inspect(cls, archive: apps_sources.Archive, answers: dict[str, Any] | None = None, *, starter: str = "") -> tuple[dict[str, Any], AppPlan | None]:
        try:
            found = _setup().inspect_archive(archive.path, **(answers or {}))
        except PlatformServiceError:
            raise
        except (ValueError, TypeError, OSError) as exc:
            raise PlatformValidationError(f"The setup of this app could not be worked out. {str(exc)[:300]}") from exc
        notes = {key: _plain(getattr(found, key, None) or []) for key in ("explain", "questions", "warnings", "alternatives")}
        notes["warnings"] = [*archive.warnings, *notes["warnings"]]
        # What is known already, so that a person only has to add what is missing.
        notes["draft"] = _plain(getattr(found, "draft", None) or {})
        plan = found.plan
        if plan is not None and plan.kind == "service" and (says := _starter_speaks(starter)):
            # A starter knows how other programs talk to it. Its files alone do not always show that.
            plan = cls._merged(plan.model_dump(mode="json"), says)
            notes["explain"] = _sentences(plan)
        if plan is not None and not notes["explain"]:
            notes["explain"] = _sentences(plan)
        return notes, plan

    def _add_version(self, db: sqlite3.Connection, app: Any, archive: apps_sources.Archive, plan: AppPlan | None, notes: dict[str, Any], *,
                     commit: str = "", plan_edited: bool = False, commands: str = "[]", changed: dict[str, Any] | None = None) -> str:
        version_id = new_id("apv_")
        number = 1 + int(db.execute("SELECT COALESCE(MAX(number),0) FROM app_versions WHERE app_id=?", (app["id"],)).fetchone()[0])
        db.execute("""INSERT INTO app_versions(id,tenant_id,project_id,app_id,number,plan_json,plan_sha256,plan_edited,notes_json,source_path,
                      source_sha256,source_bytes,source_commit,commands_json,state,created_at,changed_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (version_id, self.tenant_id, app["project_id"], app["id"], number, plan.model_dump_json() if plan else "", plan_sha256(plan) if plan else "",
                    int(plan_edited), dump(notes), f"sources/{archive.sha256}.tar.gz", archive.sha256, archive.size, commit, commands,
                    "waiting_for_approval" if plan else "draft", time.time(), dump(changed or {})))
        sync_state(db, app["id"])
        return version_id

    @staticmethod
    def _require_stored(archive: apps_sources.Archive) -> None:
        """Another app with the same files may have been deleted in this moment, and the shared archive with it."""
        if not archive.path.is_file():
            raise PlatformConflictError("The files were removed while they were stored. Try again.")

    def _drop(self, archive: apps_sources.Archive) -> None:
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                apps_sources.drop_unused(db, archive.sha256)

    @staticmethod
    def _require_policy(kind: str, version: Any = None) -> None:
        """A version is looked at too where it is built or started: it may have been changed while the policy was another one."""
        if current_install_policy() != "catalogue-only":
            return
        changed = load(version["changed_json"], {}) if version is not None else {}
        if kind != "starter" or changed.get("files") or set(changed.get("plan", [])) - {"limits"}:
            raise PlatformOperationError(
                "This server runs only unchanged apps from its own starters (LYNEWRIGHT_INSTALL_POLICY=catalogue-only). Their limits can be changed.")

    def _require_place(self, project_id: str, db: sqlite3.Connection | None = None) -> None:
        def check(connection: sqlite3.Connection) -> None:
            for name, where, values, whose in (
                ("LYNEWRIGHT_APPS_PER_PROJECT", "tenant_id=? AND project_id=?", (self.tenant_id, project_id), "This project"),
                ("LYNEWRIGHT_APPS_TOTAL", "1=1", (), "This server"),
            ):
                if connection.execute(f"SELECT COUNT(*) FROM apps WHERE removed_at IS NULL AND {where}", values).fetchone()[0] >= setting(name):
                    raise PlatformConflictError(f"{whose} already has {setting(name)} apps, which is the limit. Delete one first.")
        if db is not None:
            check(db)
            return
        with self.store.connection() as opened:
            ensure_schema(opened)
            check(opened)

    def change_plan(self, app_id: str, *, project_id: str, changes: dict[str, Any] | None = None, commands: list[Any] | None = None,
                    answers: dict[str, Any] | None = None, actor: str, by_assistant: bool = False) -> dict[str, Any]:
        """Change parts of the plan, or answer its questions so that it is worked out again.

        A plan that was approved before stays as it is; the change is a new version that waits. New commands for it count
        at once only when a person sets them who could also give the version its credentials (``_set_commands``).
        """
        require_enabled()
        if not changes and not answers and commands is None:
            raise PlatformValidationError("Say what should change.")
        if answers and "functions" in answers:
            start, offered = self._offer_functions(app_id, answers["functions"], project_id=project_id, actor=actor)
            answers = {key: value for key, value in answers.items() if key != "functions"}
            changes, commands = {**start, **(changes or {})}, offered if commands is None else commands
        checked = self._checked_commands(commands) if commands is not None else None
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            starter, base = _starter_of(app), dict(newest_version(db, app_id))
            if current_install_policy() == "catalogue-only":
                self._require_policy(app["source_kind"], {"changed_json": dump({"plan": [*(changes or {}), *(answers or {}), *(["commands"] if commands else [])]})})
        archive = apps_sources.Archive(apps_sources.source_path(base["source_sha256"]), base["source_sha256"], base["source_bytes"])
        notes = load(base["notes_json"], {})
        plan = plan_of(base)
        if answers:
            if unknown := sorted(set(answers) - ANSWERS):
                raise PlatformValidationError(f"There is no question about {unknown[0]}.")
            self._require_stored(archive)
            notes, plan = self._inspect(archive, answers, starter=starter)
        if changes:
            plan = self._merged(plan.model_dump(mode="json") if plan is not None else notes.get("draft", {}), changes)
            notes = notes | {"explain": _sentences(plan), "questions": []}
        if plan is not None and (problems := plan_problems(plan)) and changes:
            raise PlatformValidationError(" ".join(problems))
        # Without a plan so far, only what was known already or was given now can differ.
        known = load(base["plan_json"], {})
        draft = known or load(base["notes_json"], {}).get("draft", {})
        parts = changed_parts(draft, plan.model_dump(mode="json"), AppPlan.model_fields if known else {*draft, *(changes or {})} & set(AppPlan.model_fields)) \
            if plan is not None else []
        changed = merged_changes(load(base["changed_json"], {}), plan=parts)
        lost: list[str] = []
        with self.store.connection() as db:
            require_credentials(db, self.tenant_id, _credentials(plan) - _credentials(plan_of(base)), server_admin=self.server_admin)
            with db:
                db.execute("BEGIN IMMEDIATE")
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                newest = newest_version(db, app_id)
                if (newest["id"], newest["plan_sha256"], newest["source_sha256"]) != (base["id"], base["plan_sha256"], base["source_sha256"]):
                    raise PlatformConflictError("The app was changed by someone else in the meantime. Look at it again.")
                if changes or answers:
                    self._require_policy(app["source_kind"])
                    if newest["state"] in DRAFT_STATES:
                        db.execute("UPDATE app_versions SET plan_json=?,plan_sha256=?,plan_edited=?,notes_json=?,state=?,changed_json=? WHERE id=?",
                                   (plan.model_dump_json() if plan else "", plan_sha256(plan) if plan else "", int(plan is not None), dump(notes),
                                    "waiting_for_approval" if plan else "draft", dump(changed), newest["id"]))
                        sync_state(db, app_id)
                    else:
                        if plan is None:
                            raise PlatformConflictError(" ".join(str(item.get("text") or "") for item in notes["questions"]) or "The plan is not complete.")
                        self._require_stored(archive)
                        self._add_version(db, app, archive, plan, notes, commit=newest["source_commit"], plan_edited=True, commands=_own_commands(newest),
                                          changed=changed)
                        newest = newest_version(db, app_id)
                    add_event(db, app, "plan_changed", by=actor, version=newest["number"], parts=sorted({**(changes or {}), **(answers or {})}))
                if checked is not None:
                    lost = self._set_commands(db, app, newest, checked, actor, by_assistant=by_assistant)
        if lost:
            from app.services.apps_connect import AppConnections

            AppConnections(self.store, tenant_id=self.tenant_id, actor=actor).take_back(app_id, lost, project_id=project_id)
        return self.get(app_id, project_id=project_id)

    def _offer_functions(self, app_id: str, chosen: Any, *, project_id: str, actor: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """A library starts nothing by itself: add a small program that calls the chosen functions, one command for each."""
        from app.services import app_wrappers

        names = [chosen] if isinstance(chosen, str) else chosen
        if not isinstance(names, list) or not names or len(names) > 64 or not all(isinstance(item, str) for item in names):
            raise PlatformValidationError("Choose at least one function, and at most 64.")
        with self.store.connection() as db:
            ensure_schema(db)
            path = apps_sources.source_path(newest_version(db, app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)["id"])["source_sha256"])
        try:
            added, commands, argv = app_wrappers.function_app_files(_setup().files_from_archive(path), [item.replace(":", ".") for item in names])
        except (ValueError, OSError) as exc:
            raise PlatformValidationError(str(exc)[:500]) from exc
        self.write_files(app_id, project_id=project_id, files={name: body.decode("utf-8") for name, body in added.items()}, actor=actor)
        return {"kind": "command", "argv": argv}, [item.model_dump(mode="json") for item in commands]

    @staticmethod
    def _merged(plan: dict[str, Any], changes: dict[str, Any]) -> AppPlan:
        if not isinstance(changes, dict):
            raise PlatformValidationError("The changes are names and values of the plan.")
        unknown = sorted(set(changes) - set(AppPlan.model_fields))
        if unknown:
            raise PlatformValidationError(f"A plan has no part named {unknown[0]}.")
        merged = dict(plan)
        for key, value in changes.items():
            # Small groups (limits, health, restart) can be changed in part; lists and settings are given whole.
            nested = key in {"limits", "health", "restart"} and isinstance(value, dict)
            merged[key] = {**(plan.get(key) or {}), **value} if nested else value
        try:
            return AppPlan.model_validate_json(json.dumps(merged))
        except (ValidationError, TypeError, ValueError) as exc:
            raise PlatformValidationError(_plan_error(exc)) from exc

    @staticmethod
    def _checked_commands(commands: list[Any]) -> list[dict[str, Any]]:
        if not isinstance(commands, list) or len(commands) > 64:
            raise PlatformValidationError("At most 64 commands are possible.")
        try:
            checked = [AppCommand.model_validate_json(json.dumps(item)) for item in commands]
        except (ValidationError, TypeError, ValueError) as exc:
            raise PlatformValidationError(_plan_error(exc)) from exc
        from app.services import app_wrappers

        try:
            app_wrappers.openapi_for_commands("app", checked)     # The same checks as when a command is offered.
        except ValueError as exc:
            raise PlatformValidationError(str(exc)[:500]) from exc
        return [item.model_dump(mode="json") for item in checked]

    def _needs_new_yes(self, db: sqlite3.Connection, version: Any, *, by_assistant: bool) -> bool:
        """Whether this person or assistant must not change the commands of an approved version.

        The right option can make a program print its credentials. So the words are as good as the credentials themselves.
        """
        return version["approved_at"] is not None and (by_assistant or not self.server_admin and bool(
            not_allowed(db, self.tenant_id, _credentials(plan_of(version)))))

    def _set_commands(self, db: sqlite3.Connection, app: Any, newest: Any, commands: list[dict[str, Any]], actor: str, *, by_assistant: bool) -> list[str]:
        """Commands only choose words for the approved program, so they need no new build.

        But each operation was allowed for what its command did at that moment. Returns the commands of the connected app that
        do something else now or are gone. Their approval ends, and until the app is connected again nothing runs them
        (``connection_request`` compares them too, so that no request slips in between).

        Where that is not enough (``_needs_new_yes``), the approved version keeps its commands and the new ones wait for a yes in a new version.
        """
        plan = load(newest["plan_json"], {})
        if not plan:
            raise PlatformValidationError("The plan is not complete yet. Answer its open questions first, then set the commands.")
        if plan.get("kind") != "command":
            raise PlatformValidationError("Only a command-line app has commands.")
        targets = {version["id"]: version for version in (newest, *([version_row(db, app["id"], app["current_version"])] if app["current_version"] else []))}
        closed = [item for item in targets.values() if self._needs_new_yes(db, item, by_assistant=by_assistant)]
        if closed:
            if all([item.model_dump(mode="json") for item in commands_of(version)] == commands for version in targets.values()):
                return []
            if newest["approved_at"] is None:
                db.execute("UPDATE app_versions SET commands_json=? WHERE id=?", (dump(commands), newest["id"]))
            else:
                archive = apps_sources.Archive(apps_sources.source_path(newest["source_sha256"]), newest["source_sha256"], newest["source_bytes"])
                self._require_stored(archive)
                self._add_version(db, app, archive, plan_of(newest), load(newest["notes_json"], {}), commit=newest["source_commit"],
                                  plan_edited=bool(newest["plan_edited"]), commands=dump(commands), changed=load(newest["changed_json"], {}))
            add_event(db, app, "commands_changed", by=actor, commands=[item["id"] for item in commands][:64], waits=True)
            return []
        for version_id in targets:
            db.execute("UPDATE app_versions SET commands_json=? WHERE id=?", (dump(commands), version_id))
        db.execute("UPDATE apps SET connected_json='{}' WHERE id=? AND integration_id IS NULL", (app["id"],))
        add_event(db, app, "commands_changed", by=actor, commands=[item["id"] for item in commands][:64])
        if not app["integration_id"]:
            return []
        now = command_hashes(AppCommand.model_validate(item) for item in commands)
        return sorted(name for name, digest in load(app["connected_json"], {}).get("commands", {}).items() if now.get(name) != digest)

    def read_files(self, app_id: str, *, project_id: str, paths: list[str] | None = None, version_id: str = "") -> dict[str, Any]:
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            version = version_row(db, app["id"], version_id) if version_id else newest_version(db, app_id)
        path = apps_sources.source_path(version["source_sha256"])
        if not path.is_file():
            raise PlatformNotFoundError("The source files of this version are gone.")
        texts, skipped = apps_sources.read_files(path, paths)
        return {"app_id": app_id, "version_id": version["id"], "source_sha256": version["source_sha256"],
                "list": apps_sources.list_files(path), "files": texts, "left_out": skipped}

    def write_files(self, app_id: str, *, project_id: str, files: dict[str, str | None], actor: str) -> dict[str, Any]:
        """Change, add or (with no text) remove files. The result waits for approval; what runs now stays unchanged."""
        require_enabled()
        with self.store.connection() as db:
            ensure_schema(db)
            app = dict(app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id))
            base = dict(newest_version(db, app_id))
        if current_install_policy() == "catalogue-only":
            raise PlatformOperationError("This server runs only unchanged apps from its own starters (LYNEWRIGHT_INSTALL_POLICY=catalogue-only).")
        source = apps_sources.source_path(base["source_sha256"])
        if not source.is_file():
            raise PlatformNotFoundError("The source files of this version are gone.")
        archive = apps_sources.change_files(source, files)
        return self._store_files(app, base, archive, project_id=project_id, actor=actor,
                                 changed=merged_changes(load(base["changed_json"], {}), files=sorted(files)), names=sorted(files))

    def replace_source(self, app_id: str, *, project_id: str, source: dict[str, Any], actor: str) -> dict[str, Any]:
        """Exactly these files and no others, whatever was written into the app before. Nothing of the earlier draft stays."""
        require_enabled()
        kind = str(source.get("kind"))
        if kind not in {"starter", "files"}:
            raise PlatformValidationError("The files of an app come from a starter or are sent complete.")
        with self.store.connection() as db:
            ensure_schema(db)
            app = dict(app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id))
            base = dict(newest_version(db, app_id))
        same = kind == "starter" and app["source_kind"] == "starter" and source.get("id") == app["source_ref"]
        self._require_policy(app["source_kind"] if same else kind)
        before = apps_sources.source_path(base["source_sha256"])
        if not before.is_file():
            raise PlatformNotFoundError("The source files of this version are gone.")
        archive, _ = self._fetch(kind, source, None)
        names = apps_sources.differing_files(before, archive.path)
        return self._store_files(app, base | {"plan_edited": 0}, archive, project_id=project_id, actor=actor, names=names,
                                 changed={} if same else merged_changes({"files": load(base["changed_json"], {}).get("files", [])}, files=names))

    def _store_files(self, app: dict[str, Any], base: dict[str, Any], archive: apps_sources.Archive, *, project_id: str, actor: str,
                     changed: dict[str, Any], names: list[str]) -> dict[str, Any]:
        """The next draft with these files. ``base`` is the version that they were made from."""
        app_id = app["id"]
        try:
            notes, plan = self._inspect(archive, starter=_starter_of(app))
            if base["plan_edited"] and base["plan_json"]:
                # A person or an assistant set this plan on purpose; new files do not undo that.
                plan = plan_of(base)
                notes = notes | {"explain": _sentences(plan), "questions": []}
            with self.store.connection() as db, db:
                db.execute("BEGIN IMMEDIATE")
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                newest = newest_version(db, app_id)
                if (newest["id"], newest["source_sha256"]) != (base["id"], base["source_sha256"]):
                    raise PlatformConflictError("The files were changed by someone else in the meantime. Read them again.")
                apps_sources.require_room(db, archive, tenant_id=self.tenant_id, project_id=project_id)
                if newest["state"] in DRAFT_STATES:
                    db.execute("""UPDATE app_versions SET plan_json=?,plan_sha256=?,plan_edited=?,notes_json=?,source_path=?,source_sha256=?,source_bytes=?,state=?,
                                  changed_json=? WHERE id=?""",
                               (plan.model_dump_json() if plan else "", plan_sha256(plan) if plan else "", int(base["plan_edited"]), dump(notes),
                                f"sources/{archive.sha256}.tar.gz", archive.sha256, archive.size, "waiting_for_approval" if plan else "draft",
                                dump(changed), newest["id"]))
                    sync_state(db, app_id)
                    apps_sources.drop_unused(db, base["source_sha256"])
                elif archive.sha256 != base["source_sha256"]:
                    self._add_version(db, app, archive, plan, notes, commit=base["source_commit"], plan_edited=bool(base["plan_edited"]),
                                      commands=_own_commands(newest), changed=changed)
                self._require_stored(archive)
                add_event(db, app, "files_changed", by=actor, files=names[:50])
        except BaseException:
            self._drop(archive)
            raise
        return self.get(app_id, project_id=project_id)

    def update(self, app_id: str, *, project_id: str, actor: str, name: str | None = None, about: str | None = None, open_mode: str | None = None) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = clean_text(name, label="The name", largest=80, required=True)
        if about is not None:
            fields["about"] = clean_text(about, label="The description", largest=2000)
        if open_mode is not None:
            if open_mode not in OPEN_MODES:
                raise PlatformValidationError("An app opens private, public or closed.")
            fields["open_mode"] = open_mode
        if not fields:
            raise PlatformValidationError("Say what should change.")
        if open_mode == "public":
            self._require_owner(app_id, project_id=project_id)
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                db.execute(f"UPDATE apps SET {','.join(f'{key}=?' for key in fields)},updated_at=? WHERE id=?", (*fields.values(), time.time(), app_id))
                add_event(db, app, "settings_changed", by=actor, **fields)
        return self.get(app_id, project_id=project_id)

    def _require_owner(self, app_id: str, *, project_id: str) -> None:
        """Whoever opens the owner page first becomes the owner. That must not be a stranger.

        An app says so itself: ``/health`` answers with ``{"owner_set": false}``. An app without an owner page
        says nothing about it. When the app cannot be asked, it stays closed to strangers. The health address of the
        plan can be changed by anybody who may propose a plan, so it is never asked instead of ``/health``, only as well.
        """
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            version = version_row(db, app_id, app["current_version"]) if app["current_version"] else None
            plan = plan_of(version) if version is not None else None
        if app["open_mode"] == "public":
            return
        own = plan.health.path if plan is not None and app["source_kind"] != "starter" else ""
        for path in dict.fromkeys(["/health", *([own] if own else [])]):
            try:
                answer = AppCalls(self.store).http(tenant_id=self.tenant_id, project_id=project_id, app_id=app_id, timeout_seconds=15, path=path)
            except (PlatformConflictError, PlatformOperationError) as exc:
                raise PlatformConflictError(f"Before {app['name']} opens for everyone, it is asked whether it has an owner. That was not possible: {exc}") from exc
            # A program that names another address may answer /health with any fault. A starter always knows it.
            if answer["status_code"] >= 500 and path == (own or "/health"):
                raise PlatformConflictError(f"{app['name']} does not answer as it should, so it cannot open for everyone now. Look at its log.")
            try:
                says = json.loads(answer["body"])
            except (ValueError, RecursionError):
                continue
            if isinstance(says, dict) and says.get("owner_set") is False:
                raise PlatformConflictError(
                    f"{app['name']} has no owner yet, and the first visitor of its owner page would become the owner. "
                    "Open the app, go to its owner page and choose a password first. Then open it for everyone.")

    # ---- approval

    def approval(self, app_id: str, *, project_id: str, version_id: str, plan_hash: str, source_hash: str) -> dict[str, Any]:
        """Everything a person must know, bound to the exact plan and source. Refuses what could not be started anyway."""
        require_enabled()
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            version = self._approvable(db, app, version_id, plan_hash, source_hash)
            plan, changed = plan_of(version), load(version["changed_json"], {})
            helper_id = self._ready(db, app, version)
            helper = db.execute("SELECT name FROM deployment_workers WHERE id=?", (helper_id,)).fetchone()
            known = load(version_row(db, app_id, app["current_version"])["approved_commands_json"], {}) if app["current_version"] else {}
            # Not all of them may fit, so those come first that nobody has said yes to.
            hashes = command_hashes(commands_of(version))
            commands = sorted(commands_of(version), key=lambda item: hashes.get(item.id) == known.get(item.id))
        source = {"github": f"GitHub: {app['source_ref']}, version {version['source_commit'][:12]}", "starter": f"Starter of Lynewright: {app['source_ref']}",
                  "files": "Files written for this app"}[app["source_kind"]]
        parts = [word for word, there in (("files", app["source_kind"] != "files" and changed.get("files")), ("setup", changed.get("plan"))) if there]
        source += f", with changed {' and '.join(parts)}" if parts else ""
        return {
            "subject": {"app_id": app_id, "version_id": version["id"], "plan_sha256": version["plan_sha256"], "source_sha256": version["source_sha256"],
                        "commands_sha256": commands_sha256(version), "helper_id": helper_id},
            "name": app["name"], "about": app["about"], "number": version["number"], "source": source, "runs_on": helper["name"],
            "explain": load(version["notes_json"], {}).get("explain", []), "warnings": load(version["notes_json"], {}).get("warnings", []),
            "facts": [*change_words(changed, app["source_kind"]), *plan_facts(plan),
                      *plan_details(plan, commands, instructions=self._instructions(version, plan))],
        }

    @staticmethod
    def _instructions(version: Any, plan: AppPlan) -> str | None:
        """The text of the program's own container file, which decides about its images and steps."""
        path = apps_sources.source_path(version["source_sha256"])
        if plan.mode != "containerfile" or not path.is_file():
            return None
        name = plan.containerfile if plan.root in {"", "."} else f"{plan.root}/{plan.containerfile}"
        try:
            return apps_sources.read_files(path, [name])[0].get(name)
        except PlatformServiceError:
            return None

    def _approvable(self, db: sqlite3.Connection, app: Any, version_id: str, plan_hash: str, source_hash: str) -> Any:
        version = version_row(db, app["id"], version_id)
        self._require_policy(app["source_kind"], version)
        if version["state"] not in DRAFT_STATES:
            raise PlatformConflictError("This version was approved already.")
        if newest_version(db, app["id"])["id"] != version["id"] or not all(
                stored and hmac.compare_digest(str(stored), str(given)) for stored, given in (
                    (version["plan_sha256"], plan_hash), (version["source_sha256"], source_hash))):
            raise PlatformConflictError("The app changed since you looked at it. Look at the new version and approve that one.")
        plan = plan_of(version)
        if plan is None or plan_sha256(plan) != version["plan_sha256"]:
            raise PlatformConflictError("The plan of this version is not complete.")
        if problems := plan_problems(plan):
            raise PlatformConflictError(" ".join(problems))
        return version

    def _ready(self, db: sqlite3.Connection, app: Any, version: Any) -> str:
        """Checks what can be known before the start: credentials, memory and a computer with room."""
        plan = plan_of(version)
        closed = [] if self.server_admin else not_allowed(db, self.tenant_id, _credentials(plan))
        if closed and not version["credentials_for"]:
            raise refused(closed)
        for item in plan.secrets:
            if not CredentialService(self.store).get_status(item.credential_ref)["configured"]:
                raise PlatformConflictError(f"The app needs the credential {item.credential_ref}. Add it under Settings > Credentials first.")
        for name, where, values, whose in (
            ("LYNEWRIGHT_APPS_PROJECT_MEMORY_MB", "a.tenant_id=? AND a.project_id=?", (self.tenant_id, app["project_id"]), "this project"),
            ("LYNEWRIGHT_APPS_TOTAL_MEMORY_MB", "1=1", (), "this server"),
        ):
            used = promised_memory(db, where, values, except_app=app["id"])
            if used + plan.limits.memory_mb > setting(name):
                raise PlatformConflictError(f"The app wants {plan.limits.memory_mb} MB of memory. The apps of {whose} may use {setting(name)} MB "
                                            f"together and {used} MB are taken. Stop another app or give this one less.")
        helper_id = choose(db, app, plan)
        if closed and version["credentials_for"] != helper_id:
            raise PlatformOperationError(f"{app['name']} would now run on another computer and receives stored credentials. "
                                         "An administrator of this server has to start it there from the dashboard.")
        return helper_id

    def _let_have_credentials(self, db: sqlite3.Connection, version: Any, helper_id: str) -> None:
        """An administrator decided that this version may receive its credentials on this computer. Others may start it there again."""
        if self.server_admin and _credentials(plan_of(version)):
            db.execute("UPDATE app_versions SET credentials_for=? WHERE id=?", (helper_id, version["id"]))

    def approve(self, app_id: str, *, project_id: str, version_id: str, plan_hash: str, source_hash: str, actor: str, commands_hash: str = "",
                helper_id: str | None = None) -> dict[str, Any]:
        """``commands_hash``: the commands that were shown, when the version has some already.

        ``helper_id``: the computer that was named in the question, or nothing when none was there. Another one needs a new answer.
        """
        require_enabled()
        self._require_source(source_hash)
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                version = self._approvable(db, app, version_id, plan_hash, source_hash)
                if not hmac.compare_digest(commands_sha256(version), str(commands_hash)):
                    raise PlatformConflictError("The commands of the app are not the ones that were shown. Look at the new version and approve that one.")
                chosen = self._ready(db, app, version)
                if helper_id is not None and chosen != helper_id:
                    raise PlatformConflictError("The app would now run on another computer than the one that was shown. Look at it again.")
                helper_id = chosen
                self._leave_unfinished(db, app)
                self._move(db, app, helper_id)
                self._let_have_credentials(db, version, helper_id)
                db.execute("UPDATE app_versions SET state='queued',approved_by=?,approved_at=?,approved_commands_json=?,error_code='',error='' WHERE id=?",
                           (actor, time.time(), dump(command_hashes(commands_of(version))), version["id"]))
                db.execute("UPDATE apps SET desired='running',helper_id=?,updated_at=? WHERE id=?", (helper_id, time.time(), app_id))
                add_order(db, app, version, "build", helper_id=helper_id)
                add_event(db, app, "approved", by=actor, version=version["number"], plan_sha256=version["plan_sha256"], source_sha256=version["source_sha256"])
                sync_state(db, app_id)
        signal_change(self.store)
        return self.get(app_id, project_id=project_id)

    @staticmethod
    def _require_source(source_hash: str) -> None:
        """The files on the disk are still the ones that were looked at."""
        path = apps_sources.source_path(source_hash) if len(str(source_hash)) == 64 and str(source_hash).isalnum() else None
        if path is None or not path.is_file():
            raise PlatformConflictError("The app changed since you looked at it. Look at the new version and approve that one.")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != source_hash:
                raise PlatformConflictError("The stored source files were damaged. Create the app again.")

    @staticmethod
    def _leave_unfinished(db: sqlite3.Connection, app: Any) -> None:
        """A newer decision replaces work that has not finished; the version in use is not touched."""
        for row in db.execute("""SELECT DISTINCT v.id,v.image_id FROM app_versions v JOIN app_orders o ON o.version_id=v.id AND o.state IN ('queued','taken')
                                 WHERE v.app_id=? AND v.id<>COALESCE(?,'')""", (app["id"], app["current_version"])).fetchall():
            cancel_orders(db, app["id"], version_id=row["id"])
            db.execute("UPDATE app_versions SET state='stopped' WHERE id=?", (row["id"],))

    @staticmethod
    def _move(db: sqlite3.Connection, app: Any, helper_id: str) -> None:
        """Finished builds exist only on the computer that made them."""
        if app["helper_id"] and app["helper_id"] != helper_id:
            db.execute("UPDATE app_versions SET image_id='' WHERE app_id=?", (app["id"],))
            add_event(db, app, "moved")

    # ---- running

    def start(self, app_id: str, *, project_id: str, actor: str, version_id: str = "") -> dict[str, Any]:
        """The version in use, or exactly the approved version that is named."""
        return self._run(app_id, project_id=project_id, actor=actor, kind="started", version_id=version_id)

    def rollback(self, app_id: str, *, project_id: str, version_id: str, actor: str) -> dict[str, Any]:
        """Go back to an earlier version. It was approved exactly like this, so it needs no new approval."""
        return self._run(app_id, project_id=project_id, actor=actor, kind="rolled_back", version_id=version_id)

    def _run(self, app_id: str, *, project_id: str, actor: str, kind: str, version_id: str = "") -> dict[str, Any]:
        require_enabled()
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                chosen = version_id or app["current_version"]
                version = version_row(db, app_id, chosen) if chosen else db.execute(
                    "SELECT * FROM app_versions WHERE app_id=? AND approved_at IS NOT NULL ORDER BY number DESC LIMIT 1", (app_id,)).fetchone()
                if version is None or version["approved_at"] is None:
                    raise PlatformConflictError("This version was not approved yet. Look at its plan and approve it first.")
                self._require_policy(app["source_kind"], version)
                busy = db.execute("SELECT 1 FROM app_orders WHERE version_id=? AND state IN ('queued','taken') AND action IN ('build','start','restart')",
                                  (version["id"],)).fetchone()
                if busy or (version["state"] in RUNNING_STATES and app["desired"] == "running" and app["current_version"] == version["id"]):
                    if app["desired"] != "running":
                        db.execute("UPDATE apps SET desired='running' WHERE id=?", (app_id,))
                    return_now = True
                else:
                    return_now = False
                    plan = plan_of(version)
                    if problems := plan_problems(plan):
                        raise PlatformConflictError(" ".join(problems))
                    helper_id = self._ready(db, app, version)
                    self._let_have_credentials(db, version, helper_id)
                    cancel_orders(db, app_id, version_id=version["id"], actions=("stop",))
                    self._leave_unfinished(db, app)
                    image = version["image_id"] if app["helper_id"] == helper_id else ""
                    self._move(db, app, helper_id)
                    if not image:
                        self._require_source(version["source_sha256"])
                    db.execute("UPDATE apps SET desired='running',helper_id=?,updated_at=? WHERE id=?", (helper_id, time.time(), app_id))
                    db.execute("UPDATE app_versions SET state=?,error_code='',error='' WHERE id=?", ("starting" if image else "queued", version["id"]))
                    add_order(db, app, version, "start" if image else "build", helper_id=helper_id)
                    add_event(db, app, kind, by=actor, version=version["number"])
                    sync_state(db, app_id)
        if not return_now:
            signal_change(self.store)
        return self.get(app_id, project_id=project_id)

    def stop(self, app_id: str, *, project_id: str, actor: str) -> dict[str, Any]:
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                if app["desired"] == "running" or app["state"] in RUNNING_STATES | WORKING_STATES:
                    self._leave_unfinished(db, app)
                    cancel_orders(db, app_id, actions=("start", "restart", "build", "stop"))
                    db.execute("UPDATE apps SET desired='stopped',updated_at=? WHERE id=?", (time.time(), app_id))
                    current = version_row(db, app_id, app["current_version"]) if app["current_version"] else None
                    if current is not None and current["image_id"] and app["helper_id"]:
                        add_order(db, app, current, "stop", helper_id=app["helper_id"])
                    elif current is not None and current["state"] in WORKING_STATES | RUNNING_STATES:
                        db.execute("UPDATE app_versions SET state='stopped' WHERE id=?", (current["id"],))
                    add_event(db, app, "stop_asked", by=actor)
                    sync_state(db, app_id)
        signal_change(self.store)
        return self.get(app_id, project_id=project_id)

    def stop_project(self, project_id: str, *, actor: str) -> int:
        """An archived project cannot be opened any more, so its apps must not go on using a computer."""
        with self.store.connection() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='apps'").fetchone() is None:
                return 0
            found = [row[0] for row in db.execute("SELECT id FROM apps WHERE tenant_id=? AND project_id=? AND removed_at IS NULL AND desired='running'",
                                                  (self.tenant_id, project_id)).fetchall()]
        for app_id in found:
            self.stop(app_id, project_id=project_id, actor=actor)
        return len(found)

    def restart(self, app_id: str, *, project_id: str, actor: str) -> dict[str, Any]:
        require_enabled()
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("BEGIN IMMEDIATE")
                app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
                current = version_row(db, app_id, app["current_version"]) if app["current_version"] else None
                running = current is not None and current["image_id"] and app["desired"] == "running" and current["state"] in RUNNING_STATES
                if running and not db.execute("SELECT 1 FROM app_orders WHERE version_id=? AND state IN ('queued','taken')", (current["id"],)).fetchone():
                    self._require_policy(app["source_kind"], current)
                    if self._ready(db, app, current) != app["helper_id"]:
                        raise PlatformConflictError(NO_HELPER)
                    self._let_have_credentials(db, current, app["helper_id"])
                    add_order(db, app, current, "restart", helper_id=app["helper_id"])
                    add_event(db, app, "restarted", by=actor, version=current["number"])
        if not running:
            return self._run(app_id, project_id=project_id, actor=actor, kind="started")
        signal_change(self.store)
        return self.get(app_id, project_id=project_id)

    def delete(self, app_id: str, *, project_id: str, remove_data: bool, actor: str) -> dict[str, Any]:
        """The app disappears here at once. Its computer removes the container, the builds and, if asked, the data."""
        with self.store.connection() as db:
            ensure_schema(db)
            app = dict(app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id))
        if app["integration_id"]:
            from app.services.apps_connect import AppConnections

            AppConnections(self.store, tenant_id=self.tenant_id, actor=actor).disable(app["integration_id"])
        with self.store.connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            cancel_orders(db, app_id)
            db.execute("DELETE FROM app_tickets WHERE app_id=?", (app_id,))
            db.execute("UPDATE app_calls SET state='expired' WHERE app_id=? AND state IN ('queued','taken')", (app_id,))
            last = db.execute("SELECT * FROM app_versions WHERE app_id=? AND approved_at IS NOT NULL ORDER BY (id=?) DESC,number DESC LIMIT 1",
                              (app_id, app["current_version"] or "")).fetchone()
            enrolled = db.execute("SELECT 1 FROM deployment_workers WHERE id=? AND enabled=1", (app["helper_id"],)).fetchone()
            waiting = last is not None and enrolled is not None
            if waiting:
                add_order(db, app, last, "remove", helper_id=app["helper_id"], remove_data=remove_data)
                hashes = [row[0] for row in db.execute("SELECT source_sha256 FROM app_versions WHERE app_id=?", (app_id,)).fetchall()]
                db.execute("DELETE FROM app_versions WHERE app_id=? AND id<>?", (app_id, last["id"]))
                db.execute("UPDATE apps SET desired='stopped',removed_at=?,updated_at=?,current_version=? WHERE id=?", (time.time(), time.time(), last["id"], app_id))
                # The helper needs the plan to remove the app, but nobody needs the files any more.
                for sha256 in set(hashes):
                    if db.execute("""SELECT 1 FROM app_versions v JOIN apps a ON a.id=v.app_id WHERE v.source_sha256=? AND a.removed_at IS NULL LIMIT 1""",
                                  (sha256,)).fetchone() is None:
                        apps_sources.source_path(sha256).unlink(missing_ok=True)
            else:
                purge(db, app_id)
        signal_change(self.store)
        _audit("Deleted an app.", tenant_id=self.tenant_id, project_id=project_id, app_id=app_id, name=app["name"], remove_data=remove_data, actor=actor)
        return {"id": app_id, "deleted": True, "remove_data": remove_data, "waiting_for_helper": waiting}

    # ---- using

    def logs(self, app_id: str, *, project_id: str, lines: int = 200) -> dict[str, Any]:
        """Fresh lines when the app can be asked, else the last ones that were reported."""
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            newest = newest_version(db, app_id)
            current = version_row(db, app_id, app["current_version"]) if app["current_version"] else newest
        note = ""
        if current["image_id"] and app["state"] in RUNNING_STATES | {"stopped", "failed"} and newest["state"] not in WORKING_STATES | {"failed"}:
            try:
                return {"app_id": app_id, "fresh": True, "text": AppCalls(self.store).logs(
                    tenant_id=self.tenant_id, project_id=project_id, app_id=app_id, lines=lines), "note": ""}
            except (PlatformConflictError, PlatformOperationError) as exc:
                note = str(exc)
        shown = newest if newest["state"] in WORKING_STATES | {"failed"} else current
        return {"app_id": app_id, "fresh": False, "text": "\n".join(str(shown["log_tail"]).splitlines()[-lines:]), "note": note}

    def call(self, app_id: str, *, project_id: str, method: str = "GET", path: str = "/", query: dict[str, Any] | None = None,
             headers: dict[str, str] | None = None, body: Any = None, timeout_seconds: int | None = None) -> dict[str, Any]:
        sent = {str(key): str(value) for key, value in (headers or {}).items()}
        content: Any = None
        if body is not None:
            content = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            if not any(key.lower() == "content-type" for key in sent):
                sent["Content-Type"] = "text/plain; charset=utf-8" if isinstance(body, str) else "application/json"
        address = path + (f"{'&' if '?' in path else '?'}{urlencode(query, doseq=True)}" if query else "")
        answer = AppCalls(self.store).http(tenant_id=self.tenant_id, project_id=project_id, app_id=app_id, method=method, path=address,
                                           headers=sent, body=content, timeout_seconds=timeout_seconds)
        result: dict[str, Any] = {"status": answer["status_code"], "content_type": answer["content_type"], "bytes": len(answer["body"])}
        try:
            text = answer["body"].decode("utf-8")
        except UnicodeDecodeError:
            return result | {"note": "The answer is a file and not text. Open the app in the browser, or connect it to use its files in a line."}
        try:
            value = json.loads(text) if len(text) <= _MAX_CALL_TEXT else None
        except ValueError:
            value = None
        if value is not None:
            return result | {"json": value}
        return result | {"text": text[:_MAX_CALL_TEXT], **({"note": "The answer is longer and was cut."} if len(text) > _MAX_CALL_TEXT else {})}

    def open(self, app_id: str, *, project_id: str, actor: str) -> dict[str, Any]:
        """An address with a ticket that works once and only for a short time."""
        require_enabled()
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id)
            helper = next((row for row in helper_rows(db, self.tenant_id) if row["id"] == app["helper_id"]), None)
            view = self._summary(db, app, {helper["id"]: helper} if helper is not None else {})
            base = capabilities_of(helper).open_base if helper is not None and capabilities_of(helper) is not None else ""
        if app["open_mode"] == "closed":
            raise PlatformConflictError(f"{app['name']} is set to not open in a browser.")
        if not view["can_open"]:
            raise PlatformConflictError(
                f"{app['name']} is not running. Start it first." if view["state"] not in {"running", "unhealthy"} else
                "The computer that runs this app opens no pages in the browser. Set its open address first." if not base else
                view["state_text"] if view["state"] == "unhealthy" else f"{app['name']} has no page to open.")
        address = f"{_open_scheme()}://{app['slug']}.{base}/"
        if app["open_mode"] == "public":
            return {"url": address, "expires_at": None}
        ticket, now = secrets.token_urlsafe(32), time.time()
        expires = now + setting("LYNEWRIGHT_APP_TICKET_SECONDS")
        with self.store.connection() as db, db:
            db.execute("DELETE FROM app_tickets WHERE expires_at<?", (now,))
            db.execute("INSERT INTO app_tickets VALUES(?,?,?,?,?,?,?)",
                       (hashlib.sha256(ticket.encode()).hexdigest(), self.tenant_id, project_id, app_id, actor, now, expires))
        return {"url": f"{address}?{urlencode({TICKET_NAME: ticket})}", "expires_at": expires}

    def connect(self, app_id: str, *, project_id: str, actor: str) -> dict[str, Any]:
        from app.services.apps_connect import AppConnections

        require_enabled()
        return AppConnections(self.store, tenant_id=self.tenant_id, actor=actor).connect(app_id, project_id=project_id)

    # ---- computers

    def helpers(self, *, project_id: str) -> dict[str, Any]:
        """The computers of the workspace, and whether one of them can run the apps of this project."""
        found = AppHelpers(self.store).list(tenant_id=self.tenant_id, project_id=project_id)
        ready = any(item["ready"] for item in found)
        return {"enabled": apps_enabled(), "ready": ready, "helpers": found, "message": "" if ready else " ".join(
            [NO_HELPER, *(f"{item['name']}: {'; '.join(item['problems'])}." for item in found)])}


TICKET_NAME = "lynewright_ticket"


def _open_scheme() -> str:
    return "https" if os.getenv("LYNEWRIGHT_APP_OPEN_SCHEME", "http").strip().lower() == "https" else "http"


def _plan_error(exc: Exception) -> str:
    """The first problem in words, without the input: it may hold something that was typed by mistake."""
    if isinstance(exc, ValidationError):
        first = exc.errors(include_url=False, include_input=False, include_context=False)[0]
        where = ".".join(str(part) for part in first["loc"])
        return f"{where + ': ' if where else ''}{str(first['msg']).removeprefix('Value error, ')}"
    return "The changes are not valid."


def plan_facts(plan: AppPlan) -> list[str]:
    """What an app may reach and use, in words for someone who has never seen a plan."""
    limits, cores = plan.limits, f"{plan.limits.cpu_millis / 1000:g}"
    language = next((item["name"] for item in Apps.languages() if item["id"] == plan.language), "")
    kind = {"service": "It keeps running and can be opened or called.", "command": "It runs only when it is given work.",
            "background": "It keeps running in the background."}[plan.kind]
    facts = [
        f"A program in {language}. {kind}" if language else kind,
        f"Internet while it runs: {'only ' + fitted(plan.hosts) if plan.hosts else 'none'}.",
        f"Internet while it is built: {'only ' + fitted(plan.build_hosts) if plan.build_hosts else 'none'}.",
        f"Limits: {limits.memory_mb} MB memory, {cores} processor core{'' if cores == '1' else 's'}"
        + (f", {limits.data_mb} MB for its own data." if plan.data_path else ", keeps no data."),
    ]
    if plan.secrets:
        facts.append(f"It receives these stored credentials: {fitted(item.credential_ref for item in plan.secrets)}.")
    facts.append("It cannot see your files, the other apps or Lynewright itself.")
    return facts


def _audit(message: str, *, tenant_id: str, project_id: str, **details: Any) -> None:
    from app.services.application_logging import log_event

    log_event(level="info", category="apps", source="apps", message=message, details=details, tenant_id=tenant_id, project_id=project_id)
