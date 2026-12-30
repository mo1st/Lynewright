"""Ideas: one sentence of a person becomes an app or a production line that runs.

questions -> proposal -> (a person says yes) -> building -> ready, or failed. A proposal shows in plain words
what is made and what it may reach. Whatever changes later, also a repair by an AI, is a new proposal that needs
a new yes. The parts: ``ideas_starters`` (ready products), ``ideas_proposals`` (checks), ``ideas_ai`` (optional),
``ideas_lines`` (lines) and ``apps`` (building and running).
"""
from __future__ import annotations

from collections.abc import Callable
import html
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Protocol

from app.services import ideas_proposals as proposals, ideas_starters
from app.services.apps_sources import files_sha256
from app.services.ideas_ai import FILE_RULES, AiSilent, IdeaAi, read_answer
from app.services.ideas_lines import IdeaLines
from app.services.ideas_proposals import ProposalProblem
from app.services.ideas_starters import AnswerProblems, starter_files, starters
from app.services.integration_errors import redact_diagnostic
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformServiceError, PlatformStore, PlatformValidationError,
)

logger = logging.getLogger(__name__)
KEPT_IDEAS = 200
LEASE_SECONDS = 60
AI_LEASE_SECONDS = 900
STARTING = {"queued", "building", "built", "starting"}
UNHEALTHY_SECONDS = 90
PROGRESS = {
    "queued": "Lynewright waits for the computer that builds it.",
    "building": "Lynewright is building it. This usually takes a few minutes only the first time.",
    "built": "It is built and will be started now.", "starting": "It is starting.", "running": "It runs. Lynewright is trying it out.",
    "line": "The line is saved and does its first run now.",
}


class AppsPort(Protocol):
    """What ideas need from ``app.services.apps.Apps``."""

    def helpers(self, *, project_id: str) -> dict[str, Any]: ...
    def create(self, *, project_id: str, name: str, source: dict[str, Any], about: str = "", actor: str) -> dict[str, Any]: ...
    def get(self, app_id: str, *, project_id: str) -> dict[str, Any]: ...
    def change_plan(self, app_id: str, *, project_id: str, changes: dict[str, Any], actor: str) -> dict[str, Any]: ...
    def replace_source(self, app_id: str, *, project_id: str, source: dict[str, Any], actor: str) -> dict[str, Any]: ...
    def approve(self, app_id: str, *, project_id: str, version_id: str, plan_hash: str, source_hash: str, actor: str) -> dict[str, Any]: ...
    def start(self, app_id: str, *, project_id: str, actor: str, version_id: str = "") -> dict[str, Any]: ...
    def call(self, app_id: str, *, project_id: str, method: str, path: str, timeout_seconds: int) -> dict[str, Any]: ...
    def logs(self, app_id: str, *, project_id: str, lines: int) -> dict[str, Any]: ...


def repairs_allowed() -> int:
    try:
        return max(0, min(5, int(os.getenv("LYNEWRIGHT_IDEA_REPAIRS", "2"))))
    except ValueError:
        return 2


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS ideas (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL,
            starter TEXT NOT NULL DEFAULT '', example TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT 'en',
            suggestions_json TEXT NOT NULL DEFAULT '[]', answers_json TEXT NOT NULL DEFAULT '{}', proposal_json TEXT NOT NULL DEFAULT '{}',
            proposal_sha256 TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', checks_json TEXT NOT NULL DEFAULT '[]',
            app_id TEXT NOT NULL DEFAULT '', version_id TEXT NOT NULL DEFAULT '',
            line_id TEXT NOT NULL DEFAULT '', rule_id TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0, repairs INTEGER NOT NULL DEFAULT 0, events_json TEXT NOT NULL DEFAULT '[]',
            progress TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 1, lease_until REAL NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS ideas_by_project ON ideas(tenant_id, project_id, updated_at DESC);
    """)


_JSON = {"suggestions": "[]", "answers": "{}", "proposal": "{}", "checks": "[]", "events": "[]"}


def _read(row: sqlite3.Row) -> dict[str, Any]:
    idea = dict(row)
    for name, usual in _JSON.items():
        idea[name] = json.loads(idea.pop(f"{name}_json") or usual)
    return idea


def _in_background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="idea-follow", daemon=True).start()


ACCEPTED = "Accepted."


def _was_accepted(idea: dict[str, Any]) -> bool:
    """The last thing a person did was to say yes, so this proposal is a changed one."""
    done = [event for event in idea["events"] if event.get("by")]
    return bool(done) and done[-1].get("text") == ACCEPTED


class Ideas:
    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str = "ten_default", apps: AppsPort | None = None, ai: IdeaAi | None = None,
                 lines: IdeaLines | None = None, background: Callable[[Callable[[], None]], None] = _in_background,
                 pause: Callable[[float], None] = time.sleep) -> None:
        self.store, self.tenant_id = store or PlatformStore(), str(tenant_id)
        self._given_apps, self.background, self.pause = apps, background, pause
        self.ai = ai or IdeaAi(self.store)
        self.lines = lines or IdeaLines(self.store, tenant_id=self.tenant_id)

    @property
    def apps(self) -> AppsPort:
        if self._given_apps is None:
            from app.services.apps import Apps

            self._given_apps = Apps(self.store, tenant_id=self.tenant_id)
        return self._given_apps

    # ---- storage

    def _load(self, idea_id: str, project_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            ensure_schema(db)
            row = db.execute("SELECT * FROM ideas WHERE id=? AND tenant_id=? AND project_id=?", (str(idea_id), self.tenant_id, str(project_id))).fetchone()
        if row is None:
            raise PlatformNotFoundError("This idea was not found.")
        return _read(row)

    def _save(self, idea: dict[str, Any], *, event: str = "", by: str = "", **changes: Any) -> dict[str, Any]:
        """Store changes only when nobody else changed the idea since it was read."""
        if event:
            changes["events"] = [*idea["events"], {"at": time.time(), "text": event, **({"by": by} if by else {})}][-50:]
        values = {(f"{key}_json" if key in _JSON else key): json.dumps(value, ensure_ascii=False) if key in _JSON else value for key, value in changes.items()}
        values["updated_at"] = time.time()
        with self.store.connection() as db, db:
            done = db.execute(f"UPDATE ideas SET {','.join(f'{key}=?' for key in values)},revision=revision+1 WHERE id=? AND tenant_id=? AND revision=?",
                              (*values.values(), idea["id"], self.tenant_id, idea["revision"])).rowcount
        if done != 1:
            raise PlatformConflictError("The idea was changed in the meantime. Look at it again.")
        return self._load(idea["id"], idea["project_id"])

    # ---- the way of an idea

    def list(self, *, project_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            ensure_schema(db)
            rows = db.execute("SELECT * FROM ideas WHERE tenant_id=? AND project_id=? ORDER BY updated_at DESC LIMIT 100", (self.tenant_id, str(project_id))).fetchall()
        return {"items": [self._public(_read(row), short=True) for row in rows]}

    def start(self, *, text: str, project_id: str, actor: str, starter: str = "", answers: dict[str, Any] | None = None) -> dict[str, Any]:
        text = _wish(text)
        found = ideas_starters.suggest(text)
        if starter:
            found = [{"id": starter, "example": "", "language": ideas_starters.language_of(text), "fit": "clear", "kind": ideas_starters.starter_kind(starter)}]
        idea = self._insert(text, found, project_id=project_id, actor=actor)
        assistant = _by_assistant(actor)
        if found and found[0]["fit"] == "clear":
            idea = self._choose(idea, found[0]["id"])
            if answers:
                return self.answer(idea["id"], answers=answers, project_id=project_id, actor=actor)
        elif not assistant and self.ai.ready():
            idea = self._ask_ai(idea, lambda: self.ai.propose(text, lines=self.lines, project_id=project_id), by=actor)
        public = self._public(idea)
        return public | {"for_assistant": self._for_assistant(idea)} if assistant else public

    def _insert(self, text: str, found: list[dict[str, Any]], *, project_id: str, actor: str) -> dict[str, Any]:
        idea_id, now = f"idea_{os.urandom(12).hex()}", time.time()
        suggestions = [{"id": item["id"], "example": item["example"]} for item in found]
        with self.store.connection() as db:
            ensure_schema(db)
            with db:
                db.execute("""INSERT INTO ideas(id,tenant_id,project_id,text,state,language,suggestions_json,events_json,created_by,created_at,updated_at)
                              VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                           (idea_id, self.tenant_id, str(project_id), text, "questions", ideas_starters.language_of(text), json.dumps(suggestions),
                            json.dumps([{"at": now, "text": "The idea was written down.", "by": actor}]), actor, now, now))
                db.execute("""DELETE FROM ideas WHERE tenant_id=? AND project_id=? AND state!='building' AND id NOT IN (
                              SELECT id FROM ideas WHERE tenant_id=? AND project_id=? ORDER BY updated_at DESC LIMIT ?)""",
                           (self.tenant_id, str(project_id), self.tenant_id, str(project_id), KEPT_IDEAS))
        return self._load(idea_id, project_id)

    def _choose(self, idea: dict[str, Any], starter: str, answers: dict[str, Any] | None = None, note: str = "") -> dict[str, Any]:
        ideas_starters.starter_kind(starter)  # Refuses a name that does not exist.
        example = next((item["example"] for item in idea["suggestions"] if item["id"] == starter), "")
        kept = answers if answers is not None else {key: value for key, value in idea["answers"].items() if key == "name"}
        return self._save(idea, state="questions", starter=starter, example=example, answers=kept, note=note, error="")

    def get(self, idea_id: str, *, project_id: str) -> dict[str, Any]:
        idea = self._load(idea_id, project_id)
        if idea["state"] == "building" and idea["lease_until"] < time.time():
            self._follow(idea)  # Goes on by itself, also after a restart of the server.
            idea = self._load(idea_id, project_id)
        return self._public(idea)

    def answer(self, idea_id: str, *, answers: dict[str, Any], project_id: str, actor: str) -> dict[str, Any]:
        idea = self._changeable(idea_id, project_id)
        if not isinstance(answers, dict):
            raise PlatformValidationError("The answers are a list of names and values.")
        answers = dict(answers)
        chosen = str(answers.pop("starter", "") or idea["starter"])
        if not chosen:
            raise PlatformValidationError("Choose first what comes closest to your idea.")
        if idea["starter"] != chosen:
            self._keeps_its_kind(idea, ideas_starters.starter_kind(chosen))
            known = {item["id"] for item in ideas_starters.questions(chosen)}
            idea = self._choose(idea, chosen, {key: value for key, value in answers.items() if key in known})
            if not set(answers) & (known - {"name", "language"}):
                return self._public(idea)  # The form of the other product comes first.
        merged = {**idea["answers"], **answers}
        try:
            return self._public(self._propose_starter(idea, merged, by=actor))
        except AnswerProblems as exc:
            if idea["state"] == "questions":
                # What was written so far stays in the form.
                usable, _missing = ideas_starters.usable_answers(chosen, merged, language=idea["language"], example=idea["example"])
                self._save(idea, answers=usable)
            raise PlatformValidationError(str(exc)) from exc

    def _propose_starter(self, idea: dict[str, Any], answers: dict[str, Any], *, by: str) -> dict[str, Any]:
        starter, how = idea["starter"], {"language": idea["language"], "example": idea["example"]}
        own = idea["proposal"].get("files") if idea["proposal"].get("starter") == starter else None
        checked = ideas_starters.check_answers(starter, answers, **how)
        if own:  # A changed program keeps its own files when only the answers change.
            before = idea["proposal"]
            proposal = proposals.app_from_files(own, name=checked["name"], about=before["about"], summary=before["summary"], starter=starter, answers=checked,
                                                hosts=before["hosts"], checks=before["checks"][1:])
        elif ideas_starters.starter_kind(starter) == "app":
            proposal = proposals.app_from_starter(starter, checked)
        else:
            proposal = proposals.line_from_starter(starter, checked, lines=self.lines, project_id=idea["project_id"])
        return self._show(idea, proposal, answers=answers, by=by)

    def _show(self, idea: dict[str, Any], proposal: dict[str, Any], *, answers: dict[str, Any], by: str = "", note: str = "", repairs: int = 0) -> dict[str, Any]:
        return self._save(idea, event="A proposal was made.", by=by, state="proposal", proposal=proposal, proposal_sha256=proposals.digest(proposal), starter=proposal["starter"],
                          answers=answers, note=note, error="", repairs=repairs, progress="",
                          checks=[{"text": item["text"], "passed": None} for item in proposal["checks"]])

    def change(self, idea_id: str, *, text: str, project_id: str, actor: str) -> dict[str, Any]:
        """The person's own words about what should be different."""
        idea, wish = self._changeable(idea_id, project_id), _wish(text)
        if self.ai.ready() and not _by_assistant(actor):
            if idea["proposal"]:
                idea = self._ask_ai(idea, lambda: self.ai.change(idea["text"], idea["proposal"], wish, lines=self.lines, project_id=project_id), by=actor)
            else:
                whole = f"{idea['text']}\n{wish}"[:4000]
                idea = self._save(idea, text=whole)
                idea = self._ask_ai(idea, lambda: self.ai.propose(whole, lines=self.lines, project_id=project_id), by=actor)
            return self._public(idea)
        if not idea["starter"]:
            raise PlatformConflictError("Changing it in your own words needs an AI provider (Settings) or an assistant that is connected to Lynewright.")
        note = "No AI is connected here, so your words cannot be used by themselves. Change it in the form below."
        return self._public(self._save(idea, event="The form was opened again.", by=actor, state="questions", note=note, error=""))

    def _changeable(self, idea_id: str, project_id: str) -> dict[str, Any]:
        idea = self._load(idea_id, project_id)
        if idea["state"] == "building":
            raise PlatformConflictError("It is being made right now. Wait until it is finished, then change it.")
        return idea

    @staticmethod
    def _keeps_its_kind(idea: dict[str, Any], kind: str) -> None:
        if (idea["app_id"] and kind != "app") or (idea["line_id"] and kind != "line"):
            raise PlatformConflictError("Something of another kind was already made from this idea. Start a new idea for it.")

    # ---- with an AI

    def _ask_ai(self, idea: dict[str, Any], first: Callable[[], dict[str, Any]], *, by: str = "", note: str = "", repairs: int = 0) -> dict[str, Any]:
        """One question, and another one only for each repair that is allowed. ``repairs`` were used before."""
        before = idea["proposal"] or None
        ask, problem, attempts = first, "", idea["attempts"]
        while True:
            answer: dict[str, Any] | None = None
            attempts += 1
            try:
                answer = ask()
                found = read_answer(answer, before=before, language=idea["language"], lines=self.lines, project_id=idea["project_id"])
                break
            except AiSilent as exc:
                return self._without_answer(idea, str(exc), attempts=attempts, repairs=repairs)
            except (ProposalProblem, AnswerProblems, PlatformServiceError) as exc:
                problem = str(exc)
            if repairs >= repairs_allowed():
                return self._without_answer(idea, f"The AI could not make a proposal that passes the checks. {problem[:600]}", attempts=attempts, repairs=repairs)
            repairs += 1
            wrong, last = problem, answer
            ask = lambda: self.ai.repair(idea["text"], before, wrong, lines=self.lines, project_id=idea["project_id"], answer=last)  # noqa: E731
        if "ask" in found:
            idea = self._save(idea, attempts=attempts, event="The AI needs a few answers.")
            return self._choose(idea, found["ask"], found["answers"], note=f"Almost done. {' '.join(found['problems'])}")
        idea = self._save(idea, attempts=attempts)
        return self._show(idea, found, answers=found["answers"], by=by, note=note, repairs=repairs)

    def _without_answer(self, idea: dict[str, Any], problem: str, *, attempts: int, repairs: int) -> dict[str, Any]:
        """The way without an AI is still open, so a silent provider does not end an idea."""
        changes: dict[str, Any] = {"attempts": attempts, "repairs": repairs, "event": f"No proposal from the AI. {problem[:300]}"}
        if idea["state"] == "building":
            return self._save(idea, **changes, state="failed", error=problem)
        if idea["proposal"]:
            return self._save(idea, **changes, note=f"{problem} Nothing was changed.")
        return self._save(idea, **changes, state="questions", note=f"{problem} You can take one of the ready-made ones instead.")

    # ---- the yes of a person

    def _blocked(self, idea: dict[str, Any]) -> list[dict[str, str]]:
        """What has to be connected before this proposal can be made."""
        proposal = idea["proposal"]
        if proposal["kind"] == "line":
            return self.lines.missing(ideas_starters.starter_needs(proposal["starter"]), idea["project_id"]) if proposal["starter"] else []
        from app.services.integration_install_policy import current_install_policy

        helpers, needs = self.apps.helpers(project_id=idea["project_id"]), []
        if not helpers.get("enabled", True) or not helpers.get("ready"):
            needs.append({"text": str(helpers.get("message") or "Apps are switched off on this server."), "where": "/apps"})
        if current_install_policy() == "catalogue-only" and proposal["way"] != "starter":
            needs.append({"text": "This server runs only its own ready-made apps. An administrator can change that.", "where": ""})
        return needs

    def approval(self, idea_id: str, *, project_id: str) -> tuple[dict[str, Any], list[str]]:
        """What exactly is approved, and the same in words. Refuses what could not be made after a yes."""
        from app.services.clear_messages import short

        idea = self._load(idea_id, project_id)
        if idea["state"] != "proposal":
            raise PlatformConflictError("There is no proposal that waits for a yes. Look at the idea again.")
        if needs := self._blocked(idea):
            raise PlatformConflictError("This is needed first: " + " ".join(item["text"] for item in needs))
        proposal = idea["proposal"]
        subject = {"idea_id": idea["id"], "name": proposal["name"], "kind": proposal["kind"], "proposal_sha256": idea["proposal_sha256"],
                   "source_sha256": proposal.get("source_sha256", "")}
        return subject, [
            f"{'Production line' if proposal['kind'] == 'line' else 'App'}: {short(proposal['name'], 80)}{' (changes the one that runs)' if idea['app_id'] or idea['line_id'] else ''}",
            f"Made from: {_origin(proposal)}", "", *(f"• {short(line, 400)}" for line in proposal["reach"]), "",
            f"The wish: {short(idea['text'], 300)}", *(f"– {short(line, 200)}" for line in proposal["summary"][:8])]

    def accept(self, idea_id: str, *, project_id: str, actor: str, proposal_sha256: str = "", source_sha256: str = "") -> dict[str, Any]:
        """A person agrees to what the proposal shows. This is the approval of the app with its plan and its files, or of the line."""
        if _by_assistant(actor):
            raise PlatformOperationError("Only a person can accept a proposal.")
        idea = self._load(idea_id, project_id)
        if idea["state"] != "proposal":
            raise PlatformConflictError("There is no proposal that waits for a yes. Look at the idea again.")
        if (proposal_sha256 and proposal_sha256 != idea["proposal_sha256"]) or (source_sha256 and source_sha256 != idea["proposal"].get("source_sha256")):
            raise PlatformConflictError("The proposal changed since you looked at it. Look at it again.")
        if needs := self._blocked(idea):
            raise PlatformConflictError("This is needed first: " + " ".join(item["text"] for item in needs))
        proposal = idea["proposal"]
        self._keeps_its_kind(idea, proposal["kind"])
        # Taken by exactly one request. From here on a second tap finds no proposal any more.
        idea = self._save(idea, event=ACCEPTED, by=actor, state="building", error="", note="", lease_until=time.time() + AI_LEASE_SECONDS,
                          progress=PROGRESS["line" if proposal["kind"] == "line" else "queued"])
        try:
            idea = self._make_line(idea, actor) if proposal["kind"] == "line" else self._make_app(idea, actor)
        except Exception as exc:
            plain = str(exc) if isinstance(exc, PlatformServiceError) else "Something unexpected happened. The server log has the details."
            if not isinstance(exc, PlatformServiceError):
                logger.exception("An idea could not be made.")
            fresh = self._load(idea_id, project_id)
            self._save(fresh, event="It could not be made.", state="proposal", note=f"It could not be made: {plain[:600]}", lease_until=0, progress="")
            raise PlatformConflictError(plain) from exc
        if idea["state"] == "building":
            self._follow(idea)
        return self._public(self._load(idea_id, project_id))

    def _make_app(self, idea: dict[str, Any], actor: str) -> dict[str, Any]:
        proposal, where = idea["proposal"], {"project_id": idea["project_id"], "actor": actor}
        files, wanted = proposals.app_files(proposal), (proposal.get("source_sha256"), proposal["plan_sha256"])
        if files_sha256(files) != wanted[0]:
            raise PlatformConflictError("The ready-made app changed with an update of Lynewright after this proposal was made. "
                                        "Give your answers again and look at the new proposal.")
        # The yes was given to these files and this plan. Whatever else was written into the app before, by anybody, is not built.
        source = {"kind": "starter", "id": proposal["starter"], "answers": proposal["answers"]} if proposal["way"] == "starter" else {"kind": "files", "files": files}

        def shown(app: dict[str, Any]) -> tuple[str, str]:
            return app["versions"][0]["source_sha256"], app["versions"][0]["plan_sha256"]

        if idea["app_id"]:
            try:
                self.apps.get(idea["app_id"], project_id=idea["project_id"])
            except PlatformNotFoundError:
                idea = self._save(idea, app_id="")  # It was deleted, so it is made anew.
        if not idea["app_id"]:
            app = self.apps.create(name=proposal["name"][:80], about=proposal["about"][:2000], source=source, **where)
            idea = self._save(idea, app_id=app["id"])
        else:
            app = self.apps.get(idea["app_id"], project_id=idea["project_id"])
            if shown(app) != wanted:
                app = self.apps.replace_source(app["id"], source=source, **where)
        version = app["versions"][0]
        if version["plan_sha256"] != wanted[1]:
            now = version["plan"] or version.get("draft") or {}
            app = self.apps.change_plan(app["id"], changes={key: value for key, value in proposal["plan"].items() if now.get(key) != value}, **where)
            version = app["versions"][0]
        if shown(app) != wanted:
            raise PlatformConflictError("The app is not the one that was shown. Look at the app itself and approve it there.")
        if version["can_approve"]:
            # Bound to what was shown and not to what is there now: a change at this very moment makes the approval fail.
            app = self.apps.approve(app["id"], version_id=version["id"], plan_hash=wanted[1], source_hash=wanted[0], **where)
        elif version["can_start"]:
            # The same program was approved before and is only tried again.
            app = self.apps.start(app["id"], version_id=version["id"], **where)
        elif version["state"] not in STARTING | {"running"}:
            raise PlatformConflictError(" ".join(version.get("problems") or []) or "This version of the app cannot be started.")
        return self._save(idea, version_id=version["id"], lease_until=0)

    def _make_line(self, idea: dict[str, Any], actor: str) -> dict[str, Any]:
        proposal, project = idea["proposal"], idea["project_id"]
        saved = self.lines.save(proposal, line_id=idea["line_id"], rule_id=idea["rule_id"], project_id=project, actor=actor)
        checks = [{**item, "passed": True if place < 2 else None} for place, item in enumerate(idea["checks"])]
        idea = self._save(idea, line_id=saved["line_id"], rule_id=saved["rule_id"], run_id="", checks=checks)
        if not proposal["first_run"]:
            return self._save(idea, event="Ready.", state="ready", progress="", lease_until=0)
        run_id = self.lines.first_run(saved["line_id"], saved["rule_id"], project_id=project, actor=actor)
        return self._save(idea, run_id=run_id, lease_until=0)

    # ---- until it runs

    def _follow(self, idea: dict[str, Any]) -> None:
        """Watch a building idea in the background. Only one watcher has it at a time."""
        if not self._lease(idea, LEASE_SECONDS, taken=False):
            return
        where = (idea["id"], idea["project_id"])

        def watch() -> None:
            try:
                while self._step(*where):
                    self.pause(2)
            except PlatformServiceError:
                logger.info("The watch over an idea ended early; the next look goes on.", exc_info=True)
            except Exception:
                logger.exception("The watch over an idea failed; the next look tries again.")

        self.background(watch)

    def _lease(self, idea: dict[str, Any], seconds: float, *, taken: bool = True) -> bool:
        now = time.time()
        with self.store.connection() as db, db:
            return db.execute(f"UPDATE ideas SET lease_until=? WHERE id=? AND tenant_id=? AND state='building'{'' if taken else ' AND lease_until<?'}",
                              (now + seconds, idea["id"], self.tenant_id, *(() if taken else (now,)))).rowcount == 1

    def _step(self, idea_id: str, project_id: str) -> bool:
        """One look. True as long as there is more to wait for."""
        idea = self._load(idea_id, project_id)
        if idea["state"] != "building" or not self._lease(idea, LEASE_SECONDS):
            return False
        if idea["proposal"]["kind"] == "line":
            return self._look_at_run(idea)
        try:
            app = self.apps.get(idea["app_id"], project_id=project_id)
        except PlatformNotFoundError:
            self._save(idea, event="The app was deleted.", state="failed", error="The app was deleted.", app_id="", progress="")
            return False
        version = next((item for item in app["versions"] if item["id"] == idea["version_id"]), None)
        state = version["state"] if version is not None else "failed"
        if state in STARTING:
            if idea["progress"] != PROGRESS[state]:
                self._save(idea, progress=PROGRESS[state])
            return True
        if state == "running":
            self._try_out(idea)
            return False
        if state == "unhealthy" and time.time() - idea["updated_at"] < UNHEALTHY_SECONDS:
            return True  # A program may need a moment before it answers.
        said = str((version or {}).get("error") or app.get("state_text") or "It did not start.")
        self._not_working(idea, said, f"{said}\n{(version or {}).get('log_tail') or ''}")
        return False

    def _look_at_run(self, idea: dict[str, Any]) -> bool:
        state, reason = self.lines.run_state(idea["run_id"])
        if state == "working":
            return True
        checks = [*idea["checks"][:-1], {**idea["checks"][-1], "passed": state == "good"}]
        if state == "good":
            self._save(idea, event="Ready.", state="ready", checks=checks, progress="")
        else:
            self._save(idea, event="The first run failed.", state="failed", checks=checks, progress="",
                       error=f"The line is saved, but its first run did not work. {str(redact_diagnostic(reason))} You find the run under Runs.")
        return False

    def _try_out(self, idea: dict[str, Any]) -> None:
        """Use the finished app like a visitor and compare with what was promised."""
        idea = self._save(idea, progress=PROGRESS["running"])
        results, wrong = [], []
        for check in idea["proposal"]["checks"]:
            problem = ""
            for attempt in range(3):
                self._lease(idea, LEASE_SECONDS)
                problem = self._check(idea, check)
                if not problem:
                    break
                if attempt < 2:
                    self.pause(1)
            results.append({"text": check["text"], "passed": not problem})
            if problem:
                wrong.append(f"{check['text']} {check['request']['method']} {check['request']['path']}: {problem}")
        idea = self._save(idea, checks=results)
        if wrong:
            self._not_working(idea, "It runs, but not everything works as promised.", "\n".join(wrong), logs=True)
        else:
            self._save(idea, event="Ready.", state="ready", progress="", error="")

    def _check(self, idea: dict[str, Any], check: dict[str, Any]) -> str:
        wanted, request = check["expect"], check["request"]
        try:
            answer = self.apps.call(idea["app_id"], project_id=idea["project_id"], method=request["method"], path=request["path"], timeout_seconds=20)
        except PlatformServiceError as exc:
            return str(exc)
        allowed = wanted["status"] if isinstance(wanted["status"], list) else [wanted["status"]]
        if answer["status"] not in allowed:
            return f"it answered {answer['status']} and not {' or '.join(map(str, allowed))}"
        body = answer.get("text")
        body = json.dumps(answer["json"], ensure_ascii=False) if body is None and "json" in answer else html.unescape(str(body or ""))
        if wanted.get("contains") and wanted["contains"] not in body:
            return f"{wanted['contains'][:200]!r} is not on the page"
        if wanted.get("lacks") and wanted["lacks"] in body:
            return "it shows something that should be private"
        return ""

    def _not_working(self, idea: dict[str, Any], said: str, log: str, *, logs: bool = False) -> None:
        """Give an own program back to its author, or tell the person. A starter is not repaired: its program is not the cause."""
        proposal = idea["proposal"]
        if logs:
            try:
                log += "\n" + str(self.apps.logs(idea["app_id"], project_id=idea["project_id"], lines=60).get("text") or "")
            except PlatformServiceError:
                pass
        if proposal["way"] == "files" and idea["repairs"] < repairs_allowed() and self.ai.ready():
            self._lease(idea, AI_LEASE_SECONDS)
            idea = self._save(idea, event=f"It did not work: {said[:300]}", progress="It did not work at once. The AI is repairing it.")
            self._ask_ai(idea, lambda: self.ai.repair(idea["text"], proposal, log, lines=self.lines, project_id=idea["project_id"]), repairs=idea["repairs"] + 1,
                         note=f"The first try did not work ({said[:200].rstrip('.')}). The program was repaired. It is not the same as before, so it needs your yes again.")
            return
        self._save(idea, event="It did not work.", state="failed", progress="", error=str(redact_diagnostic(said))[:800])

    # ---- what people and assistants see

    def _questions(self, idea: dict[str, Any]) -> list[dict[str, Any]]:
        products = ideas_starters.starters()
        if not idea["starter"]:
            near = [item["id"] for item in idea["suggestions"]]
            offered = [next(item for item in products if item["id"] == name) for name in near] or products
            return [{"id": "starter", "text": "Which of these comes closest?", "type": "choice", "required": True, "more": False,
                     "choices": [{"id": item["id"], "text": item["name"]} for item in offered]}]
        filled = ideas_starters.defaults(idea["starter"], language=idea["language"], example=idea["example"]) | idea["answers"]
        kind = "app" if idea["app_id"] else "line" if idea["line_id"] else ""
        return [*ideas_starters.questions(idea["starter"], filled),
                {"id": "starter", "text": "Is something else meant? Take another ready-made one", "type": "choice", "required": False, "more": True, "default": idea["starter"],
                 "choices": [{"id": item["id"], "text": item["name"]} for item in products if kind in {"", item["kind"]}]}]

    def _summary(self, idea: dict[str, Any]) -> list[str]:
        note = [idea["note"]] if idea["note"] else []
        if idea["state"] == "questions":
            if idea["starter"]:
                return [*note, ideas_starters.starter_about(idea["starter"])]
            products = {item["id"]: item for item in ideas_starters.starters()}
            near = [products[item["id"]] for item in idea["suggestions"]]
            first = "It is not certain what fits. These come closest:" if near else "Nothing ready-made fits clearly. Look if one of these helps:"
            return [*note, first, *(f"{item['name']}: {' '.join(item['about'].split())}" for item in near)]
        proposal = idea["proposal"]
        return [*note, *proposal["summary"], *(proposal["reach"] if idea["state"] == "proposal" else [])]

    def _public(self, idea: dict[str, Any], *, short: bool = False) -> dict[str, Any]:
        proposal, state = idea["proposal"], idea["state"]
        name = proposal.get("name") or str(idea["answers"].get("name") or "")
        kind = proposal.get("kind") or (ideas_starters.starter_kind(idea["starter"]) if idea["starter"] else "")
        made = idea["app_id"] or idea["line_id"]
        public = {
            "id": idea["id"], "state": state, "title": name or (_name_of(idea["starter"]) if idea["starter"] else "Your idea"), "text": idea["text"],
            "makes": [{"kind": kind, "name": name or _name_of(idea["starter"]), "id": made}] if kind else [],
            "next": {"questions": "answer", "proposal": "approve", "ready": "open"}.get(state, ""), "progress": idea["progress"], "error": idea["error"],
            "created_at": idea["created_at"], "updated_at": idea["updated_at"],
        }
        if short:
            return public
        needs = self._blocked(idea) if state == "proposal" else []
        summary = self._summary(idea)
        return public | {
            "summary": summary, "questions": self._questions(idea) if state == "questions" else [], "needs": needs,
            "checks": idea["checks"] if proposal else [], "reach": proposal.get("reach", []), "origin": _origin(proposal) if proposal else "",
            "proposal_sha256": idea["proposal_sha256"] if state == "proposal" else "",
            "source_sha256": proposal.get("source_sha256", "") if state == "proposal" else "", "can_accept": state == "proposal" and not needs,
            "yes_again": summary[0] if summary and state == "proposal" and _was_accepted(idea) else "",
            "run_id": idea["run_id"], "assistant_text": assistant_text(idea["text"]), "events": idea["events"],
        }

    @staticmethod
    def _for_assistant(idea: dict[str, Any]) -> dict[str, Any]:
        """Good help for the assistant itself: it can fill in a starter, or write the files on its own."""
        return {
            "next": "Ask the person the questions in plain words, fill in sensible answers yourself, then call ideas.answer. To take another starter, answer {\"starter\": \"<id>\"}. "
                    "Show the proposal in plain words and call ideas.accept; a person confirms it. If no starter can do it, write the files yourself with apps.create "
                    "(source {\"kind\": \"files\", \"files\": {path: text}}), or a line with automation.preflight.",
            "starters": [{"id": item["id"], "name": item["name"], "about": " ".join(item["about"].split()), "kind": item["kind"]} for item in ideas_starters.starters()],
            "file_rules": FILE_RULES, "best_fits": idea["suggestions"],
        }


def _by_assistant(actor: str) -> bool:
    """An assistant that acts itself. A person who said yes inside an assistant's app is only named mcp_client:<id>."""
    return actor.startswith("mcp_client:") and " on behalf of " in actor


def _wish(text: Any) -> str:
    text = str(text or "").replace("\r\n", "\n").strip()
    if not 3 <= len(text) <= 4000 or any(ord(letter) < 32 and letter not in "\n\t" for letter in text):
        raise PlatformValidationError("Say in one or a few sentences what you want, with at most 4,000 letters.")
    return text


def _name_of(starter: str) -> str:
    return ideas_starters.starter_name(starter) if starter else ""


def _origin(proposal: dict[str, Any]) -> str:
    if proposal["way"] == "starter":
        return f"the ready-made {_name_of(proposal['starter'])!r} with your answers"
    return "steps that an AI wrote" if proposal["kind"] == "line" else "a program that an AI wrote. It was checked for form, but nobody read it"


def assistant_text(wish: str) -> str:
    """A text to paste into an assistant that is connected to Lynewright, for people without an AI key."""
    return ("Use Lynewright for this. I am not a programmer: ask me in plain words and show me no code.\n"
            "Call ideas.start with my wish. Ask me the questions that come back, or fill in good answers yourself and tell me which. Show me the proposal: what it does, "
            "what it may reach and its limits. Call ideas.accept only after I agreed; I confirm it myself. Then read ideas.get until it is ready and give me the address "
            f"with apps.open.\n\nMy wish: {wish.strip()}")


def approval_request(store: PlatformStore, *, tenant_id: str, project_id: str, idea_id: str) -> tuple[dict[str, Any], list[str]]:
    """The exact subject of a yes in chat or Telegram, and the lines a person reads before it."""
    return Ideas(store, tenant_id=tenant_id).approval(idea_id, project_id=project_id)


__all__ = ["AppsPort", "Ideas", "approval_request", "assistant_text", "ensure_schema", "repairs_allowed", "starter_files", "starters"]
