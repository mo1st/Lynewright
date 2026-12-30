"""The built-in checks of the health watch (see ``health_watch``).

Every check reads what the platform already records; none repairs, starts or asks an AI. Only the
sign-in check of social accounts asks an outside service, once in ``social_check_hours`` and
within ``social_time_limit_seconds`` for all accounts together.

A check returns one finding for everything it watches, also when it is fine: a finding that turns
"ok" is a recovery, one that is no longer returned was switched off or removed and ends silently.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.config import get_settings
from app.services.health_watch import (
    BAD, INFO, LOOP_NAME, OK, UNKNOWN, WARNING, Finding, HealthCheck, HealthContext, Threshold, columns, has_table,
    register_health_check,
)

_DAY = 86400.0
_GB, _MB = 1_000_000_000, 1_000_000
_SCHEDULER_LOOP = "operator_automation_scheduler"
_ASK = "Ask your assistant to look at it"
_CHAT_PAGE = "Settings > Telegram"


# ---- wording


def _short(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _span(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    for size, one in ((1440, "day"), (60, "hour")):
        if minutes >= size * 2 or minutes == size:
            return f"{minutes // size} {one}{'' if minutes // size == 1 else 's'}"
    return f"{minutes} minute{'' if minutes == 1 else 's'}"


def _size(count: float) -> str:
    return f"{count / _GB:.1f} GB" if count >= _GB else f"{count / _MB:.0f} MB"


def _epoch(text: Any) -> float | None:
    """A stored ISO or SQLite time (UTC when it names no zone) as seconds."""
    try:
        moment = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def _object(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(str(text or "{}"))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# ---- the tools that run in their own container


def _needed_integrations(ctx: HealthContext, db: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
    """Which of these are used by a line that an active rule starts or that is working right now.

    Without any such rule, lines are started by hand: then those of the last week count.
    """
    lines: set[str] = set()
    if has_table(db, "operator_automations"):
        for row in db.execute("SELECT action_json,guard_json FROM operator_automations WHERE tenant_id=? AND enabled=1",
                              (ctx.tenant_id,)).fetchall():
            decide = _object(row["guard_json"]).get("decide")
            lines.add(str(_object(row["action_json"]).get("line_id") or ""))
            lines.add(str(decide.get("line_id") or "") if isinstance(decide, dict) else "")
    lines.discard("")
    if has_table(db, "line_runs"):
        lines.update(str(row[0]) for row in db.execute(
            """SELECT DISTINCT line_id FROM line_runs WHERE tenant_id=? AND archived_at IS NULL AND (
                 (status IN ('queued','running') AND updated_at>?) OR (? AND created_at>?)) LIMIT 100""",
            (ctx.tenant_id, ctx.now - _DAY, not lines, ctx.now - 7 * _DAY)).fetchall())
    if not lines or not has_table(db, "production_lines"):
        return set()
    wanted = ",".join("?" * len(lines))
    return {one for one in ids if db.execute(
        f"SELECT 1 FROM production_lines WHERE tenant_id=? AND id IN ({wanted}) AND instr(definition_json,?)>0 LIMIT 1",
        (ctx.tenant_id, *sorted(lines), one)).fetchone()}


def _runners(ctx: HealthContext) -> list[dict[str, Any]]:
    """Every active tool with its own container: name, whether it is connected, whether anything needs it."""
    if "runners" in ctx.cache:
        return ctx.cache["runners"]
    found: list[dict[str, Any]] = []
    with ctx.read() as db:
        if has_table(db, "integration_runner_tokens") and has_table(db, "platform_extensions"):
            silent = ctx.limit("runner_silent_minutes") * 60
            for row in db.execute(
                """SELECT e.id,e.name,MAX(t.last_seen_at) seen_ever,
                          MAX(CASE WHEN t.revoked_at IS NULL THEN COALESCE(t.last_seen_at,t.created_at) END) active
                   FROM platform_extensions e JOIN integration_runner_tokens t ON t.tenant_id=e.tenant_id AND t.integration_id=e.id
                   WHERE e.tenant_id=? AND e.enabled=1 GROUP BY e.id,e.name ORDER BY e.name,e.id""", (ctx.tenant_id,)).fetchall():
                found.append({
                    "id": str(row["id"]), "name": _short(row["name"]) or "A tool", "last": _epoch(row["seen_ever"]),
                    # A login that was just issued gets the same time to report for the first time.
                    "connected": (_epoch(row["active"]) or 0) >= ctx.now - silent,
                })
            needed = _needed_integrations(ctx, db, [item["id"] for item in found])
            for item in found:
                item["needed"] = item["id"] in needed
    ctx.cache["runners"] = found
    return found


_DEPLOYMENT_REASONS = {
    "container_missing": "Its container is gone from the server.",
    "container_identity_mismatch": "The server found another container in its place.",
    "runtime_start_failed": "Its container did not start again.",
    "worker_revoked": "The helper program that runs it was removed.",
    "deployment_authorization_changed": "Something changed after it was approved, so it was not started.",
}


def _deployments(ctx: HealthContext) -> dict[str, dict[str, Any]]:
    with ctx.read() as db:
        if not has_table(db, "deployment_targets") or not has_table(db, "integration_deployments"):
            return {}
        return {str(row["integration_id"]): dict(row) for row in db.execute(
            """SELECT t.integration_id,d.state,d.error_code,d.approved_at,d.observed_at,d.worker_id
               FROM deployment_targets t JOIN integration_deployments d ON d.id=t.deployment_id AND d.tenant_id=t.tenant_id
               WHERE t.tenant_id=?""", (ctx.tenant_id,)).fetchall()}


def check_runners(ctx: HealthContext) -> list[Finding]:
    found = []
    everything = bool(ctx.limit("watch_unused_runners"))
    deployments: dict[str, dict[str, Any]] | None = None
    for item in _runners(ctx):
        name, base = item["name"], {"target": item["id"], "refs": {"integration_id": item["id"]}}
        if item["connected"]:
            found.append(Finding(status=OK, name=name, summary=f"{name} is connected.", **base))
        elif not item["needed"] and not everything:
            found.append(Finding(status=OK, name=name, summary=f"{name} is not connected, but nothing scheduled needs it.", **base))
        else:
            deployments = _deployments(ctx) if deployments is None else deployments
            state = deployments.get(item["id"]) or {}
            reason = _DEPLOYMENT_REASONS.get(str(state.get("error_code") or ""), "") if state.get("state") == "needs_attention" else ""
            found.append(Finding(
                status=BAD if item["needed"] else WARNING, name=name, critical=item["needed"], since=item["last"],
                summary=(f"{name} has not been connected since {ctx.when(item['last'])}." if item["last"] else
                         f"{name} is not connected.") + (f" {reason}" if reason else ""),
                meaning="Every line that uses it stops at that step." if item["needed"] else "Nothing scheduled needs it.",
                action=(f"{_ASK} and to put a fresh copy in place" if state.get("state") == "needs_attention" else
                        f"{_ASK} and to start it again") + ". If you no longer use it, switch it off in Integrations.", **base))
    return found


def check_deployments(ctx: HealthContext) -> list[Finding]:
    """Installs that hang or report a problem while the tool itself still answers."""
    states, found = _deployments(ctx), []
    patience = ctx.limit("deployment_stuck_minutes") * 60
    for item in _runners(ctx):
        state = states.get(item["id"])
        if state is None:
            continue
        name, base = item["name"], {"target": item["id"], "refs": {"integration_id": item["id"]}}
        approved = float(state["approved_at"] or 0)
        if state["state"] == "needs_attention" and item["connected"]:
            reason = _DEPLOYMENT_REASONS.get(str(state["error_code"] or ""), "The server reported a problem with it.")
            found.append(Finding(
                status=WARNING, name=name, summary=f"{name} still answers, but its installation needs attention. {reason}",
                meaning="It may not come back after the next restart", action=_ASK, **base))
        elif state["state"] in {"queued", "deploying", "awaiting_readiness"} and approved and ctx.now - approved > patience:
            found.append(Finding(
                status=WARNING, name=name, since=approved,
                summary=f"The installation of {name} was approved {_span(ctx.now - approved)} ago and is still not finished.",
                meaning="It cannot be used until then", action=_ASK, **base))
        else:       # a lost connection is told by the check above, once
            found.append(Finding(status=OK, name=name, summary=f"{name} is installed.", **base))
    return found


def check_host_workers(ctx: HealthContext) -> list[Finding]:
    silent = ctx.limit("host_worker_silent_minutes") * 60
    with ctx.read() as db:
        if not has_table(db, "deployment_workers") or not has_table(db, "deployment_targets"):
            return []
        rows = db.execute(
            """SELECT w.id,w.name,w.last_seen FROM deployment_workers w WHERE w.tenant_id=? AND w.enabled=1 AND EXISTS (
                 SELECT 1 FROM deployment_targets t JOIN integration_deployments d ON d.id=t.deployment_id
                 JOIN platform_extensions e ON e.tenant_id=t.tenant_id AND e.id=t.integration_id AND e.enabled=1
                 WHERE t.tenant_id=w.tenant_id AND d.worker_id=w.id)""", (ctx.tenant_id,)).fetchall()
    found = []
    for row in rows:
        seen, name = float(row["last_seen"] or 0), f"Server helper {_short(row['name'], 40)}".strip()
        if seen and ctx.now - seen <= silent:
            found.append(Finding(str(row["id"]), OK, name, "It reports as usual."))
            continue
        found.append(Finding(
            str(row["id"]), WARNING, name, since=seen or None,
            summary="The program that installs and restarts tools on your server has not reported"
                    + (f" since {ctx.when(seen)}." if seen else " yet."),
            meaning="Tools that already run go on working, but one that stops is not started again and nothing new can be installed",
            action="Ask your assistant to check that service on the server"))
    return found


def check_app_computers(ctx: HealthContext) -> list[Finding]:
    """The computers that run apps: do they answer, are they able, is there room on their disk."""
    from app.services.apps_store import apps_enabled, capabilities_of

    silent, least = ctx.limit("app_computer_silent_minutes") * 60, ctx.limit("app_computer_disk_mb")
    with ctx.read() as db:
        if not apps_enabled() or not has_table(db, "app_helpers"):
            return []
        rows = db.execute(
            """SELECT w.id,w.name,h.seen_at,h.capabilities_json FROM app_helpers h
               JOIN deployment_workers w ON w.id=h.helper_id AND w.tenant_id=h.tenant_id
               WHERE h.tenant_id=? AND w.enabled=1 AND EXISTS (
                 SELECT 1 FROM apps a WHERE a.helper_id=h.helper_id AND a.tenant_id=h.tenant_id AND a.removed_at IS NULL)""",
            (ctx.tenant_id,)).fetchall()
    found = []
    for row in rows:
        seen, name, report = float(row["seen_at"] or 0), f"Computer for apps {_short(row['name'], 40)}".strip(), capabilities_of(row)
        disk = "" if report is None or report.disk_free_mb >= least else f"Its disk is nearly full: {_size(report.disk_free_mb * _MB)} are free."
        if ctx.now - seen > silent:
            found.append(Finding(
                str(row["id"]), BAD, name, since=seen or None, summary="It has not answered" + (f" since {ctx.when(seen)}." if seen else " yet."),
                meaning="Its apps cannot be used from here, started or stopped. Lines that use them fail",
                action="Look whether that computer is on and connected, and whether the app helper runs on it"))
        elif report is None or not report.ready:
            found.append(Finding(
                str(row["id"]), WARNING, name, "It cannot run apps safely at the moment."
                + (f" {_short(report.problems[0], 200)}" if report is not None and report.problems else ""),
                meaning="Nothing new is built or started there", action="Repair what it names on that computer. It checks again by itself"))
        elif disk:
            found.append(Finding(
                str(row["id"]), WARNING, name, disk, meaning="New versions of apps cannot be built and running apps may fail",
                action="Free some space on that computer or delete apps that nobody uses"))
        else:
            found.append(Finding(str(row["id"]), OK, name, "It answers and has room."))
    return found


def check_apps(ctx: HealthContext) -> list[Finding]:
    """Apps that should run and do not, or that start again and again."""
    from app.services.apps_store import apps_enabled, helper_rows, is_silent

    waited, often = ctx.limit("app_broken_minutes") * 60, ctx.limit("app_restarts_per_hour")
    with ctx.read() as db:
        if not apps_enabled() or not has_table(db, "app_events"):
            return []
        # An app on a computer that does not answer is told once, with the computer.
        silent = [row["id"] for row in helper_rows(db, ctx.tenant_id) if is_silent(row, ctx.now)]
        rows = [row for row in db.execute(
            """SELECT a.id,a.project_id,a.name,a.state,a.updated_at,a.helper_id,v.error,
                      (SELECT COUNT(*) FROM app_events e WHERE e.app_id=a.id AND e.created_at>=?
                       AND e.kind IN ('waiting_to_restart','unhealthy','failed')) faults
               FROM apps a JOIN app_versions v ON v.id=a.current_version
               WHERE a.tenant_id=? AND a.removed_at IS NULL AND a.desired='running'""", (ctx.now - 3600, ctx.tenant_id)).fetchall()
            if row["helper_id"] not in silent]
    found = []
    for row in rows:
        name, since = f"App {_short(row['name'], 60)}", float(row["updated_at"])
        more = {"project_id": str(row["project_id"]), "refs": {"app_id": str(row["id"])}}
        reason = f" {_short(row['error'], 200)}" if row["error"] else ""
        if row["state"] == "failed" or (row["state"] in {"unhealthy", "waiting_to_restart"} and ctx.now - since >= waited):
            found.append(Finding(
                str(row["id"]), BAD, name, f"It should run, but does not since {ctx.when(since)}.{reason}", since=since,
                meaning="Nobody can use it, and lines that need it fail",
                action="Open the app and read its messages, or ask your assistant to repair it", **more))
        elif int(row["faults"]) >= often:
            found.append(Finding(
                str(row["id"]), WARNING, name, f"It had trouble {row['faults']} times in the last hour.{reason}",
                meaning="It starts again by itself, but work in between is lost",
                action="Open the app and read its messages. It may need more memory", **more))
        else:
            found.append(Finding(str(row["id"]), OK, name, "It runs as it should.", **more))
    return found


# ---- Lynewright itself


def check_job_worker(_: HealthContext) -> list[Finding]:
    settings = get_settings()
    if not settings.runtime_worker_enabled or settings.runtime_worker_mode == "disabled":
        return []
    from app.services.job_queue import DatabaseRuntimeJobQueue

    state = str(DatabaseRuntimeJobQueue().health().get("overall_status") or "")
    name = "Job worker"
    if state in {"failed", "offline"}:
        return [Finding(
            "job_worker", BAD, name, "The part of Lynewright that does the work is not running.", critical=True,
            meaning="Lines start but do not go on",
            action="Restart Lynewright. If it happens again, ask your assistant to look at the logs")]
    if state == "restarting":
        return [Finding(
            "job_worker", WARNING, name, "The part of Lynewright that does the work keeps restarting.",
            meaning="Lines may go on slowly or stop", action="Ask your assistant to look at the logs")]
    return [Finding("job_worker", OK, name, "It is running.")]


_LOOP_NAMES = {
    _SCHEDULER_LOOP: ("Rule scheduler", "Rules do not start their lines at the planned time"),
    "telegram_poller": ("Telegram reader", "Your taps and messages in Telegram are not read"),
}


def check_loops(_: HealthContext) -> list[Finding]:
    from app.workers.loop_supervision import loop_liveness

    found = []
    for key, state in loop_liveness()["loops"].items():
        if key == LOOP_NAME:
            continue
        name, meaning = _LOOP_NAMES.get(key, (_short(key.replace("_", " ").capitalize(), 60), "What it does in the background has stopped"))
        found.append(Finding(key, OK, name, "It is running.") if state["alive"] else Finding(
            key, BAD, name, f"{name} has stopped.", meaning=meaning, critical=True,
            action="Restart Lynewright. If it happens again, ask your assistant to look at the logs"))
    return found


# ---- rules


_IN_PROGRESS = ("reserved", "deciding", "waiting_busy")
_FAILURES = {
    "skipped_busy": "It was skipped, because the server was busy with other work for too long.",
    "skipped_missed": "Its time passed while Lynewright was not running.",
}


def _failed_start(firing: sqlite3.Row) -> str:
    reason = str(firing["reason"] or "")
    if firing["status"] in _FAILURES:
        return _FAILURES[firing["status"]]
    if reason.startswith("decider"):
        return "The step that decides whether it should start did not work."
    if reason.startswith("automation_disabled"):
        return "It was switched off while it was waiting to start."
    if reason.startswith("line_action"):
        return "Its line could not be started."
    if reason.startswith("rule_error"):
        return "An error stopped it. Lynewright keeps trying."
    return "It could not be started."


def _last_result(ctx: HealthContext, db: sqlite3.Connection, automation_id: str, since: str) -> sqlite3.Row | None:
    """The newest finished attempt. A started line that failed later has sent its own message and is not a failed start."""
    from app.services.operator_automation import RULE_ERROR_NOTICE_DELAY_SECONDS, RULE_ERROR_SUFFIX

    def start(identity: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT status,reason FROM operator_automation_firings WHERE tenant_id=? AND automation_id=? AND trigger_identity=?",
            (ctx.tenant_id, automation_id, identity)).fetchone()

    rows = db.execute(
        """SELECT * FROM operator_automation_firings
           WHERE tenant_id=? AND automation_id=? AND triggered_at>=? ORDER BY triggered_at DESC,rowid DESC LIMIT 12""",
        (ctx.tenant_id, automation_id, since)).fetchall()
    for row in rows:
        if row["status"] in _IN_PROGRESS:
            continue
        identity = str(row["trigger_identity"])
        if identity.endswith(RULE_ERROR_SUFFIX):
            # The rule tries this start again at the next tick; an outcome of its own then counts instead.
            started = start(identity.removesuffix(RULE_ERROR_SUFFIX))
            tried_for = ctx.now - (_epoch(row["triggered_at"]) or ctx.now)
            if (started is not None and started["status"] != "reserved") or tried_for < RULE_ERROR_NOTICE_DELAY_SECONDS:
                continue
        elif identity.endswith(":error"):
            started = start(identity.removesuffix(":error"))
            if started is not None and str(started["reason"]) == "line_action":
                continue
        return row
    return None


def _announced(firing: sqlite3.Row) -> bool:
    """Whether the rule itself has written about this failed start, or is about to."""
    return "notice_state" in firing.keys() and firing["notice_state"] in ("pending", "sent")


def _utc_text(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _late_reason(ctx: HealthContext) -> str:
    from app.services.operator_automation import OperatorAutomationService

    try:
        reason = str(OperatorAutomationService(ctx.store, tenant_id=ctx.tenant_id).busy_reason(ctx.now) or "")
    except Exception:
        return ""
    if reason.startswith("line run"):
        return "Another job is still running and it waits for its turn."
    return "Another rule has just started its line." if reason else ""


def check_rules(ctx: HealthContext) -> list[Finding]:
    settings = get_settings()
    if not settings.operator_automation_enabled or settings.disable_background_schedulers:
        return []
    from app.workers.loop_supervision import loop_liveness

    # A stopped scheduler makes every rule late; that is one problem and has its own finding.
    scheduler = loop_liveness()["loops"].get(_SCHEDULER_LOOP)
    scheduler_down = scheduler is not None and not scheduler["alive"]
    grace, found = ctx.limit("rule_late_minutes") * 60, []
    since = _utc_text(ctx.now - ctx.limit("rule_failure_days") * _DAY)
    with ctx.read() as db:
        if not has_table(db, "operator_automations"):
            return []
        rules = db.execute(
            """SELECT id,name,project_id,trigger_type,next_due_at_epoch FROM operator_automations
               WHERE tenant_id=? AND enabled=1 ORDER BY name,id""", (ctx.tenant_id,)).fetchall()
        last = {str(rule["id"]): _last_result(ctx, db, str(rule["id"]), since) for rule in rules}
        told = {key: _announced(row) for key, row in last.items()
                if row is not None and row["status"] in ("failed", *_FAILURES)}
    late_reason: str | None = None
    for rule in rules:
        rule_id, title = str(rule["id"]), f"Rule “{_short(rule['name'], 60)}”"
        base = {"target": rule_id, "name": title, "project_id": str(rule["project_id"] or ""), "refs": {"automation_id": rule_id}}
        due, row = float(rule["next_due_at_epoch"] or 0), last[rule_id]
        late = rule["trigger_type"] == "schedule" and due and ctx.now - due > grace
        if late and scheduler_down:
            found.append(Finding(status=UNKNOWN, summary="It waits for the rule scheduler, which has stopped.", **base))
        elif late:
            late_reason = _late_reason(ctx) if late_reason is None else late_reason
            found.append(Finding(
                status=WARNING, since=due,
                summary=f"{title} should have started on {ctx.when(due)} and has not started yet."
                        + (f" {late_reason}" if late_reason else ""),
                meaning="What it makes will be late or missing",
                action="Nothing if the other job is just long. Otherwise ask your assistant what it waits for"
                if late_reason else "Ask your assistant why it did not start", **base))
        elif rule_id in told:
            at = _epoch(row["triggered_at"]) or ctx.now
            trying = str(row["reason"]).startswith("rule_error")
            found.append(Finding(
                status=WARNING, since=at, already_told=told[rule_id],
                summary=f"{title} did not start on {ctx.when(at)}. {_failed_start(row)}",
                meaning="What it makes will be late or missing" if trying
                else "Nothing was made this time. It tries again at its next planned time",
                # A start by hand while the rule still tries could make the same thing twice.
                action="Ask your assistant to look at the rule. Do not start its line by hand before that" if trying
                else "Ask your assistant to look at the rule, and to start its line by hand if you still need this one", **base))
        else:
            # An old failure that only fell out of the window was not solved, so its end is not announced.
            at = _epoch(row["triggered_at"]) if row is not None else None
            found.append(Finding(status=OK, quiet_recovery=row is None, summary=f"Its last turn was on {ctx.when(at)}." if at
                                 else "It had no turn lately.", **base))
    return found


# ---- what runs out


def check_ai_budget(ctx: HealthContext) -> list[Finding]:
    from app.services import codex_usage

    found = []
    for provider, label in codex_usage._PROVIDER_LABELS.items():
        usage = codex_usage.usage_status(provider)
        until = _epoch(usage.get("quota_until"))
        for used, cap, kind, name in (
            (int(usage["text_calls"]), int(usage["text_cap"]), "text", f"{label} calls"),
            (int(usage["images"]), int(usage["image_cap"]), "images", f"{label} pictures"),
        ):
            target = f"{provider}:{kind}"
            if kind == "text" and until and until > ctx.now:
                found.append(Finding(
                    target, BAD, name, f"Your {label} account has reached its own limit until {ctx.when(until)}.",
                    meaning="Steps that need it use your next AI, or stop if there is none",
                    action="Wait until then, or ask your assistant to use another AI in the meantime"))
            elif cap <= 0:
                continue        # switched off on purpose
            elif used >= cap:
                found.append(Finding(
                    target, BAD, name, f"All {cap} {name} that Lynewright allows for one day are used.",
                    meaning="Steps that need them use your next AI, or stop if there is none, until 00:00 UTC",
                    action="Wait until then" + (", or raise the limit per day in Settings > Limits" if kind == "text" else "")))
            elif used * 100 >= cap * ctx.limit("ai_budget_warning_percent"):
                found.append(Finding(
                    target, WARNING, name, f"{used} of the {cap} {name} for today are used.", quiet_recovery=True,
                    meaning="When all are used, steps that need them stop until 00:00 UTC",
                    action="Avoid extra test runs today" + (", or raise the limit per day in Settings > Limits" if kind == "text" else "")))
            else:
                found.append(Finding(target, OK, name, f"{used} of {cap} for today are used."))
    return found


def check_disk(ctx: HealthContext) -> list[Finding]:
    settings, found, seen = get_settings(), [], set()
    places = ((settings.database_path.parent, "disk", "Disk space"), (settings.packages_dir, "packages", "Disk space for tools"))
    warn, critical = ctx.limit("disk_free_warning_gb") * _GB, ctx.limit("disk_free_critical_gb") * _GB
    for path, target, name in places:
        try:
            device = Path(path).stat().st_dev
        except OSError:
            if target == "disk":
                raise
            continue
        if device in seen:
            continue
        seen.add(device)
        usage = shutil.disk_usage(path)
        summary = f"{_size(usage.free)} of {_size(usage.total)} is free on the server."
        if usage.free >= max(warn, critical):
            found.append(Finding(target, OK, name, summary))
            continue
        full = usage.free < critical
        found.append(Finding(
            target, BAD if full else WARNING, name, "Only " + summary, critical=full,
            meaning="New results and backups fail now or very soon" if full else
                    "When it is full, new results and backups fail",
            action="Ask your assistant to clear old files on the server: old copies of the database, old renders and unused images"))
    return found


def check_database(ctx: HealthContext) -> list[Finding]:
    path = get_settings().database_path
    with ctx.read() as db:
        pages, free, page = (int(db.execute(f"PRAGMA {name}").fetchone()[0]) for name in ("page_count", "freelist_count", "page_size"))
    used = max(0, pages - free) * page
    ctx.sample("database_bytes", used)
    file_size = path.stat().st_size if path.is_file() else pages * page
    earlier = ctx.oldest_sample("database_bytes", ctx.now - 8 * _DAY)
    summary, growth = f"The database holds {_size(used)}", None
    if file_size > used * 1.2 and file_size - used > 50 * _MB:
        summary += f" in a file of {_size(file_size)}"
    if earlier and ctx.now - earlier[0] >= 3 * _DAY:      # one busy day is not a trend
        growth = (used - earlier[1]) / ((ctx.now - earlier[0]) / _DAY) * 7
        summary += f" and {'grew' if growth >= 0 else 'shrank'} by about {_size(abs(growth))} a week"
    name = "Database size"
    advice = "Ask your assistant which old data takes the most space and can be removed"
    if used >= ctx.limit("database_warning_mb") * _MB:
        return [Finding("database", WARNING, name, summary + ".", action=advice,
                        meaning="A large database makes backups, updates and pages slow and fills the disk")]
    if growth is not None and growth >= ctx.limit("database_growth_mb_per_week") * _MB:
        return [Finding("database", WARNING, name, summary + ".", action=advice, meaning="That is faster than usual")]
    return [Finding("database", OK, name, summary + ".")]


def check_waiting_work(ctx: HealthContext) -> list[Finding]:
    """Work that found no free place, or that nobody picked up."""
    patience = ctx.limit("work_waiting_minutes") * 60
    limit, recent = ctx.now - patience, ctx.now - 7 * _DAY
    with ctx.read() as db:
        full, ignored = (0, None), (0, None)
        if has_table(db, "contract_step_runs"):
            if "busy_since" in columns(db, "contract_step_runs"):
                full = db.execute(
                    """SELECT COUNT(*),MIN(busy_since) FROM contract_step_runs WHERE tenant_id=? AND status='queued'
                       AND busy_since>0 AND busy_since<? AND updated_at>?""", (ctx.tenant_id, limit, recent)).fetchone()
            ignored = db.execute(
                """SELECT COUNT(*),MIN(available_at) FROM contract_step_runs WHERE tenant_id=? AND status='queued'
                   AND available_at<? AND updated_at>?""", (ctx.tenant_id, limit, recent)).fetchone()
    name = "Waiting work"
    if ignored[0]:
        return [Finding(
            "steps", WARNING, name, since=float(ignored[1] or limit),
            summary=f"{ignored[0]} step{'s have' if ignored[0] > 1 else ' has'} been ready for more than {_span(patience)} "
                    "but nothing has picked " + ("them" if ignored[0] > 1 else "it") + " up.",
            meaning="The lines they belong to stand still", action="Ask your assistant to check the job worker, or restart Lynewright")]
    if full[0]:
        return [Finding(
            "steps", WARNING, name, since=float(full[1]),
            summary=f"{full[0]} step{'s wait' if full[0] > 1 else ' waits'} for a free place on the server, "
                    f"the longest for {_span(ctx.now - float(full[1]))}.",
            meaning="The server is full: another job is running, or its storage is used up",
            action="If no other job is running, ask your assistant to check the storage of the tool that does the heavy work")]
    return [Finding("steps", OK, name, "Nothing waits for long.")]


# ---- sign-ins and messages


class _KeptLogins:
    """Stored social logins; a login renewed during the check is used for the check only and not stored."""

    def __init__(self, ctx: HealthContext) -> None:
        self._ctx, self._renewed = ctx, {}

    def get(self, credential_ref: str) -> dict[str, Any]:
        if credential_ref in self._renewed:
            return self._renewed[credential_ref]
        from app.services.social.accounts import CredentialStore

        with self._ctx.read() as db:
            return CredentialStore(db).get(credential_ref)

    def replace(self, credential_ref: str, payload: dict[str, Any]) -> None:
        self._renewed[credential_ref] = payload


class _LimitedHttp:
    """The normal client with one time limit for the whole check. Remembers whether a platform had trouble itself."""

    def __init__(self, inner: Any, seconds: float) -> None:
        self._inner, self._end, self.trouble = inner, time.monotonic() + seconds, False

    def request(self, method: str, url: str, *, timeout: float = 60.0, **options: Any) -> Any:
        left = self._end - time.monotonic()
        if left <= 0:
            self.trouble = True
            raise TimeoutError("The time for this check is used up.")
        try:
            response = self._inner.request(method, url, timeout=min(timeout, left, 15.0), **options)
        except Exception:
            self.trouble = True
            raise
        if response.status == 429 or response.status >= 500:
            self.trouble = True
        return response


# Answers that mean "sign in again"; anything else says nothing about the sign-in.
_SIGN_IN_ERRORS = {"auth_expired", "permission_missing", "account_challenge"}


def _signed_out(answer: dict[str, Any]) -> bool | None:
    """True or False when the platform gave a clear answer, None when it did not."""
    if answer.get("state") == "ok":
        return False
    if answer.get("state") != "needs_reconnect":
        return None
    error = str(answer.get("error") or "")
    if error:
        return True if error in _SIGN_IN_ERRORS else None
    # The account answered without its type: an incomplete answer, not a lost sign-in.
    if "account_type" in answer and not answer["account_type"] and not answer.get("missing_scopes"):
        return None
    return True


def _social_accounts(ctx: HealthContext) -> list[Any]:
    from app.services.social.accounts import AccountRegistry

    with ctx.read() as db:
        return AccountRegistry(db).list() if has_table(db, "social_accounts") else []


def _social_changed(ctx: HealthContext, last_run: float) -> bool:
    """Someone connected an account, or publishing found out that a sign-in is over."""
    with ctx.read() as db:
        return has_table(db, "social_accounts") and db.execute(
            "SELECT 1 FROM social_accounts WHERE updated_at>? LIMIT 1", (last_run,)).fetchone() is not None


def check_social_logins(ctx: HealthContext) -> list[Finding]:
    accounts = [item for item in _social_accounts(ctx) if item.connection_status != "disconnected"]
    if not accounts:
        return []
    from app.services.publish_platforms import name as platform_name
    from app.services.social.adapters.base import UrllibHttpClient
    from app.services.social.tools import _adapters

    logins, http = _KeptLogins(ctx), _LimitedHttp(UrllibHttpClient(), ctx.limit("social_time_limit_seconds"))
    adapters: dict[str, Any] = {}
    if ctx.limit("social_check_hours"):
        with ctx.read() as db:
            adapters = _adapters(db)
        for adapter in adapters.values():
            adapter.http, adapter.credentials = http, logins
    found = []
    for account in accounts:
        name = f"{platform_name(account.provider)} sign-in ({_short(account.brand_id, 32)}, {account.locale})"
        lost: bool | None = True if account.connection_status == "needs_reconnect" else False
        adapter, http.trouble = adapters.get(account.provider), False
        if not lost and adapter is not None:
            try:
                lost = _signed_out(adapter.health(account))
            except Exception as exc:
                lost = True if str(getattr(exc, "code", "")) in _SIGN_IN_ERRORS else None
            if lost and http.trouble:
                lost = None      # the platform or the connection had trouble; that says nothing about the sign-in
        base = {"target": account.account_key, "name": name, "refs": {"account_key": account.account_key}}
        ends = _login_end(logins, account) if lost is False else None
        if lost is None:
            found.append(Finding(status=UNKNOWN, retry_soon=http.trouble,
                                 summary="The platform gave no clear answer. It is asked again later.", **base))
        elif lost:
            found.append(Finding(
                status=BAD, summary=f"The {name} is no longer accepted.", meaning="New posts to this account will fail",
                action="Open Settings > Social accounts and connect it again", **base))
        elif ends and ends - ctx.now < ctx.limit("social_expiry_days") * _DAY:
            found.append(Finding(
                status=WARNING, summary=f"The {name} ends on {ctx.when(ends)}.", meaning="After that, posts to this account fail",
                action="Open Settings > Social accounts and connect it again before then", **base))
        else:
            found.append(Finding(
                status=OK, summary="It is accepted." if adapter is not None else "It is connected. The platform was not asked.", **base))
    return found


def _login_end(logins: _KeptLogins, account: Any) -> float | None:
    """When a login ends for good, or None when it has no end or renews itself."""
    try:
        payload = logins.get(account.credential_ref)
    except Exception:
        return None
    end, person = payload.get("expires_at", account.token_expiry), payload.get("user_token_expires_at")
    if payload.get("refresh_token") or not isinstance(end, (int, float)) or end <= 0:
        return None
    if payload.get("user_access_token") and (not isinstance(person, (int, float)) or person > end):
        return None     # publishing renews it with the login of the person behind it
    return float(end)


def check_assistant_logins(ctx: HealthContext) -> list[Finding]:
    """Assistants that are in use and must sign in again soon, or just had to."""
    table = "mcp_oauth_refresh_families"
    with ctx.read() as db:
        if not all(has_table(db, name) for name in (table, "mcp_oauth_refresh_tokens", "mcp_oauth_grants", "mcp_oauth_clients")):
            return []
        # Which columns hold an end differs between releases: every one that is set counts, the first comes first.
        ends = sorted(name for name in columns(db, table) if "expires" in name)
        rows = db.execute(
            f"""SELECT f.grant_id,f.created_at_epoch,c.client_name,{','.join('f.' + name for name in ends) or 'NULL'},
                       (SELECT MAX(t.created_at_epoch) FROM mcp_oauth_refresh_tokens t WHERE t.family_id=f.family_id) used
                FROM {table} f JOIN mcp_oauth_grants g ON g.grant_id=f.grant_id JOIN mcp_oauth_clients c ON c.client_id=f.client_id
                WHERE f.revoked_at_epoch IS NULL AND g.revoked_at IS NULL AND c.disabled_at IS NULL
                ORDER BY f.created_at_epoch DESC LIMIT 200""").fetchall()
    recent, soon = ctx.now - ctx.limit("assistant_used_days") * _DAY, ctx.limit("assistant_expiry_days") * _DAY
    found, seen = [], set()
    for row in rows:        # newest first: an older sign-in of the same assistant was replaced
        name = _short(row["client_name"], 60) or "An assistant"
        used = float(row["used"] or row["created_at_epoch"])
        if name.casefold() in seen or used < recent:
            continue
        seen.add(name.casefold())
        end = min((float(row[key]) for key in ends if row[key]), default=None)
        base = {"target": str(row["grant_id"]), "name": f"Sign-in of {name}"}
        if end is None or end - ctx.now > soon:
            found.append(Finding(status=OK, summary=f"{name} is signed in" + (f" until {ctx.when(end)}." if end else "."), **base))
            continue
        over = end <= ctx.now
        found.append(Finding(
            status=WARNING, summary=f"The sign-in of {name} {'ended' if over else 'ends'} on {ctx.when(end)}.",
            meaning=f"{name} can{' no longer' if over else 'not'} use Lynewright{'' if over else ' after that'}",
            action=f"Open {name} and connect Lynewright again when it asks you", **base))
    return found


def check_messages(ctx: HealthContext) -> list[Finding]:
    """Chat connections with an error, and messages that did not arrive."""
    found = []
    with ctx.read() as db:
        chats = db.execute(
            "SELECT id,project_id,channel_type,name,last_error FROM interaction_connections WHERE tenant_id=? AND enabled=1",
            (ctx.tenant_id,)).fetchall() if has_table(db, "interaction_connections") else []
        counts = {str(row["status"]): int(row["n"]) for row in db.execute(
            """SELECT status,COUNT(*) n FROM notification_deliveries WHERE tenant_id=? AND created_at>=?
               AND event_class NOT LIKE 'health_%' GROUP BY status""",
            (ctx.tenant_id, _utc_text(ctx.now - _DAY))).fetchall()} if has_table(db, "notification_deliveries") else {}
    for chat in chats:
        channel = str(chat["channel_type"] or "chat").replace("_", " ").title()
        base = {"target": str(chat["id"]), "name": f"{channel} connection", "project_id": str(chat["project_id"] or "")}
        error = _short(chat["last_error"], 200)
        found.append(Finding(
            status=BAD, summary=f"{channel} does not work: {error}", meaning="You get no messages and your taps are not read",
            action=f"Open {_CHAT_PAGE} and check the connection", **base,
        ) if error else Finding(status=OK, summary="It works.", **base))
    lost, total = counts.get("failed", 0) + counts.get("suppressed", 0), sum(
        counts.get(status, 0) for status in ("failed", "suppressed", "sent"))
    if total:
        many = lost >= ctx.limit("undelivered_minimum") and lost * 100 >= total * ctx.limit("undelivered_percent")
        found.append(Finding(
            "undelivered", WARNING if many else OK, "Messages to you", f"{lost} of {total} messages in the last day did not reach you."
            if lost else f"All {total} messages of the last day were delivered.", quiet_recovery=True,
            meaning="You may have missed a question or a failure" if many else "",
            action=f"Check in {_CHAT_PAGE} that your chat is linked to every project, and ask your assistant what you missed"
            if many else ""))
    return found


def check_backup(ctx: HealthContext) -> list[Finding]:
    """Only for the built-in backup, and only once it is set up: backups made elsewhere are not visible here."""
    from app.services.backup_service import get_backup_settings, get_backup_status

    if not get_backup_settings()["remote_enabled"]:
        return []
    last, name = get_backup_status()["last_remote_sync"] or {}, "Backup"
    at, patience = _epoch(last.get("completed_at")), ctx.limit("backup_max_age_hours") * 3600
    advice = "Ask your assistant to check the backup settings, then run a backup"
    risk = "If the server breaks, newer work is lost"
    if last and last.get("ok") is False:
        return [Finding("built_in", BAD, name, "The last backup did not reach your backup storage.", risk, advice, since=at)]
    if at is None or last.get("ok") is None:
        return [Finding("built_in", WARNING, name, "Backups are set up, but none has been stored yet.", risk, advice)]
    if ctx.now - at > patience:
        return [Finding("built_in", WARNING, name, f"The last backup is {_span(ctx.now - at)} old.", risk, advice, since=at)]
    return [Finding("built_in", OK, name, f"The last backup is from {ctx.when(at)}.")]


# ---- listed, never a message


def list_held_lines(ctx: HealthContext) -> list[Finding]:
    with ctx.read() as db:
        if not has_table(db, "production_lines") or "held_at" not in columns(db, "production_lines"):
            return []
        rows = db.execute(
            """SELECT id,name,project_id,held_at,hold_reason FROM production_lines
               WHERE tenant_id=? AND held_at IS NOT NULL ORDER BY held_at DESC LIMIT 50""", (ctx.tenant_id,)).fetchall()
    return [Finding(
        str(row["id"]), INFO, _short(row["name"]) or "A line", project_id=str(row["project_id"] or ""), refs={"line_id": str(row["id"])},
        summary=f"On hold since {ctx.when(float(row['held_at']))}: {_short(row['hold_reason'], 200) or 'no reason given'}",
        action="Release the line when it may go on") for row in rows]


def list_waiting_for_person(ctx: HealthContext) -> list[Finding]:
    with ctx.read() as db:
        if not has_table(db, "line_runs") or not has_table(db, "production_lines"):
            return []
        rows = db.execute(
            """SELECT r.id,r.project_id,r.updated_at,l.name FROM line_runs r
               JOIN production_lines l ON l.tenant_id=r.tenant_id AND l.id=r.line_id
               LEFT JOIN line_stage_runs s ON s.tenant_id=r.tenant_id AND s.run_id=r.id AND s.stage_id=r.current_stage
               WHERE r.tenant_id=? AND r.status='waiting' AND r.archived_at IS NULL AND r.current_stage<>'' AND (
                 (json_valid(s.output_json) AND json_extract(s.output_json,'$.waiting.kind') IN ('review','choice')) OR EXISTS (
                   SELECT 1 FROM json_each(l.definition_json,'$.stages') one WHERE json_extract(one.value,'$.id')=r.current_stage
                   AND json_extract(one.value,'$.kind') LIKE 'gate:%'))
               ORDER BY r.updated_at DESC LIMIT 50""", (ctx.tenant_id,)).fetchall()
    return [Finding(
        str(row["id"]), INFO, _short(row["name"]) or "A line", project_id=str(row["project_id"] or ""), refs={"run_id": str(row["id"])},
        summary=f"Waits for your decision since {ctx.when(float(row['updated_at']))}",
        action="Answer it in your chat or on the Reviews page") for row in rows]


# ---- the list


for _check in (
    HealthCheck("runner", "Tools in containers", check_runners, thresholds=(
        Threshold("runner_silent_minutes", 3, 1, 1440, "minutes", "Tool counts as disconnected after"),
        Threshold("watch_unused_runners", 0, 0, 1, "0 or 1", "Also tell about tools nothing scheduled needs"))),
    HealthCheck("deployment", "Installations", check_deployments, thresholds=(
        Threshold("deployment_stuck_minutes", 30, 5, 1440, "minutes", "Installation counts as stuck after"),)),
    HealthCheck("host_worker", "Server helper", check_host_workers, thresholds=(
        Threshold("host_worker_silent_minutes", 10, 2, 1440, "minutes", "Helper counts as silent after"),)),
    HealthCheck("app_computer", "Computers for apps", check_app_computers, thresholds=(
        Threshold("app_computer_silent_minutes", 10, 1, 1440, "minutes", "Computer counts as silent after"),
        Threshold("app_computer_disk_mb", 4000, 100, 1_000_000, "MB", "Warn when less of its disk is free than"))),
    HealthCheck("app", "Apps", check_apps, thresholds=(
        Threshold("app_broken_minutes", 10, 1, 1440, "minutes", "App counts as broken after"),
        Threshold("app_restarts_per_hour", 4, 2, 1000, "times", "Warn when it has trouble in an hour at least"))),
    HealthCheck("job_worker", "Job worker", check_job_worker, scope="platform"),
    HealthCheck("loops", "Background parts", check_loops, scope="platform"),
    HealthCheck("rule", "Rules", check_rules, certain=True, thresholds=(
        Threshold("rule_late_minutes", 90, 5, 1440, "minutes", "Rule counts as late after",
                  "A rule waits while another line is working, so some delay is normal."),
        Threshold("rule_failure_days", 3, 1, 60, "days", "Tell about failed starts of the last"))),
    HealthCheck("ai_budget", "AI limits", check_ai_budget, scope="platform", certain=True, thresholds=(
        Threshold("ai_budget_warning_percent", 80, 1, 100, "percent", "Warn when this much of the day's calls is used"),)),
    HealthCheck("disk", "Disk space", check_disk, scope="platform", thresholds=(
        Threshold("disk_free_warning_gb", 10, 1, 10_000, "GB", "Warn when less is free than"),
        Threshold("disk_free_critical_gb", 4, 1, 10_000, "GB", "Urgent when less is free than"))),
    HealthCheck("database", "Database size", check_database, every_seconds=900, scope="platform", thresholds=(
        Threshold("database_warning_mb", 1500, 50, 1_000_000, "MB", "Warn when the database is larger than"),
        Threshold("database_growth_mb_per_week", 500, 10, 1_000_000, "MB", "Warn when it grows in a week by more than"))),
    HealthCheck("waiting_work", "Waiting work", check_waiting_work, thresholds=(
        Threshold("work_waiting_minutes", 60, 5, 1440, "minutes", "Work waits too long after"),)),
    HealthCheck(
        "social_login", "Social accounts", check_social_logins, scope="platform", certain=True,
        every_seconds=lambda ctx: ctx.limit("social_check_hours") * 3600, early=_social_changed, thresholds=(
            Threshold("social_check_hours", 24, 0, 168, "hours", "Ask the platforms every", "0 never asks them."),
            Threshold("social_time_limit_seconds", 40, 5, 120, "seconds", "Longest time for all accounts together"),
            Threshold("social_expiry_days", 7, 1, 60, "days", "Warn before a sign-in ends"))),
    HealthCheck("assistant_login", "Assistants", check_assistant_logins, every_seconds=900, scope="platform", certain=True, thresholds=(
        Threshold("assistant_expiry_days", 3, 1, 60, "days", "Warn before a sign-in ends"),
        Threshold("assistant_used_days", 7, 1, 90, "days", "Only assistants used in the last"))),
    HealthCheck("messages", "Messages to you", check_messages, thresholds=(
        Threshold("undelivered_minimum", 3, 1, 1000, "messages", "Undelivered messages in a day, at least"),
        Threshold("undelivered_percent", 50, 1, 100, "percent", "And this share of all messages"))),
    HealthCheck("backup", "Backup", check_backup, every_seconds=900, scope="platform", certain=True, thresholds=(
        Threshold("backup_max_age_hours", 48, 1, 8760, "hours", "Backup counts as old after"),)),
    HealthCheck("held_lines", "Lines on hold", list_held_lines, alerts=False),
    HealthCheck("waiting_for_you", "Waiting for your decision", list_waiting_for_person, every_seconds=120, alerts=False),
):
    register_health_check(_check)
