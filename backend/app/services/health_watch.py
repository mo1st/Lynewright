"""Health watch: tell a person once when something stops working, and once when it works again.

A registry of small checks runs on a timer inside the API process. Each check only reads and
returns findings; this module keeps their state, decides what is worth a message and sends it
through the notification gateway. ``health_checks`` holds the built-in checks, and a plugin can
add its own with ``register_health_check``.

What a person can rely on:

- one message when something goes wrong and one when it works again, never a repeat in between;
- everything found in one pass goes into one message, and the problems that already existed when
  the watch started for the first time are one summary;
- a problem counts only after it was seen ``confirm_after`` times in a row, so a restart or a
  short gap stays silent;
- a message that could not be delivered is tried again later, it is never marked as told;
- a check that fails says "could not be checked" in the status, sends nothing and stops no other.

Settings live under one platform setting and are changed by an administrator only. Nothing here
starts, stops or repairs anything, and nothing here asks an AI.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.services.platform_services import (
    PlatformNotFoundError, PlatformStore, PlatformValidationError, SettingsService,
)
from app.services.tenant_schema import DEFAULT_TENANT_ID

SETTING_KEY = "platform.health_watch"
LOOP_NAME = "health_watch"
PROBLEM_EVENT, SOLVED_EVENT = "health_problem", "health_recovered"

OK, WARNING, BAD, UNKNOWN, INFO = "ok", "warning", "bad", "unknown", "info"
_RANK = {"": 0, WARNING: 1, BAD: 2}
_WORST = (BAD, WARNING, UNKNOWN, INFO, OK)
# Results of the notification gateway after which there is nothing left to send.
_HANDLED = frozenset({"sent", "silent", "queued", "queued_digest", "duplicate"})

MAX_FINDINGS = 200
QUERY_SECONDS = 5.0            # one check's database reads are stopped after this long
RETRY_SECONDS = 3600.0         # a slow check that got no answer asks again after this, not a day later
_EARLY_FLOOR_SECONDS = 900.0
_SEND_RETRY_MAX_SECONDS = 3600.0
_SAMPLE_EVERY_SECONDS = 6 * 3600.0
_SAMPLE_KEEP_SECONDS = 60 * 86400.0
_MESSAGE_CHARS = 3400          # the gateway cuts at 4000 including the title
_CHECK_ID = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ---- what a check is


@dataclass(frozen=True)
class Threshold:
    """One number a check compares with. It is shown and changed in the dashboard."""
    key: str
    default: int
    minimum: int
    maximum: int
    unit: str
    label: str
    description: str = ""


@dataclass(frozen=True)
class Finding:
    """What a check says about one thing. All text is read by a person: plain words, no ids."""
    target: str
    status: str
    name: str                       # what it is about, e.g. "Disk space"
    summary: str                    # what is wrong, or how it is
    meaning: str = ""
    action: str = ""
    critical: bool = False          # goes out during quiet hours too
    quiet_recovery: bool = False    # its end is not worth a message
    already_told: bool = False      # another message has said this
    retry_soon: bool = False        # an "unknown" that is worth asking again before the normal time
    project_id: str = ""
    refs: dict[str, str] = field(default_factory=dict)   # ids for the dashboard and assistants
    since: float | None = None


@dataclass(frozen=True)
class HealthCheck:
    id: str
    title: str
    run: Callable[["HealthContext"], Sequence[Finding]]
    # 0 = every pass. A callable reads it from the thresholds.
    every_seconds: float | Callable[["HealthContext"], float] = 0
    # "platform": about the server itself, watched for the main workspace only.
    scope: str = "tenant"
    # A fact (a failed start) counts at once; an observation (no sign of life) is confirmed first.
    certain: bool = False
    # False: listed in the status, never a message.
    alerts: bool = True
    thresholds: tuple[Threshold, ...] = ()
    # Asked between two runs of a slow check: is there a reason to look now? Gets the last run's time.
    early: Callable[["HealthContext", float], bool] | None = None


_registry: dict[str, HealthCheck] = {}


def register_health_check(check: HealthCheck) -> Callable[[], bool]:
    """Add or replace a check; returns a function that takes it out again."""
    if not _CHECK_ID.fullmatch(check.id) or not callable(check.run) or check.scope not in {"tenant", "platform"}:
        raise ValueError("A health check needs a simple id, a scope and a function to run.")
    previous = _registry.get(check.id)
    _registry[check.id] = check

    def unregister() -> bool:
        if _registry.get(check.id) is not check:
            return False
        if previous is None:
            _registry.pop(check.id, None)
        else:
            _registry[check.id] = previous
        return True

    return unregister


def registered_checks() -> tuple[HealthCheck, ...]:
    from app.services import health_checks  # noqa: F401 - registers the built-in checks once

    return tuple(_registry.values())


def _thresholds() -> dict[str, Threshold]:
    return {item.key: item for check in registered_checks() for item in check.thresholds}


def _now() -> float:
    return time.time()


# ---- settings


@dataclass(frozen=True)
class _Number:
    default: int
    minimum: int
    maximum: int
    unit: str
    label: str
    description: str


_NUMBERS: dict[str, _Number] = {
    "interval_seconds": _Number(60, 30, 3600, "seconds", "Time between two looks", "How often everything is checked."),
    "confirm_after": _Number(2, 1, 10, "times", "Look again before telling",
                             "A problem counts only after it was seen this many times in a row."),
    "start_delay_seconds": _Number(120, 0, 3600, "seconds", "Wait after a restart",
                                   "Everything needs a moment to report again after a restart or an update."),
    "repeat_after_minutes": _Number(30, 0, 1440, "minutes", "Pause before the same problem is told again",
                                    "For something that breaks, recovers and breaks again."),
}


def _defaults() -> dict[str, Any]:
    return {
        "enabled": True, **{key: item.default for key, item in _NUMBERS.items()},
        # Quiet hours are off until both times are set.
        "quiet_from": "", "quiet_to": "", "timezone": "UTC",
        # Empty: the project of the chat that was used last.
        "project_id": "", "muted": [], "thresholds": {},
    }


def _whole(value: Any, minimum: int, maximum: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= maximum


def _stored(store: PlatformStore) -> dict[str, Any]:
    try:
        value = SettingsService(store).get(SETTING_KEY).get("value")
    except PlatformNotFoundError:
        return {}
    return value if isinstance(value, dict) else {}


def _clean_muted(value: Any, now: float) -> list[dict[str, Any]]:
    kept = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("check_id"), str):
            continue
        until = item.get("until")
        until = float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else None
        if until is None or until > now:
            kept.append({"check_id": item["check_id"], "target": str(item.get("target") or ""), "until": until})
    return kept


def load_settings(store: PlatformStore | None = None, *, now: float | None = None) -> dict[str, Any]:
    """The settings in force. A stored value that is no longer valid falls back to its default."""
    values, stored = _defaults(), _stored(store or PlatformStore())
    if isinstance(stored.get("enabled"), bool):
        values["enabled"] = stored["enabled"]
    for key, item in _NUMBERS.items():
        if _whole(stored.get(key), item.minimum, item.maximum):
            values[key] = stored[key]
    if all(isinstance(stored.get(key), str) and _CLOCK.fullmatch(stored[key]) for key in ("quiet_from", "quiet_to")):
        values["quiet_from"], values["quiet_to"] = stored["quiet_from"], stored["quiet_to"]
    if isinstance(stored.get("timezone"), str) and _zone(stored["timezone"]) is not None:
        values["timezone"] = stored["timezone"]
    if isinstance(stored.get("project_id"), str):
        values["project_id"] = stored["project_id"]
    values["muted"] = _clean_muted(stored.get("muted"), _now() if now is None else now)
    chosen = stored.get("thresholds") if isinstance(stored.get("thresholds"), dict) else {}
    values["thresholds"] = {
        key: chosen[key] if _whole(chosen.get(key), item.minimum, item.maximum) else item.default
        for key, item in _thresholds().items()
    }
    return values


def _zone(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _save(store: PlatformStore, changes: dict[str, Any], *, actor: str, what: str) -> None:
    stored = {**_stored(store), **changes}
    SettingsService(store).set({"key": SETTING_KEY, "value": {k: v for k, v in stored.items() if v is not None}})
    from app.services.application_logging import log_event

    log_event(level="info", category="settings", source=LOOP_NAME, message=what,
              details={"actor": actor[:200], "changed": sorted(changes)})


def _chosen_thresholds(store: PlatformStore, values: Any) -> dict[str, int]:
    if not isinstance(values, dict):
        raise PlatformValidationError("thresholds must be an object.")
    known, stored = _thresholds(), _stored(store).get("thresholds")
    chosen = dict(stored) if isinstance(stored, dict) else {}
    for key, value in values.items():
        item = known.get(key)
        if item is None:
            raise PlatformValidationError(f"Unknown setting: {key}")
        if value is None:
            chosen.pop(key, None)
        elif not _whole(value, item.minimum, item.maximum):
            raise PlatformValidationError(
                f"{item.label} must be a whole number from {item.minimum} to {item.maximum} {item.unit}.")
        else:
            chosen[key] = value
    return chosen


def save_settings(values: Any, *, actor: str, store: PlatformStore | None = None) -> dict[str, Any]:
    """Change only what is given; null puts one value back to its default."""
    store = store or PlatformStore()
    if not isinstance(values, dict) or not values:
        raise PlatformValidationError("Give at least one setting to change.")
    unknown = sorted(set(values) - (set(_defaults()) - {"muted"}))
    if unknown:
        raise PlatformValidationError("Unknown setting: " + ", ".join(unknown))
    changes: dict[str, Any] = {}
    for key, value in values.items():
        if value is None:
            changes[key] = None
        elif key == "thresholds":
            changes[key] = _chosen_thresholds(store, value)
        elif key == "enabled":
            if not isinstance(value, bool):
                raise PlatformValidationError("enabled must be true or false.")
            changes[key] = value
        elif key in _NUMBERS:
            item = _NUMBERS[key]
            if not _whole(value, item.minimum, item.maximum):
                raise PlatformValidationError(
                    f"{item.label} must be a whole number from {item.minimum} to {item.maximum} {item.unit}.")
            changes[key] = value
        elif key in {"quiet_from", "quiet_to"}:
            if not isinstance(value, str) or (value and not _CLOCK.fullmatch(value)):
                raise PlatformValidationError("Quiet hours must be times like 22:00.")
            changes[key] = value
        elif key == "timezone":
            if not isinstance(value, str) or _zone(value) is None:
                raise PlatformValidationError("Unknown time zone. Use a name like America/New_York or UTC.")
            changes[key] = value
        else:
            if not isinstance(value, str) or (value and not _active_project(store, value)):
                raise PlatformValidationError("That project was not found.")
            changes[key] = value
    merged = {**_stored(store), **changes}
    if bool(merged.get("quiet_from")) != bool(merged.get("quiet_to")):
        raise PlatformValidationError("Set both quiet times, or leave both empty to turn quiet hours off.")
    _save(store, changes, actor=actor, what="The health watch settings were changed.")
    return settings_view(store)


def settings_view(store: PlatformStore | None = None) -> dict[str, Any]:
    """Everything a settings page needs to draw itself: values, limits, labels and the checks."""
    store = store or PlatformStore()
    values = load_settings(store)
    return {
        **{key: values[key] for key in values if key != "thresholds"},
        "numbers": [{"key": key, "label": item.label, "description": item.description, "unit": item.unit,
                     "minimum": item.minimum, "maximum": item.maximum, "default": item.default, "value": values[key]}
                    for key, item in _NUMBERS.items()],
        "checks": [{
            "check_id": check.id, "title": check.title, "alerts": check.alerts,
            "thresholds": [{"key": item.key, "label": item.label, "description": item.description, "unit": item.unit,
                            "minimum": item.minimum, "maximum": item.maximum, "default": item.default,
                            "value": values["thresholds"][item.key]} for item in check.thresholds],
        } for check in registered_checks()],
    }


def _is_muted(muted: list[dict[str, Any]], check_id: str, target: str) -> bool:
    return any(item["check_id"] == check_id and item["target"] in {"", target} for item in muted)


def mute(check_id: str, target: str = "", *, hours: int | None = None, actor: str,
         store: PlatformStore | None = None) -> list[dict[str, Any]]:
    """No messages about this check, or about one thing it watches, for some hours or until unmuted."""
    store, now = store or PlatformStore(), _now()
    if check_id not in {check.id for check in registered_checks()}:
        raise PlatformNotFoundError("That check does not exist.")
    if len(target) > 200:
        raise PlatformValidationError("The target is too long.")
    if hours is not None and not _whole(hours, 1, 8760):
        raise PlatformValidationError("Mute for 1 to 8760 hours, or leave the time out.")
    muted = [item for item in _clean_muted(_stored(store).get("muted"), now)
             if (item["check_id"], item["target"]) != (check_id, target)]
    muted.append({"check_id": check_id, "target": target, "until": None if hours is None else now + hours * 3600})
    if len(muted) > 500:
        raise PlatformValidationError("Too many muted items. Unmute some first.")
    _save(store, {"muted": muted}, actor=actor, what="A health check was muted.")
    return muted


def unmute(check_id: str, target: str = "", *, actor: str, store: PlatformStore | None = None) -> list[dict[str, Any]]:
    store = store or PlatformStore()
    before = _clean_muted(_stored(store).get("muted"), _now())
    muted = [item for item in before if (item["check_id"], item["target"]) != (check_id, target)]
    if muted != before:
        _save(store, {"muted": muted}, actor=actor, what="A health check was unmuted.")
    return muted


def _active_project(store: PlatformStore, project_id: str, tenant_id: str = "") -> bool:
    with store.connection() as db:
        row = db.execute("SELECT tenant_id FROM tenant_projects WHERE project_id=? AND status='active'",
                         (project_id,)).fetchone()
    return row is not None and (not tenant_id or str(row["tenant_id"]) == tenant_id)


# ---- what a check may use


class HealthContext:
    """Read access for one check: a database handle that cannot write and stops by itself."""

    def __init__(self, *, tenant_id: str, now: float, settings: dict[str, Any], store: PlatformStore) -> None:
        self.tenant_id, self.now, self.settings, self.store = tenant_id, now, settings, store
        self.cache: dict[str, Any] = {}        # shared by the checks of one pass
        self.new_samples: list[tuple[str, float, float]] = []

    def limit(self, key: str) -> int:
        return int(self.settings["thresholds"][key])

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self.store.connection() as db:
            deadline = time.monotonic() + QUERY_SECONDS
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20_000)
            try:
                yield db
            finally:
                db.set_progress_handler(None, 0)
                db.execute("PRAGMA query_only=OFF")

    def when(self, epoch: float) -> str:
        """A moment as a person writes it, in the time zone of the settings."""
        moment = datetime.fromtimestamp(epoch, tz=_zone(self.settings["timezone"]) or timezone.utc)
        return f"{moment.day} {moment:%b}, {moment:%H:%M} {moment.tzname() or ''}".strip()

    def sample(self, metric: str, value: float) -> None:
        """Remember a number for a trend (at most once in six hours, kept for two months)."""
        self.new_samples.append((metric, self.now, float(value)))

    def oldest_sample(self, metric: str, since: float) -> tuple[float, float] | None:
        with self.read() as db:
            if not has_table(db, "health_watch_samples"):
                return None
            row = db.execute("SELECT sampled_at,value FROM health_watch_samples WHERE metric=? AND sampled_at>=? "
                             "ORDER BY sampled_at LIMIT 1", (metric, since)).fetchone()
        return (float(row[0]), float(row[1])) if row else None


def has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


# ---- state

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS health_watch_state (
    tenant_id TEXT NOT NULL, check_id TEXT NOT NULL, target TEXT NOT NULL,
    status TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
    meaning TEXT NOT NULL DEFAULT '', action TEXT NOT NULL DEFAULT '',
    critical INTEGER NOT NULL DEFAULT 0, quiet_recovery INTEGER NOT NULL DEFAULT 0,
    project_id TEXT NOT NULL DEFAULT '', refs_json TEXT NOT NULL DEFAULT '{}',
    bad_since REAL, bad_count INTEGER NOT NULL DEFAULT 0, ok_count INTEGER NOT NULL DEFAULT 0,
    notified_status TEXT NOT NULL DEFAULT '', notified_at REAL,
    PRIMARY KEY (tenant_id, check_id, target)
);
CREATE TABLE IF NOT EXISTS health_watch_checks (
    tenant_id TEXT NOT NULL, check_id TEXT NOT NULL, checked_at REAL NOT NULL,
    error TEXT NOT NULL DEFAULT '', seconds REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, check_id)
);
CREATE TABLE IF NOT EXISTS health_watch_meta (
    tenant_id TEXT PRIMARY KEY, value_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS health_watch_samples (
    metric TEXT NOT NULL, sampled_at REAL NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (metric, sampled_at)
);
CREATE TABLE IF NOT EXISTS health_watch_lease (
    id INTEGER PRIMARY KEY CHECK(id=1), holder TEXT NOT NULL, until REAL NOT NULL
);
"""
_STATE_COLUMNS = (
    "tenant_id", "check_id", "target", "status", "name", "summary", "meaning", "action", "critical",
    "quiet_recovery", "project_id", "refs_json", "bad_since", "bad_count", "ok_count", "notified_status", "notified_at",
)


def ensure_schema(db: sqlite3.Connection) -> None:
    """New tables only: an older release ignores them and still opens the database."""
    if not has_table(db, "health_watch_lease"):
        db.executescript(_SCHEMA_SQL)


def _meta(db: sqlite3.Connection, tenant_id: str) -> dict[str, Any]:
    row = db.execute("SELECT value_json FROM health_watch_meta WHERE tenant_id=?", (tenant_id,)).fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def _write_meta(db: sqlite3.Connection, tenant_id: str, meta: dict[str, Any]) -> None:
    db.execute("INSERT INTO health_watch_meta VALUES(?,?) ON CONFLICT(tenant_id) DO UPDATE SET value_json=excluded.value_json",
               (tenant_id, json.dumps(meta, sort_keys=True)))


def _write_state(db: sqlite3.Connection, row: dict[str, Any]) -> None:
    db.execute(
        f"INSERT OR REPLACE INTO health_watch_state({','.join(_STATE_COLUMNS)}) VALUES({','.join('?' * len(_STATE_COLUMNS))})",
        tuple(row[name] for name in _STATE_COLUMNS))


def _text(value: Any, limit: int) -> str:
    """One paragraph of safe text: no secrets, no line breaks, cut with a visible mark."""
    from app.services.vps_access.redaction import redact_text

    text = " ".join(redact_text(str(value or ""))[0].split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _next_state(old: dict[str, Any] | None, found: Finding, *, tenant_id: str, check_id: str, now: float) -> dict[str, Any]:
    """The stored row after this finding; the counters decide later whether anyone is told."""
    row = dict(old) if old else {
        "tenant_id": tenant_id, "check_id": check_id, "target": found.target, "bad_since": None,
        "bad_count": 0, "ok_count": 0, "notified_status": "", "notified_at": None, "status": "",
    }
    if found.status == UNKNOWN and old and old["status"] in (WARNING, BAD):
        return row      # no answer is not good news: the problem stays as it was
    was_bad = row["status"] in (WARNING, BAD)
    row.update(
        status=found.status, name=_text(found.name, 120), summary=_text(found.summary, 500),
        meaning=_text(found.meaning, 400), action=_text(found.action, 400), critical=int(found.critical),
        quiet_recovery=int(found.quiet_recovery), project_id=str(found.project_id or ""),
        refs_json=json.dumps(found.refs, ensure_ascii=False, sort_keys=True),
    )
    if found.status in (WARNING, BAD):
        row["bad_count"] = min(int(row["bad_count"]) + 1, 100) if was_bad else 1
        row["bad_since"] = row["bad_since"] if was_bad and row["bad_since"] else (found.since or now)
        row["ok_count"] = 0
        if found.already_told and _RANK[row["notified_status"]] < _RANK[found.status]:
            row["notified_status"], row["notified_at"] = found.status, now
    elif found.status != UNKNOWN:
        row["ok_count"] = int(row["ok_count"]) + 1 if row["notified_status"] else 1
        row["bad_count"], row["bad_since"] = 0, None
    return row


# ---- one pass


def _due(check: HealthCheck, ctx: HealthContext, last: Any) -> bool:
    if last is None:
        return True
    age = ctx.now - float(last["checked_at"])
    every = float(check.every_seconds(ctx) if callable(check.every_seconds) else check.every_seconds)
    if last["error"]:
        every = min(every, RETRY_SECONDS)
    if age < 0 or age >= every - 1:
        return True
    try:
        return (check.early is not None and age >= _EARLY_FLOOR_SECONDS
                and check.early(ctx, float(last["checked_at"])))
    except Exception:
        return False


def _run_check(check: HealthCheck, ctx: HealthContext, last: Any) -> tuple[list[Finding] | None, str, float]:
    began = time.monotonic()
    try:
        found = sorted(check.run(ctx), key=lambda item: _WORST.index(item.status))[:MAX_FINDINGS]     # raises for a wrong status
        error = UNKNOWN if any(item.status == UNKNOWN and item.retry_soon for item in found) else ""
        return found, error, time.monotonic() - began
    except Exception as exc:
        error = type(exc).__name__
        if last is None or str(last["error"]) != error:      # once per kind of failure, not every minute
            from app.services.application_logging import log_event

            log_event(level="warning", category=LOOP_NAME, source=check.id, message="A health check could not be done.",
                      exc=exc, tenant_id=ctx.tenant_id)
        return None, error, time.monotonic() - began


def _quiet_now(config: dict[str, Any], now: float) -> bool:
    start, end = config["quiet_from"], config["quiet_to"]
    if not start or not end or start == end:
        return False
    clock = datetime.fromtimestamp(now, tz=_zone(config["timezone"]) or timezone.utc).strftime("%H:%M")
    return start <= clock < end if start < end else clock >= start or clock < end


def _needed_count(check: HealthCheck, config: dict[str, Any]) -> int:
    return 1 if check.certain else int(config["confirm_after"])


def _check_tenant(tenant_id: str, *, now: float, config: dict[str, Any], store: PlatformStore,
                  send: Callable[..., bool]) -> dict[str, Any]:
    ctx = HealthContext(tenant_id=tenant_id, now=now, settings=config, store=store)
    checks = {check.id: check for check in registered_checks()
              if check.scope == "tenant" or tenant_id == DEFAULT_TENANT_ID}
    with store.connection() as db:
        ensure_schema(db)
        last_runs = {str(row["check_id"]): row for row in db.execute(
            "SELECT * FROM health_watch_checks WHERE tenant_id=?", (tenant_id,)).fetchall()}
        states = {(str(row["check_id"]), str(row["target"])): dict(row) for row in db.execute(
            "SELECT * FROM health_watch_state WHERE tenant_id=?", (tenant_id,)).fetchall()}
        meta = _meta(db, tenant_id)

    # Look first, write after: no write lock is held while a check runs.
    before = {key: dict(row) for key, row in states.items()}
    states = {key: row for key, row in states.items() if key[0] in checks}
    runs: list[tuple[str, str, float]] = []
    for check in checks.values():
        last = last_runs.get(check.id)
        if not _due(check, ctx, last):
            continue
        found, error, seconds = _run_check(check, ctx, last)
        runs.append((check.id, error, seconds))
        if found is None:
            continue
        seen = {item.target for item in found}
        for key in [key for key in states if key[0] == check.id and key[1] not in seen]:
            del states[key]     # switched off or removed: no longer watched, and not a recovery
        for item in found:
            states[check.id, item.target] = _next_state(
                states.get((check.id, item.target)), item, tenant_id=tenant_id, check_id=check.id, now=now)

    meta["passes"] = min(int(meta.get("passes") or 0) + 1, 1_000_000)
    meta["last_pass_at"] = now
    problems, solved = _pending(states, checks, config, now)
    with store.connection() as db, db:
        db.execute("BEGIN IMMEDIATE")
        for key in before.keys() - states.keys():
            db.execute("DELETE FROM health_watch_state WHERE tenant_id=? AND check_id=? AND target=?", (tenant_id, *key))
        for key, row in states.items():
            if before.get(key) != row:
                _write_state(db, row)
        for check_id, error, seconds in runs:
            db.execute("INSERT OR REPLACE INTO health_watch_checks VALUES(?,?,?,?,?)",
                       (tenant_id, check_id, now, error, round(seconds, 3)))
        db.executemany("DELETE FROM health_watch_checks WHERE tenant_id=? AND check_id=?",
                       [(tenant_id, check_id) for check_id in last_runs if check_id not in checks])
        for metric, at, value in ctx.new_samples:
            db.execute("""INSERT INTO health_watch_samples SELECT ?,?,? WHERE NOT EXISTS (
                          SELECT 1 FROM health_watch_samples WHERE metric=? AND sampled_at>?)""",
                       (metric, at, value, metric, at - _SAMPLE_EVERY_SECONDS))
            db.execute("DELETE FROM health_watch_samples WHERE metric=? AND sampled_at<?", (metric, at - _SAMPLE_KEEP_SECONDS))
        _write_meta(db, tenant_id, meta)

    sent = _tell(tenant_id, states, meta, problems, solved, now=now, config=config, store=store, send=send)
    return {"checked": len(runs), "problems": len(problems), "solved": len(solved), "messages": sent}


def _pending(states: dict[tuple[str, str], dict[str, Any]], checks: dict[str, HealthCheck],
             config: dict[str, Any], now: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rows nobody was told about yet, and rows whose end nobody was told about yet."""
    problems, solved = [], []
    pause = config["repeat_after_minutes"] * 60
    for (check_id, target), row in states.items():
        check = checks[check_id]
        needed, told = _needed_count(check, config), str(row["notified_status"])
        silent = not check.alerts or _is_muted(config["muted"], check_id, target)
        if row["status"] in (WARNING, BAD):
            recently = not told and row["notified_at"] is not None and now - float(row["notified_at"]) < pause
            if not silent and int(row["bad_count"]) >= needed and _RANK[row["status"]] > _RANK[told] and not recently:
                problems.append(row)
        elif told and row["status"] != UNKNOWN and int(row["ok_count"]) >= needed:
            if silent or row["quiet_recovery"]:
                row["notified_status"], row["notified_at"] = "", now
            else:
                solved.append(row)
    problems.sort(key=lambda row: (-_RANK[row["status"]], -row["critical"], row["check_id"], row["name"]))
    return problems, solved


def _tell(tenant_id: str, states: dict[tuple[str, str], dict[str, Any]], meta: dict[str, Any],
          problems: list[dict[str, Any]], solved: list[dict[str, Any]], *, now: float, config: dict[str, Any],
          store: PlatformStore, send: Callable[..., bool]) -> int:
    first = not meta.get("first_summary_at")
    if first and int(meta["passes"]) < config["confirm_after"]:
        return 0      # still finding out what was already wrong before the watch existed
    if first and not problems:
        meta["first_summary_at"] = now
        _remember(store, tenant_id, [], meta)
        return 0
    if _quiet_now(config, now):
        urgent = [row for row in problems if row["critical"]]
        problems, solved = (problems if first and urgent else urgent), []
    if not problems and not solved or now < float(meta.get("send_next_at") or 0):
        return 0
    project_id = _message_project(tenant_id, config, store)
    if not project_id:
        return 0      # no chat to write to yet: everything stays untold and goes out together once there is one
    sent, failed = 0, False
    for rows, event_class, told in ((problems, PROBLEM_EVENT, True), (solved, SOLVED_EVENT, False)):
        if not rows:
            continue
        title, body = _problem_message(rows, first=first) if told else _solved_message(rows)
        if not send(tenant_id=tenant_id, project_id=project_id, event_class=event_class, title=title, body=body):
            failed = True
            continue
        sent += 1
        for row in rows:
            row["notified_status"], row["notified_at"] = (row["status"] if told else ""), now
        if told:
            meta["first_summary_at"] = meta.get("first_summary_at") or now
        _remember(store, tenant_id, rows, meta)
    failures = int(meta.get("send_failures") or 0) + 1 if failed else 0
    if failures or meta.get("send_failures"):
        meta["send_failures"] = failures
        meta["send_next_at"] = now + min(60.0 * 2 ** min(failures - 1, 10), _SEND_RETRY_MAX_SECONDS) if failures else 0
        _remember(store, tenant_id, [], meta)
    return sent


def _remember(store: PlatformStore, tenant_id: str, rows: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    with store.connection() as db, db:
        db.execute("BEGIN IMMEDIATE")
        for row in rows:
            db.execute("UPDATE health_watch_state SET notified_status=?,notified_at=? WHERE tenant_id=? AND check_id=? AND target=?",
                       (row["notified_status"], row["notified_at"], tenant_id, row["check_id"], row["target"]))
        _write_meta(db, tenant_id, meta)


# ---- messages


def _message_project(tenant_id: str, config: dict[str, Any], store: PlatformStore) -> str:
    """Where messages go: the chosen project, one with its own route for them, or the chat used last."""
    if config["project_id"] and _active_project(store, config["project_id"], tenant_id):
        return config["project_id"]
    with store.connection() as db:
        rows = db.execute(
            # A project where the messages are switched off must not take them away from the others.
            "SELECT project_id FROM notification_routes WHERE tenant_id=? AND event_class=? AND enabled=1 "
            "AND intent<>'SILENT' ORDER BY project_id",
            (tenant_id, PROBLEM_EVENT)).fetchall() if has_table(db, "notification_routes") else []
        rows += db.execute(
            """SELECT c.project_id FROM interaction_conversations c JOIN interaction_connections k ON k.id=c.connection_id
               WHERE c.tenant_id=? AND c.state='active' AND c.external_chat_id<>'' AND k.enabled=1
               ORDER BY COALESCE(c.last_inbound_at,c.created_at) DESC LIMIT 50""",
            (tenant_id,)).fetchall() if has_table(db, "interaction_conversations") else []
    candidates = dict.fromkeys(str(row["project_id"]) for row in rows)
    return next((project for project in candidates if _active_project(store, project, tenant_id)), "")


def _send(**message: Any) -> bool:
    """True only when the gateway says that nothing is left to deliver."""
    from app.services.notification_gateway import send_notification

    try:
        result = asyncio.run(send_notification(**message))
    except Exception as exc:
        from app.services.application_logging import log_event

        log_event(level="warning", category=LOOP_NAME, source="messages", message="A health message could not be sent.",
                  exc=exc, tenant_id=str(message.get("tenant_id") or ""))
        return False
    return bool(result.get("duplicate")) or any(
        str(item.get("status") or "") in _HANDLED for item in result.get("results") or [])


def _sentence(text: str) -> str:
    text = text.strip()
    return text if not text or text[-1] in ".!?…" else text + "."


def _fit(blocks: list[str], separator: str) -> str:
    """As many whole blocks as fit, and how many more there are."""
    for count in range(len(blocks), 0, -1):
        left = len(blocks) - count
        text = separator.join(blocks[:count]) + (
            f"{separator}And {left} more. Ask your assistant for the health status to see all of them." if left else "")
        if len(text) <= _MESSAGE_CHARS:
            return text
    return blocks[0][:_MESSAGE_CHARS]


def _problem_message(rows: list[dict[str, Any]], *, first: bool) -> tuple[str, str]:
    def block(row: dict[str, Any], number: str) -> str:
        lines = [number + _sentence(row["summary"])]
        if row["meaning"]:
            lines.append(_sentence(row["meaning"]))
        if row["action"]:
            lines.append("What to do: " + _sentence(row["action"]))
        return "\n".join(lines)

    if len(rows) == 1:
        title, blocks = f"Needs your attention: {rows[0]['name']}", [block(rows[0], "")]
    else:
        title = f"{len(rows)} things need your attention"
        blocks = [block(row, f"{index}. ") for index, row in enumerate(rows, 1)]
    if first:
        blocks[0] = ("Lynewright now watches itself and writes to you when something stops working. "
                     "This is what it found on its first look.\n\n" + blocks[0])
    return title, _fit(blocks, "\n\n")


def _solved_message(rows: list[dict[str, Any]]) -> tuple[str, str]:
    if len(rows) == 1:
        return f"Solved: {rows[0]['name']}", _sentence(rows[0]["summary"])
    return f"{len(rows)} problems are solved", _fit(
        [f"- {row['name']}: {_sentence(row['summary'])}" for row in rows], "\n")


# ---- the loop


def _take_lease(store: PlatformStore, holder: str, *, now: float, seconds: float) -> bool:
    """One process does the watching, also when several run against the same database."""
    with store.connection() as db:
        ensure_schema(db)
        with db:
            return db.execute(
                """INSERT INTO health_watch_lease(id,holder,until) VALUES(1,?,?)
                   ON CONFLICT(id) DO UPDATE SET holder=excluded.holder,until=excluded.until
                   WHERE health_watch_lease.holder=excluded.holder OR health_watch_lease.until<=?""",
                (holder, now + seconds, now)).rowcount == 1


def _give_lease_back(store: PlatformStore, holder: str) -> None:
    try:
        with store.connection() as db, db:
            db.execute("UPDATE health_watch_lease SET until=0 WHERE holder=?", (holder,))
    except Exception:
        pass


def run_health_pass(*, now: float | None = None, store: PlatformStore | None = None,
                    send: Callable[..., bool] | None = None, holder: str = "") -> dict[str, Any]:
    """Look at everything that is due once, for every workspace, and tell what is new."""
    from app.services.application_logging import log_event
    from app.services.tenant_enumerator import list_active_tenant_ids

    store, now = store or PlatformStore(), _now() if now is None else float(now)
    config = load_settings(store, now=now)
    result: dict[str, Any] = {"interval_seconds": config["interval_seconds"], "workspaces": {}}
    if not config["enabled"] or (holder and not _take_lease(
            store, holder, now=now, seconds=config["interval_seconds"] * 2 + 120)):
        return result
    for tenant_id in list_active_tenant_ids():
        try:
            result["workspaces"][tenant_id] = _check_tenant(tenant_id, now=now, config=config, store=store, send=send or _send)
        except Exception as exc:      # one workspace never stops the others
            log_event(level="error", category=LOOP_NAME, source="pass", message="A health watch pass failed.",
                      exc=exc, tenant_id=tenant_id)
    return result


async def run_health_watch() -> None:
    """Background loop of the API process. The work runs in a thread; a failed pass is tried again."""
    from app.services.application_logging import clear_loop_failures, log_loop_failure
    from app.workers.loop_supervision import record_loop_beat

    holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    interval = float(_NUMBERS["interval_seconds"].default)
    try:
        config = await asyncio.to_thread(load_settings)
        delay = float(config["start_delay_seconds"])
        record_loop_beat(LOOP_NAME, interval_seconds=max(interval, delay))
        await asyncio.sleep(delay)
        while True:
            try:
                interval = float((await asyncio.to_thread(run_health_pass, holder=holder))["interval_seconds"])
                record_loop_beat(LOOP_NAME, interval_seconds=interval)
                clear_loop_failures(category=LOOP_NAME, source=LOOP_NAME)
            except Exception as exc:
                log_loop_failure(category=LOOP_NAME, source=LOOP_NAME, message="The health watch could not look.",
                                 exc=exc, tick_seconds=interval)
            await asyncio.sleep(interval)
    finally:
        _give_lease_back(PlatformStore(), holder)


# ---- what a person or an assistant reads


def _iso(epoch: Any) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds")


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def health_status(tenant_id: str, *, project_ids: Sequence[str] | None = None, verbose: bool = False,
                  store: PlatformStore | None = None, now: float | None = None) -> dict[str, Any]:
    """The answer to "is everything all right?", from the stored state. Reads only.

    ``project_ids`` limits it to what belongs to those projects or to no project at all.
    """
    store, now = store or PlatformStore(), _now() if now is None else float(now)
    config = load_settings(store, now=now)
    rows: list[dict[str, Any]] = []
    runs: dict[str, Any] = {}
    meta: dict[str, Any] = {}
    with store.connection() as db:
        if has_table(db, "health_watch_lease"):
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM health_watch_state WHERE tenant_id=? ORDER BY check_id,name,target", (tenant_id,)).fetchall()]
            runs = {str(row["check_id"]): row for row in db.execute(
                "SELECT * FROM health_watch_checks WHERE tenant_id=?", (tenant_id,)).fetchall()}
            meta = _meta(db, tenant_id)
    if project_ids is not None:
        rows = [row for row in rows if not row["project_id"] or row["project_id"] in set(project_ids)]
    checks = [check for check in registered_checks() if check.scope == "tenant" or tenant_id == DEFAULT_TENANT_ID]
    by_id = {check.id: check for check in checks}

    def level(row: dict[str, Any]) -> str:
        """A problem seen only once is not one yet: it is looked at again first."""
        check = by_id.get(row["check_id"])
        waiting = row["status"] in (WARNING, BAD) and check is not None and int(row["bad_count"]) < _needed_count(check, config)
        return UNKNOWN if waiting else row["status"]

    def item(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "check_id": row["check_id"], "target": row["target"], "name": row["name"], "status": level(row),
            "summary": row["summary"], "meaning": row["meaning"], "action": row["action"],
            "since": _iso(row["bad_since"]), "muted": _is_muted(config["muted"], row["check_id"], row["target"]),
            "refs": json.loads(row["refs_json"] or "{}"),
        }

    def counts(row: dict[str, Any]) -> bool:
        check = by_id.get(row["check_id"])
        return check is not None and check.alerts and level(row) in (WARNING, BAD)

    problems = sorted((item(row) for row in rows if counts(row)), key=lambda one: -_RANK[one["status"]])
    needs_you = [one for one in problems if not one["muted"]]
    notes = [item(row) for row in rows if row["check_id"] in by_id and row["status"] == INFO]
    last_pass = meta.get("last_pass_at")
    late = last_pass is None or now - float(last_pass) > max(300.0, config["interval_seconds"] * 5.0)
    watching = bool(config["enabled"]) and not late
    overview = []
    for check in checks:
        run, own = runs.get(check.id), [row for row in rows if row["check_id"] == check.id]
        if run is None:
            status, summary = UNKNOWN, "Not checked yet."
        elif run["error"] and not own:
            status, summary = UNKNOWN, "This could not be checked."
        else:
            levels = [level(row) for row in own]
            status = next((one for one in _WORST if one in levels), OK)
            wrong = sum(one in (WARNING, BAD) for one in levels)
            summary = (own[0]["summary"] if len(own) == 1 else "Nothing to report." if not own
                       else f"{wrong} of {len(own)} need attention." if wrong else f"{len(own)} listed." if status == INFO
                       else f"{len(own)} checked.")
        overview.append({
            "check_id": check.id, "title": check.title, "status": status, "summary": summary,
            "checked_at": _iso(run["checked_at"]) if run else None, "alerts": check.alerts,
            "muted": _is_muted(config["muted"], check.id, ""),
            **({"items": [item(row) for row in own]} if verbose else {}),
        })
    if not config["enabled"]:
        headline = "The health watch is switched off."
    elif last_pass is None:
        headline = "The health watch has not looked yet."
    elif late:
        headline = f"The health watch has not looked since {_iso(last_pass)}, so this may be out of date."
    elif needs_you:
        headline = _count(len(needs_you), "thing needs", "things need") + " attention: " + ", ".join(
            one["name"] for one in needs_you[:5]) + (f" and {len(needs_you) - 5} more" if len(needs_you) > 5 else "") + "."
    else:
        headline = "Everything that is watched looks fine."
    return {
        "ok": watching and not needs_you, "watching": watching, "summary": headline, "checked_at": _iso(last_pass),
        "needs_you": needs_you, "muted": [one for one in problems if one["muted"]], "notes": notes, "checks": overview,
    }


def health_line(tenant_id: str, project_ids: Sequence[str] | None = None, *, store: PlatformStore | None = None) -> str:
    """One sentence for the start of a conversation. Never raises: it is an extra, not the answer."""
    try:
        state = health_status(tenant_id, project_ids=project_ids, store=store)
    except Exception:
        return "The health status could not be read."
    return state["summary"] + (" Call health.status for what to do." if state["needs_you"] else "")


__all__ = [
    "BAD", "INFO", "OK", "UNKNOWN", "WARNING", "Finding", "HealthCheck", "HealthContext", "Threshold", "columns",
    "has_table", "health_line", "health_status", "load_settings", "mute", "register_health_check",
    "registered_checks", "run_health_pass", "run_health_watch", "save_settings", "settings_view", "unmute",
]
