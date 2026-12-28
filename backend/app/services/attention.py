"""What needs a person now, across every project of a workspace: one light read for the dashboard.

Nothing here loads a full run or a list of definitions. Counts and lists come from two covering
indexes, so the size of a run's stored outputs does not matter; only the few items that are shown
are looked at closer, and what is learned about them is kept in memory until they change.

Nothing here decides anything. An item says where it is answered; a review that belongs to chat
stays there, and the only thing offered for it is a reminder in that same chat.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from app.services import clear_messages
from app.services.interaction_actions import answerable_here
from app.services.line_corrections import correction_of
from app.services.line_engine import ProductionLineEngine, _duration_text, _stage_seconds
from app.services.line_holds import ACTIVE_STATUSES, LINE_HOLD, hold_view
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformStore

FAILED, PARTIAL = "failed", "done_with_errors"
PROBLEM_STATUSES = (FAILED, PARTIAL)
# Longest list sent to a phone; every count stays complete.
MAX_ITEMS = 50
RECENT_RUNS = 5
WEEK_SECONDS = 7 * 86400
# A second tap must not send the same reminder twice.
REMIND_COOLDOWN_SECONDS = 60.0
_REMINDER_EVENT = "gate.reminder_requested"
_MEMO_LIMIT = 2000
_NO_LINE = "Removed line"

# Additive: an older build ignores the indexes and the table. The indexes hold every column the
# overview reads, so the large JSON columns in the same rows are never touched.
_SCHEMA = (
    """CREATE INDEX IF NOT EXISTS line_runs_overview ON line_runs(
        tenant_id,line_id,created_at,status,project_id,id,current_stage,updated_at,archived_at)""",
    """CREATE INDEX IF NOT EXISTS production_lines_overview ON production_lines(
        tenant_id,project_id,id,name,version,enabled,updated_at,held_at,held_by,hold_reason,hold_source)""",
    """CREATE TABLE IF NOT EXISTS attention_dismissed (
        tenant_id TEXT NOT NULL, run_id TEXT NOT NULL, run_updated_at REAL NOT NULL,
        dismissed_by TEXT NOT NULL DEFAULT '', dismissed_at REAL NOT NULL, PRIMARY KEY (tenant_id, run_id))""",
)
_HEAD = "line_id,created_at,status,project_id,id,current_stage,updated_at,archived_at"
_ACTIVE_SQL = "status IN (" + ",".join(f"'{status}'" for status in ACTIVE_STATUSES) + ")"


class _Memo:
    """Small facts about items that did not change since they were last looked at."""

    def __init__(self, limit: int) -> None:
        self._items: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._lock, self._limit = threading.Lock(), limit

    def get(self, key: tuple[Any, ...], build: Callable[[], Any]) -> Any:
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
                return self._items[key]
        value = build()
        with self._lock:
            self._items[key] = value
            while len(self._items) > self._limit:
                self._items.popitem(last=False)
        return value


_memo = _Memo(_MEMO_LIMIT)


def _object(value: Any) -> dict[str, Any]:
    try:
        found = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _family(line_id: str) -> str:
    """Versions of one planned line are one line here: a new version replaces the old one's failure."""
    match = clear_messages._LINE_ID.match(line_id)
    return f"preview-{match.group(1)}" if match else line_id


def _version(line_id: str) -> str:
    return clear_messages.version(line_id).capitalize() if clear_messages._LINE_ID.match(line_id) else ""


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _epoch(stored: Any) -> float | None:
    """A database timestamp (UTC text) as seconds."""
    try:
        return datetime.fromisoformat(str(stored).replace(" ", "T")).replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _marks(values: Iterable[Any]) -> str:
    return ",".join("?" for _ in values)


class AttentionService:
    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str, user_id: str = "",
                 now: Callable[[], float] = time.time) -> None:
        self.engine = ProductionLineEngine(store, tenant_id=tenant_id)
        self.store, self.tenant_id, self.user_id, self.now = self.engine.store, self.engine.tenant_id, str(user_id), now
        with self.store.connection() as db:
            for statement in _SCHEMA:
                db.execute(statement)
            db.commit()

    # ---- small reads

    def _rows(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self.store.connection() as db:
            return db.execute(sql, tuple(args)).fetchall()

    def _projects(self) -> dict[str, str]:
        with self.store.connection() as db:
            if not _has_table(db, "tenant_projects"):
                return {}
            rows = db.execute("SELECT project_id,name FROM tenant_projects WHERE tenant_id=? AND status='active' "
                              "ORDER BY created_at,project_id", (self.tenant_id,)).fetchall()
        return {str(row["project_id"]): str(row["name"] or row["project_id"]) for row in rows}

    def _lines(self) -> dict[str, dict[str, Any]]:
        rows = self._rows("SELECT project_id,id,name,version,enabled,updated_at,held_at,held_by,hold_reason,hold_source "
                          "FROM production_lines WHERE tenant_id=?", (self.tenant_id,))
        return {str(row["id"]): {
            "id": str(row["id"]), "project_id": str(row["project_id"]), "name": str(row["name"]),
            "version": int(row["version"]), "version_label": _version(str(row["id"])), "enabled": bool(row["enabled"]),
            "updated_at": float(row["updated_at"]), **self._hold(row)} for row in rows}

    def _hold(self, row: Any) -> dict[str, Any]:
        hold = hold_view(row)
        return {**hold, "held_by": self.person(hold["held_by"]) if hold["held"] else ""}

    def _definition(self, line_id: str) -> dict[str, Any]:
        rows = self._rows("SELECT definition_json FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id))
        return _object(rows[0]["definition_json"]) if rows else {}

    def _labels(self, line: dict[str, Any] | None) -> dict[str, str]:
        """Stage names in order. Kept per saved version, so a list of lines parses each definition once."""
        if line is None:
            return {}
        return _memo.get(("labels", self.tenant_id, line["id"], line["version"], line["updated_at"]), lambda: {
            str(stage.get("id")): _sentence(clear_messages.stage_name(stage))
            for stage in clear_messages._stages(self._definition(line["id"]))})

    def _stage_label(self, line: dict[str, Any] | None, stage_id: str) -> str:
        return self._labels(line).get(stage_id) or _sentence(clear_messages.words(stage_id))

    # ---- names instead of internal ids

    def person(self, actor_id: str) -> str:
        """The name behind a stored actor id. An id nobody has a name for is not shown."""
        if not actor_id:
            return ""
        if actor_id == self.user_id:
            return "You"
        if not actor_id.isdigit():
            return actor_id if "@" in actor_id or " " in actor_id else ""
        with self.store.connection() as db:
            row = db.execute("SELECT email FROM users WHERE id=?", (int(actor_id),)).fetchone() if _has_table(db, "users") else None
        return str(row["email"]) if row is not None else ""

    def _started_by(self, run_id: str) -> dict[str, str]:
        """Who or what started a run: ``kind`` is automation, person, assistant or system."""
        def read() -> dict[str, str]:
            with self.store.connection() as db:
                event = db.execute(
                    "SELECT detail_json,actor_id FROM line_run_events WHERE tenant_id=? AND run_id=? "
                    "AND event_type='run.started' ORDER BY id LIMIT 1", (self.tenant_id, run_id)).fetchone()
                if event is None:
                    return {"kind": "system", "name": "", "actor_id": ""}
                origin = _object(event["detail_json"]).get("origin")
                automation_id = str(origin.get("automation_id") or "") if isinstance(origin, dict) else ""
                if automation_id:
                    rule = db.execute("SELECT name FROM operator_automations WHERE tenant_id=? AND id=?", (
                        self.tenant_id, automation_id)).fetchone() if _has_table(db, "operator_automations") else None
                    return {"kind": "automation", "name": str(rule["name"]) if rule else "", "actor_id": "",
                            "automation_id": automation_id}
                actor_id = str(event["actor_id"] or "")
                if not actor_id:
                    return {"kind": "system", "name": "", "actor_id": ""}
                stored = db.execute("SELECT actor_json FROM line_runs WHERE tenant_id=? AND id=?",
                                    (self.tenant_id, run_id)).fetchone()
            name = str(_object(stored["actor_json"]).get("name") or "") if stored is not None else ""
            person = actor_id.isdigit() or "@" in actor_id
            return {"kind": "person" if person else "assistant", "name": name, "actor_id": actor_id}

        found = _memo.get(("started", self.tenant_id, run_id), read)
        if found["kind"] == "person":
            return {"kind": "person", "name": self.person(found["actor_id"])}
        return {"kind": found["kind"], "name": found["name"]}

    # ---- what a run is about, and why it failed

    def _subject(self, run_id: str, definition: dict[str, Any]) -> dict[str, Any]:
        """The few run variables that name the run's topic, read without loading its context."""
        choices = [str(stage.get("id")) for stage in clear_messages._stages(definition) if stage.get("kind") == "gate:choice"]
        fields = [("vars", "", key) for key in ("title", "topic")]
        fields += [("stages", stage_id, key) for stage_id in choices for key in ("label", "title", "name")]
        paths = [f'$.vars."{key}"' if group == "vars" else f'$.stages."{stage_id}".output."{key}"'
                 for group, stage_id, key in fields]
        rows = self._rows(f"SELECT {','.join('json_extract(vars_json,?)' for _ in paths)} FROM line_runs WHERE tenant_id=? AND id=?",
                          [*paths, self.tenant_id, run_id])
        context: dict[str, Any] = {"vars": {}, "stages": {}}
        for (group, stage_id, key), value in zip(fields, rows[0] if rows else ()):
            if not isinstance(value, str):
                continue
            if group == "vars":
                context["vars"][key] = value
            else:
                context["stages"].setdefault(stage_id, {"output": {}})["output"][key] = value
        return context

    def _explain(self, head: sqlite3.Row, line: dict[str, Any] | None) -> dict[str, Any]:
        """Why a run failed and what to do, in the words the failure message in chat uses."""
        key = ("why", self.tenant_id, str(head["id"]), float(head["updated_at"]), line["version"] if line else 0)
        why = _memo.get(key, lambda: self._read_explanation(head, line))
        replaced_by = self.engine.restarted_as(str(head["id"])) if why["can_retry"] or why["can_restart"] else ""
        if not replaced_by:
            return why
        # Its new run makes the same thing, so going on with this one would make it twice.
        return {**why, "can_retry": False, "can_restart": False,
                "next_step": f"It was already started again, as run {replaced_by[:12]}. Look at that one instead."}

    def _read_explanation(self, head: sqlite3.Row, line: dict[str, Any] | None) -> dict[str, Any]:
        from app.services import run_diagnostics, run_failure_channel

        run_id = str(head["id"])
        definition = self._definition(line["id"]) if line else {}
        stages = self._rows("SELECT stage_id,status FROM line_stage_runs WHERE tenant_id=? AND run_id=?", (self.tenant_id, run_id))
        statuses = {str(row["stage_id"]): str(row["status"]) for row in stages}
        if str(head["status"]) == PARTIAL:
            return self._explain_partial(run_id, definition, statuses)
        stage_id = str(head["current_stage"] or "")
        if statuses.get(stage_id) != FAILED:
            stage_id = next((item for item, status in statuses.items() if status == FAILED), stage_id)
        stored = self._rows("SELECT error FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                            (self.tenant_id, run_id, stage_id))
        error = str(stored[0]["error"] or "") if stored else ""
        try:
            facts = clear_messages.failure_facts(
                self.store, self.tenant_id, definition=definition, context=self._subject(run_id, definition),
                statuses=statuses, stage_id=stage_id, error=error)
        except Exception:  # a missing fact never hides the failure itself
            facts = {}
        job_said = str(facts.get("job_said") or "")
        cause, suggestion = run_failure_channel.explain_failure(error, job_said)
        expired = run_failure_channel.is_expired_decision(error)
        published = str(facts.get("published") or "")
        stage = next((item for item in clear_messages._stages(definition) if str(item.get("id")) == stage_id), {})
        # The chat wording points to the dashboard; here the reader is in it already.
        suggestion = ("Choose Ask me again to get the same question once more, or dismiss this if you no longer need it."
                      if expired else suggestion.replace(" in the dashboard", ""))
        # A retry could publish the same thing twice, so looking comes before any other advice.
        check_first = published.startswith("not certain")
        if check_first:
            suggestion = "Look at the account first. Retry this step only if the post is not there."
        return {
            "stage_id": stage_id, "step": _sentence(facts.get("step") or clear_messages.words(stage_id) or "The start of the run"),
            "about": str(facts.get("about") or ""), "reason": cause, "next_step": _sentence(suggestion),
            "job_said": job_said, "published": _sentence(published), "check_first": check_first, "expired": expired,
            "technical": run_diagnostics.redact(run_failure_channel.readable_error(error)),
            "operation": ".".join(str(stage[key]) for key in ("contract", "operation") if stage.get(key)),
            "can_retry": bool(line and statuses.get(stage_id) == FAILED),
            "retry_label": "Ask me again" if expired else "Retry this step",
            # Starting again would make and publish a second one when something is already out.
            "can_restart": bool(line and line["enabled"] and not published.startswith(("yes", "not certain"))),
        }

    def _explain_partial(self, run_id: str, definition: dict[str, Any], statuses: dict[str, str]) -> dict[str, Any]:
        stage_id = next((item for item, status in statuses.items() if status == PARTIAL), "")
        counts = self._rows("SELECT json_extract(output_json,'$.failed') failed,json_extract(output_json,'$.total') total "
                            "FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?", (self.tenant_id, run_id, stage_id))
        stage = next((item for item in clear_messages._stages(definition) if str(item.get("id")) == stage_id), {"id": stage_id})
        failed, total = (counts[0]["failed"], counts[0]["total"]) if counts else (None, None)
        known = isinstance(failed, int) and isinstance(total, int) and failed > 0
        return {
            "stage_id": stage_id, "step": _sentence(clear_messages.stage_name(stage)),
            "about": clear_messages.run_subject(definition, self._subject(run_id, definition)),
            "reason": f"The run finished, but {failed} of {total} items failed." if known else "The run finished, but a part of it failed.",
            "next_step": "Open Items in the run to see why, then choose Retry failed items." if known else "Open the run to see which part failed.",
            "job_said": "", "published": "", "check_first": False, "expired": False, "technical": "", "operation": "",
            "can_retry": False, "retry_label": "", "can_restart": False, "items_failed": failed if known else 0,
        }

    # ---- lines whose newest finished run failed

    def _correction(self, row: sqlite3.Row) -> dict[str, Any]:
        """What the overview needs to know when a run is a correction or a requested new result; empty for others.

        ``silent``: it only made a preview, or its change was refused. The assistant that asked says so.
        """
        def read() -> dict[str, Any]:
            stored = self._rows("SELECT json_extract(vars_json,'$.vars.correction') correction FROM line_runs "
                                "WHERE tenant_id=? AND id=?", (self.tenant_id, str(row["id"])))
            found = correction_of({"vars": {"correction": _object(stored[0]["correction"])}}) if stored else {}
            if not found:
                return {}
            return {"silent": bool(found.get("preview")) or self.engine.refused_change(str(row["id"])),
                    "corrects": {str(found.get("of_run") or ""), str(found.get("first_run") or "")}}

        return _memo.get(("correction", self.tenant_id, str(row["id"]), float(row["updated_at"])), read)

    def _run_that_counts(self, family: str, newest: sqlite3.Row) -> sqlite3.Row | None:
        """The run that says whether a line works: a correction says nothing about that.

        A correction that failed for good is shown while it is the newest. One that worked also settles
        the run it corrects.
        """
        first = self._correction(newest)
        if not first or (str(newest["status"]) in PROBLEM_STATUSES and not first["silent"]):
            return newest
        settled: set[str] = set()
        prefix = family + "-" if family != str(newest["line_id"]) else ""
        where, args = ("substr(line_id,1,?)=?", [len(prefix), prefix]) if prefix else ("line_id=?", [family])
        for row in self._rows(f"SELECT {_HEAD} FROM line_runs WHERE tenant_id=? AND {where} AND NOT {_ACTIVE_SQL} "
                              "ORDER BY rowid DESC LIMIT 200", [self.tenant_id, *args]):
            found = self._correction(row)
            if not found:
                return None if str(row["id"]) in settled else row
            if not found["silent"] and str(row["status"]) == "done":
                settled |= found["corrects"]
        return None

    def _problems(self, lines: dict[str, dict[str, Any]]) -> list[tuple[sqlite3.Row, dict[str, Any], bool]]:
        """(run, line, dismissed) for each line whose newest finished run failed. Later success clears it."""
        rows = self._rows(
            f"SELECT {_HEAD},MAX(created_at) FROM line_runs WHERE tenant_id=? AND NOT {_ACTIVE_SQL} GROUP BY line_id",
            (self.tenant_id,))
        newest: dict[str, sqlite3.Row] = {}
        for row in rows:
            family = _family(str(row["line_id"]))
            if family not in newest or row["created_at"] > newest[family]["created_at"]:
                newest[family] = row
        versions: dict[str, list[dict[str, Any]]] = {}
        for line in lines.values():
            versions.setdefault(_family(line["id"]), []).append(line)
        dismissed = {str(row["run_id"]): float(row["run_updated_at"]) for row in self._rows(
            "SELECT run_id,run_updated_at FROM attention_dismissed WHERE tenant_id=?", (self.tenant_id,))}
        found = []
        for family, latest in newest.items():
            known = versions.get(family)
            row = self._run_that_counts(family, latest) if known else None
            if row is None or str(row["status"]) not in PROBLEM_STATUSES or row["archived_at"] or not known:
                continue
            line = lines.get(str(row["line_id"])) or max(known, key=lambda item: item["updated_at"])
            line = {**line, "enabled": any(item["enabled"] for item in known)}
            # A retry that fails again changes the run, so it is shown again.
            found.append((row, line, dismissed.get(str(row["id"]), -1.0) >= float(row["updated_at"])))
        return sorted(found, key=lambda item: -float(item[0]["updated_at"]))

    def _problem_item(self, row: sqlite3.Row, line: dict[str, Any], projects: dict[str, str]) -> dict[str, Any]:
        why = self._explain(row, line)
        project_id = str(row["project_id"] or line["project_id"])
        return {
            "run_id": str(row["id"]), "status": str(row["status"]), "line_id": str(row["line_id"]), "line_name": line["name"],
            "version_label": _version(str(row["line_id"])), "project_id": project_id,
            "project_name": projects.get(project_id, project_id), "failed_at": float(row["updated_at"]),
            **{key: why[key] for key in ("step", "about", "reason", "next_step", "published", "expired")},
        }

    # ---- what waits for a person

    def _waiting_facts(self, head: sqlite3.Row, line: dict[str, Any] | None) -> dict[str, Any]:
        def read() -> dict[str, Any]:
            from app.config import get_settings

            run_id, stage_id = str(head["id"]), str(head["current_stage"] or "")
            definition = self._definition(line["id"]) if line else {}
            stage = next((item for item in clear_messages._stages(definition) if str(item.get("id")) == stage_id), {"id": stage_id})
            kind = {"gate:review": "review", "gate:choice": "choice"}.get(str(stage.get("kind") or ""), "")
            if not kind:
                asked = self._rows("SELECT json_extract(output_json,'$.waiting.kind') kind FROM line_stage_runs "
                                   "WHERE tenant_id=? AND run_id=? AND stage_id=?", (self.tenant_id, run_id, stage_id))
                kind = "review" if asked and asked[0]["kind"] == "review" else "input"
            in_chat = stage.get("kind") == "gate:review" and definition.get("review_by") == "telegram"
            facts = self.engine._gate_wait_facts(run_id, stage_id)
            return {
                "kind": kind, "answer_in": "telegram" if in_chat else "dashboard" if kind != "input" else "run",
                "asked_in_chat": in_chat or stage.get("kind") == "gate:choice", "gate": bool(stage.get("kind", "").startswith("gate:")),
                "stage": stage, "step": clear_messages.stage_name(stage),
                "about": clear_messages.run_subject(definition, self._subject(run_id, definition)),
                "since": facts["since"] if facts["since"] is not None else float(head["updated_at"]),
                "expires_after": _stage_seconds(stage, "expires_after_seconds", get_settings().line_gate_expires_after_seconds),
            }

        found = _memo.get(("waiting", self.tenant_id, str(head["id"]), float(head["updated_at"]),
                           str(head["current_stage"]), line["version"] if line else 0), read)
        return dict(found)

    def _chat_session(self, head: sqlite3.Row, facts: dict[str, Any]) -> dict[str, Any] | None:
        from app.services import choice_channel

        if not facts["asked_in_chat"] or not head["project_id"]:
            return None
        try:
            return choice_channel.latest_session(
                tenant_id=self.tenant_id, project_id=str(head["project_id"]),
                set_key=self.engine._gate_set_key(str(head["id"]), {**facts["stage"], "id": str(head["current_stage"])}))
        except sqlite3.Error:
            return None

    def _waiting_item(self, head: sqlite3.Row, line: dict[str, Any] | None, projects: dict[str, str]) -> dict[str, Any]:
        facts, now = self._waiting_facts(head, line), self.now()
        session = self._chat_session(head, facts)
        state = str((session or {}).get("status") or "")
        # What the person needs to know about the question in chat, not the stored delivery state.
        chat_state = ("sent" if state == "open" else "sending" if state in {"sending", "delivering"}
                      else "no_chat" if state == "no_chat" else "not_sent") if facts["asked_in_chat"] else ""
        expires_at = None
        if facts["gate"] and facts["expires_after"] > 0:
            expires_at = facts["since"] + facts["expires_after"] + self.engine.held_seconds(str(head["id"]), facts["since"], now)
        project_id = str(head["project_id"] or "")
        return {
            "id": str(head["id"]), "kind": facts["kind"], "answer_in": facts["answer_in"], "run_id": str(head["id"]),
            "stage_id": str(head["current_stage"]), "line_id": str(head["line_id"]), "line_name": line["name"] if line else _NO_LINE,
            "version_label": _version(str(head["line_id"])), "project_id": project_id,
            "project_name": projects.get(project_id, project_id), "title": facts["step"], "about": facts["about"],
            "since": facts["since"], "sent_at": _epoch(session["created_at"]) if session and chat_state == "sent" else None,
            "expires_at": expires_at, "chat_state": chat_state, "can_remind": chat_state == "sent",
        }

    def _operator_items(self, projects: dict[str, str]) -> list[dict[str, Any]]:
        with self.store.connection() as db:
            if not _has_table(db, "operator_approvals"):
                return []
            rows = db.execute("SELECT id,project_id,action,summary,created_at FROM operator_approvals "
                              "WHERE tenant_id=? AND status='pending' ORDER BY created_at DESC LIMIT ?",
                              (self.tenant_id, MAX_ITEMS)).fetchall()
        return [self._question(row, projects, kind="operator", answer_in="dashboard", title="The Operator asks for your OK",
                               about=str(row["summary"] or clear_messages.words(row["action"]))) for row in rows]

    def _assistant_items(self, projects: dict[str, str]) -> list[dict[str, Any]]:
        """Questions an assistant's change is waiting for. Most can be answered here; some only in chat."""
        with self.store.connection() as db:
            if not _has_table(db, "interaction_actions"):
                return []
            rows = db.execute(
                "SELECT * FROM interaction_actions "
                "WHERE tenant_id=? AND status='pending' AND expires_at_epoch>? ORDER BY created_at DESC LIMIT ?",
                (self.tenant_id, self.now(), MAX_ITEMS)).fetchall()
        items = []
        for row in rows:
            payload = _object(row["payload_ref"])
            if payload.get("kind") != "mcp_human_approval":
                continue
            lines = [item.strip() for item in str(row["summary"] or "").splitlines() if item.strip()]
            asks = clear_messages._ASKS.get(str(payload.get("tool") or ""))
            title = lines[0].removeprefix("❓ ") if lines and lines[0].startswith("❓") else asks[0] if asks else "An assistant asks for your OK"
            about = next((item for item in lines if re.match(r"(Line|Automation|Project|File|Service): ", item)), "")
            # The same rule the answer itself is checked against, so this never offers what the server refuses.
            answer_in = "telegram" if answerable_here(dict(row)) else "dashboard"
            items.append({**self._question(row, projects, kind="assistant", answer_in=answer_in, title=title, about=about),
                          "expires_at": float(row["expires_at_epoch"]), "chat_state": "sent", "sent_at": _epoch(row["created_at"])})
        return items

    @staticmethod
    def _question(row: Any, projects: dict[str, str], *, kind: str, answer_in: str, title: str, about: str) -> dict[str, Any]:
        project_id = str(row["project_id"] or "")
        return {
            "id": str(row["id"]), "kind": kind, "answer_in": answer_in, "run_id": "", "stage_id": "", "line_id": "", "line_name": "",
            "version_label": "", "project_id": project_id, "project_name": projects.get(project_id, project_id),
            "title": clear_messages.short(title, 160), "about": clear_messages.short(about, 200), "since": _epoch(row["created_at"]),
            "sent_at": None, "expires_at": None, "chat_state": "", "can_remind": False,
        }

    def _chat_links(self, project_ids: Iterable[str]) -> dict[str, str]:
        """A link that opens the bot's own chat, for each project whose bot has a known name."""
        with self.store.connection() as db:
            if not _has_table(db, "interaction_connections"):
                return {}
            rows = db.execute("SELECT project_id,external_identity FROM interaction_connections WHERE tenant_id=? AND enabled=1 "
                              "AND channel_type='telegram' ORDER BY created_at DESC", (self.tenant_id,)).fetchall()
        wanted = set(project_ids)
        return {str(row["project_id"]): f"https://t.me/{str(row['external_identity'])[1:]}" for row in rows
                if str(row["project_id"]) in wanted and re.fullmatch(r"@[A-Za-z0-9_]{3,64}", str(row["external_identity"] or ""))}

    # ---- the overview

    def summary(self, *, since: float | None = None) -> dict[str, Any]:
        """Everything the first screen needs. ``since`` is the start of the reader's day (default: today, UTC)."""
        from app.config import get_settings

        now = self.now()
        day = now - now % 86400 if since is None else min(max(float(since), now - 2 * 86400), now)
        names, lines = self._projects(), self._lines()
        visible = (lambda project_id: not names or not project_id or project_id in names)
        counts = {project_id: {"project_id": project_id, "name": name, "lines": 0, "runs_today": 0, "running": 0, "waiting": 0,
                               "failed": 0, "held": 0, "last_activity_at": None} for project_id, name in names.items()}

        def count(project_id: str) -> dict[str, Any]:
            return counts.setdefault(project_id, {
                "project_id": project_id, "name": project_id or "No project", "lines": 0, "runs_today": 0, "running": 0,
                "waiting": 0, "failed": 0, "held": 0, "last_activity_at": None})

        lines = {key: line for key, line in lines.items() if visible(line["project_id"])}
        for line in lines.values():
            count(line["project_id"])["lines"] += 1
        for row in self._rows(
                "SELECT project_id,status,SUM(created_at>=?) today,COUNT(*) total,MAX(updated_at) latest FROM line_runs "
                "WHERE tenant_id=? AND archived_at IS NULL GROUP BY project_id,status", (day, self.tenant_id)):
            if not visible(str(row["project_id"])):
                continue
            entry = count(str(row["project_id"]))
            entry["runs_today"] += int(row["today"] or 0)
            entry["running"] += int(row["total"]) if str(row["status"]) in {"queued", "running"} else 0
            entry["last_activity_at"] = max(entry["last_activity_at"] or 0.0, float(row["latest"]))

        waiting, active_lines = self._waiting(lines, names, visible)
        for item in waiting:
            if item["kind"] != "input":
                count(item["project_id"])["waiting"] += 1
        limit_days = get_settings().overview_failure_days
        hidden = {"dismissed": 0, "older": 0, "off": 0}
        shown = []
        for row, line, dismissed in self._problems(lines):
            if dismissed:
                hidden["dismissed"] += 1
            elif not line["enabled"]:
                hidden["off"] += 1
            elif limit_days and float(row["updated_at"]) < now - limit_days * 86400:
                hidden["older"] += 1
            else:
                shown.append((row, line))
                count(str(row["project_id"] or line["project_id"]))["failed"] += 1
        failed = [{**self._problem_item(row, line, names), "running_again": _family(line["id"]) in active_lines}
                  for row, line in shown[:MAX_ITEMS]]
        held = self._held(lines, names, visible)
        for item in held:
            count(item["project_id"])["held"] += 1
        asked = [item for item in waiting if item["kind"] != "input"]
        links = self._chat_links(item["project_id"] for item in asked if item["answer_in"] == "telegram")
        for item in waiting:
            item["chat_url"] = links.get(item["project_id"], "") if item["answer_in"] == "telegram" else ""
        projects = [entry for entry in counts.values() if entry["project_id"] or entry["lines"] or entry["last_activity_at"]]
        return {
            "generated_at": now, "projects": projects,
            "totals": {**{key: sum(entry[key] for entry in projects) for key in ("lines", "runs_today", "running", "held")},
                       "waiting": len(asked), "waiting_here": sum(item["answer_in"] == "dashboard" for item in asked),
                       "failed": sum(str(row["status"]) == FAILED for row, _ in shown),
                       "partial": sum(str(row["status"]) == PARTIAL for row, _ in shown)},
            "waiting": waiting[:MAX_ITEMS * 2], "failed": failed, "held": held[:MAX_ITEMS],
            "hidden": {**hidden, "failure_days": limit_days},
            "recent": self._run_items(self._recent(names, RECENT_RUNS), lines, names),
        }

    def _recent(self, names: dict[str, str], limit: int) -> list[sqlite3.Row]:
        scope = f" AND project_id IN ({_marks(names)},'')" if names else ""
        return self._rows(f"SELECT {_HEAD} FROM line_runs WHERE tenant_id=? AND archived_at IS NULL{scope} "
                          "ORDER BY rowid DESC LIMIT ?", [self.tenant_id, *names, limit])

    def _active(self) -> list[sqlite3.Row]:
        return self._rows(f"SELECT {_HEAD} FROM line_runs WHERE tenant_id=? AND {_ACTIVE_SQL} AND archived_at IS NULL "
                          "ORDER BY updated_at DESC", (self.tenant_id,))

    def _waiting(self, lines: dict[str, dict[str, Any]], names: dict[str, str],
                 visible: Callable[[str], bool]) -> tuple[list[dict[str, Any]], set[str]]:
        """(questions, newest first; the lines that are working right now)."""
        active = [row for row in self._active() if visible(str(row["project_id"]))]
        items = [self._waiting_item(row, lines.get(str(row["line_id"])), names) for row in active if str(row["status"]) == "waiting"]
        items += [item for item in [*self._operator_items(names), *self._assistant_items(names)] if visible(item["project_id"])]
        # What runs out first comes first; then the newest.
        items.sort(key=lambda item: (item["kind"] == "input", item["expires_at"] or float("inf"), -(item["since"] or 0.0)))
        return items, {_family(str(row["line_id"])) for row in active if str(row["status"]) != "waiting"}

    def _held(self, lines: dict[str, dict[str, Any]], names: dict[str, str],
              visible: Callable[[str], bool]) -> list[dict[str, Any]]:
        items = [{"kind": "line", "run_id": "", "line_id": line["id"], "line_name": line["name"], "version_label": line["version_label"],
                  "project_id": line["project_id"], "held_at": line["held_at"], "held_by": line["held_by"],
                  "reason": line["hold_reason"], "automatic": line["hold_source"] == "automatic"}
                 for line in lines.values() if line["held"]]
        for row in self._rows(
                "SELECT id,line_id,project_id,held_at,held_by,hold_reason,hold_source FROM line_runs WHERE rowid IN "
                f"(SELECT rowid FROM line_runs WHERE tenant_id=? AND {_ACTIVE_SQL} AND archived_at IS NULL) "
                "AND held_at IS NOT NULL AND hold_source<>?", (self.tenant_id, LINE_HOLD)):
            if visible(str(row["project_id"])):
                line = lines.get(str(row["line_id"]))
                items.append({
                    "kind": "run", "run_id": str(row["id"]), "line_id": str(row["line_id"]), "line_name": line["name"] if line else _NO_LINE,
                    "version_label": _version(str(row["line_id"])), "project_id": str(row["project_id"]), "held_at": float(row["held_at"]),
                    "held_by": self.person(str(row["held_by"] or "")), "reason": str(row["hold_reason"] or ""), "automatic": False})
        for item in items:
            item["project_name"] = names.get(item["project_id"], item["project_id"])
        return sorted(items, key=lambda item: -(item["held_at"] or 0.0))

    # ---- lists

    def _run_items(self, rows: list[sqlite3.Row], lines: dict[str, dict[str, Any]], names: dict[str, str]) -> list[dict[str, Any]]:
        ids = [str(row["id"]) for row in rows]
        durations: dict[str, float] = {}
        holds: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), 400):
            part = ids[start:start + 400]
            durations.update({str(row["run_id"]): float(row["total"] or 0) for row in self._rows(
                f"SELECT run_id,SUM(duration_s) total FROM line_stage_runs WHERE tenant_id=? AND run_id IN ({_marks(part)}) GROUP BY run_id",
                [self.tenant_id, *part])})
        active = [str(row["id"]) for row in rows if str(row["status"]) in ACTIVE_STATUSES][:400]
        if active:
            holds = {str(row["id"]): self._hold(row) for row in self._rows(
                f"SELECT id,held_at,held_by,hold_reason,hold_source FROM line_runs WHERE tenant_id=? AND id IN ({_marks(active)})",
                [self.tenant_id, *active])}
        items = []
        for row in rows:
            run_id, status, line = str(row["id"]), str(row["status"]), lines.get(str(row["line_id"]))
            why = self._explain(row, line) if status in PROBLEM_STATUSES else {}
            project_id = str(row["project_id"] or "")
            items.append({
                "id": run_id, "line_id": str(row["line_id"]), "line_name": line["name"] if line else _NO_LINE,
                "version_label": _version(str(row["line_id"])), "project_id": project_id, "project_name": names.get(project_id, project_id),
                "status": status, "stage_label": self._stage_label(line, str(row["current_stage"])) if row["current_stage"] else "",
                "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"]),
                "duration_s": durations.get(run_id) or max(0.0, float(row["updated_at"]) - float(row["created_at"])),
                "started_by": self._started_by(run_id), "about": why.get("about", ""), "reason": why.get("reason", ""),
                "next_step": why.get("next_step", ""),
                **holds.get(run_id, {"held": False, "held_at": None, "held_by": "", "hold_reason": "", "hold_source": ""}),
            })
        return items

    def runs(self, *, project_id: str = "", line_id: str = "", status: str = "", limit: int = 30) -> dict[str, Any]:
        """Newest runs with their plain reason and who started them; ``total`` counts every match."""
        where, args = "tenant_id=? AND archived_at IS NULL", [self.tenant_id]
        for column, value in (("project_id", project_id), ("line_id", line_id)):
            if value:
                where += f" AND {column}=?"
                args.append(value)
        if status == "running":
            where += " AND status IN ('queued','running')"
        elif status == "held":
            where += (f" AND id IN (SELECT id FROM line_runs WHERE rowid IN (SELECT rowid FROM line_runs WHERE tenant_id=? AND {_ACTIVE_SQL}) "
                      "AND held_at IS NOT NULL)")
            args.append(self.tenant_id)
        elif status:
            where += " AND status=?"
            args.append(status)
        rows = self._rows(f"SELECT {_HEAD} FROM line_runs WHERE {where} ORDER BY rowid DESC LIMIT ?", [*args, limit])
        total = int(self._rows(f"SELECT COUNT(*) total FROM line_runs WHERE {where}", args)[0]["total"])
        return {"items": self._run_items(rows, self._lines(), self._projects()), "total": total}

    def lines(self, *, project_id: str) -> dict[str, Any]:
        """The project's lines (and shared ones) with their newest run and whether they need a person."""
        every, names = self._lines(), self._projects()
        chosen = [line for line in every.values() if line["project_id"] in {project_id, ""}]
        latest = {str(row["line_id"]): row for row in self._rows(
            f"SELECT {_HEAD},MAX(created_at) FROM line_runs WHERE tenant_id=? AND archived_at IS NULL GROUP BY line_id", (self.tenant_id,))}
        week = {str(row["line_id"]): int(row["total"]) for row in self._rows(
            "SELECT line_id,COUNT(*) total FROM line_runs WHERE tenant_id=? AND archived_at IS NULL AND created_at>=? GROUP BY line_id",
            (self.tenant_id, self.now() - WEEK_SECONDS))}
        problems = {str(row["line_id"]): (row, line) for row, line, _dismissed in self._problems(every)}
        active: dict[str, str] = {}
        for row in self._active():
            # A question goes before work in progress: it is what the person can act on.
            if str(row["status"]) == "waiting" or str(row["line_id"]) not in active:
                active[str(row["line_id"])] = "waiting" if str(row["status"]) == "waiting" else "running"
        items = []
        for line in chosen:
            newest, problem = latest.get(line["id"]), problems.get(line["id"])
            state = ("off" if not line["enabled"] else active.get(line["id"], "") if active.get(line["id"]) == "waiting"
                     else {FAILED: "failed", PARTIAL: "partial"}[str(problem[0]["status"])] if problem
                     else "held" if line["held"] else active.get(line["id"], ""))
            items.append({
                **{key: line[key] for key in ("id", "name", "project_id", "enabled", "version_label", "held", "held_at", "held_by",
                                              "hold_reason", "hold_source")},
                "stages": list(self._labels(line).values()), "state": state, "runs_this_week": week.get(line["id"], 0),
                "reason": line["hold_reason"] if state == "held" else self._explain(*problem)["reason"] if problem else "",
                "last_run": {"id": str(newest["id"]), "status": str(newest["status"]), "created_at": float(newest["created_at"])}
                if newest is not None else None,
            })
        return {"items": items, "project_name": names.get(project_id, project_id)}

    # ---- one run

    def _head(self, run_id: str) -> sqlite3.Row:
        rows = self._rows(f"SELECT {_HEAD} FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id))
        if not rows:
            raise PlatformNotFoundError("Production line run was not found.")
        return rows[0]

    def run(self, run_id: str) -> dict[str, Any]:
        """What a person needs to know about one run: why it failed, what it waits for, or that it stopped moving."""
        head, names = self._head(run_id), self._projects()
        line = self._lines().get(str(head["line_id"]))
        item = self._run_items([head], {line["id"]: line} if line else {}, names)[0]
        status = item["status"]
        waiting = self._waiting_item(head, line, names) if status == "waiting" else None
        if waiting is not None:
            waiting["chat_url"] = self._chat_links([waiting["project_id"]]).get(waiting["project_id"], "")
        return {**item, "failure": self._explain(head, line) if status in PROBLEM_STATUSES else None,
                "waiting": waiting, "stuck": self._stuck(run_id, line) if status == "running" else None}

    def _stuck(self, run_id: str, line: dict[str, Any] | None) -> dict[str, str] | None:
        from app.services import run_diagnostics

        if line is None:
            return None
        view = run_diagnostics.diagnose(self.engine, run_id)
        current = next((item for item in view["stages"] if item["stage_id"] == view["current_stage"]), None)
        idle = (current or {}).get("last_event_age_seconds")
        stage = next((item for item in clear_messages._stages(self._definition(line["id"]))
                      if str(item.get("id")) == view["current_stage"]), None)
        if view["held"] or not current or idle is None or idle <= run_diagnostics.stall_seconds_for(stage):
            return None
        return {"reason": f"Nothing has moved for {_duration_text(idle)} at {self._stage_label(line, view['current_stage'])}.",
                "next_step": "Lynewright checks this by itself and stops the step if it does not go on. You can also cancel the run.",
                "technical": view["why_stuck"]}

    # ---- the few things a person can do from the overview

    def dismiss(self, run_id: str) -> None:
        """Take a failure off the overview until the same run, or a later one, fails again."""
        head = self._head(run_id)
        if str(head["status"]) not in PROBLEM_STATUSES:
            raise PlatformConflictError("This run did not fail, so there is nothing to dismiss.")
        with self.store.connection() as db:
            db.execute("INSERT INTO attention_dismissed(tenant_id,run_id,run_updated_at,dismissed_by,dismissed_at) VALUES(?,?,?,?,?) "
                       "ON CONFLICT(tenant_id,run_id) DO UPDATE SET run_updated_at=excluded.run_updated_at,"
                       "dismissed_by=excluded.dismissed_by,dismissed_at=excluded.dismissed_at",
                       (self.tenant_id, run_id, float(head["updated_at"]), self.user_id, self.now()))
            db.commit()

    def remind(self, run_id: str) -> dict[str, str]:
        """Point to an open question again in the chat it was sent to. The question and its buttons stay as they are."""
        import asyncio

        from app.services import choice_channel

        head = self._head(run_id)
        if str(head["status"]) != "waiting":
            raise PlatformConflictError("This run is not waiting for an answer any more.")
        line = self._lines().get(str(head["line_id"]))
        facts = self._waiting_facts(head, line)
        session = self._chat_session(head, facts)
        if session is None or session["status"] != "open":
            raise PlatformConflictError("There is no open question in Telegram to point to. Lynewright sends a missing question again by itself.")
        last = self._rows("SELECT MAX(created_at) at FROM line_run_events WHERE tenant_id=? AND run_id=? AND event_type=?",
                          (self.tenant_id, run_id, _REMINDER_EVENT))[0]["at"]
        if last is not None and self.now() - float(last) < REMIND_COOLDOWN_SECONDS:
            raise PlatformConflictError("A reminder was sent a moment ago. Look in Telegram.")
        self.engine._event(run_id, _REMINDER_EVENT, stage_id=str(head["current_stage"]), detail={}, actor_id=self.user_id)
        text = (f"⏰ {line['name'] if line else 'A run'} waits for your decision: {facts['step']}."
                + (f"\nAbout: {facts['about']}" if facts["about"] else "") + "\nUse the buttons on the earlier message.")
        sent = asyncio.run(choice_channel.send_reminder(str(session["id"]), text=text))
        if sent.get("status") != "sent":
            raise PlatformConflictError("The reminder could not be sent to Telegram. Try again in a minute.")
        return {"status": "sent"}

    def restart(self, run_id: str, *, actor: Any = None) -> dict[str, Any]:
        """A new run of the same line with the same inputs, as "Restart run" does in chat."""
        from app.services.run_failure_channel import close_after_restart, fresh_variables

        head = self._head(run_id)
        line = self._lines().get(str(head["line_id"]))
        if str(head["status"]) != FAILED or not self._explain(head, line)["can_restart"]:
            raise PlatformConflictError("This run cannot be started again from here.")
        stored = self._rows("SELECT vars_json FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id))
        variables = _object(stored[0]["vars_json"]).get("vars")
        run = self.engine.start(str(head["line_id"]), variables=fresh_variables(variables if isinstance(variables, dict) else {}),
                                project_id=str(head["project_id"] or ""), actor=actor, restart_of=run_id)
        close_after_restart(tenant_id=self.tenant_id, run_id=run_id, new_run_id=str(run["id"]))
        return {"id": str(run["id"]), "held": bool(run["held"])}


__all__ = ["AttentionService"]
