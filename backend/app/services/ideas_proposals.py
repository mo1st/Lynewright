"""From answers, files or steps to a proposal: what would be made, checked by Lynewright itself.

Nothing here stores or starts anything. A proposal holds everything that a yes covers: the files, the
plan with what the app may reach, or the steps of a line with its times. Its hash changes with each of them.
``source_sha256`` is the hash of the archive that these files make, so a yes means exactly these files.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from typing import Any

from pydantic import ValidationError

from execution_contracts.apps import AppPlan, plan_sha256
from app.services import ideas_starters
from app.services.platform_services import PlatformServiceError, PlatformValidationError

MAX_FILES, MAX_FILES_BYTES = 20, 200_000
LATER = "Nothing else changes by itself: every later change needs your yes again."
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}(/[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}){0,3}\.(py|js|css|html|json|svg|txt|md|csv)")
_DAYS = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}


class ProposalProblem(PlatformValidationError):
    """What is wrong with own files or steps, in words for the one who wrote them."""


def digest(proposal: dict[str, Any]) -> str:
    covered = {key: value for key, value in proposal.items() if key not in {"needs", "summary", "note"}}
    return hashlib.sha256(json.dumps(covered, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ---- apps


def app_files(proposal: dict[str, Any]) -> dict[str, str]:
    """The complete files of the app that a proposal describes."""
    if proposal["starter"]:
        files = ideas_starters.starter_files(proposal["starter"], proposal["answers"])
    else:
        settings = {"name": proposal["name"], "about": proposal["about"][:200], "language": proposal.get("language") or "en", "colour": "#2f6f5e", "foot": "", "texts": {}}
        files = {**ideas_starters.kit_files(), "settings.json": json.dumps(settings, ensure_ascii=False, indent=2) + "\n"}
    return files | proposal["files"]


def app_from_starter(starter: str, answers: dict[str, Any], *, language: str = "", example: str = "") -> dict[str, Any]:
    checked = ideas_starters.check_answers(starter, answers, language=language, example=example)
    return _app({"way": "starter", "starter": starter, "answers": checked, "files": {}, "name": checked["name"],
                 "about": ideas_starters.starter_about(starter), "hosts": [], "changes": ideas_starters.starter_speaks(starter),
                 "checks": ideas_starters.starter_checks(starter, checked)},
                [ideas_starters.starter_about(starter), *ideas_starters.overview(starter, checked)])


def app_from_files(files: dict[str, str], *, name: str, about: str, summary: list[str], starter: str = "", answers: dict[str, Any] | None = None,
                   language: str = "", hosts: list[str] | None = None, checks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """An own program. It stands on the files of a starter, or only on the kit that all starters share."""
    check_files(files)
    checked = ideas_starters.check_answers(starter, answers, language=language) if starter else {}
    changes: dict[str, Any] = ideas_starters.starter_speaks(starter) if starter else {}
    if hosts:
        changes["hosts"] = sorted(set(hosts))
    return _app({"way": "files", "starter": starter, "answers": checked, "files": files, "name": name, "about": about, "language": language,
                 "hosts": sorted(set(hosts or [])), "changes": changes, "checks": [{"text": "It opens", "request": {"method": "GET", "path": "/"}, "expect": {"status": 200}}, *(checks or [])]},
                summary)


def check_files(files: dict[str, str]) -> None:
    if len(files) > MAX_FILES:
        raise ProposalProblem(f"At most {MAX_FILES} files are possible.")
    if sum(len(text.encode()) for text in files.values()) > MAX_FILES_BYTES:
        raise ProposalProblem(f"The files are larger than {MAX_FILES_BYTES // 1000} KB together.")
    for path, text in files.items():
        if not _FILE.fullmatch(path):
            raise ProposalProblem(f"The file name {path[:80]!r} is not possible. Use plain names such as app.py or pages/list.html.")
        if path in ideas_starters.KIT_FILES:
            raise ProposalProblem(f"{path} belongs to the kit and cannot be changed.")
        if "\x00" in text:
            raise ProposalProblem(f"{path} is not a text.")
        try:
            if path.endswith(".py"):
                ast.parse(text)
            elif path.endswith(".json"):
                json.loads(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise ProposalProblem(f"{path} has a mistake: {str(exc)[:200]}") from exc


def _app(proposal: dict[str, Any], summary: list[str]) -> dict[str, Any]:
    from app.services.app_setup import inspect_source
    from app.services.apps import plan_facts, plan_problems
    from app.services.apps_sources import files_sha256

    files = app_files(proposal)
    try:
        plan = inspect_source(files).plan
        if plan is None:
            raise ProposalProblem("It is not clear how the program is started. It needs a file app.py that is started with: python app.py")
        plan = AppPlan.model_validate_json(json.dumps({**plan.model_dump(mode="json"), **proposal["changes"]}))
    except ValidationError as exc:
        raise ProposalProblem(str(exc.errors(include_url=False, include_input=False)[0]["msg"])[:300]) from exc
    if problems := plan_problems(plan):
        raise ProposalProblem(" ".join(problems))
    return {"kind": "app", **proposal, "plan": plan.model_dump(mode="json"), "plan_sha256": plan_sha256(plan), "reach": [*plan_facts(plan), LATER],
            "summary": summary, "source_sha256": files_sha256(files)}


# ---- production lines


def line_from_starter(starter: str, answers: dict[str, Any], *, language: str = "", lines: Any, project_id: str) -> dict[str, Any]:
    checked = ideas_starters.check_answers(starter, answers, language=language)
    made = ideas_starters.starter_line(starter, checked)
    missing = lines.missing(made["needs"], project_id)
    if not missing:
        lines.check(made["definition"], made["rule"], project_id)
    return {"kind": "line", "way": "starter", "starter": starter, "answers": checked, "name": made["name"], "about": ideas_starters.starter_about(starter),
            "definition": made["definition"], "rule": made["rule"], "first_run": made["first_run"], "needs": missing,
            "reach": [*step_words(made["definition"]), LATER], "summary": made["plan"], "checks": line_checks(made["first_run"])}


def line_from_steps(definition: dict[str, Any], rule: dict[str, Any] | None, *, name: str, about: str, summary: list[str], lines: Any, project_id: str) -> dict[str, Any]:
    if definition.get("review_by", "dashboard") == "dashboard_or_assistant":
        raise ProposalProblem("Only a person may decide in the reviews of this line.")
    lines.check(definition, rule, project_id)
    first = not rule or rule["trigger_config"].get("kind") != "interval"  # An interval starts at once by itself.
    return {"kind": "line", "way": "line", "starter": "", "answers": {}, "name": name, "about": about, "definition": definition, "rule": rule, "first_run": first,
            "needs": [], "reach": [*step_words(definition), rule_words(rule), LATER], "summary": summary, "checks": line_checks(first)}


def line_checks(first_run: bool) -> list[dict[str, Any]]:
    return [{"text": "Every step is known and fits the one before it"}, {"text": "The line is saved"}, *([{"text": "The first run worked"}] if first_run else [])]


def step_words(definition: dict[str, Any]) -> list[str]:
    """What a line may use and do, from its steps and not from what somebody says about it."""
    used, words = [], []
    for stage in definition.get("stages") or []:
        kind = str(stage.get("kind") or "operation")
        if stage.get("operation"):
            used.append(f"{str(stage.get('contract') or '')}: {str(stage['operation']).replace('_', ' ')}"[:120])
        elif kind.startswith("gate:"):
            words.append("It waits for your decision before it goes on.")
        elif kind == "notify":
            words.append("It sends you a message.")
    return [f"It uses {', '.join(dict.fromkeys(used))}." if used else "It uses no other service.", *dict.fromkeys(words)]


def rule_words(rule: dict[str, Any] | None) -> str:
    if not rule:
        return "It starts only when you start it."
    config = rule["trigger_config"]
    if config.get("kind") == "interval":
        minutes = int(config["interval_seconds"]) // 60
        return f"It starts every {f'{minutes // 60} hours' if minutes % 60 == 0 and minutes > 60 else 'hour' if minutes == 60 else f'{minutes} minutes'}."
    days = ", ".join(_DAYS.get(str(day)[:3].lower(), str(day)) for day in config.get("days") or [])
    return f"It starts {'on ' + days if days else 'every day'} at {config.get('time')} ({config.get('timezone')})."


def checked_rule(value: Any) -> dict[str, Any] | None:
    """The times of a line as somebody else wrote them. Only a schedule is possible here."""
    if not value:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("trigger_config"), dict) or value.get("trigger_type", "schedule") != "schedule":
        raise ProposalProblem("The rule needs trigger_config with kind daily, weekly or interval.")
    from app.services.operator_schedule import describe_schedule, parse_schedule

    payload = value.get("payload") or {}
    if not isinstance(payload, dict):
        raise ProposalProblem("The payload of the rule must be names and values.")
    try:
        config = {key: item for key, item in describe_schedule(parse_schedule(value["trigger_config"])).items() if item not in ("", [], None, 0)}
    except PlatformServiceError as exc:
        raise ProposalProblem(str(exc)) from exc
    return {"trigger_type": "schedule", "trigger_config": config, "payload": payload}
