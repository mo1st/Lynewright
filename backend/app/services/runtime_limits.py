"""Admin-editable time and size limits for AI and search steps, the daily Codex call budget,
the number of failed runs after which a line is held, and how long assistants stay signed in.

The values live in the ``runtime_limits`` table (one JSON row). Every limit has a
code default that applies when nothing is stored or the stored value cannot be
read, and every read happens at call time, so a change in Settings > Limits
takes effect on the next call without a restart or redeploy.

Like resource limits, this is reachable only from the admin dashboard API, not
from MCP clients or the internal operator: an AI connection must never raise its
own budget.
"""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from app.services.platform_services import PlatformValidationError


@dataclass(frozen=True)
class LimitField:
    key: str
    minimum: int
    maximum: int
    unit: str
    label: str
    description: str
    enforced_in: str


AI_WRITER_BUDGET = "ai_writer_budget_seconds"
CODEX_JOB_TIMEOUT = "codex_job_timeout_seconds"
ASSET_SEARCH_BUDGET = "asset_search_budget_seconds"
STAGE_STALL_ALERT = "stage_stall_alert_minutes"
RUN_CONTEXT_BYTES = "run_context_bytes"
LINE_DEFINITION_BYTES = "line_definition_bytes"
AUTOMATION_PAYLOAD_BYTES = "automation_payload_bytes"
CODEX_DAILY_TEXT_CALLS = "codex_daily_text_calls"
HOLD_AFTER_FAILED_RUNS = "hold_after_failed_runs"
ASSISTANT_SIGN_IN_IDLE = "assistant_sign_in_idle_days"
ASSISTANT_SIGN_IN_MAX = "assistant_sign_in_max_days"
ASSISTANT_RENEWAL_GRACE = "assistant_renewal_grace_seconds"
ASSISTANT_RECONNECT_WARNING = "assistant_reconnect_warning_days"
APPROVAL_OPEN_MINUTES = "approval_open_minutes"
APPROVAL_USE_MINUTES = "approval_use_minutes"
APPROVAL_ASK_AGAIN_MINUTES = "approval_ask_again_minutes"
APPROVAL_AUTO_DECLINE_SECONDS = "approval_auto_decline_seconds"

# The host stops waiting this long before the AI writer budget, so a CLI job that
# uses all of its own time still reports its result inside the step budget.
CODEX_HEADROOM_SECONDS = 20
# Seconds the asset search keeps back from its budget to store what it found.
ASSET_SEARCH_HEADROOM_SECONDS = 35

FIELDS: tuple[LimitField, ...] = (
    LimitField(AI_WRITER_BUDGET, 60, 1200, "seconds", "AI writer step time",
               "Longest one AI writer step (generate_json, for example a long document) may run before Lynewright stops waiting. "
               "Raise it for slow models or high reasoning effort.",
               "backend/app/integrations/ai_writer/provider.py (host execution budget)"),
    LimitField(CODEX_JOB_TIMEOUT, 30, 900, "seconds", "CLI runner job time",
               "Longest one Codex, Gemini, OpenCode or Antigravity CLI job may run on the runner. "
               f"It must stay at least {CODEX_HEADROOM_SECONDS} seconds below the AI writer step time. "
               "A per-provider runner timeout set in AI provider settings still takes precedence.",
               "backend/app/services/codex_provider.py (_bridge_generate), runner cap 900 s"),
    LimitField(ASSET_SEARCH_BUDGET, 60, 600, "seconds", "Asset search step time",
               f"Longest one asset_search step may run. The search itself stops {ASSET_SEARCH_HEADROOM_SECONDS} seconds earlier "
               "and lists the entries it did not reach in missing[].",
               "backend/app/integrations/asset_search/provider.py"),
    LimitField(STAGE_STALL_ALERT, 5, 1440, "minutes", "Stage stall alert",
               "A running line stage with no progress (no run event and no queue activity) for this long is marked "
               "stalled: the run fails visibly with a Telegram message offering Retry. Stages with a longer own "
               "timeout get that timeout plus 5 minutes.",
               "backend/app/services/run_diagnostics.py (sweep_stalled_stages, run by the job worker)"),
    LimitField(RUN_CONTEXT_BYTES, 64 * 1024, 4 * 1024 * 1024, "bytes", "Run context size",
               "Largest the whole run context (every stage output of one run together) may grow. Each single stage "
               "output, event and operation argument keeps its own fixed 64 KiB bound, which also protects MCP "
               "responses. Pass very large data as media artifacts instead.",
               "backend/app/services/line_engine.py (_encode, label 'Run context')"),
    LimitField(LINE_DEFINITION_BYTES, 160 * 1024, 512 * 1024, "bytes", "Line definition size",
               "Largest saved definition of one production line: all its steps with their prompts and schemas. It cannot go "
               "below the built-in 160 KiB, so a saved line never stops being valid. Plans, receipts and assistant requests "
               "that carry a definition grow with it.",
               "backend/app/services/line_engine.py (definition_limit)"),
    LimitField(AUTOMATION_PAYLOAD_BYTES, 4 * 1024, 32 * 1024, "bytes", "Automation rule payload size",
               "Largest saved payload of one automation rule (the payload of the line it starts and the payload of its "
               "decider line), measured as stored JSON, where each non-ASCII character counts as its escaped form "
               "(up to 6 bytes). The payload after its placeholders are filled in keeps its own fixed 64 KiB bound.",
               "backend/app/services/operator_automation.py (_check_payload_size)"),
    LimitField(CODEX_DAILY_TEXT_CALLS, 0, 10000, "calls", "Codex text calls per day",
               "Lynewright's own budget of Codex text calls (AI writer and other JSON or text requests) per UTC day; "
               "the count resets at 00:00 UTC. When it is used up, Codex is skipped until the next UTC day and the "
               "next configured AI provider is tried. It does not change the ChatGPT account's own usage limit. "
               "A value set in the publishing integration's settings (codex_daily_text_calls), where that integration "
               "is installed, still takes precedence.",
               "backend/app/services/codex_usage.py (reserve_call)"),
    LimitField(HOLD_AFTER_FAILED_RUNS, 0, 100, "runs", "Hold a line after failed runs",
               "When this many finished runs of one line in a row have failed, the line is held, so a scheduled rule does "
               "not repeat the same failure. New runs are still created but wait until someone releases the line. "
               "Failures from before the last release and cancelled runs are not counted. 0 turns this off.",
               "backend/app/services/line_holds.py (_hold_after_failures)"),
    LimitField(ASSISTANT_SIGN_IN_IDLE, 1, 365, "days", "Assistant sign-in without use",
               "An AI assistant stays signed in while it is used. After this many days without use it must be connected "
               "again. A longer time applies from the assistant's next use, a shorter one at once.",
               "backend/app/services/mcp_oauth.py (exchange_refresh_token)"),
    LimitField(ASSISTANT_SIGN_IN_MAX, 1, 365, "days", "Longest assistant sign-in",
               "However often it is used, an AI assistant must be connected again this many days after it was connected. "
               "This always wins over the time without use.",
               "backend/app/services/mcp_oauth.py (_sign_in_deadline)"),
    LimitField(ASSISTANT_RENEWAL_GRACE, 0, 120, "seconds", "Repeated sign-in renewal",
               "When an assistant repeats a sign-in renewal within this time, because the answer was lost or two of its "
               "windows asked at once, it gets the same answer again. Later repeats count as a stolen sign-in and sign "
               "the assistant out. 0 signs it out on every repeat.",
               "backend/app/services/mcp_oauth.py (_repeated_renewal)"),
    LimitField(ASSISTANT_RECONNECT_WARNING, 0, 90, "days", "Warn before an assistant sign-in ends",
               "The list of connected assistants warns this many days before one must be connected again. 0 turns the "
               "warning off.",
               "backend/app/services/mcp_oauth.py (list_connections)"),
    LimitField(APPROVAL_OPEN_MINUTES, 2, 1440, "minutes", "Time to answer an approval",
               "How long an assistant's question stays open in Telegram. After that the buttons do nothing and the "
               "assistant has to ask again. The message states this time.",
               "backend/app/services/mcp_human_approval.py (approval_open_seconds)"),
    LimitField(APPROVAL_USE_MINUTES, 1, 720, "minutes", "Time to use an approval",
               "How long after your Approve the assistant may still do the approved thing. It can do it once, and only "
               "if nothing about it changed. Changes to server files keep their own, shorter limit.",
               "backend/app/services/mcp_human_approval.py (approval_use_seconds)"),
    LimitField(APPROVAL_ASK_AGAIN_MINUTES, 0, 1440, "minutes", "Pause after a refusal",
               "After you refuse, an assistant cannot ask you the very same thing again for this long. 0 lets it ask "
               "again at once.",
               "backend/app/services/mcp_human_approval.py (_telegram_approval)"),
    LimitField(APPROVAL_AUTO_DECLINE_SECONDS, 0, 60, "seconds", "Automatic refusal by an app",
               "Some assistant apps refuse a question by themselves, without showing it. A refusal faster than this is "
               "not counted as yours: the question goes to Telegram instead. 0 counts every refusal as yours.",
               "backend/app/services/mcp_human_approval.py (request_human_approval)"),
)
FIELD_BY_KEY = {field.key: field for field in FIELDS}

READ_ONLY: tuple[dict[str, Any], ...] = (
    {"key": "workspace_tools_generate_json_seconds", "label": "Workspace tools generate_json time", "value": 150, "unit": "seconds",
     "enforced_in": "backend/app/services/extension_manifest.py (execution_timeout_seconds le=150)",
     "reason": "Set by the workspace-tools package manifest, which is part of the package's approved identity. Changing it needs a "
               "package upgrade, not a setting. For longer generations use the AI writer, whose time is editable above."},
    {"key": "stage_output_bytes", "label": "Single stage output size", "value": 65536, "unit": "bytes",
     "enforced_in": "backend/app/services/line_engine.py (_MAX_JSON_BYTES)",
     "reason": "Bounds each stage output, event, operation argument, trace and MCP response. The run context as a "
               "whole is editable above. Pass large data as media artifacts instead of inline output."},
)


def _env_default(name: str, fallback: int) -> int:
    try:
        return int(os.getenv(name, "") or fallback)
    except ValueError:
        return fallback


def defaults() -> dict[str, int]:
    return {
        AI_WRITER_BUDGET: 300,
        CODEX_JOB_TIMEOUT: _env_default("LYNEWRIGHT_CODEX_STRUCTURED_TIMEOUT_SECONDS", 180),
        ASSET_SEARCH_BUDGET: 150,
        STAGE_STALL_ALERT: 15,
        RUN_CONTEXT_BYTES: 512 * 1024,
        LINE_DEFINITION_BYTES: 160 * 1024,
        AUTOMATION_PAYLOAD_BYTES: 16 * 1024,
        CODEX_DAILY_TEXT_CALLS: 400,
        HOLD_AFTER_FAILED_RUNS: 0,
        ASSISTANT_SIGN_IN_IDLE: 30,
        ASSISTANT_SIGN_IN_MAX: 180,
        ASSISTANT_RENEWAL_GRACE: 30,
        ASSISTANT_RECONNECT_WARNING: 14,
        APPROVAL_OPEN_MINUTES: 30,
        APPROVAL_USE_MINUTES: 60,
        APPROVAL_ASK_AGAIN_MINUTES: 10,
        APPROVAL_AUTO_DECLINE_SECONDS: 5,
    }


@contextmanager
def _connection():
    from app.database import get_connection
    db = get_connection()
    try:
        yield db
    finally:
        db.close()


def _schema(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_limits(
        id INTEGER PRIMARY KEY CHECK(id=1), limits_json TEXT NOT NULL,
        updated_at REAL NOT NULL, updated_by TEXT NOT NULL)""")


def _stored(db) -> tuple[dict[str, int], float | None, str | None]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_limits'").fetchone():
        return {}, None, None
    row = db.execute("SELECT limits_json, updated_at, updated_by FROM runtime_limits WHERE id=1").fetchone()
    if row is None:
        return {}, None, None
    try:
        value = json.loads(row[0])
    except ValueError:
        return {}, row[1], row[2]
    if not isinstance(value, dict):
        return {}, row[1], row[2]
    return ({key: int(item) for key, item in value.items()
             if key in FIELD_BY_KEY and isinstance(item, int) and not isinstance(item, bool)}, row[1], row[2])


def _clamp(field: LimitField, value: int) -> int:
    return max(field.minimum, min(int(value), field.maximum))


def effective(stored: dict[str, int] | None = None) -> dict[str, int]:
    base = defaults()
    chosen = {**base, **(stored or {})}
    values = {key: _clamp(FIELD_BY_KEY[key], chosen[key]) for key in base}
    # Keep the CLI job inside the AI writer step even if the defaults disagree.
    values[CODEX_JOB_TIMEOUT] = max(FIELD_BY_KEY[CODEX_JOB_TIMEOUT].minimum,
                                    min(values[CODEX_JOB_TIMEOUT], values[AI_WRITER_BUDGET] - CODEX_HEADROOM_SECONDS))
    values[ASSISTANT_SIGN_IN_IDLE] = min(values[ASSISTANT_SIGN_IN_IDLE], values[ASSISTANT_SIGN_IN_MAX])
    return values


def limits_from(db) -> dict[str, int]:
    """Effective values read through a connection the caller already holds, inside its transaction."""
    try:
        stored, _, _ = _stored(db)
    except Exception:  # noqa: BLE001 - a broken settings row must never stop the caller
        stored = {}
    return effective(stored)


def get_limit(key: str) -> int:
    """Effective value read at call time; falls back to the code default on any error."""
    try:
        with _connection() as db:
            stored, _, _ = _stored(db)
    except Exception:  # noqa: BLE001 - a broken settings row must never stop a run
        stored = {}
    return effective(stored)[key]


def overview() -> dict[str, Any]:
    with _connection() as db:
        stored, updated_at, updated_by = _stored(db)
    base, values = defaults(), effective(stored)
    return {
        "limits": [{"key": f.key, "label": f.label, "description": f.description, "unit": f.unit,
                    "minimum": f.minimum, "maximum": f.maximum, "default": base[f.key],
                    "configured": stored.get(f.key), "effective": values[f.key], "enforced_in": f.enforced_in}
                   for f in FIELDS],
        "read_only": [dict(item) for item in READ_ONLY],
        "updated_at": updated_at, "updated_by": updated_by,
    }


def update(values: Any, *, actor: str) -> dict[str, Any]:
    if not isinstance(values, dict) or not values:
        raise PlatformValidationError("Provide at least one limit to change.")
    unknown = sorted(set(values) - set(FIELD_BY_KEY))
    if unknown:
        raise PlatformValidationError("Unknown or read-only limit: " + ", ".join(unknown))
    with _connection() as db:
        _schema(db)
        chosen, _, _ = _stored(db)
        for key, raw in values.items():
            field = FIELD_BY_KEY[key]
            if raw is None:
                chosen.pop(key, None)  # back to the code default
                continue
            if not isinstance(raw, int) or isinstance(raw, bool):
                raise PlatformValidationError(f"{field.label} must be a whole number.")
            if not field.minimum <= raw <= field.maximum:
                raise PlatformValidationError(
                    f"{field.label} must be between {field.minimum} and {field.maximum} {field.unit}.")
            chosen[key] = raw
        merged = {**defaults(), **chosen}
        if merged[CODEX_JOB_TIMEOUT] > merged[AI_WRITER_BUDGET] - CODEX_HEADROOM_SECONDS:
            raise PlatformValidationError(
                f"CLI runner job time ({merged[CODEX_JOB_TIMEOUT]} s) must be at least {CODEX_HEADROOM_SECONDS} seconds below "
                f"the AI writer step time ({merged[AI_WRITER_BUDGET]} s). Raise the AI writer step time first.")
        db.execute("INSERT INTO runtime_limits VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                   "limits_json=excluded.limits_json, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                   (json.dumps(chosen, sort_keys=True), time.time(), str(actor)[:200]))
        db.commit()
    return overview()


MAX_EXECUTION_SECONDS = max(field.maximum for field in FIELDS if field.unit == "seconds")
