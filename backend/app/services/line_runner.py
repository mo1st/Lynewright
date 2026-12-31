"""Durable, provider-neutral execution for stepped contract operations."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable

from app.services.platform_services import PlatformOperationError, PlatformStore, PlatformValidationError
from app.services.tenant_schema import DEFAULT_TENANT_ID


MAX_ARGUMENT_BYTES = 256 * 1024
MAX_RETRIES = 3
MAX_STEPS = 200
DEFAULT_LEASE_SECONDS = 120
_SCHEMA_LOCK = threading.RLock()
_DB_LOCK = threading.RLock()
_TRANSIENT_CATEGORIES = frozenset({
    "RATE_LIMITED", "PROVIDER_UNAVAILABLE", "CONNECTION_FAILED", "TIMEOUT",
})
_InvokeFn = Callable[[str, str, dict[str, Any], str, Any], Any]
POLL_TRANSIENT_RETRIES = 10
# Errors that only say the remote side was briefly unreachable (restart, proxy hiccup).
_TRANSIENT_TEXT = re.compile(
    r"HTTP (?:408|425|429|500|502|503|504)\b|bad gateway|service unavailable|gateway time-?out|"
    r"connection (?:refused|reset|aborted)|temporarily unavailable|timed out|remote end closed|"
    r"outbound http request failed\.",
    re.IGNORECASE,
)


# A step *result* that says the remote side is healthy but has no room for one more job right now.
# A raised error is judged by ``integration_operations.refused_before_start`` instead.
_BUSY_TEXT = re.compile(r"HTTP 429\b|admission_rejected", re.IGNORECASE)
_RATE_LIMIT_TEXT = re.compile(r"HTTP 429\b", re.IGNORECASE)


def busy_wait() -> tuple[float, float]:
    """``(recheck, limit)`` seconds a step waits in line while the remote side is full."""
    from app.config import get_settings

    settings = get_settings()
    return float(settings.line_busy_recheck_seconds), float(settings.line_busy_max_wait_seconds)


def poll_delay(pacing: Any, polls_done: int) -> float:
    """Seconds to wait before the next status check of a job that is still running.

    ``pacing`` is ``[initial, ceiling, multiplier]``. The first check is immediate;
    each later one waits longer, up to the ceiling, so a long job costs few checks.
    """
    try:
        initial, ceiling, multiplier = (float(value) for value in pacing)
    except (TypeError, ValueError):
        return 0.0
    if polls_done < 1 or initial <= 0:
        return 0.0
    try:
        delay = initial * max(1.0, multiplier) ** (polls_done - 1)
    except OverflowError:
        delay = ceiling
    return max(0.0, min(delay, max(initial, ceiling)))


def poll_pacing(overrides: Any = None) -> list[float]:
    """``[initial, ceiling, multiplier]``: the configured pace, with a stage's own values on top.

    ``overrides`` may carry ``poll_interval_seconds`` and ``poll_interval_max_seconds``.
    The settings are read at call time, so a step queued before a settings change
    simply follows the new pace; nothing about the pace is stored with the step.
    """
    from app.config import get_settings

    settings = get_settings()

    def chosen(field: str, default: float) -> float:
        value = overrides.get(field) if isinstance(overrides, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return max(0.0, float(default))
        return max(0.0, float(value))

    initial = chosen("poll_interval_seconds", settings.line_poll_interval_seconds)
    ceiling = chosen("poll_interval_max_seconds", settings.line_poll_interval_max_seconds)
    return [initial, max(initial, ceiling), float(settings.line_poll_interval_multiplier)]


def _signal_work() -> None:
    """Wake the in-process job worker, if there is one; never a reason to fail a caller."""
    try:
        from app.workers.work_signal import signal_work

        signal_work()
    except Exception:
        pass


def _json(value: Any, *, label: str) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise PlatformValidationError(f"Contract step {label} must be JSON serializable.") from exc
    if len(encoded.encode("utf-8")) > MAX_ARGUMENT_BYTES:
        raise PlatformValidationError(f"Contract step {label} exceeds the 256 KiB limit.")
    return encoded


def run_key_for(contract: str, operation: str, payload: dict[str, Any], *, scope: str = "") -> str:
    """Return a stable key for one stepped run and optional caller scope."""
    identity = _json([str(contract), str(operation), payload, str(scope)], label="identity")
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _actor_dict(actor: Any) -> dict[str, Any]:
    if actor is None:
        return {}
    return {
        "client_id": str(getattr(actor, "client_id", "")),
        "name": str(getattr(actor, "name", "")),
        "client_type": str(getattr(actor, "client_type", "")),
        "permission_mode": str(getattr(actor, "permission_mode", "")),
        "granted_capabilities": sorted(str(item) for item in (getattr(actor, "granted_capabilities", ()) or ())),
        "enabled": bool(getattr(actor, "enabled", True)),
        "internal": bool(getattr(actor, "internal", False)),
        "authorization_id": str(getattr(actor, "authorization_id", "")),
        "tenant_id": str(getattr(actor, "tenant_id", "")),
        "project_ids": list(getattr(actor, "project_ids", ()) or ()),
        "on_behalf_of": str(getattr(actor, "on_behalf_of", "")),
    }


def _actor_from(value: dict[str, Any], *, tenant_id: str = '', project_id: str = '') -> Any:
    if not value:
        return None
    from app.services.platform_capabilities import CapabilityActor

    if tenant_id and value.get('tenant_id') and value['tenant_id'] != tenant_id:
        raise PlatformOperationError('Queued operation actor belongs to a different tenant.')
    projects = tuple(str(item) for item in value.get('project_ids', []))
    if project_id and projects and project_id not in projects:
        raise PlatformOperationError('Queued operation actor does not authorize this project.')

    return CapabilityActor(
        client_id=str(value.get("client_id") or ""),
        name=str(value.get("name") or ""),
        client_type=str(value.get("client_type") or ""),
        permission_mode=str(value.get("permission_mode") or ""),
        granted_capabilities=frozenset(str(item) for item in (value.get("granted_capabilities") or ())),
        enabled=bool(value.get("enabled", True)),
        internal=bool(value.get("internal", False)),
        authorization_id=str(value.get("authorization_id") or ""),
        tenant_id=str(value.get("tenant_id") or tenant_id),
        project_ids=projects or ((project_id,) if project_id else ()),
        on_behalf_of=str(value.get("on_behalf_of") or ""),
    )


def _result_json(value: Any) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        encoded = "{}"
    if len(encoded.encode("utf-8")) > MAX_ARGUMENT_BYTES:
        status = str(value.get("status") or "") if isinstance(value, dict) else ""
        return json.dumps({"status": status, "truncated": True}, separators=(",", ":"))
    return encoded


class ContractStepRunStore:
    """SQLite queue with one fenced, recoverable row per stepped run."""

    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str = DEFAULT_TENANT_ID) -> None:
        self.store = store or PlatformStore()
        self.tenant_id = str(tenant_id or DEFAULT_TENANT_ID)
        with self._connection() as db:
            self.ensure_schema(db)

    @contextmanager
    def _connection(self):
        with _DB_LOCK:
            with self.store.connection() as db:
                yield db

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        with _SCHEMA_LOCK:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS contract_step_runs (
                    tenant_id TEXT NOT NULL,
                    run_key TEXT NOT NULL,
                    contract TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    project_id TEXT NOT NULL DEFAULT '',
                    actor_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'queued',
                    worker_id TEXT NOT NULL DEFAULT '',
                    claim_token TEXT NOT NULL DEFAULT '',
                    lease_expires_at REAL NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL DEFAULT 0,
                    step_index INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    max_steps INTEGER NOT NULL DEFAULT 200,
                    resume_requested INTEGER NOT NULL DEFAULT 0,
                    notify_failure INTEGER NOT NULL DEFAULT 1,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tenant_id, run_key)
                );
                CREATE INDEX IF NOT EXISTS contract_step_runs_ready
                    ON contract_step_runs (tenant_id, status, available_at, created_at);
                -- The host worker looks for work of every tenant, many times a minute. These two hold
                -- only the few open steps, so that look never reads the finished ones.
                CREATE INDEX IF NOT EXISTS contract_step_runs_queued
                    ON contract_step_runs (available_at, created_at, run_key) WHERE status='queued';
                CREATE INDEX IF NOT EXISTS contract_step_runs_leased
                    ON contract_step_runs (lease_expires_at) WHERE status='running';
                """
            )
            columns = {str(row[1]) for row in db.execute("PRAGMA table_info(contract_step_runs)").fetchall()}
            if "metadata_json" not in columns:
                db.execute("ALTER TABLE contract_step_runs ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}' ")
            if "busy_since" not in columns:
                try:
                    db.execute("ALTER TABLE contract_step_runs ADD COLUMN busy_since REAL NOT NULL DEFAULT 0")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
            if "retry_at" not in columns:
                try:
                    # When a retry planned for later is due; 0 for every other step.
                    db.execute("ALTER TABLE contract_step_runs ADD COLUMN retry_at REAL NOT NULL DEFAULT 0")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
            if "manual_retry_count" not in columns:
                try:
                    db.execute("ALTER TABLE contract_step_runs ADD COLUMN manual_retry_count INTEGER NOT NULL DEFAULT 0")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise

    def schedule(
        self,
        *,
        contract: str,
        operation: str,
        payload: dict[str, Any],
        run_key: str,
        project_id: str,
        actor: Any,
        retry: bool = False,
        resume: bool = False,
        notify_failure: bool = True,
        metadata: dict[str, Any] | None = None,
        delay_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """Queue a step. ``delay_seconds`` holds a newly queued or retried step back before a worker may claim it."""
        contract, operation = str(contract or "").strip(), str(operation or "").strip()
        run_key = str(run_key or "").strip()
        if not contract or not operation or not run_key:
            raise PlatformValidationError("Contract, operation, and run_key are required.")
        if len(run_key) > 256:
            raise PlatformValidationError("run_key exceeds 256 characters.")
        payload_json = _json(payload, label="payload")
        actor_json = _json(_actor_dict(actor), label="actor")
        metadata_json = _json(metadata or {}, label="metadata")
        project_id = str(project_id or "")
        now = time.time()
        due = now + max(0.0, float(delay_seconds or 0))
        retry_at = due if retry and due > now else 0
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM contract_step_runs WHERE tenant_id=? AND run_key=?",
                (self.tenant_id, run_key),
            ).fetchone()
            matched_by_payload = False
            # A resume must reach the run that is actually waiting. The key it
            # names can belong to an earlier, already finished row for the same
            # payload (a review approval would find a succeeded row and stop, and
            # the waiting run would never continue), so fall back to the payload.
            if resume and (row is None or str(row["status"]) not in {"waiting", "running"}):
                waiting = db.execute(
                    """SELECT * FROM contract_step_runs WHERE tenant_id=? AND contract=? AND operation=?
                       AND payload_json=? AND status IN ('waiting','running')
                       ORDER BY updated_at DESC,created_at DESC,run_key LIMIT 1""",
                    (self.tenant_id, contract, operation, payload_json),
                ).fetchone()
                if waiting is not None:
                    row = waiting
                    run_key = str(row["run_key"])
                    matched_by_payload = True
            if row is None and resume:
                row = db.execute(
                    """SELECT * FROM contract_step_runs WHERE tenant_id=? AND contract=? AND operation=?
                       AND payload_json=? AND status IN ('waiting','running')
                       ORDER BY updated_at DESC,created_at DESC,run_key LIMIT 1""",
                    (self.tenant_id, contract, operation, payload_json),
                ).fetchone()
                if row is not None:
                    run_key = str(row["run_key"])
                    matched_by_payload = True
            created = row is None
            retried_from = ""
            if row is None:
                db.execute(
                    """INSERT INTO contract_step_runs
                    (tenant_id,run_key,contract,operation,payload_json,project_id,actor_json,
                     status,available_at,retry_at,max_retries,max_steps,notify_failure,metadata_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,'queued',?,?,?,?,?,?,?,?)""",
                    (self.tenant_id, run_key, contract, operation, payload_json, project_id, actor_json,
                     due, retry_at, MAX_RETRIES, MAX_STEPS, int(notify_failure),
                     metadata_json, now, now),
                )
            else:
                if (
                    str(row["contract"]) != contract
                    or str(row["operation"]) != operation
                    or str(row["payload_json"]) != payload_json
                    or (not matched_by_payload and str(row["project_id"] or "") != project_id)
                    or (not matched_by_payload and str(row["metadata_json"] or "{}") != metadata_json)
                ):
                    db.rollback()
                    raise PlatformValidationError("run_key was reused with different contract step data.")
                status = str(row["status"])
                if retry and status in {"failed", "succeeded", "cancelled"}:
                    # A retry must never be a silent no-op. A 'succeeded' row is seen when the line
                    # stage failed later than this step (an async submit succeeded, then its poll
                    # failed): run the step again with the same payload, so an idempotent executor
                    # hands back the job it already holds.
                    db.execute(
                        """UPDATE contract_step_runs SET status='queued',actor_json=?,worker_id='',claim_token='',
                           lease_expires_at=0,available_at=?,retry_at=?,step_index=0,attempts=0,retry_count=0,resume_requested=0,
                           result_json=NULL,error='',notify_failure=?,updated_at=?,manual_retry_count=manual_retry_count+1,busy_since=0
                           WHERE tenant_id=? AND run_key=? AND status=?""",
                        (actor_json, due, retry_at, int(notify_failure), now, self.tenant_id, run_key, status),
                    )
                    retried_from = status
                elif resume and status == "waiting":
                    db.execute(
                        """UPDATE contract_step_runs SET status='queued',actor_json=?,worker_id='',claim_token='',
                           lease_expires_at=0,available_at=?,step_index=step_index+1,attempts=0,retry_count=0,
                           resume_requested=0,result_json=NULL,error='',updated_at=?
                           WHERE tenant_id=? AND run_key=? AND status='waiting'""",
                        (actor_json, now, now, self.tenant_id, run_key),
                    )
                elif resume and status == "running":
                    db.execute(
                        """UPDATE contract_step_runs SET actor_json=?,resume_requested=1,updated_at=?
                           WHERE tenant_id=? AND run_key=? AND status='running'""",
                        (actor_json, now, self.tenant_id, run_key),
                    )
            db.commit()
        _signal_work()
        value = self.get(run_key)
        value["created"] = created
        if retry:
            # "requeued" tells the caller the retry really queued work; an already active row
            # (queued/running/waiting) is left alone and reported as such, never silently.
            value["retried_from"] = retried_from
            value["retry_outcome"] = "requeued" if retried_from or created else f"already_{value['status']}"
        return value

    def get(self, run_key: str) -> dict[str, Any]:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM contract_step_runs WHERE tenant_id=? AND run_key=?",
                (self.tenant_id, str(run_key)),
            ).fetchone()
        if row is None:
            raise PlatformOperationError("Contract step run was not found.")
        return self._public(row)

    def claim_next_for_worker(self, *, worker_id: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Any] | None:
        """Host worker only: select a tenant, then use its ordinary fenced claim."""
        now = time.time()
        with self._connection() as db:
            candidate = db.execute(
                """SELECT tenant_id FROM (
                     SELECT tenant_id,available_at,created_at,run_key FROM contract_step_runs
                       WHERE status='queued' AND available_at<=?
                     UNION ALL
                     SELECT tenant_id,available_at,created_at,run_key FROM contract_step_runs
                       WHERE status='running' AND lease_expires_at>0 AND lease_expires_at<=?
                   ) ORDER BY available_at,created_at,run_key LIMIT 1""", (now, now),
            ).fetchone()
        if candidate is None:
            return None
        return ContractStepRunStore(self.store, tenant_id=candidate['tenant_id']).claim_next(
            worker_id=worker_id, lease_seconds=lease_seconds)

    def claim_next(self, *, worker_id: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Any] | None:
        if not str(worker_id or "").strip():
            raise PlatformValidationError("Contract step claims require a worker id.")
        lease = max(10, min(int(lease_seconds), 900))
        now = time.time()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT * FROM contract_step_runs WHERE tenant_id=? AND (
                   (status='queued' AND available_at<=?) OR
                   (status='running' AND lease_expires_at>0 AND lease_expires_at<=?)
                   ) ORDER BY available_at,created_at,run_key LIMIT 1""",
                (self.tenant_id, now, now),
            ).fetchone()
            if row is None:
                db.commit()
                return None
            run_key = str(row["run_key"])
            token = secrets.token_urlsafe(24)
            changed = db.execute(
                """UPDATE contract_step_runs SET status='running',worker_id=?,claim_token=?,lease_expires_at=?,
                   attempts=attempts+1,updated_at=? WHERE tenant_id=? AND run_key=? AND
                   ((status='queued' AND available_at<=?) OR (status='running' AND lease_expires_at<=?))""",
                (worker_id, token, now + lease, now, self.tenant_id, run_key, now, now),
            ).rowcount
            if changed != 1:
                db.rollback()
                return None
            db.commit()
            claimed = db.execute(
                "SELECT * FROM contract_step_runs WHERE tenant_id=? AND run_key=?",
                (self.tenant_id, run_key),
            ).fetchone()
        value = self._public(claimed)
        value.update(
            claim_token=token,
            payload=json.loads(str(claimed["payload_json"])),
            actor=_actor_from(json.loads(str(claimed["actor_json"] or "{}")),
                              tenant_id=self.tenant_id, project_id=str(claimed['project_id'] or '')),
        )
        return value

    def heartbeat(self, run_key: str, *, worker_id: str, claim_token: str, lease_seconds: int) -> bool:
        now = time.time()
        lease = max(10, min(int(lease_seconds), 900))
        with self._connection() as db, db:
            updated = db.execute(
                """UPDATE contract_step_runs SET lease_expires_at=?,updated_at=?
                   WHERE tenant_id=? AND run_key=? AND status='running' AND worker_id=? AND claim_token=?""",
                (now + lease, now, self.tenant_id, str(run_key), str(worker_id), str(claim_token)),
            ).rowcount
        return updated == 1

    def complete_step(
        self, run: dict[str, Any], *, worker_id: str, result: Any, max_retries: int = MAX_RETRIES,
    ) -> dict[str, Any] | None:
        status = str(result.get("status") or "").strip().lower() if isinstance(result, dict) else ""
        result_json = _result_json(result)
        now = time.time()
        waiting = status in {"waiting", "awaiting_review", "awaiting_choice", "waiting_review", "waiting_external"}
        stop_after_one = bool((run.get("metadata") or {}).get("stop_after_one"))
        is_running = status == "running" and not stop_after_one
        explicit_failure = status in {"failed", "failure", "error"}
        message = ""
        next_status = "succeeded"
        step_index = int(run.get("step_index") or 0)
        retry_count = int(run.get("retry_count") or 0)
        if is_running and step_index + 1 >= int(run.get("max_steps") or MAX_STEPS):
            explicit_failure = True
            message = f"Step limit of {int(run.get('max_steps') or MAX_STEPS)} reached."
        if explicit_failure and not message and isinstance(result, dict):
            busy_text = result.get("last_error") or result.get("error") or ""
            if isinstance(busy_text, dict):
                busy_text = busy_text.get("message") or ""
            if _BUSY_TEXT.search(str(busy_text)):
                in_line = self._wait_in_line(run, worker_id=worker_id, reason=str(busy_text))
                if in_line is not None:
                    return in_line
        if explicit_failure:
            result_retryable = isinstance(result, dict) and result.get("retryable") is True
            retry_limit = int(run.get("max_retries") or max_retries)
            polling = str((run.get("metadata") or {}).get("phase") or "").startswith("poll")
            if polling and isinstance(result, dict) and not result_retryable:
                error_text = result.get("last_error") or result.get("error") or ""
                if isinstance(error_text, dict):
                    error_text = error_text.get("message") or ""
                result_retryable = bool(_TRANSIENT_TEXT.search(str(error_text)))
            if polling and result_retryable:
                retry_limit = max(retry_limit, POLL_TRANSIENT_RETRIES)
            if result_retryable and retry_count < retry_limit:
                retry_count += 1
                next_status = "queued"
            else:
                next_status = "failed"
                retry_count = retry_count + 1 if result_retryable else max(1, retry_count)
                if not message:
                    last_error = result.get("last_error") if isinstance(result, dict) else None
                    if isinstance(last_error, dict):
                        last_error = last_error.get("message")
                    message = str(last_error or (result.get("error") if isinstance(result, dict) else "") or status)[:500]
        elif waiting:
            next_status = "waiting"
        elif is_running:
            next_status = "queued"
        requeue_delay = 0.0
        if is_running and isinstance(result, dict):
            try:
                requeue_delay = max(0.0, min(float(result.get("requeue_after_seconds") or 0), 300.0))
            except (TypeError, ValueError):
                requeue_delay = 0.0
            if not requeue_delay and str((run.get("metadata") or {}).get("phase") or "").startswith("poll"):
                # A status check answered "still running" without saying when to ask again.
                requeue_delay = poll_delay(poll_pacing((run.get("metadata") or {}).get("poll_pacing")), step_index + 1)
        delay = (
            min(300.0, 2.0 ** (retry_count - 1) * 5.0)
            if explicit_failure and next_status == "queued"
            else requeue_delay if is_running else 0.0
        )
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT resume_requested FROM contract_step_runs WHERE tenant_id=? AND run_key=? AND status='running' AND worker_id=? AND claim_token=?",
                (self.tenant_id, str(run["run_key"]), worker_id, str(run.get("claim_token") or "")),
            ).fetchone()
            if row is None:
                db.rollback()
                return None
            resume_requested = bool(row["resume_requested"])
            if waiting and resume_requested:
                next_status = "queued"
            updated = db.execute(
                """UPDATE contract_step_runs SET status=?,worker_id='',claim_token='',lease_expires_at=0,
                   available_at=?,step_index=step_index+?,attempts=0,retry_count=?,resume_requested=0,
                   busy_since=CASE WHEN ? THEN busy_since ELSE 0 END,
                   result_json=?,error=?,updated_at=? WHERE tenant_id=? AND run_key=? AND status='running'
                   AND worker_id=? AND claim_token=?""",
                (next_status, now + delay, int(next_status == "queued" and not explicit_failure),
                 retry_count if explicit_failure else 0, int(explicit_failure), result_json, message, now,
                 self.tenant_id, str(run["run_key"]), worker_id, str(run.get("claim_token") or "")),
            ).rowcount
            db.commit()
        if updated != 1:
            return None
        return self.get(str(run["run_key"]))

    def cancel(self, run_key: str) -> bool:
        now = time.time()
        with self._connection() as db, db:
            changed = db.execute(
                """UPDATE contract_step_runs SET status='cancelled',worker_id='',claim_token='',
                   lease_expires_at=0,updated_at=? WHERE tenant_id=? AND run_key=?
                   AND status IN ('queued','running','waiting')""",
                (now, self.tenant_id, str(run_key)),
            ).rowcount
        return changed == 1

    def _wait_in_line(self, run: dict[str, Any], *, worker_id: str, reason: str) -> dict[str, Any] | None:
        """Requeue a step that was turned away before it started (no room, or its runner is away).

        Nothing was started, so asking again is safe and is not an error retry: the
        step keeps its retry budget and asks again every recheck interval until the
        configured limit has passed since the first refusal. After that it returns
        None and the usual retry rules apply. The remote side's own ``reason`` is kept
        on the step. A status check never waits here: it has its own retry budget.

        The answer carries ``waiting_in_line``: "first" for the first refusal, then "again".
        """
        if str((run.get("metadata") or {}).get("phase") or "").startswith("poll"):
            return None
        recheck, limit = busy_wait()
        now = time.time()
        with self._connection() as db, db:
            updated = db.execute(
                """UPDATE contract_step_runs SET status='queued',worker_id='',claim_token='',lease_expires_at=0,
                   available_at=?,step_index=step_index+1,max_steps=max_steps+1,attempts=0,error=?,updated_at=?,
                   busy_since=CASE WHEN busy_since>0 THEN busy_since ELSE ? END
                   WHERE tenant_id=? AND run_key=? AND status='running' AND worker_id=? AND claim_token=?
                   AND (busy_since=0 OR ?-busy_since<?)""",
                (now + recheck, reason[:500], now, now, self.tenant_id, str(run["run_key"]), worker_id,
                 str(run.get("claim_token") or ""), now, limit),
            ).rowcount
        if updated != 1:
            return None
        return {**self.get(str(run["run_key"])), "waiting_in_line": "again" if run.get("busy_since") else "first"}

    def wait_for_release(self, run: dict[str, Any], *, worker_id: str) -> bool:
        """Put a planned retry back while its line run is held: it is new work, so it starts after the release.

        A run that ended or went on without this step no longer wants the retry: it is cancelled.
        A retry that may start is an ordinary step from then on, also when a hold follows.
        """
        if not run.get("retry_at"):
            return False
        metadata = run.get("metadata") or {}
        now = time.time()
        claim = (self.tenant_id, str(run["run_key"]), worker_id, str(run.get("claim_token") or ""))
        own = "tenant_id=? AND run_key=? AND status='running' AND worker_id=? AND claim_token=?"
        with self._connection() as db, db:
            if metadata.get("line_run_id") and metadata.get("phase") == "start" and db.execute(
                f"""UPDATE contract_step_runs SET status='queued',worker_id='',claim_token='',lease_expires_at=0,
                    available_at=?,attempts=0,updated_at=? WHERE {own}
                    AND EXISTS (SELECT 1 FROM line_runs WHERE tenant_id=? AND id=? AND held_at IS NOT NULL)""",
                (now + busy_wait()[0], now, *claim, self.tenant_id, str(metadata["line_run_id"])),
            ).rowcount:
                return True
            if metadata.get("line_run_id") and metadata.get("item_index") is None and db.execute(
                f"""UPDATE contract_step_runs SET status='cancelled',worker_id='',claim_token='',lease_expires_at=0,
                    updated_at=? WHERE {own}
                    AND EXISTS (SELECT 1 FROM line_runs r LEFT JOIN line_stage_runs s
                                  ON s.tenant_id=r.tenant_id AND s.run_id=r.id AND s.stage_id=?
                                WHERE r.tenant_id=? AND r.id=? AND (r.status<>'running' OR r.current_stage<>?
                                  OR COALESCE(s.runner_key,'')<>contract_step_runs.run_key))""",
                (now, *claim, str(metadata.get("stage_id") or ""), self.tenant_id, str(metadata["line_run_id"]),
                 str(metadata.get("stage_id") or "")),
            ).rowcount:
                return True
            db.execute(f"UPDATE contract_step_runs SET retry_at=0 WHERE {own}", claim)
        return False

    def fail_or_retry(
        self, run: dict[str, Any], *, worker_id: str, error: BaseException,
    ) -> tuple[dict[str, Any] | None, bool]:
        from app.services.integration_operations import refused_before_start

        message = str(error)
        if refused_before_start(error):
            in_line = self._wait_in_line(run, worker_id=worker_id, reason=message)
            if in_line is not None:
                return in_line, False
            busy_since = float(run.get("busy_since") or 0)
            if busy_since:
                from app.services.run_failure_channel import waited_in_line

                message = waited_in_line(time.time() - busy_since, message)
        retryable = _is_retryable(error)
        if retryable and (run.get("metadata") or {}).get("sent_once"):
            from app.services.run_failure_channel import never_arrived

            retryable = refused_before_start(error) or never_arrived(str(error))
        next_retry = int(run.get("retry_count") or 0) + 1
        limit = int(run.get("max_retries") or MAX_RETRIES)
        if retryable and str((run.get("metadata") or {}).get("phase") or "").startswith("poll"):
            # Polling an existing job is read-only: ride out an executor restart (~25 min of backoff)
            # instead of failing a job that is still running or already finished.
            limit = max(limit, POLL_TRANSIENT_RETRIES)
        failed = not retryable or next_retry > limit
        status = "failed" if failed else "queued"
        delay = min(300.0, 2.0 ** (next_retry - 1) * 5.0)
        now = time.time()
        with self._connection() as db, db:
            updated = db.execute(
                """UPDATE contract_step_runs SET status=?,worker_id='',claim_token='',lease_expires_at=0,
                   available_at=?,retry_count=?,attempts=0,error=?,updated_at=?
                   WHERE tenant_id=? AND run_key=? AND status='running' AND worker_id=? AND claim_token=?""",
                (status, now + (0 if failed else delay), next_retry, message[:500], now,
                 self.tenant_id, str(run["run_key"]), worker_id, str(run.get("claim_token") or "")),
            ).rowcount
        if updated != 1:
            return None, False
        return self.get(str(run["run_key"])), failed

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        try:
            result = json.loads(str(row["result_json"])) if row["result_json"] else None
        except (TypeError, ValueError):
            result = None
        return {
            "tenant_id": str(row["tenant_id"]),
            "run_key": str(row["run_key"]),
            "contract": str(row["contract"]),
            "operation": str(row["operation"]),
            "project_id": str(row["project_id"] or ""),
            "status": str(row["status"]),
            "worker_id": str(row["worker_id"] or ""),
            "step_index": int(row["step_index"] or 0),
            "attempts": int(row["attempts"] or 0),
            "retry_count": int(row["retry_count"] or 0),
            "busy_since": float(row["busy_since"] or 0),
            "manual_retry_count": int(row["manual_retry_count"] or 0),
            "retry_at": float(row["retry_at"] or 0),
            "max_retries": int(row["max_retries"] or MAX_RETRIES),
            "max_steps": int(row["max_steps"] or MAX_STEPS),
            "notify_failure": bool(row["notify_failure"]),
            "metadata": json.loads(str(row["metadata_json"] or "{}")),
            "result": result,
            "error": str(row["error"] or ""),
        }


def _is_retryable(exc: BaseException) -> bool:
    if getattr(exc, "retryable", False) is True or getattr(exc, "nothing_started", False) is True:
        return True
    category = getattr(exc, "category", "")
    if str(getattr(category, "value", category) or "").upper() in _TRANSIENT_CATEGORIES:
        return True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    retry_text = getattr(exc, "retry_text", None)
    text = retry_text if isinstance(retry_text, str) else str(exc)
    if _RATE_LIMIT_TEXT.search(text) and not isinstance(retry_text, str):
        # A rate limit without a clear refusal may be a used-up daily allowance: asking again
        # right away cannot help there and may be charged, so those fail with their own reason.
        from app.services.run_failure_channel import is_technical_failure

        return is_technical_failure(text)
    return bool(_TRANSIENT_TEXT.search(text))


def _default_invoke(contract: str, operation: str, payload: dict[str, Any], project_id: str, actor: Any) -> Any:
    from app.services.operator_dispatch import _contract_registry

    return _contract_registry().invoke(contract, operation, payload, project_id=project_id, actor=actor)


def _invocation_key(run: dict[str, Any], descriptor: dict[str, Any], arguments: dict[str, Any]) -> str:
    """Identity of one dispatch of a queued step.

    A step requeued after a passing fault must really be sent again: with an
    unchanged key the stored failed execution would be replayed and the retry
    would never reach the integration. The retry gets its own key only when
    sending twice is safe -- the operation is read-only, or it carries an
    idempotency key (unchanged across retries) the receiving side dedupes on.

    A step that is called again by design (it answered "still running", waited
    for an answer, or was refused because the other side is full) has a new
    ``step_index`` and is a new request; with the old key it would only get its
    stored answer. A step taken over from a lost worker keeps its number, so
    nothing is sent twice.
    """
    key = str(run.get("run_key") or "")
    if run.get("manual_retry_count"):
        key += f":retry:{int(run['manual_retry_count'])}"
    if run.get("step_index"):
        key += f":step:{int(run['step_index'])}"
    automatic = int(run.get("retry_count") or 0)
    if automatic > 0 and (descriptor.get("read_only") is True or arguments.get("idempotency_key")):
        key += f":auto:{automatic}"
    return key


def _execution_failure_message(execution: dict) -> str:
    result = execution.get("result")
    result = result if isinstance(result, dict) else {}
    parts: list[str] = []
    execution_id = execution.get("execution_id")
    if execution_id:
        parts.append(f"execution {execution_id}")
    job_id = result.get("job_id")
    execution_result = result.get("execution_result")
    if not job_id and isinstance(execution_result, dict):
        job_id = execution_result.get("job_id")
    if job_id:
        parts.append(f"job {job_id}")
    error = str(result.get("error") or execution.get("error") or "")
    if error:
        # How the job ended stands last; it must survive the cut of a long reason.
        ending = error[error.rfind(" [category="):] if len(error) > 300 and " [category=" in error else ""
        parts.append(error[:max(0, 300 - len(ending))] + ending[:300])
    detail = f" ({'; '.join(parts)})" if parts else ""
    return f"Integration execution did not succeed: {execution.get('status') or 'unknown'}{detail}"[:1000]

def _tenant_invoke(run: dict[str, Any], store: PlatformStore | None = None) -> _InvokeFn:
    tenant_id = str(run.get("tenant_id") or DEFAULT_TENANT_ID)
    metadata = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}

    def invoke(contract: str, operation: str, payload: dict[str, Any], project_id: str, actor: Any) -> Any:
        if metadata.get("line_run_id"):
            workflow_pin = metadata.get("workflow_revision_pin")
            if isinstance(workflow_pin, dict):
                try:
                    with (store or PlatformStore()).connection() as db:
                        current = db.execute(
                            """SELECT r.project_id,r.status,r.current_stage,r.line_version,r.actor_json,
                                      l.version,l.enabled,s.status AS stage_status,s.runner_key,s.runner_phase
                               FROM line_runs r JOIN production_lines l
                                 ON l.tenant_id=r.tenant_id AND l.id=r.line_id
                               JOIN line_stage_runs s
                                 ON s.tenant_id=r.tenant_id AND s.run_id=r.id
                               WHERE r.tenant_id=? AND r.id=? AND s.stage_id=?""",
                            (tenant_id, str(metadata.get("line_run_id") or ""), str(metadata.get("stage_id") or "")),
                        ).fetchone()
                    actor_data = json.loads(current["actor_json"] or "{}") if current else {}
                except Exception as exc:
                    raise PlatformOperationError("The pinned workflow revision could not be verified before dispatch.") from exc
                expected_version = int(workflow_pin.get("line_version") or 0)
                if (current is None or not bool(current["enabled"])
                        or int(current["line_version"] or 0) != expected_version
                        or int(current["version"] or 0) != expected_version
                        or str(current["project_id"] or "") != project_id
                        or str(current["status"] or "") != "running"
                        or str(current["current_stage"] or "") != str(metadata.get("stage_id") or "")
                        or str(current["stage_status"] or "") != "running"
                        or str(current["runner_key"] or "") != str(run.get("run_key") or "")
                        or str(current["runner_phase"] or "") != "start"
                        or str(actor_data.get("client_id") or "") != str(workflow_pin.get("owner_client_id") or "")):
                    raise PlatformOperationError("The approved workflow or failed stage changed before its pinned resume ran.")
            from app.services.integration_operations import build_tenant_operation_catalog

            catalogue = build_tenant_operation_catalog(tenant_id)
            resolved = catalogue.resolve_operation(
                actor, project_id=project_id,
                operation_id=str(metadata.get("operation_catalog_id") or ""),
                contract=contract, operation=operation,
            )
            # Every transport enters through this one invocation path. Native
            # service operations still reach IntegrationServiceContractRegistry
            # inside the catalogue, preserving provider selection and async
            # decoration while sharing the same prepared-execution lifecycle.
            descriptor = resolved["descriptor"]
            revision_pin = metadata.get("source_revision_pin")
            if isinstance(revision_pin, dict):
                connection = resolved["entry"].get("connection") or {}
                if (connection.get("origin_kind") != "managed_source"
                        or str(connection.get("id") or "") != str(revision_pin.get("connection_id") or "")
                        or str(connection.get("integration_id") or "") != str(revision_pin.get("integration_id") or "")
                        or str(connection.get("endpoint_url") or "") != "managed-source://" + str(revision_pin.get("runtime_id") or "")
                        or int(connection.get("revision") or 0) != int(revision_pin.get("connection_revision") or 0)
                        or str(descriptor.get("revision") or "") != str(revision_pin.get("operation_revision") or "")):
                    raise PlatformOperationError("The approved source runtime revision changed before the workflow step ran.")
            arguments = dict(payload)
            schema = descriptor.get("input_schema") if isinstance(descriptor.get("input_schema"), dict) else {}
            properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            if "project_id" in properties:
                arguments.setdefault("project_id", project_id)
            if not descriptor.get("read_only") and "idempotency_key" in properties:
                identity_parts = [str(metadata.get(key) or "") for key in ("line_run_id", "stage_id", "phase")]
                if metadata.get("item_index") is not None:
                    identity_parts.append(str(metadata["item_index"]))
                identity = ":".join(identity_parts)
                arguments.setdefault("idempotency_key", "line-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:48])
            execution = catalogue.invoke(
                actor, project_id=project_id, operation_id=resolved["operation_id"], arguments=arguments,
                **({"source_revision_pin": revision_pin} if isinstance(revision_pin, dict) else {}),
                invocation_key=_invocation_key(run, descriptor, arguments),
            )
            if isinstance(execution, dict) and "execution_id" in execution and "result" in execution:
                result = execution["result"]
                asynchronous = result.get("async_operation") if isinstance(result,dict) else None
                declaration = descriptor.get("async")
                active_async = (
                    execution.get("status")=="running" and isinstance(declaration,dict)
                    and isinstance(asynchronous,dict) and asynchronous.get("terminal") is False
                    and bool(asynchronous.get("task_id"))
                    # decorate_async_result reports every declared active state as "processing".
                    and asynchronous.get("state") in {"processing", *declaration.get("active_states",[])}
                )
                if execution.get("status") != "succeeded" and not active_async:
                    failure = PlatformOperationError(_execution_failure_message(execution))
                    # Retry decisions keep using the original text: the added evidence
                    # (e.g. an integration's "HTTP 503") must not make a failed stage retryable.
                    failure.retry_text = "Integration execution did not succeed: " + str(
                        execution.get("status") or "unknown"
                    )
                    raise failure
                return result
            return execution

        from app.services.capability_dispatch import get_contract_registry
        return get_contract_registry(tenant_id).invoke(
            contract, operation, payload, project_id=project_id, actor=actor,
        )

    return invoke


def _notify_line_update(run: dict[str, Any] | None) -> None:
    if not run or not (run.get("metadata") or {}).get("line_run_id"):
        return
    try:
        from app.services.line_engine import handle_runner_update

        handle_runner_update(run)
    except Exception as exc:
        from app.services.application_logging import log_event

        waits = _database_was_busy(exc)
        log_event(level="error", category="production_line", source="line_runner",
                  message="Could not apply a durable operation update to its line stage."
                          + (" The database was busy; the watchdog applies the stored result." if waits else ""),
                  details={"run_key": str(run.get("run_key") or ""), "error": type(exc).__name__})
        if not waits:
            _fail_line_stage_visibly(run, exc)


def _database_was_busy(exc: BaseException) -> bool:
    """A passing lock: the stored result of the step is complete and can be applied a moment later."""
    return isinstance(exc, sqlite3.OperationalError) and bool(re.search(r"locked|busy", str(exc), re.IGNORECASE))


def _fail_line_stage_visibly(run: dict[str, Any], exc: BaseException) -> None:
    """A step result that cannot be applied must not leave its stage 'running' forever.

    Fail the stage with the reason (stage.failed + the Telegram failure prompt). Retrying an
    async stage afterwards resumes polling its job, so a fixed cause (e.g. a raised limit)
    lets the same job finish the stage.
    """
    metadata = run.get("metadata") or {}
    run_id, stage_id = str(metadata.get("line_run_id") or ""), str(metadata.get("stage_id") or "")
    if not run_id or not stage_id or metadata.get("item_index") is not None:
        return
    try:
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(tenant_id=str(run.get("tenant_id") or DEFAULT_TENANT_ID))
        current = engine.get_run(run_id)
        stage = next((s for s in current["stages"] if s["stage_id"] == stage_id), None)
        if current["status"] not in {"running", "queued"} or current["current_stage"] != stage_id:
            return
        if stage is None or stage["status"] not in {"running", "queued"}:
            return
        engine._fail_stage(run_id, stage_id, PlatformOperationError(
            f"The {metadata.get('phase') or 'step'} result could not be applied to the stage: "
            f"{type(exc).__name__}: {str(exc)[:400]}"), retry=True)
    except Exception as nested:
        from app.services.application_logging import log_event

        log_event(level="error", category="production_line", source="line_runner",
                  message="Could not mark the line stage failed after an update error.",
                  details={"run_key": str(run.get("run_key") or ""), "error": type(nested).__name__})


def _another_try_is_planned(run: dict[str, Any]) -> bool:
    """True when the failed step is one of several for_each items with the same input.

    Such items are spare tries of one request. The line reports the request itself, once,
    if none of its tries succeeds. Any doubt answers False, so a failure is never hidden.
    """
    metadata = run["metadata"]
    try:
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(tenant_id=str(run.get("tenant_id") or DEFAULT_TENANT_ID))
        return engine.item_has_twin(
            str(metadata["line_run_id"]), str(metadata.get("stage_id") or ""), int(metadata["item_index"]))
    except Exception:
        return False


def _line_and_step(run: dict[str, Any], metadata: dict[str, Any]) -> str:
    """Which line and step a failed item belongs to; the step id alone when the run cannot be read."""
    from app.services.clear_messages import stage_name, words

    stage_id, item = str(metadata.get("stage_id") or ""), int(metadata.get("item_index") or 0) + 1
    try:
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(tenant_id=str(run.get("tenant_id") or DEFAULT_TENANT_ID))
        run_row = engine._run_row(str(metadata["line_run_id"]))
        line = engine.db.get_line(str(run_row["line_id"]))
        stage = next(item for item in line["definition"]["stages"] if item["id"] == stage_id)
        return f"Line: {line['name']}\nStep: {stage_name(stage)} (part {item})"
    except Exception:
        return f"Step: {words(stage_id)} (part {item})"


def _notify_failure(run: dict[str, Any]) -> None:
    if not run.get("notify_failure") or not run.get("project_id"):
        return
    metadata = run.get("metadata") if isinstance(run.get("metadata"), dict) else {}
    if metadata.get("line_run_id") and metadata.get("item_index") is None:
        # The line run fails with this stage and sends its own actionable
        # Telegram message (run_failure_channel); do not send a second one.
        return
    if metadata.get("line_run_id") and _another_try_is_planned(run):
        return
    try:
        import asyncio

        from app.services.notification_gateway import send_notification

        from app.services.run_failure_channel import explain_failure, readable_error

        error = str(run.get("error") or "").strip()
        tries = max(1, int(run.get("retry_count") or 0))
        diagnostic = readable_error(error) if error else (
            f"No error text was stored. Run key: {str(run.get('run_key') or 'unknown')}")
        what = f"What happened: {explain_failure(error)[0]} It was tried {tries} time{'s' if tries > 1 else ''}."
        if metadata.get("line_run_id"):
            title = "⚠️ One part of a step failed"
            body = (f"{_line_and_step(run, metadata)}\n{what}\n"
                    "What to do: nothing now. If the run cannot go on without this part, "
                    "it stops and you get another message with buttons.")
        else:
            title = "❌ A background task failed"
            body = f"Task: {run['contract']}.{run['operation']}\n{what}\nWhat to do: open the dashboard and tap Retry failed step."
        asyncio.run(send_notification(
            tenant_id=str(run.get("tenant_id") or DEFAULT_TENANT_ID),
            project_id=str(run["project_id"]),
            event_class="integration_failure",
            title=title, body=f"{body}\nTechnical details: {diagnostic}",
            intent="IMMEDIATE",
            dedupe_key=f"contract-step:{run['run_key']}",
            actor="system",
            data={"run_key": run["run_key"], "status": run.get("status")},
        ))
    except Exception:
        pass


def process_claimed_step(
    run: dict[str, Any],
    worker_id: str,
    *,
    store: ContractStepRunStore | None = None,
    invoke: _InvokeFn | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> dict[str, Any] | None:
    """Execute one claimed operation step and persist its next state."""
    tenant_id = str(run.get('tenant_id') or DEFAULT_TENANT_ID)
    active = store if store is not None and store.tenant_id == tenant_id else ContractStepRunStore(
        store.store if store is not None else None, tenant_id=tenant_id)
    if active.wait_for_release(run, worker_id=worker_id):
        return None
    stop = threading.Event()
    lease_lost = threading.Event()

    def renew() -> None:
        interval = max(1.0, min(float(lease_seconds) / 3.0, 30.0))
        while not stop.wait(interval):
            try:
                if not active.heartbeat(
                    str(run["run_key"]), worker_id=worker_id,
                    claim_token=str(run.get("claim_token") or ""), lease_seconds=lease_seconds,
                ):
                    lease_lost.set()
                    return
            except Exception:
                # A temporary heartbeat error is retried on the next interval.
                continue

    renewal = threading.Thread(target=renew, daemon=True, name="contract-step-lease")
    renewal.start()
    try:
        result = (invoke or _tenant_invoke(run, active.store))(
            str(run["contract"]), str(run["operation"]), dict(run.get("payload") or {}),
            str(run.get("project_id") or ""), run.get("actor"),
        )
    except Exception as exc:
        updated, failed = active.fail_or_retry(run, worker_id=worker_id, error=exc)
        if failed and updated is not None:
            _notify_failure(updated)
        _notify_line_update(updated)
        return updated
    finally:
        stop.set()
        renewal.join(timeout=1.0)
    if lease_lost.is_set():
        return None
    updated = active.complete_step(run, worker_id=worker_id, result=result)
    if updated is not None and updated["status"] == "failed":
        failure_result = updated.get("result")
        if not (isinstance(failure_result, dict) and failure_result.get("notified") is True):
            _notify_failure(updated)
    _notify_line_update(updated)
    return updated


def _worker_is_configured() -> bool:
    from app.config import get_settings

    settings = get_settings()
    return bool(settings.runtime_worker_enabled and settings.runtime_worker_mode != "disabled")


def schedule_step(
    contract: str,
    operation: str,
    payload: dict[str, Any],
    *,
    run_key: str,
    project_id: str = "",
    actor: Any = None,
    tenant_id: str = DEFAULT_TENANT_ID,
    store: PlatformStore | None = None,
    invoke: _InvokeFn | None = None,
    on_failure: Callable[[BaseException], None] | None = None,
    retry: bool = False,
    resume: bool = False,
    notify_failure: bool = True,
    metadata: dict[str, Any] | None = None,
    delay_seconds: float = 0.0,
) -> dict[str, Any]:
    """Schedule a durable step, using a local thread only without a worker."""
    if _worker_is_configured() and invoke is None:
        return ContractStepRunStore(store, tenant_id=tenant_id).schedule(
            contract=contract, operation=operation, payload=payload, run_key=run_key,
            project_id=project_id, actor=actor, retry=retry, resume=resume,
            notify_failure=notify_failure, metadata=metadata, delay_seconds=delay_seconds,
        )
    from app.services import contract_driver

    kwargs: dict[str, Any] = {
        "contract": contract, "operation": operation, "payload": payload,
        "project_id": project_id, "actor": actor,
    }
    if invoke is not None:
        kwargs["invoke"] = invoke
    if on_failure is not None:
        kwargs["on_failure"] = on_failure
    if delay_seconds and float(delay_seconds) > 0:
        kwargs["initial_delay"] = float(delay_seconds)
    if metadata and metadata.get("line_run_id") and str(metadata.get("phase") or "").startswith("poll"):
        overrides = metadata.get("poll_pacing")
        kwargs["repeat_delay"] = lambda calls_done: poll_delay(poll_pacing(overrides), calls_done)
    if invoke is None and metadata and metadata.get("line_run_id"):
        kwargs["invoke"] = _tenant_invoke({
            "tenant_id": tenant_id, "metadata": metadata, "run_key": run_key,
        }, store)
    if metadata and metadata.get("line_run_id"):
        # A polling stage can legitimately repeat the same operation and
        # payload after a pending result. Use the durable line-step identity
        # to avoid coalescing the next poll with the callback still unwinding
        # for the previous one.
        kwargs["dedupe_key"] = run_key

        def on_result(result: Any) -> bool:
            status = str(result.get("status") or "").lower() if isinstance(result, dict) else ""
            stop_after_one = bool(metadata.get("stop_after_one"))
            queue_status = "succeeded" if status == "running" and stop_after_one else "queued" if status == "running" else "waiting" if status in {"waiting", "awaiting_review", "awaiting_choice", "waiting_review", "waiting_external"} else "failed" if status in {"failed", "failure", "error"} else "succeeded"
            _notify_line_update({"tenant_id": tenant_id, "run_key": run_key, "status": queue_status,
                                 "result": result, "metadata": metadata, "error": str((result or {}).get("error") or "")})
            return not (status == "running" and stop_after_one)
        kwargs["on_result"] = on_result
        existing_failure = on_failure
        def on_line_failure(exc: BaseException) -> None:
            if existing_failure is not None:
                try:
                    existing_failure(exc)
                except Exception:
                    pass
            _notify_line_update({"tenant_id": tenant_id, "run_key": run_key, "status": "failed",
                                 "result": {}, "metadata": metadata, "error": str(exc)[:500]})
        kwargs["on_failure"] = on_line_failure
    thread = contract_driver.drive_in_background(**kwargs)
    return {"run_key": run_key, "status": "fallback", "started": thread is not None}


def get_run(
    run_key: str, *, tenant_id: str = DEFAULT_TENANT_ID, store: PlatformStore | None = None,
) -> dict[str, Any]:
    return ContractStepRunStore(store, tenant_id=tenant_id).get(run_key)


def cancel_run(
    run_key: str, *, tenant_id: str = DEFAULT_TENANT_ID, store: PlatformStore | None = None,
) -> bool:
    return ContractStepRunStore(store, tenant_id=tenant_id).cancel(run_key)


__all__ = [
    "ContractStepRunStore", "DEFAULT_LEASE_SECONDS", "MAX_RETRIES", "MAX_STEPS",
    "cancel_run", "get_run", "poll_delay", "poll_pacing", "process_claimed_step", "run_key_for", "schedule_step",
]
