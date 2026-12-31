"""Operator automation: scheduled, event, and condition triggers.

This module owns triggers and schedules only. The flow is always:

    trigger -> reserve durable firing -> persist operator objective request
            -> (future integration) Operator wakes -> works -> persists -> sleeps

No LLM is needed to stay alive: every decision here is deterministic SQLite +
pure functions. Reuses the existing platform store/event patterns rather than
introducing a second scheduler engine — one small asyncio tick loop joins the
other background schedulers in ``main.py``.

Firing dedupe contract: a firing row with UNIQUE(tenant_id, automation_id,
trigger_identity) is reserved *before* any side effect. Scheduler restarts,
event redelivery, and multi-process ticks therefore cannot duplicate an
objective request. Schedule identities are the due epoch; event identities are
the platform event id; condition identities are the rising-edge timestamp.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from app.services.operator_conditions import (
    compare_value,
    describe_clause,
    evaluate_conditions,
    unmet_clauses,
    register_default_resolvers,
    resolve_metrics,
    validate_condition_spec,
)
from app.services.operator_objectives import OperatorObjectiveService
from app.services.operator_schedule import (
    advance_due_at,
    describe_schedule,
    initial_due_at,
    parse_schedule,
)
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import (
    EventService,
    PlatformNotFoundError,
    PlatformStore,
    PlatformValidationError,
)
from app.services.tenant_schema import DEFAULT_TENANT_ID


TRIGGER_TYPES: tuple[str, ...] = ("schedule", "event", "condition")
FIRING_DISPATCHED = "dispatched"
FIRING_SUPPRESSED_COOLDOWN = "suppressed_cooldown"
FIRING_SKIPPED_MISSED = "skipped_missed"
FIRING_FAILED = "failed"
FIRING_SKIPPED_BUSY = "skipped_busy"
# A scheduled line run waits while another line run is working, so two lines never compete for the server. It waits up
# to BUSY_MAX_WAIT_SECONDS past its due time; a run that has not changed for BUSY_STALE_SECONDS no longer blocks.
BUSY_MAX_WAIT_SECONDS = 4 * 3600
BUSY_STALE_SECONDS = 3 * 3600
BUSY_START_GRACE_SECONDS = 10 * 60
MAX_COOLDOWN_SECONDS = 7 * 24 * 3600
_MAX_PATTERNS = 8
_MAX_TEMPLATE_CHARS = 8_000
_MAX_CATCHUP_WINDOWS = 50
# The saved action/decider payload is bounded by the editable limit in Settings > Limits
# (runtime_limits.AUTOMATION_PAYLOAD_BYTES); the payload after placeholders are filled in keeps this fixed bound.
_MAX_RESOLVED_PAYLOAD_BYTES = 64 * 1024
FIRING_SUPPRESSED_CHAIN = "suppressed_chain_depth"
# An event wants to start a line while another line run is working: the firing
# is kept and started later, the same rule scheduled lines follow.
FIRING_WAITING_BUSY = "waiting_busy"
# The automation's guard conditions did not hold when the trigger arrived.
FIRING_SKIPPED_GUARD = "skipped_guard"
# A decider line is running; its result decides whether the action starts.
FIRING_DECIDING = "deciding"
FIRING_DECLINED = "declined_by_decider"
DEFAULT_DECIDE_TIMEOUT_SECONDS = 15 * 60
MAX_DECIDE_TIMEOUT_SECONDS = 24 * 3600
_DECIDE_PATH = re.compile(r"^(status|vars(\.[A-Za-z0-9_-]{1,64}){1,6}|stages\.[A-Za-z0-9_-]{1,64}\.(status|output(\.[A-Za-z0-9_-]{1,64}){1,6}))$")
_DECIDER_OK = ("done",)
_DECIDER_STOPPED = ("failed", "rejected", "cancelled", "canceled", "done_with_errors")
# How many automation-started line runs may follow one another (line A's event
# starts line B, whose event starts line C ...) before a trigger refuses.
DEFAULT_MAX_CHAIN_DEPTH = 3
MAX_CHAIN_DEPTH_LIMIT = 10
WHERE_OPERATORS: tuple[str, ...] = ("eq", "neq", "gt", "gte", "lt", "lte", "in")
_MAX_WHERE_CLAUSES = 8
_WHERE_PATH = re.compile(r"^(type|project_id|payload(\.[A-Za-z0-9_-]{1,64}){1,6})$")
# Same {{ path }} syntax production lines use, limited to the namespaces an
# automation owns; any other {{...}} text in a payload is passed on untouched.
# {{history.<path>}} = the values at <path> (e.g. stages.<stage id>.output.<field>) in the
# action line's earlier runs that ended "done", newest first, without repeats: a line can
# remember what it already made (items, topics) without anyone editing the rule.
# {{history_all.<path>}} = the same over every run of the line whatever its status, for what
# a person decided inside a run that need not finish (an option dropped from a choice).
_ACTION_REF = re.compile(r"\{\{\s*((?:event|automation|decision|history|history_all)\.[A-Za-z0-9_.-]+\??)\s*\}\}")
_HISTORY_PREFIXES = ("history.", "history_all.")
HISTORY_MAX_RUNS = 100
_EVENT_CURSOR_KEY = "event_cursor"
_EVENT_BATCH = 500
_MAX_DRAIN_BATCHES = 10
# Starts that did not happen although the rule was meant to start. A rule that decided by itself not to
# start (cooldown, conditions, its check said no) did what it was told, so those are only recorded.
TOLD_STATUSES = frozenset({FIRING_FAILED, FIRING_SKIPPED_BUSY, FIRING_SKIPPED_MISSED, FIRING_SUPPRESSED_CHAIN})
MAX_REASON_CHARS = 500
RULE_ERROR_NOTICE_DELAY_SECONDS = 5 * 60
RULE_ERROR_SUFFIX = ":rule-error"  # not ":error", which is the failure of a start that did happen
_SCHEDULE_IDENTITY = re.compile(r"^schedule:(\d+)")
_LINE_IN_REASON = re.compile(r"line run \S+ \(([^)]+)\) is ")
DeliveryHook = Callable[..., None]
_delivery_hook: DeliveryHook | None = None


def _log_automation_failure(automation: dict[str, Any], exc: BaseException, *, tenant_id: str) -> None:
    """A rule that raised must leave a trace; logging itself never breaks the tick."""
    try:
        from app.services.application_logging import log_event

        log_event(
            level="error", category="operator_automation", source="operator_automation_scheduler",
            message="An automation rule failed while it was being processed.",
            details={"automation_id": str(automation.get("id") or ""), "automation_name": str(automation.get("name") or "")},
            exc=exc, tenant_id=tenant_id, project_id=str(automation.get("project_id") or "") or None,
        )
    except Exception:
        pass


def _log_automation_recovery(automation: dict[str, Any], identity: str, *, tenant_id: str) -> None:
    try:
        from app.services.application_logging import log_event

        log_event(
            level="warning", category="operator_automation", source="operator_automation_scheduler",
            message="Recovered a scheduled start that was interrupted before it began.",
            details={"automation_id": str(automation.get("id") or ""), "trigger_identity": identity},
            tenant_id=tenant_id, project_id=str(automation.get("project_id") or "") or None,
        )
    except Exception:
        pass


def register_delivery_hook(hook: DeliveryHook) -> Callable[[], bool]:
    """Register another delivery for rule failures. It replaces the linked chat."""
    global _delivery_hook
    if not callable(hook):
        raise TypeError("Delivery hook must be callable.")
    previous = _delivery_hook
    _delivery_hook = hook

    def unregister() -> bool:
        global _delivery_hook
        if _delivery_hook is not hook:
            return False
        _delivery_hook = previous
        return True

    return unregister


class _RenderValues(dict):
    """format_map helper: unknown placeholders stay literal instead of raising."""

    def __missing__(self, key: str) -> str:  # pragma: no cover - trivial
        return "{" + key + "}"


class OperatorAutomationService:
    """CRUD + trigger evaluation for operator automations."""

    def __init__(
        self,
        store: PlatformStore | None = None,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
        objectives: OperatorObjectiveService | None = None,
        events: EventService | None = None,
        now: Callable[[], float] = time.time,
        metric_resolvers: dict[str, Callable[[dict[str, Any]], Any]] | None = None,
    ) -> None:
        self.store = store or PlatformStore()
        self.tenant_id = tenant_id
        self.now = now
        self.events = events or EventService(self.store, tenant_id=self.tenant_id)
        self.objectives = objectives or OperatorObjectiveService(
            self.store, tenant_id=self.tenant_id, events=self.events
        )
        self.metric_resolvers = metric_resolvers if metric_resolvers is not None else {}
        if metric_resolvers is None:
            register_default_resolvers(self.metric_resolvers, self.store, tenant_id=self.tenant_id)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self.store.connection() as db:
            self.ensure_schema(db)
            yield db

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS operator_automations (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                project_id TEXT,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                trigger_type TEXT NOT NULL,
                trigger_config_json TEXT NOT NULL,
                objective_template TEXT NOT NULL,
                action_json TEXT NOT NULL DEFAULT '',
                guard_json TEXT NOT NULL DEFAULT '',
                objective_title TEXT NOT NULL DEFAULT '',
                notification_policy_json TEXT NOT NULL DEFAULT '{}',
                cooldown_seconds INTEGER NOT NULL DEFAULT 0,
                last_triggered_at TEXT,
                last_triggered_epoch REAL,
                next_due_at_epoch REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_operator_automations_scope
                ON operator_automations(tenant_id, project_id, enabled, trigger_type);
            CREATE TABLE IF NOT EXISTS operator_automation_firings (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                automation_id TEXT NOT NULL,
                trigger_identity TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                request_id TEXT,
                triggered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                detail_json TEXT NOT NULL DEFAULT '',
                UNIQUE(tenant_id, automation_id, trigger_identity)
            );
            CREATE INDEX IF NOT EXISTS idx_operator_firings_audit
                ON operator_automation_firings(tenant_id, automation_id, triggered_at DESC);
            CREATE TABLE IF NOT EXISTS operator_automation_state (
                tenant_id TEXT NOT NULL,
                automation_id TEXT NOT NULL,
                state_key TEXT NOT NULL,
                state_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (tenant_id, automation_id, state_key)
            );
            """
        )
        # Deployed databases created before last_triggered_epoch existed keep
        # their rows; cooldown logic treats a missing epoch as "never fired".
        columns = {str(row[1]) for row in db.execute("PRAGMA table_info(operator_automations)").fetchall()}
        if "last_triggered_epoch" not in columns:
            db.execute("ALTER TABLE operator_automations ADD COLUMN last_triggered_epoch REAL")
        if "action_json" not in columns:
            db.execute("ALTER TABLE operator_automations ADD COLUMN action_json TEXT NOT NULL DEFAULT ''")
        if "guard_json" not in columns:
            db.execute("ALTER TABLE operator_automations ADD COLUMN guard_json TEXT NOT NULL DEFAULT ''")
        firing_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(operator_automation_firings)").fetchall()}
        if "detail_json" not in firing_columns:
            db.execute("ALTER TABLE operator_automation_firings ADD COLUMN detail_json TEXT NOT NULL DEFAULT ''")
        # The message to the owner about a start that did not happen, kept with the start itself:
        # it is written in the same step as the outcome, so a restart or an outage cannot lose it.
        for column, declaration in (
            ("notice_json", "TEXT NOT NULL DEFAULT ''"), ("notice_state", "TEXT NOT NULL DEFAULT ''"),
            ("notice_tries", "INTEGER NOT NULL DEFAULT 0"), ("notice_after", "REAL NOT NULL DEFAULT 0"),
        ):
            if column not in firing_columns:
                try:
                    db.execute(f"ALTER TABLE operator_automation_firings ADD COLUMN {column} {declaration}")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
        db.execute(
            """CREATE INDEX IF NOT EXISTS idx_operator_firings_notice
               ON operator_automation_firings(notice_after) WHERE notice_state='pending'""")

    # ------------------------------------------------------------------ CRUD

    def create(
        self,
        *,
        name: str,
        trigger_type: str,
        trigger_config: dict[str, Any],
        objective_template: str = "",
        action: dict[str, Any] | None = None,
        project_id: str | None = None,
        objective_title: str = "",
        notification_policy: dict[str, Any] | None = None,
        cooldown_seconds: int = 0,
        enabled: bool = True,
        guard: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not str(name or "").strip() or len(name) > 120:
            raise PlatformValidationError("Automation names must be 1-120 characters.")
        if trigger_type not in TRIGGER_TYPES:
            raise PlatformValidationError(f"Trigger type must be one of: {', '.join(TRIGGER_TYPES)}.")
        text = str(objective_template or "").strip()
        if bool(text) == (action is not None):
            raise PlatformValidationError(
                "Automations require exactly one of an objective_template or an action."
            )
        if text and len(text) > _MAX_TEMPLATE_CHARS:
            raise PlatformValidationError("Automations require an objective template up to 8,000 characters.")
        action_json = self._validate_action(action) if action is not None else ""
        normalized_guard = self._validate_guard(guard)
        self._check_action_references(action, trigger_type, normalized_guard)
        normalized_config, schedule = self._validate_trigger(trigger_type, trigger_config)
        policy_json = self._safe_json(notification_policy or {}, label="notification_policy")
        cooldown = self._validate_cooldown(cooldown_seconds)
        automation_id = f"oam_{secrets.token_hex(12)}"
        now = self.now()
        next_due = initial_due_at(schedule, now) if schedule is not None else None
        with self._connection() as db, db:
            db.execute(
                """INSERT INTO operator_automations
                (id,tenant_id,project_id,name,enabled,trigger_type,trigger_config_json,
                 objective_template,action_json,objective_title,notification_policy_json,cooldown_seconds,next_due_at_epoch,
                 guard_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    automation_id, self.tenant_id, project_id, str(name).strip(), int(bool(enabled)),
                    trigger_type, self._safe_json(normalized_config, label="trigger_config"),
                    text, action_json, str(objective_title or "").strip()[:200], policy_json, cooldown, next_due,
                    self._safe_json(normalized_guard, label="guard") if normalized_guard else "",
                ),
            )
        created = self.get(automation_id)
        if schedule is not None:
            created["schedule"] = describe_schedule(schedule)
        return created

    def check(
        self, *, name: Any, trigger_type: str, trigger_config: Any, action: Any,
        guard: Any = None, cooldown_seconds: Any = 0,
    ) -> dict[str, Any]:
        """Validate an action automation exactly as ``create`` would and return
        it normalized, without saving anything."""
        if not str(name or "").strip() or len(str(name)) > 120:
            raise PlatformValidationError("Automation names must be 1-120 characters.")
        if trigger_type not in TRIGGER_TYPES:
            raise PlatformValidationError(f"Trigger type must be one of: {', '.join(TRIGGER_TYPES)}.")
        action_json = self._validate_action(action)
        normalized_guard = self._validate_guard(guard)
        self._check_action_references(action, trigger_type, normalized_guard)
        normalized_config, _schedule = self._validate_trigger(trigger_type, trigger_config)
        return {
            "name": str(name).strip(), "trigger_type": trigger_type, "trigger_config": normalized_config,
            "action": json.loads(action_json), "guard": normalized_guard,
            "cooldown_seconds": self._validate_cooldown(cooldown_seconds),
        }

    def _validate_action(self, action: Any) -> str:
        """``action`` = {"contract", "operation", "payload"}. The operation must
        declare ``"schedulable": true`` in its own schema (checked through
        operator_dispatch.find_schedulable_operation, the way the tool runtime
        discovers operations) -- an automation can never call an arbitrary one.
        """
        if not isinstance(action, dict):
            raise PlatformValidationError("action must be an object with contract, operation and payload.")
        if action.get("line_id") is not None:
            line_id = str(action.get("line_id") or "").strip()
            payload = action.get("payload") or {}
            if not line_id or len(line_id) > 160 or not isinstance(payload, dict):
                raise PlatformValidationError("A line action needs a line_id and object payload.")
            from app.services.line_engine import ProductionLineStore

            line = ProductionLineStore(self.store, tenant_id=self.tenant_id).get_line(line_id)
            if not line["enabled"]:
                raise PlatformValidationError("This production line is disabled.")
            unknown = sorted(
                name for name in _payload_placeholders(payload) - set(LINE_PAYLOAD_PLACEHOLDERS)
                if not name.startswith(("event.", "automation.", "decision.", *_HISTORY_PREFIXES))
            )
            if unknown:
                raise PlatformValidationError(
                    "Unknown placeholder(s) in the line action payload: "
                    + ", ".join("{{" + name + "}}" for name in unknown)
                    + ". Allowed: " + ", ".join("{{" + name + "}}" for name in LINE_PAYLOAD_PLACEHOLDERS) + "."
                )
            _check_payload_size(self._safe_json(payload, label="line action payload"), "action payload")
            return self._safe_json({"line_id": line_id, "payload": payload}, label="action")
        contract = str(action.get("contract") or "").strip()
        operation = str(action.get("operation") or "").strip()
        if not contract or not operation:
            raise PlatformValidationError("action requires both contract and operation.")
        payload = action.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise PlatformValidationError("action payload must be an object.")
        _check_payload_size(self._safe_json(payload, label="action payload"), "action payload")
        from app.services.operator_dispatch import find_schedulable_operation

        if find_schedulable_operation(contract, operation) is None:
            raise PlatformValidationError("This operation cannot be scheduled.")
        return self._safe_json({"contract": contract, "operation": operation, "payload": payload}, label="action")

    @staticmethod
    def _check_action_references(action: Any, trigger_type: str, guard: dict[str, Any] | None = None) -> None:
        """Only an event trigger has an event to read values from, and only an
        automation with a decider has a decision."""
        decide = (guard or {}).get("decide") if isinstance(guard, dict) else None
        action_paths = _action_reference_paths(action.get("payload")) if isinstance(action, dict) else []
        decide_paths = _action_reference_paths(decide.get("payload")) if isinstance(decide, dict) else []
        if trigger_type != "event" and any(path.startswith("event.") for path in action_paths + decide_paths):
            raise PlatformValidationError(
                "This automation reads {{event...}} values, which only an event trigger provides."
            )
        if any(path.startswith("decision.") for path in decide_paths):
            raise PlatformValidationError("The decider's own payload cannot read {{decision...}} values.")
        if decide is None and any(path.startswith("decision.") for path in action_paths):
            raise PlatformValidationError(
                "This action reads {{decision...}} values, which only an automation with a decider line provides."
            )

    def _validate_guard(self, guard: Any) -> dict[str, Any] | None:
        """Normalize an automation's optional guard.

        ``{"conditions": {"all": [...], "any": [...]},
           "decide": {"line_id", "payload", "path", "op", "value", "timeout_seconds"}}``

        ``conditions`` are checked when the trigger arrives; ``decide`` then
        runs a production line and starts the action only when the value at
        ``path`` of the finished run satisfies ``op``/``value`` (default: is
        exactly ``true``).
        """
        if guard is None or guard == {}:
            return None
        if not isinstance(guard, dict):
            raise PlatformValidationError("guard must be an object with conditions and/or decide.")
        unknown = sorted(set(guard) - {"conditions", "decide"})
        if unknown:
            raise PlatformValidationError(f"Unknown guard field(s): {', '.join(unknown)}.")
        normalized: dict[str, Any] = {}
        if guard.get("conditions"):
            spec = validate_condition_spec(guard["conditions"], stateless=True)
            missing = sorted({str(clause["metric"]) for group in ("all", "any") for clause in spec.get(group, [])
                              if str(clause["metric"]) not in self.metric_resolvers})
            if missing:
                raise PlatformValidationError(f"Unknown guard metric(s): {', '.join(missing)}.")
            for group in ("all", "any"):
                for clause in spec.get(group, []):
                    if str(clause["metric"]).startswith("line.") and not str((clause.get("metric_args") or {}).get("line_id") or "").strip():
                        raise PlatformValidationError(f"The metric {clause['metric']} needs metric_args.line_id.")
            normalized["conditions"] = spec
        if guard.get("decide"):
            decide = guard["decide"]
            if not isinstance(decide, dict):
                raise PlatformValidationError("guard.decide must be an object.")
            line_id = str(decide.get("line_id") or "").strip()
            payload = decide.get("payload") or {}
            if not line_id or len(line_id) > 160 or not isinstance(payload, dict):
                raise PlatformValidationError("guard.decide needs a line_id and an object payload.")
            from app.services.line_engine import ProductionLineStore

            if not ProductionLineStore(self.store, tenant_id=self.tenant_id).get_line(line_id)["enabled"]:
                raise PlatformValidationError("The decider line is disabled.")
            _check_payload_size(self._safe_json(payload, label="decider payload"), "The decider payload")
            path = str(decide.get("path") or "").strip()
            if not _DECIDE_PATH.fullmatch(path):
                raise PlatformValidationError(
                    "guard.decide.path must be status, vars.<name> or stages.<stage id>.output.<field>."
                )
            operator = str(decide.get("op") or "eq").strip().lower()
            if operator not in WHERE_OPERATORS:
                raise PlatformValidationError(
                    f"Unknown decider operator {operator!r}; allowed: {', '.join(WHERE_OPERATORS)}."
                )
            value = decide["value"] if "value" in decide else True
            if operator == "in" and not isinstance(value, list):
                raise PlatformValidationError("The 'in' operator needs a list value.")
            raw_timeout = decide.get("timeout_seconds", DEFAULT_DECIDE_TIMEOUT_SECONDS)
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or not 30 <= raw_timeout <= MAX_DECIDE_TIMEOUT_SECONDS:
                raise PlatformValidationError(
                    f"guard.decide.timeout_seconds must be a whole number from 30 to {MAX_DECIDE_TIMEOUT_SECONDS}."
                )
            normalized["decide"] = {
                "line_id": line_id, "payload": payload, "path": path, "op": operator, "value": value,
                "timeout_seconds": raw_timeout,
            }
        return normalized or None

    def update(self, automation_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get(automation_id)
        sets: list[str] = ["updated_at=CURRENT_TIMESTAMP"]
        params: list[Any] = []
        if "name" in patch:
            name = str(patch.get("name") or "").strip()
            if not name or len(name) > 120:
                raise PlatformValidationError("Automation names must be 1-120 characters.")
            sets.append("name=?"); params.append(name)
        if "enabled" in patch:
            sets.append("enabled=?"); params.append(int(bool(patch["enabled"])))
        if "objective_template" in patch:
            text = str(patch.get("objective_template") or "").strip()
            if len(text) > _MAX_TEMPLATE_CHARS:
                raise PlatformValidationError("Automations allow an objective template up to 8,000 characters.")
            sets.append("objective_template=?"); params.append(text)
        if "action" in patch:
            action = patch.get("action")
            if action is not None:
                sets.append("action_json=?"); params.append(self._validate_action(action))
            else:
                sets.append("action_json=?"); params.append("")
        next_guard = current.get("guard")
        if "guard" in patch:
            next_guard = self._validate_guard(patch.get("guard"))
            sets.append("guard_json=?")
            params.append(self._safe_json(next_guard, label="guard") if next_guard else "")
        if "action" in patch or "guard" in patch:
            self._check_action_references(patch.get("action", current.get("action")), current["trigger_type"], next_guard)
        if "objective_title" in patch:
            sets.append("objective_title=?"); params.append(str(patch["objective_title"] or "").strip()[:200])
        if "notification_policy" in patch:
            sets.append("notification_policy_json=?")
            params.append(self._safe_json(patch.get("notification_policy") or {}, label="notification_policy"))
        if "cooldown_seconds" in patch:
            sets.append("cooldown_seconds=?"); params.append(self._validate_cooldown(patch["cooldown_seconds"]))
        new_schedule = None
        if "trigger_config" in patch:
            normalized, new_schedule = self._validate_trigger(current["trigger_type"], patch.get("trigger_config"))
            sets.append("trigger_config_json=?")
            params.append(self._safe_json(normalized, label="trigger_config"))
        next_text = str(patch.get("objective_template", current.get("objective_template") or "")).strip()
        next_action = patch.get("action", current.get("action"))
        if bool(next_text) == (next_action is not None):
            raise PlatformValidationError("Automations require exactly one of an objective_template or an action.")
        params.append(automation_id)
        params.append(self.tenant_id)
        with self._connection() as db, db:
            cursor = db.execute(
                f"""UPDATE operator_automations SET {", ".join(sets)}
                WHERE id=? AND tenant_id=?""",
                params,
            )
            if cursor.rowcount != 1:
                raise PlatformNotFoundError("Operator automation not found.")
            if new_schedule is not None:
                # A changed schedule restarts its calendar from "now"; the old
                # due time belongs to a configuration that no longer exists.
                db.execute(
                    "UPDATE operator_automations SET next_due_at_epoch=? WHERE id=? AND tenant_id=?",
                    (initial_due_at(new_schedule, self.now()), automation_id, self.tenant_id),
                )
        updated = self.get(automation_id)
        if new_schedule is not None:
            updated["schedule"] = describe_schedule(new_schedule)
        return updated

    def get(self, automation_id: str) -> dict[str, Any]:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM operator_automations WHERE id=? AND tenant_id=?",
                (automation_id, self.tenant_id),
            ).fetchone()
        if row is None:
            raise PlatformNotFoundError("Operator automation not found.")
        return self._public(row)

    def list(self, *, project_id: str | None = None, enabled: bool | None = None, trigger_type: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM operator_automations WHERE tenant_id=?"
        params: list[Any] = [self.tenant_id]
        if project_id is not None:
            query += " AND project_id=?"
            params.append(project_id)
        if enabled is not None:
            query += " AND enabled=?"
            params.append(int(enabled))
        if trigger_type is not None:
            if trigger_type not in TRIGGER_TYPES:
                raise PlatformValidationError(f"Unknown trigger type: {trigger_type!r}")
            query += " AND trigger_type=?"
            params.append(trigger_type)
        query += " ORDER BY created_at DESC, id DESC"
        with self._connection() as db:
            rows = db.execute(query, params).fetchall()
        return [self._public(row) for row in rows]

    def delete(self, automation_id: str) -> None:
        with self._connection() as db, db:
            cursor = db.execute(
                "DELETE FROM operator_automations WHERE id=? AND tenant_id=?",
                (automation_id, self.tenant_id),
            )
            if cursor.rowcount != 1:
                raise PlatformNotFoundError("Operator automation not found.")

    def list_firings(self, automation_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self._connection() as db:
            rows = db.execute(
                """SELECT * FROM operator_automation_firings
                WHERE tenant_id=? AND automation_id=?
                ORDER BY triggered_at DESC, id DESC LIMIT ?""",
                (self.tenant_id, automation_id, limit),
            ).fetchall()
        firings: list[dict[str, Any]] = []
        for row in rows:
            firing = dict(row)
            for column in ("notice_json", "notice_tries", "notice_after"):
                firing.pop(column, None)
            firing["told_owner"] = {"pending": "waiting", "sent": "yes", "gave_up": "no"}.get(
                str(firing.pop("notice_state", "") or ""), "")
            raw = firing.pop("detail_json", "") or ""
            try:
                firing["detail"] = json.loads(raw) if raw else {}
            except ValueError:
                firing["detail"] = {}
            firing["summary"] = describe_firing(firing)
            firings.append(firing)
        return firings

    def metric_list(self) -> list[dict[str, Any]]:
        """The metrics a guard or condition can read here, with what they mean."""
        from app.services.operator_conditions import METRIC_DESCRIPTIONS

        known = {str(item["metric"]): dict(item) for item in METRIC_DESCRIPTIONS}
        return [known.get(name, {"metric": name, "args": [], "value": "number", "description": ""})
                for name in sorted(self.metric_resolvers)]

    # ------------------------------------------------------- schedule triggers

    def process_due(self, *, now: float | None = None) -> dict[str, Any]:
        """Fire every due schedule automation at most once, safely across restarts."""
        self._reconcile_action_firings()
        current = self.now() if now is None else float(now)
        fired: list[str] = []
        suppressed: list[str] = []
        failed: list[str] = []
        waiting: list[str] = []
        deciding: list[str] = []
        skipped_guard: list[str] = []
        missed_windows = 0
        due = [a for a in self.list(enabled=True, trigger_type="schedule") if a["next_due_at_epoch"] is not None]
        due.sort(key=lambda a: (float(a["next_due_at_epoch"]), str(a["id"])))      # oldest due first
        for automation in due:
            try:
                if (automation.get("action") or self._starts_line(automation)) and float(automation["next_due_at_epoch"]) <= current:
                    blocker = "another scheduled line started in this tick" if (fired or deciding) else self.busy_reason(current)
                    if blocker:
                        if current - float(automation["next_due_at_epoch"]) < BUSY_MAX_WAIT_SECONDS:
                            waiting.append(automation["id"])
                            continue
                        self._skip_busy(automation, current, blocker)
                        failed.append(automation["id"])
                        continue
                status, skipped = self._process_schedule_automation(automation, current)
            except Exception as exc:
                failed.append(automation["id"])
                _log_automation_failure(automation, exc, tenant_id=self.tenant_id)
                self._record_rule_error(automation, exc)
                continue
            missed_windows += skipped
            if status == FIRING_DISPATCHED:
                fired.append(automation["id"])
            elif status == FIRING_SUPPRESSED_COOLDOWN:
                suppressed.append(automation["id"])
            elif status == FIRING_FAILED:
                failed.append(automation["id"])
            elif status == FIRING_DECIDING:
                deciding.append(automation["id"])
            elif status == FIRING_SKIPPED_GUARD:
                skipped_guard.append(automation["id"])
        return {"fired": fired, "suppressed": suppressed, "failed": failed, "waiting": waiting,
                "deciding": deciding, "skipped_guard": skipped_guard, "missed_windows": missed_windows}

    def busy_reason(self, current: float | None = None) -> str | None:
        """Why a scheduled line run must wait now, or None when the VPS is free.

        Busy = another line run of this tenant is queued or working (a run that only waits for a human review or
        choice does not count, nor does a held run with nothing in flight or a correction of an earlier run), or a
        line automation fired in the last few minutes (its run may not exist yet).
        """
        from app.services.line_corrections import correction_sql
        from app.services.line_holds import IDLE_HELD_RUN_SQL

        now = self.now() if current is None else float(current)
        with self._connection() as db:
            try:
                rows = db.execute(
                    """SELECT r.id,r.line_id,r.status,r.current_stage,r.updated_at,l.definition_json
                       FROM line_runs r LEFT JOIN production_lines l ON l.tenant_id=r.tenant_id AND l.id=r.line_id
                       WHERE r.tenant_id=? AND r.archived_at IS NULL AND r.status IN ('queued','running','waiting')
                         AND r.updated_at>? AND NOT """ + IDLE_HELD_RUN_SQL + " AND NOT " + correction_sql("r."),
                    (self.tenant_id, now - BUSY_STALE_SECONDS),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                if row["status"] == "waiting" and self._is_human_gate(row["definition_json"], row["current_stage"]):
                    continue
                return "line run %s (%s) is %s" % (row["id"], row["line_id"], row["status"])
            recent = db.execute(
                """SELECT name FROM operator_automations WHERE tenant_id=? AND trigger_type='schedule'
                   AND action_json!='' AND last_triggered_epoch>? ORDER BY last_triggered_epoch DESC LIMIT 1""",
                (self.tenant_id, now - BUSY_START_GRACE_SECONDS),
            ).fetchone()
        if recent is not None:
            return "automation %s started a line moments ago" % recent["name"]
        return None

    @staticmethod
    def _is_human_gate(definition_json: Any, stage_id: Any) -> bool:
        try:
            stages = json.loads(str(definition_json or "{}")).get("stages") or []
        except (ValueError, AttributeError):
            return False
        for stage in stages:
            if isinstance(stage, dict) and stage.get("id") == stage_id:
                return str(stage.get("kind") or "").startswith("gate:")
        return False

    def _skip_busy(self, automation: dict[str, Any], current: float, reason: str) -> None:
        """Give up on a window after waiting BUSY_MAX_WAIT_SECONDS: record it and move to the next window."""
        identity = f"schedule:{int(float(automation['next_due_at_epoch']))}"
        if self._reserve_firing(automation, identity):
            self._mark_firing(automation, identity, FIRING_SKIPPED_BUSY, reason=f"vps_busy: {reason}")
        self._advance_cursor(automation, current, self._normalized_schedule(automation))

    def _process_schedule_automation(self, automation: dict[str, Any], current: float) -> tuple[str, int]:
        due = float(automation["next_due_at_epoch"])
        if due > current:
            return ("not_due", 0)
        schedule = self._normalized_schedule(automation)
        # Collect every window that came due, fire only the latest, and record
        # the earlier ones as skipped: a long outage produces one run and
        # truthful history, not a flood of catch-up runs.
        windows: list[float] = []
        cursor = due
        while cursor <= current and len(windows) < _MAX_CATCHUP_WINDOWS:
            windows.append(cursor)
            cursor = advance_due_at(schedule, cursor, current)
        # The owner gets one message for all of them, with the last one.
        for missed in windows[:-1]:
            self._record_firing(automation, f"schedule:{int(missed)}", FIRING_SKIPPED_MISSED,
                                reason="missed_window", request_id=None,
                                notify=missed == windows[-2], missed=len(windows) - 1)
        skipped = max(0, len(windows) - 1)
        identity = f"schedule:{int(windows[-1])}"
        reserved = self._reserve_firing(automation, identity)
        if not reserved:
            # Another process (or a previous life of this one) already owns this
            # exact window. A window that was only reserved -- its start never
            # recorded -- is recovered instead of being counted as fired.
            recovery = self._recover_reservation(automation, identity)
            if recovery == "pending":
                return ("reserved_pending", skipped)
            if recovery != "reclaimed":
                self._advance_cursor(automation, current, schedule)
                return ("deduplicated", skipped)
        outcome = self._dispatch(
            automation,
            trigger_type="schedule",
            trigger_identity=identity,
            render_context={"triggered_at": self._iso_from_epoch(windows[-1]), "due_at": self._iso_from_epoch(windows[-1])},
            request_dedupe_key=f"auto:{automation['id']}:schedule:{int(windows[-1])}",
            context=None,
        )
        self._advance_cursor(automation, current, schedule)
        return (outcome["status"], skipped)

    def _normalized_schedule(self, automation: dict[str, Any]) -> Any:
        cached = automation.get("_normalized_schedule")
        if cached is not None:
            return cached
        schedule = parse_schedule(automation["trigger_config"])
        automation["_normalized_schedule"] = schedule
        return schedule


    # ---------------------------------------------------------- event triggers

    def handle_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Evaluate one platform event against event-triggered automations.

        Idempotent per (automation, event id): redelivery reserves nothing new.
        Never raises; event delivery must not break publishers.
        """
        delivered: list[str] = []
        suppressed: list[str] = []
        failed: list[str] = []
        ignored = 0
        event_tenant = str(event.get("tenant_id") or "") or None
        if event_tenant is not None and event_tenant != self.tenant_id:
            return {"delivered": delivered, "suppressed": suppressed, "failed": failed, "ignored": -1}
        event_id = str(event.get("id") or "").strip()
        event_type = str(event.get("type") or "").strip()
        if not event_id or not event_type:
            return {"delivered": delivered, "suppressed": suppressed, "failed": failed, "ignored": -1}
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        event_project = str(event.get("project_id") or payload.get("project_id") or "")
        event_view = {"id": event_id, "type": event_type, "project_id": event_project, "payload": payload}
        for automation in self.list(enabled=True, trigger_type="event"):
            config = automation["trigger_config"]
            patterns = config.get("patterns") if isinstance(config.get("patterns"), list) else []
            if not any(_matches_pattern(str(pattern), event_type) for pattern in patterns):
                continue
            # An automation's own "fired" event must not fire it again.
            if event_type == "operator.automation_fired" and payload.get("automation_id") == automation["id"]:
                continue
            # Neither must the run of its own decider line.
            if payload.get("origin_role") == "decider" and payload.get("origin_automation_id") == automation["id"]:
                continue
            # A project-scoped automation only reacts to its own project.
            scope_project = str(automation.get("project_id") or "")
            if scope_project and event_project and scope_project != event_project:
                continue
            if not _where_matches(config.get("where"), event_view):
                continue
            identity = f"event:{event_id}"
            if not self._reserve_firing(automation, identity):
                ignored += 1
                continue
            if self._starts_line(automation):
                blocker = self.busy_reason()
                if blocker:
                    self._mark_firing(automation, identity, FIRING_WAITING_BUSY, reason=f"vps_busy: {blocker}"[:200])
                    continue
            outcome = self._fire_event(automation, event_view, identity)
            if outcome["status"] == FIRING_DISPATCHED:
                delivered.append(automation["id"])
            elif outcome["status"] in {FIRING_SUPPRESSED_COOLDOWN, FIRING_SUPPRESSED_CHAIN}:
                suppressed.append(automation["id"])
            elif outcome["status"] == FIRING_FAILED:
                failed.append(automation["id"])
        return {"delivered": delivered, "suppressed": suppressed, "failed": failed, "ignored": ignored}

    def _fire_event(self, automation: dict[str, Any], event_view: dict[str, Any], identity: str) -> dict[str, Any]:
        return self._dispatch(
            automation,
            trigger_type="event",
            trigger_identity=identity,
            render_context={
                "event_type": event_view["type"],
                "event_id": event_view["id"],
                "triggered_at": self._now_iso(),
            },
            context={"event": event_view},
            request_dedupe_key=f"auto:{automation['id']}:event:{event_view['id']}",
        )

    def process_waiting_events(self, *, now: float | None = None) -> dict[str, Any]:
        """Start line runs whose event arrived while the VPS was busy.

        Oldest first, at most one start per pass; a firing that waited longer
        than BUSY_MAX_WAIT_SECONDS is recorded as skipped and reported.
        """
        current = self.now() if now is None else float(now)
        started: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []
        with self._connection() as db:
            rows = db.execute(
                """SELECT automation_id,trigger_identity,CAST(strftime('%s',triggered_at) AS REAL) AS reserved_epoch
                   FROM operator_automation_firings WHERE tenant_id=? AND status=?
                   ORDER BY triggered_at,id LIMIT 100""",
                (self.tenant_id, FIRING_WAITING_BUSY),
            ).fetchall()
        if not rows:
            return {"started": started, "skipped": skipped, "failed": failed, "waiting": 0}
        blocker = self.busy_reason(current)
        waiting = 0
        for row in rows:
            identity = str(row["trigger_identity"])
            try:
                automation = self.get(str(row["automation_id"]))
            except PlatformNotFoundError:
                continue
            if not automation["enabled"]:
                self._mark_firing(automation, identity, FIRING_FAILED, reason="automation_disabled_while_waiting")
                failed.append(automation["id"])
                continue
            if blocker or started:
                if time.time() - float(row["reserved_epoch"] or 0) >= BUSY_MAX_WAIT_SECONDS:
                    reason = blocker or "another line was started first"
                    self._mark_firing(automation, identity, FIRING_SKIPPED_BUSY, reason=f"vps_busy: {reason}")
                    skipped.append(automation["id"])
                else:
                    waiting += 1
                continue
            try:
                event = self.events.get(identity.split(":", 1)[1])
            except Exception:
                self._mark_firing(automation, identity, FIRING_FAILED, reason="event_no_longer_available")
                failed.append(automation["id"])
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            outcome = self._fire_event(automation, {
                "id": str(event["id"]), "type": str(event["type"]),
                "project_id": str(event.get("project_id") or payload.get("project_id") or ""), "payload": payload,
            }, identity)
            if outcome["status"] in {FIRING_DISPATCHED, FIRING_DECIDING}:
                started.append(automation["id"])
            elif outcome["status"] == FIRING_FAILED:
                failed.append(automation["id"])
        return {"started": started, "skipped": skipped, "failed": failed, "waiting": waiting}

    def attach_event_listener(self, bus: Any) -> Callable[[], None]:
        """Subscribe this service to an existing CoreEventBus instance.

        Optional fast path: durable-event draining (see drain_recent_events)
        already covers correctness, so nothing needs to hold a reference to a
        process-wide bus for automations to fire.
        """

        def listener(event: dict[str, Any]) -> None:
            try:
                self.handle_event(event)
            except Exception:
                pass  # a broken automation must never break event dispatch

        return bus.subscribe("*", listener)

    def drain_recent_events(self, *, limit: int = 200) -> dict[str, Any]:
        """Feed the most recent durable platform events through handle_event.

        Every publish path persists to platform_events before notifying
        subscribers, so tailing that log catches all events without needing a
        shared in-process bus. Replay is safe: firing identity is the event id,
        and the UNIQUE constraint makes redelivery a no-op.
        """
        delivered: list[str] = []
        suppressed: list[str] = []
        failed: list[str] = []
        ignored = 0

        def feed(events: list[dict[str, Any]]) -> None:
            nonlocal ignored
            for event in events:  # oldest first so ordering is preserved
                try:
                    outcome = self.handle_event(event)
                except Exception:
                    ignored += 1
                    continue
                delivered.extend(outcome.get("delivered", []))
                suppressed.extend(outcome.get("suppressed", []))
                failed.extend(outcome.get("failed", []))
                if outcome.get("ignored", 0) > 0:
                    ignored += int(outcome["ignored"])

        # Normal path: read forward from a saved position, so a burst of more
        # than ``limit`` events between two ticks is still seen in full. The
        # position moves only after its batch was handled.
        for _ in range(_MAX_DRAIN_BATCHES):
            batch = self._events_after_cursor()
            if batch is None:
                # No usable position (first run, or the log was compacted):
                # take the most recent events once and start from there.
                top = self._event_log_top()
                try:
                    recent = self.events.list(limit=max(1, min(int(limit), 500)))
                except Exception:
                    return {"delivered": [], "suppressed": [], "failed": [], "ignored": -1}
                feed(list(reversed(recent)))
                if top:
                    self._save_state("", _EVENT_CURSOR_KEY, {"rowid": top})
                break
            rows, position = batch
            if not rows:
                break
            feed(rows)
            self._save_state("", _EVENT_CURSOR_KEY, {"rowid": position})
            if len(rows) < _EVENT_BATCH:
                break
        return {
            "delivered": delivered, "suppressed": suppressed,
            "failed": failed, "ignored": ignored,
        }

    def _event_log_top(self) -> int:
        try:
            with self.store.connection() as db:
                row = db.execute(
                    "SELECT MAX(rowid) AS top FROM platform_events WHERE tenant_id=?", (self.tenant_id,),
                ).fetchone()
            return int(row["top"] or 0) if row is not None else 0
        except Exception:
            return 0

    def _events_after_cursor(self) -> tuple[list[dict[str, Any]], int] | None:
        """One batch of events after the saved position, oldest first.

        ``None`` means there is no trustworthy position: none saved yet, or it
        lies beyond the end of the log (SQLite may renumber rows when the
        table is compacted). Replaying is always safe -- a firing is unique per
        event id.
        """
        try:
            position = self._load_state("", _EVENT_CURSOR_KEY).get("rowid")
            if not isinstance(position, int) or isinstance(position, bool) or position > self._event_log_top():
                return None
            with self.store.connection() as db:
                rows = db.execute(
                    "SELECT rowid AS _rowid,* FROM platform_events WHERE tenant_id=? AND rowid>? ORDER BY rowid LIMIT ?",
                    (self.tenant_id, position, _EVENT_BATCH),
                ).fetchall()
        except Exception:
            return None
        events: list[dict[str, Any]] = []
        for row in rows:
            position = int(row["_rowid"])
            try:
                event = EventService._public(row)
            except Exception:
                continue
            event.pop("_rowid", None)
            events.append(event)
        return events, position

    # ------------------------------------------------------- condition triggers

    def evaluate_condition(self, automation_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Resolve metrics and evaluate one condition automation.

        This is a real evaluation tick: baselines advance here exactly as they
        do in the batch path, so ``changed``/``percent_change_gt`` measure
        movement between consecutive evaluations no matter who drives them.
        Dispatch is left to the batch path.
        """
        current = self.now() if now is None else float(now)
        result, _state = self._evaluate_condition_tick(self.get(automation_id), now=current)
        result["evaluated_at_epoch"] = current
        return result

    def _evaluate_condition_tick(self, automation: dict[str, Any], *, now: float) -> tuple[dict[str, Any], dict[str, Any]]:
        spec = automation["trigger_config"]
        scope = {"tenant_id": self.tenant_id, "project_id": automation.get("project_id")}
        resolved = {name: value for name, (value, _origin) in resolve_metrics(spec, self.metric_resolvers, scope).items()}
        state = self._load_state(automation["id"], "conditions")
        baselines = state.get("baselines", {})
        previously_triggered = bool(state.get("last_triggered"))
        result = evaluate_conditions(spec, resolved, baselines=baselines)
        new_state = {
            "baselines": result["next_baselines"],
            "last_triggered": result["triggered"],
            "last_evaluated_at_epoch": now,
            "not_evaluated": result["not_evaluated"],
        }
        # Persist observations regardless of outcome so edges and percent
        # changes are measured between consecutive evaluations.
        self._save_state(automation["id"], "conditions", new_state)
        return result, {"previously_triggered": previously_triggered}

    def process_condition_automations(self, *, now: float | None = None) -> dict[str, Any]:
        """Rising-edge + cooldown dispatch for every enabled condition automation."""
        current = self.now() if now is None else float(now)
        fired: list[str] = []
        suppressed: list[str] = []
        failed: list[str] = []
        for automation in self.list(enabled=True, trigger_type="condition"):
            try:
                outcome = self._evaluate_and_maybe_dispatch(automation, now=current)
            except Exception as exc:
                # Checked again at every tick, so a lasting error is one message a day, not one a tick.
                self._record_firing(automation, f"condition:error:{int(current)}", FIRING_FAILED,
                                    reason=f"evaluation_error: {type(exc).__name__}: {exc}", request_id=None,
                                    notify=not self._told_recently(automation, "evaluation_error"))
                failed.append(automation["id"])
                continue
            if outcome == FIRING_DISPATCHED:
                fired.append(automation["id"])
            elif outcome == FIRING_SUPPRESSED_COOLDOWN:
                suppressed.append(automation["id"])
            elif outcome == FIRING_FAILED:
                failed.append(automation["id"])
        return {"fired": fired, "suppressed": suppressed, "failed": failed}

    def _evaluate_and_maybe_dispatch(self, automation: dict[str, Any], *, now: float) -> str:
        result, edge = self._evaluate_condition_tick(automation, now=now)
        previously_triggered = bool(edge["previously_triggered"])
        rising_edge = result["triggered"] and not previously_triggered
        if not rising_edge:
            return "not_triggered"
        identity = f"condition:{int(now)}"
        if not self._reserve_firing(automation, identity):
            return "deduplicated"
        outcome = self._dispatch(
            automation,
            trigger_type="condition",
            trigger_identity=identity,
            render_context={"triggered_at": self._iso_from_epoch(now)},
            context={"condition_results": result["results"]},
            request_dedupe_key=None,
        )
        return outcome["status"]

    # ------------------------------------------------------------ dispatch path

    def _dispatch(
        self,
        automation: dict[str, Any],
        *,
        trigger_type: str,
        trigger_identity: str,
        render_context: dict[str, Any],
        context: dict[str, Any] | None,
        request_dedupe_key: str | None,
    ) -> dict[str, Any]:
        """Reserve done; apply cooldown and the automation's guard, then either
        dispatch the automation's action directly or create the durable
        objective request."""
        if not self._cooldown_elapsed(automation):
            self._mark_firing(automation, trigger_identity, FIRING_SUPPRESSED_COOLDOWN, reason="cooldown_active")
            self._touch_last_triggered(automation)
            return {"status": FIRING_SUPPRESSED_COOLDOWN}
        guard = automation.get("guard") or {}
        if guard.get("conditions"):
            verdict = self._evaluate_guard(automation, guard["conditions"])
            if not verdict["triggered"]:
                unmet = [describe_clause(item) for item in unmet_clauses(verdict)]
                self._mark_firing(automation, trigger_identity, FIRING_SKIPPED_GUARD,
                                  reason=("guard_not_met: " + "; ".join(unmet))[:200])
                self._set_firing_detail(automation, trigger_identity, {"guard": verdict["results"], "unmet": unmet})
                return {"status": FIRING_SKIPPED_GUARD}
            self._set_firing_detail(automation, trigger_identity, {"guard": verdict["results"]})
        if guard.get("decide"):
            return self._start_decider(
                automation, guard["decide"], trigger_type=trigger_type, trigger_identity=trigger_identity,
                render_context=render_context, context=context, request_dedupe_key=request_dedupe_key,
            )
        return self._deliver(
            automation, trigger_type=trigger_type, trigger_identity=trigger_identity,
            render_context=render_context, context=context, request_dedupe_key=request_dedupe_key,
        )

    def _starts_line(self, automation: dict[str, Any]) -> bool:
        """Whether a firing of this automation starts a production line run."""
        return bool((automation.get("action") or {}).get("line_id")
                    or ((automation.get("guard") or {}).get("decide") or {}).get("line_id"))

    def _evaluate_guard(self, automation: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
        scope = {"tenant_id": self.tenant_id, "project_id": automation.get("project_id"), "now": self.now()}
        resolved = {key: value for key, (value, _origin) in resolve_metrics(spec, self.metric_resolvers, scope).items()}
        return evaluate_conditions(spec, resolved)

    def _chain_depth(self, automation: dict[str, Any], event: dict[str, Any] | None) -> tuple[int, int]:
        """(depth a run started now would have, this automation's limit)."""
        event_payload = event.get("payload") if isinstance(event, dict) and isinstance(event.get("payload"), dict) else {}
        try:
            depth = int(event_payload.get("chain_depth") or 0) + 1 if event else 0
        except (TypeError, ValueError):
            depth = 1
        limit = int((automation.get("trigger_config") or {}).get("max_chain_depth") or DEFAULT_MAX_CHAIN_DEPTH)
        return depth, limit

    def _action_scope(self, automation: dict[str, Any], event: dict[str, Any] | None,
                      decision: dict[str, Any] | None = None, *, line_id: str = "",
                      payload: Any = None) -> dict[str, Any]:
        return {
            "event": event or {},
            "automation": {
                "id": automation["id"], "name": automation["name"],
                "project_id": automation.get("project_id") or "",
            },
            "decision": decision or {},
            "history": self._history_values(line_id, payload),
        }

    def _history_values(self, line_id: str, payload: Any) -> dict[str, list[Any]]:
        """{ref: values} for every {{history.<path>}} / {{history_all.<path>}} the payload uses.

        Keys keep their prefix (``history.<path>`` / ``history_all.<path>``); read only when used.
        """
        refs = sorted({ref.rstrip("?") for ref in _action_reference_paths(payload)
                       if ref.startswith(_HISTORY_PREFIXES)})
        if not refs or not line_id:
            return {}
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(self.store, tenant_id=self.tenant_id)
        contexts_by_kind: dict[bool, list[dict[str, Any]]] = {}
        found: dict[str, list[Any]] = {}
        for ref in refs:
            any_status = ref.startswith("history_all.")
            path = ref.split(".", 1)[1]
            if any_status not in contexts_by_kind:
                contexts_by_kind[any_status] = engine.finished_run_contexts(
                    line_id, limit=HISTORY_MAX_RUNS, any_status=any_status)
            contexts = contexts_by_kind[any_status]
            values: list[Any] = []
            seen: set[str] = set()
            for context in contexts:
                value = _lookup(context, path)
                if value is None or value in ("", [], {}):
                    continue
                key = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
                if key not in seen:
                    seen.add(key)
                    values.append(value)
            found[ref] = values
        return found

    # ------------------------------------------------------------ decider line

    def _start_decider(
        self, automation: dict[str, Any], decide: dict[str, Any], *, trigger_type: str, trigger_identity: str,
        render_context: dict[str, Any], context: dict[str, Any] | None, request_dedupe_key: str | None,
    ) -> dict[str, Any]:
        """Start the decider line; the firing waits as "deciding" until it ends."""
        event = (context or {}).get("event")
        depth, limit = self._chain_depth(automation, event)
        if depth > limit:
            self._mark_firing(automation, trigger_identity, FIRING_SUPPRESSED_CHAIN,
                              reason=f"chain_depth_{depth}_over_limit_{limit}")
            return {"status": FIRING_SUPPRESSED_CHAIN}
        try:
            from app.services.line_engine import ProductionLineEngine

            decide_payload = dict(decide.get("payload") or {})
            payload = _resolve_action_payload(decide_payload, self._action_scope(
                automation, event, line_id=str(decide.get("line_id") or ""), payload=decide_payload))
            variables = render_line_payload(payload, line_payload_values(render_context or {}, automation.get("trigger_config")))
            # Saved before the run starts: a decider that finishes at once must
            # already find what it decides about.
            self._save_state(automation["id"], _decision_key(trigger_identity), {
                "trigger_type": trigger_type, "render_context": render_context, "context": context,
                "request_dedupe_key": request_dedupe_key, "started_epoch": self.now(),
            })
            run = ProductionLineEngine(self.store, tenant_id=self.tenant_id).start(
                str(decide["line_id"]), variables=variables, project_id=str(automation.get("project_id") or ""),
                origin={"automation_id": automation["id"], "chain_depth": depth,
                        "event_id": str((event or {}).get("id") or ""), "role": "decider"},
            )
        except Exception as exc:
            self._delete_state(automation["id"], _decision_key(trigger_identity))
            self._mark_firing(automation, trigger_identity, FIRING_FAILED,
                              reason=f"decider_start_failed: {exc}")
            return {"status": FIRING_FAILED}
        self._mark_firing(automation, trigger_identity, FIRING_DECIDING,
                          reason=f"decider_line: {decide['line_id']}"[:200], request_id=str(run["id"]))
        self._set_firing_detail(automation, trigger_identity, {"decider_run_id": str(run["id"]),
                                                               "decider_line_id": str(decide["line_id"])})
        return {"status": FIRING_DECIDING, "request_id": run["id"]}

    def process_deciding(self, *, now: float | None = None) -> dict[str, Any]:
        """Finish firings whose decider line has ended: start the action, or record why not."""
        current = self.now() if now is None else float(now)
        outcome: dict[str, list[str]] = {"dispatched": [], "declined": [], "failed": [], "waiting": []}
        with self._connection() as db:
            rows = db.execute(
                """SELECT automation_id,trigger_identity,request_id FROM operator_automation_firings
                   WHERE tenant_id=? AND status=? ORDER BY triggered_at,id LIMIT 100""",
                (self.tenant_id, FIRING_DECIDING),
            ).fetchall()
        for row in rows:
            identity = str(row["trigger_identity"])
            try:
                automation = self.get(str(row["automation_id"]))
            except PlatformNotFoundError:
                # The rule was deleted while its decider ran: close the firing so it is not looked at again.
                gone = {"id": str(row["automation_id"])}
                self._mark_firing(gone, identity, FIRING_FAILED, reason="automation_deleted_while_deciding",
                                  request_id=str(row["request_id"] or "") or None, notify=False)
                self._delete_state(gone["id"], _decision_key(identity))
                continue
            try:
                status = self._finish_decision(automation, identity, str(row["request_id"] or ""), current,
                                               started_line=bool(outcome["dispatched"]))
            except Exception as exc:
                self._mark_firing(automation, identity, FIRING_FAILED, reason=f"decider_error: {exc}",
                                  request_id=str(row["request_id"] or "") or None)
                self._delete_state(automation["id"], _decision_key(identity))
                status = FIRING_FAILED
            key = {FIRING_DISPATCHED: "dispatched", FIRING_DECLINED: "declined", FIRING_FAILED: "failed"}.get(status, "waiting")
            if status not in {FIRING_SUPPRESSED_COOLDOWN, FIRING_SUPPRESSED_CHAIN, FIRING_SKIPPED_BUSY}:
                outcome[key].append(automation["id"])
        return outcome

    def _finish_decision(self, automation: dict[str, Any], identity: str, run_id: str, current: float,
                         *, started_line: bool) -> str:
        from app.services.line_engine import ProductionLineEngine

        state_key = _decision_key(identity)
        state = self._load_state(automation["id"], state_key)
        decide = (automation.get("guard") or {}).get("decide") or {}
        started = float(state.get("started_epoch") or current)

        def end(status: str, reason: str, *, detail: dict[str, Any] | None = None) -> str:
            self._mark_firing(automation, identity, status, reason=reason, request_id=run_id or None)
            if detail:
                self._set_firing_detail(automation, identity, detail)
            self._delete_state(automation["id"], state_key)
            return status

        if not automation["enabled"]:
            return end(FIRING_FAILED, "automation_disabled_while_deciding")
        if not decide or not state:
            return end(FIRING_FAILED, "decider_removed_while_deciding")
        decision = state.get("decision") if isinstance(state.get("decision"), dict) else None
        if decision is None:
            try:
                engine = ProductionLineEngine(self.store, tenant_id=self.tenant_id)
                run = engine.get_run(run_id)
            except Exception:
                return end(FIRING_FAILED, "decider_run_missing")
            status = str(run["status"])
            if status not in _DECIDER_OK + _DECIDER_STOPPED:
                limit = int(decide.get("timeout_seconds") or DEFAULT_DECIDE_TIMEOUT_SECONDS)
                # Time the decider run spent on hold is not its own delay.
                if run.get("held") or current - started - engine.held_seconds(run_id, started, current) < limit:
                    return FIRING_DECIDING
                return end(FIRING_FAILED, f"decider_timeout: still {status} after {limit} s")
            if status == "rejected":
                return end(FIRING_DECLINED, "decider_rejected: a reviewer rejected the decider run",
                           detail={"decider_run_id": run_id, "decision": {"status": status}})
            if status in _DECIDER_STOPPED:
                return end(FIRING_FAILED, f"decider_failed: run ended as {status}")
            context_data = run.get("context") if isinstance(run.get("context"), dict) else {}
            view = {
                "status": status, "run_id": run_id,
                "vars": context_data.get("vars") if isinstance(context_data.get("vars"), dict) else {},
                "stages": {str(stage["stage_id"]): {"status": stage.get("status"), "output": stage.get("output")}
                           for stage in run.get("stages", [])},
            }
            observed = _lookup(view, str(decide["path"]))
            verdict = compare_value(observed, str(decide.get("op") or "eq"), decide.get("value", True))
            if verdict is not True:
                seen = "no value" if observed is None else repr(observed)[:80]
                return end(
                    FIRING_DECLINED,
                    f"decider_said_no: {decide['path']} is {seen}, wanted {decide.get('op') or 'eq'} {decide.get('value', True)!r}",
                    detail={"decider_run_id": run_id, "decision": {"path": decide["path"], "observed": observed}},
                )
            decision = {"value": observed, "run_id": run_id, "status": status, "vars": view["vars"], "stages": view["stages"]}
            try:
                state["decision"] = decision
                self._save_state(automation["id"], state_key, state)
            except PlatformValidationError:
                # A decider output too large to keep is still a yes; only the
                # small part is passed on.
                decision = {"value": observed, "run_id": run_id, "status": status, "vars": {}, "stages": {}}
                state["decision"] = decision
                self._save_state(automation["id"], state_key, state)
        # The decider said yes. A line action still follows the one-run-at-a-time rule.
        if (automation.get("action") or {}).get("line_id"):
            blocker = "another line was started first" if started_line else self.busy_reason(current)
            if blocker:
                decided_at = float(state.get("decided_epoch") or current)
                if "decided_epoch" not in state:
                    state["decided_epoch"] = current
                    self._save_state(automation["id"], state_key, state)
                if current - decided_at < BUSY_MAX_WAIT_SECONDS:
                    return FIRING_DECIDING
                return end(FIRING_SKIPPED_BUSY, f"vps_busy: {blocker}")
        self._set_firing_detail(automation, identity, {
            "decider_run_id": run_id, "decision": {"path": decide["path"], "observed": decision.get("value")},
        })
        self._delete_state(automation["id"], state_key)
        context = state.get("context") if isinstance(state.get("context"), dict) else None
        delivered = self._deliver(
            automation, trigger_type=str(state.get("trigger_type") or automation["trigger_type"]),
            trigger_identity=identity,
            render_context=state.get("render_context") if isinstance(state.get("render_context"), dict) else {},
            context=context, request_dedupe_key=state.get("request_dedupe_key"), decision=decision,
        )
        return str(delivered["status"])

    def _deliver(
        self,
        automation: dict[str, Any],
        *,
        trigger_type: str,
        trigger_identity: str,
        render_context: dict[str, Any],
        context: dict[str, Any] | None,
        request_dedupe_key: str | None,
        decision: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Every check passed: start the action, or request the objective."""
        if automation.get("action"):
            return self._dispatch_action(
                automation, trigger_type=trigger_type, trigger_identity=trigger_identity,
                render_context=render_context, event=(context or {}).get("event"), decision=decision,
            )
        if decision is not None:
            context = {**(context or {}), "decision": {key: decision.get(key) for key in ("value", "run_id", "status")}}
        values = _RenderValues({
            "automation_id": automation["id"],
            "automation_name": automation["name"],
            "project_id": automation.get("project_id") or "",
            "trigger_type": trigger_type,
            **render_context,
        })
        try:
            objective_text = automation["objective_template"].format_map(values)
        except Exception:
            objective_text = automation["objective_template"]
        try:
            request = self.objectives.request(
                objective_text,
                project_id=automation.get("project_id"),
                source=trigger_type if trigger_type in {"schedule", "event", "condition"} else "manual",
                title=automation.get("objective_title") or automation["name"],
                trigger_type=trigger_type,
                trigger_identity=trigger_identity,
                automation_id=automation["id"],
                context=context,
                dedupe_key=request_dedupe_key,
            )
        except Exception as exc:
            self._mark_firing(automation, trigger_identity, FIRING_FAILED,
                              reason=f"objective_request_failed: {exc}")
            return {"status": FIRING_FAILED}
        self._mark_firing(automation, trigger_identity, FIRING_DISPATCHED,
                          reason="", request_id=request["id"])
        self._touch_last_triggered(automation)
        try:
            self.events.publish({
                "type": "operator.automation_fired",
                "payload": {
                    "automation_id": automation["id"],
                    "automation_name": automation["name"],
                    "trigger_type": trigger_type,
                    "trigger_identity": trigger_identity,
                    "request_id": request["id"],
                    "project_id": automation.get("project_id"),
                    "notification_policy": automation.get("notification_policy"),
                },
            })
        except Exception:
            pass
        return {"status": FIRING_DISPATCHED, "request_id": request["id"], "created": request.get("created", True)}

    def _resolved_payload(self, automation: dict[str, Any], event: dict[str, Any] | None = None,
                          decision: dict[str, Any] | None = None) -> dict[str, Any]:
        action = automation["action"]
        action_payload = dict(action.get("payload") or {})
        resolved_payload = _resolve_action_payload(action_payload, self._action_scope(
            automation, event, decision, line_id=str(action.get("line_id") or ""), payload=action_payload))
        encoded = self._safe_json(resolved_payload, label="action payload")
        if len(encoded.encode("utf-8")) > _MAX_RESOLVED_PAYLOAD_BYTES:
            raise PlatformValidationError("Resolved action payload is too large.")
        return resolved_payload

    def line_variables(self, automation: dict[str, Any], *, moment: float) -> dict[str, Any]:
        """What this rule would give its line at ``moment``, without an event or a decision. Starts nothing."""
        when = self._iso_from_epoch(moment)
        return render_line_payload(self._resolved_payload(automation), line_payload_values(
            {"triggered_at": when, "due_at": when}, automation.get("trigger_config")))

    def _dispatch_action(
        self, automation: dict[str, Any], *, trigger_type: str, trigger_identity: str,
        render_context: dict[str, Any] | None = None,
        event: dict[str, Any] | None = None,
        decision: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Drive the automation's contract action directly, in the background --
        no objective request, so a step that needs no judgement never spends a
        model call.

        The actor is granted the operation's own declared capability plus the
        declaring integration's own requested capabilities: an
        operation's implementation routinely needs facades -- storage, media
        -- the tool-layer capability alone never covers, and the integration's
        own granted-capability check (the SDK's *other* principal) still
        intersects this, so the automation can never act with more authority
        than the integration itself was given.
        """
        action = automation["action"]
        try:
            resolved_payload = self._resolved_payload(automation, event, decision)
        except Exception as exc:
            self._mark_firing(automation, trigger_identity, FIRING_FAILED,
                              reason=f"action_payload_unresolved: {exc}")
            return {"status": FIRING_FAILED}
        if action.get("line_id"):
            # Loop guard: a run started by an automation carries its depth in
            # every event it publishes; refuse to extend a chain past the limit.
            depth, limit = self._chain_depth(automation, event)
            if depth > limit:
                self._mark_firing(automation, trigger_identity, FIRING_SUPPRESSED_CHAIN,
                                  reason=f"chain_depth_{depth}_over_limit_{limit}")
                return {"status": FIRING_SUPPRESSED_CHAIN}
            try:
                from app.services.line_engine import ProductionLineEngine

                values = line_payload_values(render_context or {}, automation.get("trigger_config"))
                variables = render_line_payload(resolved_payload, values)
                run = ProductionLineEngine(self.store, tenant_id=self.tenant_id).start(
                    str(action["line_id"]), variables=variables,
                    project_id=str(automation.get("project_id") or ""),
                    origin={
                        "automation_id": automation["id"], "chain_depth": depth,
                        "event_id": str((event or {}).get("id") or ""),
                    },
                )
            except Exception as exc:
                self._mark_firing(automation, trigger_identity, FIRING_FAILED, reason=f"line_action_failed: {exc}")
                return {"status": FIRING_FAILED}
            self._mark_firing(automation, trigger_identity, FIRING_DISPATCHED,
                              reason="line_action", request_id=str(run["id"]))
            self._touch_last_triggered(automation)
            try:
                self.events.publish({"type": "operator.automation_fired", "payload": {
                    "automation_id": automation["id"], "automation_name": automation["name"],
                    "trigger_type": trigger_type, "trigger_identity": trigger_identity,
                    "line_id": action["line_id"], "line_run_id": run["id"],
                    "project_id": automation.get("project_id"),
                    "notification_policy": automation.get("notification_policy"),
                }})
            except Exception:
                pass
            return {"status": FIRING_DISPATCHED, "request_id": run["id"]}
        contract = str(action.get("contract") or "")
        operation = str(action.get("operation") or "")
        payload = resolved_payload
        from app.services.operator_dispatch import find_schedulable_operation

        declared = find_schedulable_operation(contract, operation)
        if declared is None:
            self._mark_firing(automation, trigger_identity, FIRING_FAILED, reason="contract_action_unschedulable")
            return {"status": FIRING_FAILED}
        integration_id = str(declared.get("integration_id") or "")
        try:
            from app.services.integration_registry import IntegrationRegistry

            requested = IntegrationRegistry(self.store, tenant_id=self.tenant_id).get(integration_id)["requested_capabilities"]
        except Exception:
            self._mark_firing(automation, trigger_identity, FIRING_FAILED, reason="contract_action_integration_unknown")
            return {"status": FIRING_FAILED}
        actor = CapabilityActor(
            client_id=f"automation:{automation['id']}", name=f"automation:{automation['id']}",
            client_type="automation", permission_mode="restricted",
            granted_capabilities=frozenset({declared["caller_capability"], *requested}),
        )

        def on_failure(exc: BaseException) -> None:
            # The primary firing row already says "dispatched" by the time a
            # background failure can happen; a second row (never colliding,
            # since its identity carries ":error") is what makes the failure
            # visible at all.
            self._record_firing(automation, f"{trigger_identity}:error", FIRING_FAILED,
                                reason=f"contract_action_error: {exc}", request_id=None)

        try:
            from app.services import line_runner

            run_key = line_runner.run_key_for(
                contract, operation, payload,
                scope=f"automation:{automation['id']}:{trigger_identity}",
            )
            line_runner.schedule_step(
                contract=contract, operation=operation, payload=payload,
                run_key=run_key, project_id=automation.get("project_id") or "", actor=actor,
                tenant_id=self.tenant_id, store=self.store, on_failure=on_failure,
                notify_failure=False,
            )
        except Exception as exc:
            self._mark_firing(automation, trigger_identity, FIRING_FAILED, reason=f"contract_action_failed: {exc}")
            return {"status": FIRING_FAILED}
        self._mark_firing(
            automation, trigger_identity, FIRING_DISPATCHED,
            reason="contract_action", request_id=run_key,
        )
        self._touch_last_triggered(automation)
        try:
            self.events.publish({
                "type": "operator.automation_fired",
                "payload": {
                    "automation_id": automation["id"],
                    "automation_name": automation["name"],
                    "trigger_type": trigger_type,
                    "trigger_identity": trigger_identity,
                    "contract": contract,
                    "operation": operation,
                    "project_id": automation.get("project_id"),
                    "notification_policy": automation.get("notification_policy"),
                },
            })
        except Exception:
            pass
        return {"status": FIRING_DISPATCHED}

    def _failed_starts_not_noted(self, db: sqlite3.Connection) -> list[sqlite3.Row]:
        """Starts whose run failed afterwards and that have no ``:error`` entry yet.

        The database picks them out. Every start stays ``dispatched`` for good, so
        reading each run in full here made every tick slower with every start.
        """
        found: list[sqlite3.Row] = []
        for reason, table, key in (("line_action", "line_runs", "id"),
                                   ("contract_action", "contract_step_runs", "run_key")):
            try:
                found += db.execute(
                    f"""SELECT f.automation_id,f.trigger_identity,f.request_id,f.reason
                        FROM operator_automation_firings f
                        JOIN {table} r ON r.tenant_id=f.tenant_id AND r.{key}=f.request_id
                        WHERE f.tenant_id=? AND f.status=? AND f.reason=? AND f.request_id<>'' AND r.status='failed'
                          AND NOT EXISTS (SELECT 1 FROM operator_automation_firings e
                            WHERE e.tenant_id=f.tenant_id AND e.automation_id=f.automation_id
                              AND e.trigger_identity=substr(f.trigger_identity||':error',1,160))
                        ORDER BY f.triggered_at,f.id LIMIT 500""",
                    (self.tenant_id, FIRING_DISPATCHED, reason),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise  # A missing table only means that no run of this kind was ever started.
        return found

    def _reconcile_action_firings(self) -> None:
        """Surface durable action failures that arrived after dispatch."""
        try:
            from app.services import line_runner

            with self._connection() as db:
                rows = self._failed_starts_not_noted(db)
            if not rows:
                return
            automations = {item["id"]: item for item in self.list(enabled=None)}
            for row in rows:
                automation = automations.get(str(row["automation_id"]))
                if automation is None:
                    continue
                try:
                    if str(row["reason"]) == "line_action":
                        from app.services.line_engine import ProductionLineEngine

                        run = ProductionLineEngine(self.store, tenant_id=self.tenant_id).get_run(str(row["request_id"]))
                    else:
                        run = line_runner.get_run(str(row["request_id"]), tenant_id=self.tenant_id, store=self.store)
                except Exception:
                    continue
                if run.get("status") != "failed":
                    continue
                identity = f"{row['trigger_identity']}:error"
                if not self._reserve_firing(automation, identity):
                    continue
                # A failed line run sends its own message, with buttons; it is only noted here.
                self._mark_firing(automation, identity, FIRING_FAILED, notify=str(row["reason"]) != "line_action",
                                  reason=f"contract_action_error: {run.get('error') or 'step failed'}")
        except Exception:
            # The durable run remains available for the next scheduler tick.
            return

    # ---------------------------------------------------- telling the owner

    def _record_rule_error(self, automation: dict[str, Any], exc: BaseException) -> None:
        """Note, once per due time, that a rule raised. Its start is tried again at the next tick,
        so the owner is told only when it still has not started a few minutes later."""
        try:
            self._record_firing(
                automation, f"schedule:{int(float(automation['next_due_at_epoch']))}{RULE_ERROR_SUFFIX}", FIRING_FAILED,
                reason=f"rule_error: {type(exc).__name__}: {exc}", request_id=None,
                notice_delay=RULE_ERROR_NOTICE_DELAY_SECONDS)
        except Exception:
            pass  # already logged; the tick goes on with the other rules

    def _told_recently(self, automation: dict[str, Any], code: str) -> bool:
        """Whether the owner already got (or is about to get) a message about this lasting problem today."""
        with self._connection() as db:
            return db.execute(
                """SELECT 1 FROM operator_automation_firings WHERE tenant_id=? AND automation_id=?
                   AND notice_state<>'' AND reason LIKE ? AND triggered_at>datetime('now','-1 day') LIMIT 1""",
                (self.tenant_id, automation["id"], f"{code}%"),
            ).fetchone() is not None

    def _notice(self, automation: dict[str, Any], identity: str, status: str, reason: str, *, missed: int = 0) -> str:
        """The owner's message about a start that did not happen, as JSON; empty when there is none to send."""
        if status not in TOLD_STATUSES or not automation.get("name"):
            return ""
        happened, todo = explain_firing(status, reason)
        match = _LINE_IN_REASON.search(reason) if status == FIRING_SKIPPED_BUSY else None
        busy_line = self._line_name(match.group(1)) if match else ""
        if busy_line:
            happened = happened.replace("Another line was", f"Another line ({busy_line}) was")
        if status == FIRING_SKIPPED_MISSED and missed > 1:
            happened = f"This and {missed - 1} earlier planned start{'s' if missed > 2 else ''} passed" \
                       + happened.removeprefix("It passed")
        hook = _delivery_hook
        if hook is not None:
            try:
                hook(tenant_id=self.tenant_id, project_id=str(automation.get("project_id") or ""),
                     set_key=f"{automation['id']}:{identity}",
                     text=f"The rule {automation['name']} did not start: {happened}")
            except Exception:
                pass
            return ""
        planned = _SCHEDULE_IDENTITY.match(identity)
        return json.dumps({
            "rule": str(automation["name"]), "project_id": str(automation.get("project_id") or ""),
            "planned": int(planned.group(1)) if planned else None, "happened": happened, "todo": todo,
        }, ensure_ascii=False)

    def _line_name(self, line_id: str) -> str:
        try:
            with self._connection() as db:
                row = db.execute("SELECT name FROM production_lines WHERE tenant_id=? AND id=?",
                                 (self.tenant_id, line_id)).fetchone()
            return str(row["name"] or "") if row is not None else ""
        except sqlite3.OperationalError:
            return ""

    # ---------------------------------------------------------------- internals

    def _validate_trigger(self, trigger_type: str, config: Any) -> tuple[dict[str, Any], Any]:
        if not isinstance(config, dict):
            raise PlatformValidationError("Trigger config must be an object.")
        if trigger_type == "schedule":
            schedule = parse_schedule(config)
            return describe_schedule(schedule), schedule
        if trigger_type == "event":
            patterns_raw = config.get("patterns")
            if not isinstance(patterns_raw, list) or not patterns_raw:
                raise PlatformValidationError("Event automations require a 'patterns' list.")
            if len(patterns_raw) > _MAX_PATTERNS:
                raise PlatformValidationError(f"Event automations accept at most {_MAX_PATTERNS} patterns.")
            patterns: list[str] = []
            for raw in patterns_raw:
                pattern = str(raw or "").strip()
                if not _valid_event_pattern(pattern):
                    raise PlatformValidationError(
                        f"Invalid event pattern {raw!r}; use exact types, 'namespace.*', or '*'."
                    )
                if pattern not in patterns:
                    patterns.append(pattern)
            normalized: dict[str, Any] = {"patterns": patterns}
            where = _validate_where(config.get("where"))
            if where:
                normalized["where"] = where
            if config.get("max_chain_depth") is not None:
                raw_depth = config.get("max_chain_depth")
                if isinstance(raw_depth, bool) or not isinstance(raw_depth, int) or not 1 <= raw_depth <= MAX_CHAIN_DEPTH_LIMIT:
                    raise PlatformValidationError(
                        f"max_chain_depth must be a whole number from 1 to {MAX_CHAIN_DEPTH_LIMIT}."
                    )
                normalized["max_chain_depth"] = raw_depth
            return normalized, None
        return validate_condition_spec(config), None

    def _cooldown_elapsed(self, automation: dict[str, Any]) -> bool:
        cooldown = int(automation.get("cooldown_seconds") or 0)
        last_epoch = automation.get("last_triggered_epoch")
        if cooldown <= 0 or last_epoch is None:
            return True
        # Epoch-based so injected clocks and real clocks behave identically;
        # wall-clock timestamps are kept for audit display only.
        try:
            age = self.now() - float(last_epoch)
        except (TypeError, ValueError):
            return True
        return age >= cooldown

    def _advance_cursor(self, automation: dict[str, Any], now: float, schedule: Any) -> None:
        due = automation["next_due_at_epoch"]
        base = float(due) if due is not None else now
        nxt = base
        while nxt <= now:
            nxt = advance_due_at(schedule, nxt, now)
        with self._connection() as db, db:
            db.execute(
                "UPDATE operator_automations SET next_due_at_epoch=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND tenant_id=?",
                (nxt, automation["id"], self.tenant_id),
            )

    def _reserve_firing(self, automation: dict[str, Any], identity: str) -> bool:
        """Insert-before-effect dedupe: True means this caller owns the firing."""
        with self._connection() as db, db:
            try:
                db.execute(
                    """INSERT INTO operator_automation_firings
                    (id,tenant_id,automation_id,trigger_identity,status)
                    VALUES (?,?,?,?,?)""",
                    (f"fir_{secrets.token_hex(12)}", self.tenant_id, automation["id"], identity[:160], "reserved"),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def _recover_reservation(self, automation: dict[str, Any], identity: str) -> str:
        """Settle a firing left in ``reserved`` by an interrupted start.

        Returns ``settled`` (nothing to do: the firing has an outcome),
        ``pending`` (reserved moments ago; its owner may still be starting it)
        or ``reclaimed`` (this caller now owns it and must dispatch).
        """
        from app.config import get_settings

        grace = float(get_settings().operator_automation_reservation_grace_seconds)
        with self._connection() as db, db:
            row = db.execute(
                """SELECT status, CAST(strftime('%s', triggered_at) AS REAL) reserved_at
                FROM operator_automation_firings
                WHERE tenant_id=? AND automation_id=? AND trigger_identity=?""",
                (self.tenant_id, automation["id"], identity[:160]),
            ).fetchone()
        if row is None or str(row["status"]) != "reserved":
            return "settled"
        reserved_at = float(row["reserved_at"] or 0)
        if time.time() - reserved_at < grace:
            return "pending"
        started = self._run_started_since(automation, reserved_at)
        if started:
            # The line did start; only recording it was interrupted.
            self._mark_firing(automation, identity, FIRING_DISPATCHED, reason="line_action", request_id=started)
            self._touch_last_triggered(automation)
            return "settled"
        with self._connection() as db, db:
            owned = db.execute(
                """UPDATE operator_automation_firings SET triggered_at=CURRENT_TIMESTAMP
                WHERE tenant_id=? AND automation_id=? AND trigger_identity=? AND status='reserved'
                  AND CAST(strftime('%s', triggered_at) AS REAL)<=?""",
                (self.tenant_id, automation["id"], identity[:160], reserved_at),
            ).rowcount
        if owned != 1:
            return "pending"
        _log_automation_recovery(automation, identity, tenant_id=self.tenant_id)
        return "reclaimed"

    def _run_started_since(self, automation: dict[str, Any], since_epoch: float) -> str:
        """Id of a line run this automation started at or after ``since_epoch``, if any."""
        with self._connection() as db:
            try:
                rows = db.execute(
                    """SELECT run_id, detail_json FROM line_run_events
                    WHERE tenant_id=? AND event_type='run.started' AND created_at>=?
                    ORDER BY id DESC LIMIT 200""",
                    (self.tenant_id, float(since_epoch) - 1.0),
                ).fetchall()
            except sqlite3.OperationalError:
                return ""
        for row in rows:
            try:
                origin = (json.loads(str(row["detail_json"] or "{}")) or {}).get("origin") or {}
            except ValueError:
                continue
            if isinstance(origin, dict) and str(origin.get("automation_id") or "") == str(automation["id"]):
                return str(row["run_id"])
        return ""

    def _mark_firing(self, automation: dict[str, Any], identity: str, status: str, *, reason: str,
                     request_id: str | None = None, notify: bool = True) -> None:
        """Store what became of a firing. A start that did not happen queues one message to the owner with it."""
        notice = self._notice(automation, identity, status, str(reason)) if notify else ""
        with self._connection() as db, db:
            db.execute(
                """UPDATE operator_automation_firings
                SET status=?, reason=?, request_id=?,
                    notice_json=CASE WHEN notice_state='' THEN ? ELSE notice_json END,
                    notice_state=CASE WHEN notice_state='' AND ?<>'' THEN 'pending' ELSE notice_state END
                WHERE tenant_id=? AND automation_id=? AND trigger_identity=?""",
                (status, str(reason)[:MAX_REASON_CHARS], request_id, notice, notice,
                 self.tenant_id, automation["id"], identity[:160]),
            )

    def _set_firing_detail(self, automation: dict[str, Any], identity: str, detail: dict[str, Any]) -> None:
        """Keep the facts behind a firing's outcome (merged with what is there); best effort."""
        try:
            with self._connection() as db, db:
                row = db.execute(
                    "SELECT detail_json FROM operator_automation_firings WHERE tenant_id=? AND automation_id=? AND trigger_identity=?",
                    (self.tenant_id, automation["id"], identity[:160]),
                ).fetchone()
                if row is None:
                    return
                try:
                    merged = json.loads(row["detail_json"]) if row["detail_json"] else {}
                except ValueError:
                    merged = {}
                merged.update(detail)
                encoded = json.dumps(merged, sort_keys=True, default=str)
                if len(encoded.encode("utf-8")) > 8 * 1024:
                    encoded = json.dumps({"note": "detail too large to keep"})
                db.execute(
                    "UPDATE operator_automation_firings SET detail_json=? WHERE tenant_id=? AND automation_id=? AND trigger_identity=?",
                    (encoded, self.tenant_id, automation["id"], identity[:160]),
                )
        except Exception:
            return

    def _delete_state(self, automation_id: str, key: str) -> None:
        with self._connection() as db, db:
            db.execute(
                "DELETE FROM operator_automation_state WHERE tenant_id=? AND automation_id=? AND state_key=?",
                (self.tenant_id, automation_id, key),
            )

    def _record_firing(self, automation: dict[str, Any], identity: str, status: str, *, reason: str,
                       request_id: str | None, notify: bool = True, missed: int = 0, notice_delay: float = 0.0) -> None:
        notice = self._notice(automation, identity, status, str(reason), missed=missed) if notify else ""
        with self._connection() as db, db:
            db.execute(
                """INSERT OR IGNORE INTO operator_automation_firings
                (id,tenant_id,automation_id,trigger_identity,status,reason,request_id,
                 notice_json,notice_state,notice_after)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (f"fir_{secrets.token_hex(12)}", self.tenant_id, automation["id"],
                 identity[:160], status, str(reason)[:MAX_REASON_CHARS], request_id,
                 notice, "pending" if notice else "", time.time() + notice_delay if notice_delay else 0.0),
            )

    def _touch_last_triggered(self, automation: dict[str, Any]) -> None:
        with self._connection() as db, db:
            db.execute(
                """UPDATE operator_automations
                SET last_triggered_at=CURRENT_TIMESTAMP,last_triggered_epoch=?,updated_at=CURRENT_TIMESTAMP
                WHERE id=? AND tenant_id=?""",
                (self.now(), automation["id"], self.tenant_id),
            )

    def _load_state(self, automation_id: str, key: str) -> dict[str, Any]:
        with self._connection() as db:
            row = db.execute(
                "SELECT state_json FROM operator_automation_state WHERE tenant_id=? AND automation_id=? AND state_key=?",
                (self.tenant_id, automation_id, key),
            ).fetchone()
        try:
            return json.loads(row["state_json"]) if row is not None else {}
        except (TypeError, ValueError):
            return {}

    def _save_state(self, automation_id: str, key: str, state: dict[str, Any]) -> None:
        encoded = self._safe_json(state, label="automation_state")
        with self._connection() as db, db:
            db.execute(
                """INSERT INTO operator_automation_state (tenant_id,automation_id,state_key,state_json)
                VALUES (?,?,?,?)
                ON CONFLICT(tenant_id,automation_id,state_key)
                DO UPDATE SET state_json=excluded.state_json,updated_at=CURRENT_TIMESTAMP""",
                (self.tenant_id, automation_id, key, encoded),
            )

    def _public(self, row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["enabled"] = bool(value["enabled"])
        value["trigger_config"] = json.loads(value.pop("trigger_config_json") or "{}")
        value["notification_policy"] = json.loads(value.pop("notification_policy_json") or "{}")
        action_json = value.pop("action_json", "") or ""
        value["action"] = json.loads(action_json) if action_json else None
        guard_json = value.pop("guard_json", "") or ""
        value["guard"] = json.loads(guard_json) if guard_json else None
        if value.get("trigger_type") == "schedule":
            try:
                value["schedule"] = describe_schedule(parse_schedule(value["trigger_config"]))
            except PlatformValidationError:
                value["schedule"] = None
        return value

    @staticmethod
    def _validate_cooldown(value: Any) -> int:
        try:
            cooldown = int(value)
        except (TypeError, ValueError) as exc:
            raise PlatformValidationError("cooldown_seconds must be an integer.") from exc
        if not 0 <= cooldown <= MAX_COOLDOWN_SECONDS:
            raise PlatformValidationError(f"cooldown_seconds must be 0..{MAX_COOLDOWN_SECONDS}.")
        return cooldown

    @staticmethod
    def _safe_json(value: Any, *, label: str) -> str:
        try:
            encoded = json.dumps(value, sort_keys=True, default=str)
        except (TypeError, ValueError) as exc:
            raise PlatformValidationError(f"{label} must be JSON serializable.") from exc
        if len(encoded.encode("utf-8")) > 64 * 1024:
            raise PlatformValidationError(f"{label} exceeds the 64 KiB limit.")
        return encoded

    @staticmethod
    def _iso_from_epoch(epoch: float) -> str:
        from datetime import datetime, timezone as dt_timezone
        return datetime.fromtimestamp(float(epoch), tz=dt_timezone.utc).isoformat()

    def _now_iso(self) -> str:
        return self._iso_from_epoch(self.now())


# ------------------------------------------------------------- default templates

AUTOMATION_TEMPLATES: dict[str, dict[str, Any]] = {
    "daily_operations_review": {
        "name": "Daily operations review",
        "trigger_type": "schedule",
        "trigger_config": {"kind": "daily", "time": "12:00", "timezone": "UTC"},
        "objective_title": "Daily operations review",
        "objective_template": (
            "Review the last 24 hours of publication and operational "
            "results for project {project_id}. Identify important anomalies and opportunities. "
            "Do not publish, spend money or change sensitive settings without policy approval. "
            "Return a concise factual summary followed by recommendations."
        ),
    },
    "failed_publication_investigation": {
        "name": "Failed publication investigation",
        "trigger_type": "event",
        "trigger_config": {"patterns": ["job.failed"]},
        "objective_title": "Investigate failed publication",
        "objective_template": (
            "A job failed in project {project_id} (event {event_id}, type {event_type}). "
            "Inspect provider health and job state, diagnose the failure, and attempt only "
            "policy-permitted remediation. Summarize cause and resolution."
        ),
    },
}


def _load_integration_templates() -> None:
    root = Path(__file__).resolve().parents[1] / "integrations"
    for path in sorted(root.glob("*/data/automations/*.json")):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and all(key in value for key in ("name", "trigger_type", "trigger_config")):
            AUTOMATION_TEMPLATES.setdefault(path.stem, value)


_load_integration_templates()


LINE_PAYLOAD_PLACEHOLDERS = ("due_date", "due_at", "triggered_at")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}")


def _payload_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _payload_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _payload_strings(item)


def _payload_placeholders(payload: Any) -> set[str]:
    return {m.group(1) for text in _payload_strings(payload) for m in _PLACEHOLDER_RE.finditer(text)}


def _check_payload_size(encoded: str, label: str) -> None:
    """A saved action or decider payload stays within the editable limit, read at call time."""
    from app.services import runtime_limits

    limit = int(runtime_limits.get_limit(runtime_limits.AUTOMATION_PAYLOAD_BYTES))
    size = len(encoded.encode("utf-8"))
    if size > limit:
        raise PlatformValidationError(
            f"{label} must be at most {limit // 1024} KiB of JSON ({size:,} bytes given). "
            "Raise it in Settings > Limits > Automation rule payload size."
        )


def line_payload_values(render_context: dict[str, Any], trigger_config: Any) -> dict[str, str]:
    """{{due_at}} / {{triggered_at}} as UTC ISO; {{due_date}} as YYYY-MM-DD in the schedule's timezone."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    triggered = str(render_context.get("triggered_at") or "")
    due = str(render_context.get("due_at") or triggered)
    tz_name = str((trigger_config or {}).get("timezone") or "UTC") if isinstance(trigger_config, dict) else "UTC"
    due_date = ""
    try:
        moment = datetime.fromisoformat(due)
        try:
            moment = moment.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass
        due_date = moment.date().isoformat()
    except ValueError:
        pass
    return {"due_date": due_date, "due_at": due, "triggered_at": triggered}


def render_line_payload(value: Any, values: dict[str, str]) -> Any:
    if isinstance(value, str):
        return _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), value)
    if isinstance(value, dict):
        return {k: render_line_payload(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [render_line_payload(v, values) for v in value]
    return value


def create_from_template(
    service: OperatorAutomationService,
    template_key: str,
    *,
    project_id: str | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    template = AUTOMATION_TEMPLATES.get(template_key)
    if template is None:
        raise PlatformNotFoundError(f"Unknown automation template: {template_key!r}")
    payload: dict[str, Any] = {**template, "project_id": project_id}
    payload.update(overrides or {})
    return service.create(
        name=payload["name"],
        trigger_type=payload["trigger_type"],
        trigger_config=payload["trigger_config"],
        objective_template=payload["objective_template"],
        action=payload.get("action"),
        project_id=payload.get("project_id"),
        objective_title=payload.get("objective_title", ""),
        cooldown_seconds=payload.get("cooldown_seconds", 0),
        enabled=payload.get("enabled", True),
    )


# --------------------------------------------------------------- scheduler loop

def run_operator_automation_tick(
    service: OperatorAutomationService | None = None,
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> OperatorAutomationService:
    """Run one deterministic operator-automation iteration for one tenant.

    Extracted from the async loop so an existing frozen startup scheduler can
    host the tick (there must be no second scheduler loop at startup); the
    service instance is created lazily and returned for reuse by the host.
    The lazily created service is bound to ``tenant_id`` — the hosted loop
    calls this once per active tenant with a per-tenant cached instance, so
    automations of different tenants never share state.
    """
    active = service
    if active is None:
        active = OperatorAutomationService(tenant_id=tenant_id)
    elif active.tenant_id != tenant_id:
        raise ValueError(
            f"Automation service is bound to tenant {active.tenant_id!r}, not {tenant_id!r}."
        )
    active.process_deciding()
    active.process_due()
    active.process_condition_automations()
    active.process_waiting_events()
    active.drain_recent_events()
    return active


async def run_operator_automation_scheduler(
    service: OperatorAutomationService | None = None,
    *,
    tick_seconds: float | None = None,
) -> None:
    """Standalone background tick loop.

    Mirrors email_scheduler's isolation rules: one failing iteration (or a
    failing automation inside an iteration) is logged and retried on the next
    tick — never propagated, never allowed to kill sibling schedulers. Startup
    wiring hosts this tick inside run_sync_scheduler instead of creating an
    additional asyncio task here.
    """
    import asyncio

    from app.config import get_settings
    from app.services.application_logging import clear_loop_failures, log_loop_failure
    from app.workers.loop_supervision import record_loop_beat

    settings = get_settings()
    interval = tick_seconds if tick_seconds is not None else max(5.0, float(settings.operator_automation_tick_seconds))
    active = service
    if active is None:
        from app.services.operator_objectives import OperatorObjectiveService as _OOS
        active = OperatorAutomationService(objectives=_OOS())

    while True:
        try:
            # Off the event loop: a slow tick must not freeze requests or the Telegram poller.
            active = await asyncio.to_thread(run_operator_automation_tick, active)
            record_loop_beat("operator_automation_scheduler", interval_seconds=interval)
            clear_loop_failures(category="operator_automation", source="operator_automation_scheduler")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_loop_failure(
                category="operator_automation", source="operator_automation_scheduler",
                message="Operator automation iteration failed.", exc=exc, tick_seconds=interval,
            )
        await asyncio.sleep(interval)


def send_waiting_notices(*, store: PlatformStore | None = None, limit: int = 10) -> list[str]:
    """Send the queued messages about starts that did not happen; the job worker's sweep calls this.

    Each message is claimed (and its next try set) before it is sent, so two workers never send the
    same one, and one that did not arrive is tried again with growing pauses until it is too old.
    """
    import asyncio

    from app.config import get_settings
    from app.services.notification_gateway import DELIVERED, send_notification
    from app.services.operator_dispatch import default_project_for_notification
    from app.services.run_failure_channel import resend_delay

    active = store or PlatformStore()
    max_age = float(get_settings().failure_message_max_age_seconds)
    now = time.time()
    with active.connection() as db:
        OperatorAutomationService.ensure_schema(db)
        rows = [dict(row) for row in db.execute(
            """SELECT id,tenant_id,automation_id,trigger_identity,reason,notice_json,notice_tries,
                      CAST(strftime('%s',triggered_at) AS REAL) AS since
               FROM operator_automation_firings WHERE notice_state='pending' AND notice_after<=?
               ORDER BY notice_after,triggered_at LIMIT ?""", (now, max(1, int(limit)))).fetchall()]
    sent: list[str] = []

    def settle(firing_id: str, state: str) -> None:
        with active.connection() as db, db:
            db.execute("UPDATE operator_automation_firings SET notice_state=? WHERE id=? AND notice_state='pending'",
                       (state, firing_id))

    for row in rows:
        firing_id, tries = str(row["id"]), int(row["notice_tries"] or 0)
        with active.connection() as db, db:
            owned = db.execute(
                """UPDATE operator_automation_firings SET notice_tries=notice_tries+1,notice_after=?
                   WHERE id=? AND notice_state='pending' AND notice_tries=?""",
                (now + resend_delay(tries + 1), firing_id, tries)).rowcount
        if owned != 1:
            continue
        if tries and now - float(row["since"] or now) > max_age:
            settle(firing_id, "gave_up")
            continue
        if str(row["reason"]).startswith("rule_error") and _started_after_all(active, row):
            settle(firing_id, "not_needed")
            continue
        try:
            notice = json.loads(str(row["notice_json"]))
            outcome = asyncio.run(send_notification(
                tenant_id=str(row["tenant_id"]),
                project_id=default_project_for_notification(str(row["tenant_id"]), notice.get("project_id")),
                event_class="rule_failed", title="⚠️ A planned start did not happen" if notice.get("planned")
                else "⚠️ A rule could not do its work",
                body=_notice_body(notice), intent="IMMEDIATE", dedupe_key=f"rule-start:{firing_id}",
            ))
        except ValueError as exc:  # no such project, or a broken row: trying again cannot help
            _log_automation_failure({"id": row["automation_id"]}, exc, tenant_id=str(row["tenant_id"]))
            settle(firing_id, "gave_up")
            continue
        except Exception as exc:
            _log_automation_failure({"id": row["automation_id"]}, exc, tenant_id=str(row["tenant_id"]))
            continue
        if outcome.get("duplicate") or any(item.get("status") in DELIVERED for item in outcome.get("results") or []):
            settle(firing_id, "sent")
            sent.append(firing_id)
    return sent


def _started_after_all(store: PlatformStore, row: dict[str, Any]) -> bool:
    """Whether the start a rule error was about got an outcome of its own at a later tick."""
    with store.connection() as db:
        start = db.execute(
            """SELECT status FROM operator_automation_firings
               WHERE tenant_id=? AND automation_id=? AND trigger_identity=?""",
            (row["tenant_id"], row["automation_id"], str(row["trigger_identity"]).removesuffix(RULE_ERROR_SUFFIX)),
        ).fetchone()
    return start is not None and str(start["status"]) != "reserved"


def _notice_body(notice: dict[str, Any]) -> str:
    from datetime import datetime, timezone

    lines = [f"Rule: {notice['rule']}"]
    if notice.get("planned"):
        lines.append("Planned for: " + datetime.fromtimestamp(int(notice["planned"]), tz=timezone.utc)
                     .strftime("%d %b %Y, %H:%M UTC"))
    lines += [f"What happened: {notice['happened']}", f"What to do: {notice['todo']}"]
    return "\n".join(lines)


def _decision_key(trigger_identity: str) -> str:
    return f"decision:{trigger_identity}"[:200]


_START_BY_HAND = "Start the line by hand if you still need this run. The next planned start is not affected."
_CHECK_RULE = "Open the rule in the dashboard and check it. If you still need this run, start it by hand."
_CHECK_TOOL = "Check in the dashboard that the integration is installed and switched on."
# What a stored reason means, by its first word: (what happened, what to do, whether the rest is an error text).
_REASON_TEXT: dict[str, tuple[str, str, bool]] = {
    "line_action_failed": ("The line could not be started.", _CHECK_RULE, True),
    "action_payload_unresolved": ("The rule could not fill in the values it hands over.", _CHECK_RULE, True),
    "objective_request_failed": ("The task could not be handed to the assistant.", _CHECK_RULE, True),
    "contract_action_unschedulable": ("The tool this rule uses can not be used by rules.", _CHECK_TOOL, False),
    "contract_action_integration_unknown": ("The integration this rule uses was not found.", _CHECK_TOOL, False),
    "contract_action_failed": ("The task could not be put in line.", _CHECK_RULE, True),
    "contract_action_error": ("The task started, but it failed.", _CHECK_RULE, True),
    "decider_start_failed": ("The check that runs before this rule could not be started.", _CHECK_RULE, True),
    "decider_error": ("The check that runs before this rule stopped with an error.", _CHECK_RULE, True),
    "decider_run_missing": ("The check that runs before this rule is no longer there.", _CHECK_RULE, False),
    "decider_timeout": ("The check that runs before this rule took too long.", _CHECK_RULE, False),
    "decider_failed": ("The check that runs before this rule did not finish.", _CHECK_RULE, False),
    "decider_removed_while_deciding": ("The rule was changed while its check was still running.", _CHECK_RULE, False),
    "automation_disabled_while_deciding": (
        "The rule was switched off while this start was waiting.",
        "Nothing, if you did this on purpose. Otherwise switch the rule on again.", False),
    "automation_disabled_while_waiting": (
        "The rule was switched off while this start was waiting.",
        "Nothing, if you did this on purpose. Otherwise switch the rule on again.", False),
    "automation_deleted_while_deciding": (
        "The rule was deleted while this start was waiting.", "Nothing.", False),
    "event_no_longer_available": ("What set off this rule is no longer stored.", _START_BY_HAND, False),
    "evaluation_error": ("The conditions of this rule could not be checked.", _CHECK_RULE, True),
    "rule_error": ("Lynewright could not start it because of an error. It keeps trying.",
                   "Open the rule in the dashboard. If it has not started by itself, start the line by hand.", True),
    "vps_busy": (f"Another line was working the whole time, so this start was given up after "
                 f"{BUSY_MAX_WAIT_SECONDS // 3600} hours.", _START_BY_HAND, False),
    "missed_window": ("It passed while Lynewright was not running or was busy with other work.",
                      "Nothing, if a later start is enough. Otherwise start the line by hand.", False),
}


def explain_firing(status: str, reason: str) -> tuple[str, str]:
    """(what happened, what to do) for a start that did not happen, in plain words."""
    if status == FIRING_SUPPRESSED_CHAIN:
        return ("Rules were starting each other one after the other, so Lynewright stopped it before it became a loop.",
                "Nothing, if this was not meant to go on. Otherwise raise the chain limit of the rule.")
    code, _, rest = str(reason or "").partition(":")
    happened, todo, has_error = _REASON_TEXT.get(
        code.strip(), ("The start failed.", _CHECK_RULE, True))
    if has_error and rest.strip():
        from app.services.run_failure_channel import readable_error

        happened += f" The reason given was: {readable_error(rest).rstrip('.')}."
    return happened, todo


_FIRING_TEXT = {
    "reserved": "Being started.",
    FIRING_SUPPRESSED_COOLDOWN: "Not started: the automation's cooldown was still active.",
    FIRING_SKIPPED_MISSED: "Skipped: this scheduled time passed while the scheduler was not running; only the latest missed time is run.",
    FIRING_WAITING_BUSY: "Waiting: another line run is working; it starts when the server is free.",
    FIRING_SKIPPED_BUSY: f"Skipped: the server stayed busy for {BUSY_MAX_WAIT_SECONDS // 3600} hours.",
    FIRING_SUPPRESSED_CHAIN: "Not started: this would extend a chain of automation-started runs past its limit (loop protection).",
    FIRING_DECIDING: "Deciding: the decider line is running; the action starts if it says yes.",
}


def describe_firing(firing: dict[str, Any]) -> str:
    """One sentence saying what happened to a firing and why."""
    status = str(firing.get("status") or "")
    reason = str(firing.get("reason") or "")
    request = str(firing.get("request_id") or "")
    tail = reason.split(": ", 1)[1] if ": " in reason else ""
    if status == FIRING_DISPATCHED:
        if reason == "line_action":
            return f"Started line run {request}." if request else "Started a line run."
        if reason == "contract_action":
            return "Started the operation."
        return f"Requested objective {request}." if request else "Requested the objective."
    if status == FIRING_SKIPPED_GUARD:
        return "Not started: the guard conditions did not hold" + (f" ({tail})." if tail else ".")
    if status == FIRING_DECLINED:
        return "Not started: the decider said no" + (f" ({tail})." if tail else ".")
    if status == FIRING_FAILED:
        return "Failed: " + explain_firing(status, reason)[0] if reason else "Failed."
    if status in {FIRING_WAITING_BUSY, FIRING_SKIPPED_BUSY} and tail:
        return _FIRING_TEXT[status][:-1] + f" ({tail})."
    if status == FIRING_DECIDING and request:
        return f"Deciding: decider run {request} is working; the action starts if it says yes."
    return _FIRING_TEXT.get(status, status or "Unknown.")


def _validate_where(raw: Any) -> list[dict[str, Any]]:
    """Normalize an event trigger's optional ``where`` filter.

    A flat list of clauses, all of which must hold:

        [{"path": "payload.line_id", "op": "eq", "value": "daily-report"},
         {"path": "payload.status", "op": "in", "value": ["failed", "rejected"]}]
    """
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > _MAX_WHERE_CLAUSES:
        raise PlatformValidationError(f"'where' must be a list of at most {_MAX_WHERE_CLAUSES} clauses.")
    clauses: list[dict[str, Any]] = []
    for item in raw:
        clause = item if isinstance(item, dict) else {}
        path = str(clause.get("path") or "").strip()
        if not _WHERE_PATH.fullmatch(path):
            raise PlatformValidationError(
                f"Invalid where path {clause.get('path')!r}; use type, project_id or payload.<field>."
            )
        operator = str(clause.get("op") or "eq").strip().lower()
        if operator not in WHERE_OPERATORS:
            raise PlatformValidationError(
                f"Unknown where operator {operator!r}; allowed: {', '.join(WHERE_OPERATORS)}."
            )
        if "value" not in clause:
            raise PlatformValidationError("Each where clause needs a value.")
        value = clause["value"]
        if operator == "in" and not isinstance(value, list):
            raise PlatformValidationError("The 'in' operator needs a list value.")
        clauses.append({"path": path, "op": operator, "value": value})
    return clauses


def _lookup(source: Any, path: str) -> Any:
    value = source
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _where_matches(where: Any, event: dict[str, Any]) -> bool:
    """Every clause must hold; a missing field never matches."""
    if not isinstance(where, list):
        return True
    for clause in where:
        if not isinstance(clause, dict):
            return False
        observed = _lookup(event, str(clause.get("path") or ""))
        if compare_value(observed, str(clause.get("op") or "eq"), clause.get("value")) is not True:
            return False
    return True


def _action_reference_paths(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [path for item in value.values() for path in _action_reference_paths(item)]
    if isinstance(value, list):
        return [path for item in value for path in _action_reference_paths(item)]
    if isinstance(value, str):
        return [match.group(1) for match in _ACTION_REF.finditer(value)]
    return []


def _reference_value(scope: dict[str, Any], path: str) -> Any:
    optional = path.endswith("?")
    clean = path[:-1] if optional else path
    if clean.startswith(_HISTORY_PREFIXES):
        # Always a list (empty before the first finished run), so never "missing".
        return list((scope.get("history") or {}).get(clean, []))
    value = _lookup(scope, clean)
    if value is None and not optional:
        raise PlatformValidationError(f"No value for {{{{{path}}}}}")
    return value


def _resolve_action_payload(value: Any, scope: dict[str, Any]) -> Any:
    """Fill ``{{event...}}`` / ``{{automation...}}`` references in a payload.

    A string that is exactly one reference keeps the referenced value's type;
    references inside longer text are written as text. End a path with ``?``
    to accept a missing value.
    """
    if isinstance(value, dict):
        return {str(key): _resolve_action_payload(item, scope) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_action_payload(item, scope) for item in value]
    if not isinstance(value, str):
        return value
    whole = _ACTION_REF.fullmatch(value)
    if whole:
        return _reference_value(scope, whole.group(1))

    def text(match: re.Match[str]) -> str:
        found = _reference_value(scope, match.group(1))
        if isinstance(found, list):
            return ", ".join(str(item) for item in found)
        return "" if found is None else str(found)

    return _ACTION_REF.sub(text, value)


def _matches_pattern(pattern: str, event_type: str) -> bool:
    """Exact/prefix matching consistent with IntegrationAutomationBridge._matches."""
    return pattern == "*" or pattern == event_type or (
        pattern.endswith(".*") and event_type.startswith(pattern[:-1])
    )


def _valid_event_pattern(pattern: str) -> bool:
    if pattern == "*":
        return True
    body = pattern[:-2] if pattern.endswith(".*") else pattern
    if not body or len(pattern) > 100:
        return False
    parts = body.split(".")
    return all(part and part.replace("_", "a").replace("-", "a").isalnum() and part[0].isalpha() for part in parts)


__all__ = [
    "AUTOMATION_TEMPLATES",
    "FIRING_DECIDING",
    "FIRING_DECLINED",
    "FIRING_DISPATCHED",
    "FIRING_SKIPPED_GUARD",
    "describe_firing",
    "OperatorAutomationService",
    "TRIGGER_TYPES",
    "attach_default_event_listener",
    "create_from_template",
    "run_operator_automation_scheduler",
]


def attach_default_event_listener(bus: Any, service: OperatorAutomationService | None = None) -> Callable[[], None]:
    """Wire operator automations to a live CoreEventBus (used by main.py)."""
    active = service
    if active is None:
        active = OperatorAutomationService()
    unsubscribe = active.attach_event_listener(bus)

    def stop() -> None:
        try:
            unsubscribe()
        except Exception:
            pass

    return stop
