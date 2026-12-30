"""Repair a failed production line run from Telegram.

When a line run fails, the project's linked review chat gets one message:
the line, the failed stage and a short readable error, with three buttons:

  * "Retry this step"  -> ProductionLineEngine.retry_stage for that stage
  * "Restart run"      -> a new run of the same line with the same vars and a
                          fresh invocation_key
  * "Cancel run"       -> close the failed run as cancelled

Authorization is the review-gate rule: the tapping Telegram account must hold
an active link in the same tenant and project, on the connection the message
was sent through. Callbacks are single-winner (open -> acting is one atomic
update), so a double tap or a replayed update acts at most once. The message
loses its buttons and the chat gets a reply with the result.

Like ``choice_channel`` this module owns one small table and is transport plus
state only; the line engine stays authoritative for what a retry means.
"""

from __future__ import annotations

import asyncio
import json
import re
import textwrap
import secrets
import sqlite3
from contextlib import closing
from typing import Any

from app.database import get_connection, init_db
from app.services.application_logging import log_event

CALLBACK_PREFIX = "f:"
ACTIONS = {"r": "retry", "p": "retry_provider", "s": "restart", "x": "cancel"}
_LABELS = {"r": "Retry this step", "p": "Retry with another AI provider", "s": "Restart run", "x": "Cancel run"}
# A question nobody answered in time: there is nothing to repair, so only these three make sense.
_EXPIRED_LABELS = {"r": "Ask me again", "s": "Restart run", "x": "Cancel run"}
EXPIRED_TITLE = "⌛ No answer in time, the run stopped"
_EXPIRED = re.compile(r"No decision was made within ([0-9.]+ (?:h|min|s))\b")
PROVIDER_SKIP_MINUTES = 30
# A message still "being sent" after this long was interrupted (the process stopped).
STALE_DELIVERY_SECONDS = 120.0
_MAX_ERROR_CHARS = 280
_FRESH_KEY_VARS = ("invocation_key",)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS run_failure_sessions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    stage_id TEXT NOT NULL DEFAULT '',
    failure_key TEXT NOT NULL,
    connection_id TEXT NOT NULL DEFAULT '',
    chat_ref TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'sending',
    result_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_failure_sessions_key
    ON run_failure_sessions(tenant_id, failure_key);
CREATE INDEX IF NOT EXISTS idx_run_failure_sessions_run
    ON run_failure_sessions(tenant_id, run_id, status);
"""


class RunFailureError(ValueError):
    pass


def _db():
    init_db()
    db = get_connection()
    db.executescript(_SCHEMA_SQL)
    if "tries" not in {str(row[1]) for row in db.execute("PRAGMA table_info(run_failure_sessions)").fetchall()}:
        try:
            db.execute("ALTER TABLE run_failure_sessions ADD COLUMN tries INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise
    return db


def resend_delay(tries: int) -> float:
    """Seconds between two attempts to deliver a failure message: the pace decision requests use."""
    from app.config import get_settings

    settings = get_settings()
    ceiling = float(settings.line_gate_delivery_retry_max_seconds)
    try:
        delay = float(settings.line_gate_delivery_retry_initial_seconds) * (
            max(1.0, float(settings.line_gate_delivery_retry_multiplier)) ** max(0, tries - 1))
    except OverflowError:
        delay = ceiling
    return max(1.0, min(delay, ceiling))


def get_session(session_id: str) -> dict[str, Any] | None:
    with closing(_db()) as db:
        row = db.execute("SELECT * FROM run_failure_sessions WHERE id=?", (session_id,)).fetchone()
    return dict(row) if row else None


def readable_error(error: str) -> str:
    """One short line a human can act on: no tracebacks, no runaway JSON."""
    text = str(error or "").strip()
    if "Traceback (most recent call last)" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        text = lines[-1] if lines else text
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(?i)(bearer|token|api[_-]?key|secret|password)([=: ]+)\S+", r"\1\2[redacted]", text)
    if not text:
        return "No error text was stored."
    return text if len(text) <= _MAX_ERROR_CHARS else text[: _MAX_ERROR_CHARS - 3].rstrip() + "..."


RETRY = "Retry this step usually fixes this."
RETRY_THEN_RESTART = "Retry this step; if it fails again, Restart run."
FIX_LINE = "Retry will fail the same way. Fix the line in the dashboard, then Restart run."
_LOW_DISK = re.compile(r"low disk space|no space left on device|disk (is )?full", re.IGNORECASE)

_WAITED = re.compile(r"^Waited in line for ([0-9.]+ [a-z]+): ", re.IGNORECASE)


def waited_in_line(seconds: float, reason: str) -> str:
    """The stored error of a step that asked for a free place until its waiting time was over."""
    from app.services.line_engine import _duration_text

    return f"Waited in line for {_duration_text(seconds)}: {reason}"


def has_waited_in_line(error: str) -> bool:
    """The step already waited its full time, so one more automatic round would only repeat the wait."""
    return bool(_WAITED.match(str(error or "").strip()))


# (pattern, cause, suggestion). First match wins; patterns are matched on the
# redacted error, lower-cased. Order from most to least specific.
_EXPLANATIONS: tuple[tuple[str, str, str], ...] = (
    (r"publishing was partial", "The post went public on some platforms and failed on others.",
     "If the missing platform needs a new connection, connect it first. Then Retry this step: it posts only where "
     "the post is missing. Do not use Restart run: it would make and publish a new one."),
    (r"publishing failed everywhere", "The post could not be made public on any platform.",
     "If a platform needs a new connection, connect it first. Then Retry this step: nothing is posted twice."),
    (r"admission_rejected|admission budget", "The server had no free room for this step.",
     "Wait until the other jobs are finished, then Retry this step."),
    (r"decision request could not be delivered", "Your question could not be sent to you on Telegram, so the run stopped.",
     "Retry this step sends the question again."),
    (r"template reference has no value", "The line asks for an output an earlier stage did not produce.", FIX_LINE),
    (r"asset[-_]search.*(execution budget|timed out|took too long)",
     "Picture search took too long.",
     "Retry this step; pictures already found are reused, so it continues where it stopped."),
    (r"runnerconfigurationerror|sdk call outcome is incomplete|runner (socket )?api request failed",
     "The integration lost contact with Lynewright while working (often a Lynewright restart or a very slow AI reply).",
     RETRY_THEN_RESTART),
    (r"lynewright's own daily [a-z ]+ limit was reached",
     "Lynewright's own daily AI call budget is used up (it resets at 00:00 UTC).",
     "Raise the budget in Settings > Limits, then Retry this step; or wait until 00:00 UTC."),
    (r"all configured ai providers failed", "No AI service gave an answer, neither the first choice nor the backup.",
     "Wait a few minutes, then Retry this step. If it comes back, the AI limit of the day may be used up "
     "(it starts again at 00:00 UTC)."),
    (r"kib limit|argument list too long", "The line gave this step more text than it accepts.",
     "Restart run, so the texts are made again. If it comes back, the line needs a fix."),
    (r"arguments\.[\w.]+ is invalid|should be non-empty", "An earlier step gave this step nothing useful to work with.",
     "Restart run, so the earlier steps run again."),
    (r"runner operation failed", "The integration stopped with an internal error.", RETRY_THEN_RESTART),
    (r"wall_time_exceeded|category=timeout",
     "The step used up its time limit. This can happen when another run was working at the same time.",
     "Retry this step when no other run is working."),
    (r"category=oom", "The step needed more memory than it may use.",
     "Retry this step when no other run is working. If it comes back, the step needs a higher memory limit."),
    (r"category=(signal|sandbox_error|indeterminate)", "The server stopped the step while it was working.", RETRY),
    (r"nonzero_exit|export_rejected", "The step ran, but it stopped itself because something was not right.",
     "Restart run makes new content from the beginning. Retry this step helps only if the problem was a passing one."),
    (r"container runner not connected", "The integration's container is not connected right now.",
     "Wait a minute, then Retry this step. If it keeps failing, check the integration in the dashboard."),
    (r"did not succeed: running|timed out|timeout|took too long|deadline|execution budget",
     "The step took too long and Lynewright stopped waiting for it.", "Retry usually fixes a timeout."),
    (r"\b429\b|rate limit|too many requests|quota|daily_cap",
     "The AI or remote service is rate-limited (429) or out of quota.",
     "Wait a few minutes, then Retry this step."),
    (r"\b(401|403)\b|unauthori[sz]ed|forbidden|rejected the api key|invalid api key|authenticat",
     "The service rejected Lynewright's credentials.",
     "Update the key in Settings (AI providers or Credentials), then Retry this step."),
    (r"\b5\d\d\b|bad gateway|service unavailable|overloaded",
     "The AI or remote service had a temporary error (5xx).", RETRY),
    (r"schema|did not match|not valid json|invalid json|output budget|validation",
     "The AI answer did not match the required format.", RETRY_THEN_RESTART),
    (r"not approved|allowed_images|exceed live executor limits|exceeds? the executor",
     "The job asked for an image or resources the executor does not allow.", FIX_LINE),
    (r"exit code|lifecycle|executor",
     "The container job itself failed.", "Open the run in the dashboard to read the job log, then Retry or Restart run."),
    (r"line changed|changed before",
     "The line was edited while this run was going.", "Restart run to use the new version."),
    (r"every item failed", "This step works on a list, and every item in it failed.",
     "Retry this step once. If it fails again, open the run to see the reason for each item."),
    (r"does not satisfy the versioned contract|idempotency key was reused",
     "Lynewright refused the request of this step before it ran. The line itself needs a fix.", FIX_LINE),
    (r"too large", "A file was too big for this step.", FIX_LINE),
    (r"platformoperationerror", "The integration refused the job before it ran. A full result storage can cause this.",
     "Retry this step once. If it fails again, ask your assistant to check the storage."),
    (r"did not succeed: failed", "The integration failed and gave no reason.", RETRY_THEN_RESTART),
)


_TECHNICAL = re.compile(
    r"sandbox_creation_failed|export (was )?rejected|runnerconfigurationerror|sdk call outcome is incomplete"
    r"|runner (socket )?api request failed|container runner not connected|lost contact"
    r"|did not succeed: running|timed out|timeout|took too long|deadline|execution budget"
    r"|\b429\b|rate limit|too many requests"
    r"|\b5\d\d\b|bad gateway|service unavailable|overloaded|connection (reset|refused|aborted)"
    r"|category=(oom|signal|sandbox_error|export_rejected|indeterminate)"
    r"|low disk space|no space left on device|database is locked|\bstalled:|outbound http request failed\."
    # A post that is missing on a platform for a passing reason; the platform is asked before it is repeated.
    r"|missing: .*\((transient|rate_limited|outcome_unknown)\)"
    # Refused before anything ran, without a reason (a full result storage can do this).
    r"|platformoperationerror\)?$"
)
_NOT_TECHNICAL = re.compile(
    r"\b(401|403)\b|unauthori[sz]ed|forbidden|api key|authenticat|quota|daily_cap|all configured ai providers failed"
    r"|schema|did not match|invalid json|not valid json|validation|template reference|not approved"
)


# A call that ran over its budget goes on in the background; its outcome is only unknown to us.
_UNSETTLED = re.compile(
    r"did not succeed: running|lost contact|sdk call outcome is incomplete|execution budget|\bstalled:"
    r"|outbound http request failed\.")
# What a job writes when it has reached its end: asked again, it can only say the same.
_JOB_END = re.compile(r"\[category=([a-z_]+);")
_PUBLISHING_END = re.compile(r"publishing (was partial|failed everywhere)")
_NEVER_ARRIVED = re.compile(r"container runner not connected|admission_rejected|connection refused|\b429\b|rate limit|too many requests")


def is_unsettled_attempt(error: str) -> bool:
    """Whether the failed attempt may still be running or may already have taken effect."""
    return bool(_UNSETTLED.search(readable_error(error).lower()))


def job_has_ended(error: str) -> bool:
    """Whether the job behind this error is over, so only starting it again can change the result."""
    text = str(error or "").lower()
    return bool(_JOB_END.search(text) or _PUBLISHING_END.search(text))


def never_arrived(error: str) -> bool:
    """Whether the request was turned away before the other side could do anything with it."""
    return bool(_NEVER_ARRIVED.search(readable_error(error).lower()))


def is_technical_failure(error: str) -> bool:
    """Whether a stage error is a passing technical fault worth an automatic retry.

    Content, format, credential and line errors are never retried automatically.
    """
    ended = _JOB_END.search(str(error or "").lower())
    # The readable text is cut; the kind of end must count even when a long reason stands before it.
    text = (f"category={ended.group(1)} " if ended else "") + readable_error(error).lower()
    return bool(_TECHNICAL.search(text)) and not _NOT_TECHNICAL.search(text)


# A command-line program of an app that ended by itself. Its own words say more than any guess from them.
_PROGRAM_END = re.compile(r"The program ended with code (\d+)\.(?: It wrote:\s*(.+?))?\)?\s*$", re.DOTALL)
_GAVE_REASON = re.compile(r"did not succeed: failed \((?:execution [^;)]+; )?(?:job [^;)]+; )?(?!execution |job )(.+?)\)?\s*$", re.DOTALL)


def explain_failure(error: str, job_said: str = "") -> tuple[str, str]:
    """Return (plain cause, suggested choice) for a stored stage error and what the job said about itself."""
    expired = _EXPIRED.search(str(error or ""))
    if expired:
        return (f"You were asked a question and no answer came within {expired.group(1)}. Nothing is broken.",
                "tap Ask me again to get the same question once more, or Cancel run if you no longer need it.")
    waited = _WAITED.match(str(error or "").strip())
    if waited:
        cause, suggestion = explain_failure(str(error).strip()[waited.end():], job_said)
        return f"{cause} Lynewright kept asking for {waited.group(1)} and then stopped.", suggestion
    if _LOW_DISK.search(f"{job_said} {error}"):
        return ("The server had too little free space for this step.",
                "Retry this step will probably fail the same way. Space must be freed first; ask your assistant to do it.")
    ended = _PROGRAM_END.search(str(error or ""))
    if ended:
        # Lists show this sentence, so it stays short. The run page has all of it.
        wrote = textwrap.shorten(readable_error(ended.group(2)), 160, placeholder=" ...") if ended.group(2) else ""
        return (f"The program ended with code {ended.group(1)}" + (f" and wrote: “{wrote}”" if wrote else " and wrote nothing."),
                "Look at what it says. Correct the file or the values, then Restart run. Retry this step helps only if the problem was a passing one.")
    text = readable_error(error).lower()
    for pattern, cause, suggestion in _EXPLANATIONS:
        if re.search(pattern, text):
            reason = _GAVE_REASON.search(str(error)) if "gave no reason" in cause else None
            return f"The integration failed: “{readable_error(reason.group(1))}”" if reason else cause, suggestion
    return "The step failed with an error Lynewright does not recognise.", \
        "Retry this step once; if the same error returns, open the run in the dashboard."


def is_expired_decision(error: str) -> bool:
    """Nobody answered a question in time: nothing is broken, the run only waited too long."""
    return bool(_EXPIRED.search(str(error or "")))


def failure_text(*, line_name: str, stage_id: str, stage_kind: str, operation: str,
                 error: str, run_id: str, dashboard_url: str, facts: dict[str, str] | None = None) -> str:
    """What stopped, what it was about, why, whether anything went public, and what to tap.

    ``facts`` (see ``clear_messages.failure_facts``) are optional: a missing one leaves its line out.
    """
    facts = facts or {}
    job_said = str(facts.get("job_said") or "")
    cause, suggestion = explain_failure(error, job_said)
    if stage_kind == "operation" and operation.rpartition(".")[2].startswith("publish") and not never_arrived(error):
        suggestion = ("Look at the account first: the post may already be there. "
                      "Tap Retry this step only when it is missing.")
    expired = is_expired_decision(error)
    corrected = re.search(r"Content recovery attempts used: (\d+)/(\d+)", str(error or ""))
    if corrected and int(corrected.group(1)):
        cause += f" Automatic corrections were tried first ({corrected.group(1)} of {corrected.group(2)})."
    if facts.get("tries"):
        cause += f" It was already tried again by itself: {facts['tries']}."
    step = str(facts.get("step") or stage_id.replace("_", " ") or "unknown")
    lines = [f"{EXPIRED_TITLE if expired else '❌ Run stopped'}: {line_name}"]
    if facts.get("about"):
        lines.append(f"About: {facts['about']}")
    if facts.get("started_by"):
        lines.append(f"Started by: {facts['started_by']}")
    lines += [f"{'Waiting for you at' if expired else 'Stopped at'}: {step}", "", f"What happened: {cause}"]
    if job_said:
        lines.append(f"The step's own words: “{job_said}”")
    if facts.get("published"):
        lines.append(f"Published: {facts['published']}")
    lines += [f"What to do: {suggestion}", ""]
    if not expired:
        lines.append(f"Technical details: {readable_error(error)}")
        kind = operation or stage_kind
        if kind:
            lines.append(f"Operation: {kind}")
    lines.append(f"Run: {run_id[:12]}")
    if dashboard_url:
        lines.append(dashboard_url)
    return "\n".join(lines)


def buttons(session_id: str, *, settings_url: str = "", expired: bool = False) -> tuple[tuple[str, Any], ...]:
    """Repair buttons; with ``settings_url`` a last link button opens Settings -> Limits."""
    labels = _EXPIRED_LABELS if expired else _LABELS
    rows: list[tuple[str, Any]] = [(label, f"{CALLBACK_PREFIX}{code}:{session_id}") for code, label in labels.items()]
    if settings_url:
        rows.append(("Raise a limit (Settings → Limits)", {"url": settings_url}))
    return tuple(rows)


def _limits_url() -> str:
    try:
        from app.config import get_settings

        base = str(get_settings().public_url or "").rstrip("/")
    except Exception:
        return ""
    return f"{base}/settings/limits" if base.startswith("https://") else ""


def decode(data: str) -> tuple[str, str] | None:
    if not data.startswith(CALLBACK_PREFIX):
        return None
    parts = data[len(CALLBACK_PREFIX):].split(":")
    if len(parts) != 2 or parts[0] not in ACTIONS or not re.fullmatch(r"rfs_[a-f0-9]{16}", parts[1]):
        return None
    return ACTIONS[parts[0]], parts[1]


def request_failure_prompt(*, tenant_id: str, project_id: str, run_id: str, stage_id: str,
                           failure_key: str, text: str) -> dict[str, Any] | None:
    """Record one prompt per distinct failure; a repeat of the same failure is ignored."""
    session_id = "rfs_" + secrets.token_hex(8)
    with closing(_db()) as db, db:
        inserted = db.execute(
            "INSERT OR IGNORE INTO run_failure_sessions "
            "(id,tenant_id,project_id,run_id,stage_id,failure_key,text) VALUES (?,?,?,?,?,?,?)",
            (session_id, tenant_id, project_id, run_id, stage_id, failure_key[:300], text[:3500]),
        ).rowcount
        if inserted != 1:
            return None
        # An older prompt for the same run is now out of date, also one that never reached the chat.
        db.execute(
            "UPDATE run_failure_sessions SET status='superseded', updated_at=CURRENT_TIMESTAMP "
            "WHERE tenant_id=? AND run_id=? AND id<>? AND status IN ('sending','delivering','send_failed','open')",
            (tenant_id, run_id, session_id),
        )
    return get_session(session_id)


async def send_session(session_id: str) -> dict[str, Any]:
    from app.services import choice_channel
    from app.services.interaction_channels import OutboundMessage, default_registry

    with closing(_db()) as db, db:
        claimed = db.execute(
            "UPDATE run_failure_sessions SET status='delivering', tries=tries+1, updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND status='sending'", (session_id,),
        ).rowcount
    if claimed != 1:
        return {"status": "not_live"}
    session = get_session(session_id) or {}
    target = choice_channel._telegram_target(str(session["tenant_id"]), str(session["project_id"]))
    if target is None:
        _finish(session_id, "no_chat", {"detail": "No linked Telegram chat for this project."})
        return {"status": "no_chat"}
    connection, chat_ref = target
    expired = str(session["text"]).startswith(EXPIRED_TITLE)
    text = str(session["text"])
    if int(session.get("tries") or 0) > 1:
        text += "\n\nThis message is late: it could not be delivered when the run stopped."
    try:
        result = await choice_channel.send_with_retry(
            default_registry().get("telegram"), connection=connection, chat_ref=chat_ref,
            message=OutboundMessage(text=text, buttons=buttons(
                session_id, settings_url="" if expired else _limits_url(), expired=expired)),
        )
        if not result.ok:
            raise RunFailureError(result.detail or "failure message not delivered")
    except Exception as exc:
        _finish(session_id, "send_failed", {"detail": f"{type(exc).__name__}: {exc}"[:300]})
        log_event(level="warning", category="interaction", source="run_failure_channel",
                  message="A run failure prompt could not be sent to Telegram.",
                  tenant_id=str(session["tenant_id"]), details={"session_id": session_id})
        return {"status": "send_failed"}
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE run_failure_sessions SET status='open', connection_id=?, chat_ref=?, message_id=?, "
            "updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='delivering'",
            (str(connection["id"]), chat_ref, str(result.external_message_id or ""), session_id),
        )
    return {"status": "open", "session_id": session_id}


def _still_failed(tenant_id: str, run_id: str) -> bool:
    """Whether the run a message is about still stands failed. An unreadable run counts as yes."""
    from app.services.line_engine import ProductionLineEngine
    from app.services.platform_services import PlatformNotFoundError

    try:
        return str(ProductionLineEngine(tenant_id=tenant_id)._run_row(run_id)["status"]) == "failed"
    except PlatformNotFoundError:
        return False
    except Exception:
        return True


def recover_stale_deliveries(*, limit: int = 20) -> list[dict[str, Any]]:
    """Send failure messages that never arrived again (a restart while sending, or Telegram was away).

    Only the newest message of a run, only while the run is still failed, with growing pauses, and
    not once the message is older than ``failure_message_max_age_seconds``. Anything that is no
    longer worth sending is closed, so it is looked at once and never again.
    """
    from app.config import get_settings
    from app.services.notification_gateway import is_switched_off

    max_age = float(get_settings().failure_message_max_age_seconds)
    with closing(_db()) as db:
        rows = [dict(row) for row in db.execute(
            """SELECT s.id,s.tenant_id,s.project_id,s.run_id,s.status,s.tries,s.updated_at,
                      CAST(strftime('%s','now') AS REAL)-CAST(strftime('%s',s.created_at) AS REAL) AS age,
                      CAST(strftime('%s','now') AS REAL)-CAST(strftime('%s',s.updated_at) AS REAL) AS quiet,
                      EXISTS(SELECT 1 FROM run_failure_sessions n WHERE n.tenant_id=s.tenant_id
                             AND n.run_id=s.run_id AND n.rowid>s.rowid) AS overtaken
               FROM run_failure_sessions s WHERE s.status IN ('sending','delivering','send_failed')
               ORDER BY s.updated_at,s.id LIMIT 500""").fetchall()]
    outcomes: list[dict[str, Any]] = []
    for row in rows:
        if len(outcomes) >= max(1, int(limit)):
            break
        in_hand = row["status"] != "send_failed"
        if float(row["quiet"] or 0) < (STALE_DELIVERY_SECONDS if in_hand else resend_delay(int(row["tries"] or 0))):
            continue
        why_not = (
            "overtaken" if row["overtaken"] else
            "too_old" if float(row["age"] or 0) > max_age else
            "not_failed" if not _still_failed(str(row["tenant_id"]), str(row["run_id"])) else
            "switched_off" if is_switched_off(tenant_id=str(row["tenant_id"]), project_id=str(row["project_id"]),
                                              event_class="run_failed") else ""
        )
        with closing(_db()) as db, db:
            owned = db.execute(
                "UPDATE run_failure_sessions SET status=?, updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status=? AND updated_at=? AND tries=?",
                ("undelivered" if why_not else "sending", row["id"], row["status"], row["updated_at"], row["tries"]),
            ).rowcount
        if owned != 1:
            continue
        if why_not:
            _finish(str(row["id"]), "undelivered", {"detail": why_not})
            continue
        outcomes.append({"session_id": str(row["id"]), **asyncio.run(send_session(str(row["id"])))})
    return outcomes


def _finish(session_id: str, status: str, result: dict[str, Any]) -> None:
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE run_failure_sessions SET status=?, result_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, json.dumps(result)[:4000], session_id),
        )


def _authorize(session: dict[str, Any] | None, link: dict[str, Any]) -> dict[str, Any]:
    if session is None:
        raise RunFailureError("This failure message no longer exists.")
    if str(session["tenant_id"]) != str(link.get("tenant_id")):
        raise PermissionError("This run does not belong to your workspace.")
    if (str(session["project_id"]) != str(link.get("project_id"))
            or str(session.get("connection_id") or "") != str(link.get("connection_id") or "")):
        raise PermissionError("This run is not assigned to your Telegram link.")
    return session


def _actor(link: dict[str, Any]) -> dict[str, str]:
    who = str(link.get("external_username") or link.get("external_user_id") or link.get("id") or "")
    client_id = f"telegram:{link.get('id')}"
    return {"user_id": client_id, "client_id": client_id, "name": f"Telegram reviewer {who}".strip()}


def fresh_variables(variables: dict[str, Any]) -> dict[str, Any]:
    fresh = dict(variables)
    for key in _FRESH_KEY_VARS:
        if key in fresh:
            fresh[key] = f"tg-restart-{secrets.token_hex(10)}"
    return fresh


_RESTARTED = "already started again"


def close_after_restart(*, tenant_id: str, run_id: str, new_run_id: str) -> None:
    """A run that was started again from the dashboard needs no answer in chat any more."""
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE run_failure_sessions SET status='resolved', result_json=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE tenant_id=? AND run_id=? AND status='open'",
            (json.dumps({"action": "restart", "run_id": run_id, "new_run_id": new_run_id, "via": "dashboard"}), tenant_id, run_id))


def act(*, session_id: str, action: str, link: dict[str, Any], engine: Any = None) -> dict[str, Any]:
    """Apply one button. Returns {"session", "message"}; raises on refusal."""
    if action not in ACTIONS.values():
        raise RunFailureError("Unknown action.")
    session = _authorize(get_session(session_id), link)
    with closing(_db()) as db, db:
        claimed = db.execute(
            "UPDATE run_failure_sessions SET status='acting', updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND status='open'", (session_id,),
        ).rowcount
    if claimed != 1:
        raise RunFailureError("This failure was already handled.")
    if engine is None:
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(tenant_id=str(session["tenant_id"]))
    actor = _actor(link)
    run_id, stage_id = str(session["run_id"]), str(session["stage_id"])
    try:
        run = engine.get_run(run_id)
        if str(run.get("status")) != "failed":
            raise RunFailureError(f"The run is no longer failed (it is {run.get('status')}); nothing was changed.")
        replaced_by = engine.restarted_as(run_id) if action != "cancel" else ""
        if replaced_by:  # both runs would make and publish the same thing
            raise RunFailureError(f"This run was {_RESTARTED}, as run {replaced_by[:12]}. Look at that one instead.")
        if action == "retry_provider":
            if not stage_id:
                raise RunFailureError("This failure has no stage to retry; use Restart run.")
            from app.services import ai_provider

            ai_provider.skip_primary_provider(minutes=PROVIDER_SKIP_MINUTES, reason=f"telegram retry {run_id[:12]}")
            try:
                engine.retry_stage(run_id, stage_id, actor=actor, actor_id=actor["client_id"], new_attempt=True)
            except Exception as exc:
                if "idempotency key" not in str(exc) and "failed operation stage" not in str(exc):
                    raise
                engine.retry_stage(run_id, stage_id, actor=actor, actor_id=actor["client_id"])
            message = (f"Retrying step {stage_id.replace('_', ' ')} with the next AI provider in your fallback list "
                       f"(your first choice is skipped for {PROVIDER_SKIP_MINUTES} minutes).")
            result = {"action": action, "run_id": run_id, "stage_id": stage_id}
        elif action == "retry":
            if not stage_id:
                raise RunFailureError("This failure has no stage to retry; use Restart run.")
            engine.retry_stage(run_id, stage_id, actor=actor, actor_id=actor["client_id"])
            message = ("The question is on its way to you again." if str(session["text"]).startswith(EXPIRED_TITLE)
                       else f"Retrying step {stage_id.replace('_', ' ')}. You get a new message if it fails again.")
            result: dict[str, Any] = {"action": action, "run_id": run_id, "stage_id": stage_id}
        elif action == "restart":
            variables = (run.get("context") or {}).get("vars") or {}
            new_run = engine.start(
                str(run["line_id"]), variables=fresh_variables(variables),
                project_id=str(session["project_id"]), actor=actor, restart_of=run_id,
            )
            message = f"Started again from the beginning, as new run {str(new_run['id'])[:12]}."
            if new_run.get("held"):
                message += f" Its line is on hold ({new_run['hold_reason']}), so it waits for the release."
            result = {"action": action, "run_id": run_id, "new_run_id": str(new_run["id"])}
        else:
            engine.close_failed(run_id, actor_id=actor["client_id"])
            message = "Run cancelled. Nothing else will happen for it."
            result = {"action": action, "run_id": run_id}
    except PermissionError:
        _reopen(session_id)
        raise
    except Exception as exc:
        terminal = "no longer failed" in str(exc) or _RESTARTED in str(exc)
        if terminal:
            _finish(session_id, "stale", {"action": action, "detail": str(exc)[:300]})
        else:
            _reopen(session_id)
        log_event(level="warning", category="interaction", source="run_failure_channel",
                  message="A Telegram run repair could not be applied.", tenant_id=str(session["tenant_id"]),
                  details={"session_id": session_id, "action": action, "detail": f"{type(exc).__name__}: {exc}"[:300]})
        raise RunFailureError(readable_error(str(exc)) if not terminal else str(exc)) from exc
    result["reviewer"] = actor["name"]
    _finish(session_id, "resolved", result)
    log_event(level="info", category="interaction", source="run_failure_channel",
              message="A failed run was handled from Telegram.", tenant_id=str(session["tenant_id"]),
              details={"session_id": session_id, "action": action, "run_id": run_id})
    session = get_session(session_id) or session
    return {"session": session, "message": message, "result": result}


def _reopen(session_id: str) -> None:
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE run_failure_sessions SET status='open', updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND status='acting'", (session_id,),
        )


def notify_line_failure(*, tenant_id: str, project_id: str, run_id: str, stage_id: str,
                        failure_key: str, text: str) -> str:
    """Create and send the prompt. Returns the delivery status."""
    session = request_failure_prompt(
        tenant_id=tenant_id, project_id=project_id, run_id=run_id, stage_id=stage_id,
        failure_key=failure_key, text=text,
    )
    if session is None:
        return "duplicate"
    return str(asyncio.run(send_session(str(session["id"]))).get("status") or "")


__all__ = [
    "CALLBACK_PREFIX", "RunFailureError", "act", "buttons", "decode", "explain_failure", "failure_text",
    "fresh_variables", "get_session", "notify_line_failure", "readable_error", "recover_stale_deliveries",
    "request_failure_prompt", "resend_delay", "send_session",
]
