"""Single-host SQLite job journal with fencing, idempotency and result receipts."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from execution_contracts import (
    ArtifactAcknowledgement, ArtifactManifest, ExecutionIntent, ExecutionResult,
    canonical_json, request_sha256,
)


TERMINAL = frozenset({"succeeded", "failed", "cancelled", "indeterminate"})
ACTIVE = frozenset({"accepted", "preparing", "running", "exporting", "cancellation_requested"})
_SCHEMA_LOCK = threading.Lock()
# Serializes export pruning inside this process (worker sweep vs. a submit that
# frees space); a separately started retention CLI is tolerated by the prune.
_PRUNE_LOCK = threading.Lock()


class IdempotencyConflict(ValueError):
    pass


class AdmissionRejected(ValueError):
    pass


class ArtifactStorageFull(AdmissionRejected):
    """Retained exports plus reserved outputs exceed the artifact storage cap."""

    def __init__(self, message: str, *, needed_bytes: int) -> None:
        super().__init__(message)
        self.needed_bytes = max(1, int(needed_bytes))


class JournalError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class JobJournal:
    def __init__(self, data_dir: Path, *, max_pending_jobs: int, max_concurrent_jobs: int,
                 max_reserved_workspace_bytes: int,
                 max_reserved_memory_bytes: int,
                 max_artifact_storage_bytes: int) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.data_dir.is_symlink():
            raise RuntimeError("Executor data directory cannot be a symlink.")
        try:
            self.data_dir.chmod(0o700)
        except OSError:
            pass
        self.db_path = self.data_dir / "executor.sqlite3"
        self.max_pending_jobs = max_pending_jobs
        self.max_concurrent_jobs = max_concurrent_jobs
        self.max_reserved_workspace_bytes = max_reserved_workspace_bytes
        self.max_reserved_memory_bytes = max_reserved_memory_bytes
        self.max_artifact_storage_bytes = max_artifact_storage_bytes
        self._ensure_schema()

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
        finally:
            db.close()

    def _ensure_schema(self) -> None:
        with _SCHEMA_LOCK, self._connection() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS executor_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    integration_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    lifecycle TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'accepted',
                    recovery_state TEXT NOT NULL DEFAULT 'normal',
                    cleanup_state TEXT NOT NULL DEFAULT 'not_required',
                    latest_event_sequence INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    deadline_epoch REAL NOT NULL,
                    sandbox_name TEXT NOT NULL,
                    sandbox_id TEXT NOT NULL DEFAULT '',
                    cancellation_requested INTEGER NOT NULL DEFAULT 0,
                    claim_owner TEXT NOT NULL DEFAULT '',
                    claim_token TEXT NOT NULL DEFAULT '',
                    claim_generation INTEGER NOT NULL DEFAULT 0,
                    claim_attempts INTEGER NOT NULL DEFAULT 0,
                    lease_expires_epoch REAL NOT NULL DEFAULT 0,
                    exit_code INTEGER,
                    exit_reason TEXT NOT NULL DEFAULT '',
                    manifest_json TEXT,
                    manifest_sha256 TEXT,
                    result_json TEXT,
                    UNIQUE(tenant_id, project_id, integration_id, idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS executor_jobs_ready
                    ON executor_jobs(lifecycle, lease_expires_epoch, created_at);
                CREATE TABLE IF NOT EXISTS executor_events (
                    job_id TEXT NOT NULL REFERENCES executor_jobs(job_id),
                    sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(job_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS executor_artifacts (
                    job_id TEXT NOT NULL REFERENCES executor_jobs(job_id),
                    path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    bytes INTEGER NOT NULL,
                    content_type TEXT NOT NULL,
                    storage_path TEXT NOT NULL,
                    artifact_ref TEXT NOT NULL,
                    PRIMARY KEY(job_id, path)
                );
                CREATE TABLE IF NOT EXISTS executor_delivery_acknowledgements (
                    job_id TEXT PRIMARY KEY REFERENCES executor_jobs(job_id),
                    tenant_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    integration_id TEXT NOT NULL,
                    manifest_sha256 TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    acknowledged_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _emit(db: sqlite3.Connection, job_id: str, event_type: str, payload: dict[str, Any] | None = None) -> int:
        row = db.execute(
            "SELECT latest_event_sequence FROM executor_jobs WHERE job_id=?", (job_id,),
        ).fetchone()
        if row is None:
            raise JournalError("Executor job disappeared during a journal update.")
        sequence = int(row["latest_event_sequence"]) + 1
        db.execute(
            "UPDATE executor_jobs SET latest_event_sequence=?, updated_at=? WHERE job_id=?",
            (sequence, utc_now(), job_id),
        )
        db.execute(
            "INSERT INTO executor_events(job_id,sequence,event_type,payload_json,created_at) VALUES(?,?,?,?,?)",
            (job_id, sequence, event_type, json.dumps(payload or {}, sort_keys=True, separators=(",", ":")), utc_now()),
        )
        return sequence

    @staticmethod
    def _public(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        for source, target in (("request_json", "intent"), ("policy_json", "policy"),
                               ("manifest_json", "manifest"), ("result_json", "result")):
            raw = value.pop(source, None)
            value[target] = json.loads(raw) if raw else None
        value["cancellation_requested"] = bool(value["cancellation_requested"])
        return value

    def _get_row(self, db: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM executor_jobs WHERE job_id=?", (job_id,)).fetchone()

    def submit(
        self, *, intent: ExecutionIntent, scope: Any,
        policy_factory: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        request_json = canonical_json(intent)
        digest = request_sha256(intent)
        current = time.time()
        job_id = f"ej_{uuid.uuid4().hex}"
        sandbox_name = f"lynewright-exec-{uuid.uuid4().hex}"
        now = utc_now()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT * FROM executor_jobs WHERE tenant_id=? AND project_id=? AND integration_id=? AND idempotency_key=?""",
                (scope.tenant_id, scope.project_id, scope.integration_id, intent.idempotency_key),
            ).fetchone()
            if existing is not None:
                if str(existing["request_hash"]) != digest:
                    db.rollback()
                    raise IdempotencyConflict("Idempotency key was already used for different execution content.")
                db.commit()
                return self._public(existing), False
            policy = policy_factory()
            active = db.execute(
                """SELECT COUNT(*) AS count
                   FROM executor_jobs WHERE lifecycle IN ('accepted','preparing','running','exporting','cancellation_requested')""",
            ).fetchone()
            # The queue is bounded by max_pending_jobs (queued and running).
            if int(active["count"]) >= self.max_pending_jobs:
                db.rollback()
                raise AdmissionRejected("Executor queue is full.")
            # Jobs run strictly one at a time, so a queued job reserves no
            # memory or workspace: by the time this job starts, the running
            # one has released its sandbox. Only a job that could never fit
            # the budget on its own is refused; host capacity is re-checked
            # by the worker right before the job starts.
            if intent.resources.workspace_bytes > self.max_reserved_workspace_bytes:
                db.rollback()
                raise AdmissionRejected("Executor workspace admission budget is full.")
            if intent.resources.memory_bytes > self.max_reserved_memory_bytes:
                db.rollback()
                raise AdmissionRejected("Executor aggregate memory admission budget is full.")
            retained = db.execute("SELECT COALESCE(SUM(bytes),0) AS used FROM executor_artifacts").fetchone()
            reserved_outputs = db.execute(
                """SELECT COALESCE(SUM(json_extract(request_json,'$.outputs.max_total_bytes')),0) AS reserved
                   FROM executor_jobs WHERE lifecycle IN ('accepted','preparing','running','exporting','cancellation_requested')""",
            ).fetchone()
            projected_artifacts = int(retained["used"] or 0) + int(reserved_outputs["reserved"] or 0) + intent.outputs.max_total_bytes
            if projected_artifacts > self.max_artifact_storage_bytes:
                db.rollback()
                raise ArtifactStorageFull(
                    "Executor retained artifact storage budget is full.",
                    needed_bytes=projected_artifacts - self.max_artifact_storage_bytes,
                )
            # deadline_epoch is only a placeholder while the job is queued:
            # the wall clock starts when the job first becomes running (see
            # transition()). Queue time is bounded separately by the worker.
            db.execute(
                """INSERT INTO executor_jobs
                (job_id,tenant_id,project_id,integration_id,idempotency_key,request_hash,request_json,policy_json,
                 lifecycle,phase,created_at,updated_at,deadline_epoch,sandbox_name)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, scope.tenant_id, scope.project_id, scope.integration_id, intent.idempotency_key,
                 digest, request_json, json.dumps(policy, sort_keys=True, separators=(",", ":")),
                 "accepted", "accepted", now, now, current + intent.resources.wall_time_seconds, sandbox_name),
            )
            self._emit(db, job_id, "accepted", {"request_sha256": digest})
            db.commit()
            return self._public(self._get_row(db, job_id)), True

    def get(self, job_id: str, scope: Any) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM executor_jobs WHERE job_id=? AND tenant_id=? AND project_id=? AND integration_id=?",
                (job_id, scope.tenant_id, scope.project_id, scope.integration_id),
            ).fetchone()
        return self._public(row)

    def input_retention_references(
        self, *, scope: Any, digests: set[str], deadline: float, max_jobs: int = 100_000,
    ) -> dict[str, Any]:
        """Read one bounded snapshot while the caller holds the input-store lock.

        Protect unfinished/uncertain jobs regardless of age. Completed jobs
        extend retention from their last journal update (including cleanup).
        Malformed records fail the entire pass before any file is removed.
        """
        protected: set[str] = set()
        latest: dict[str, float] = {}
        scanned = 0
        with self._connection() as db:
            db.execute("BEGIN")
            rows = db.execute(
                """SELECT request_json,lifecycle,cleanup_state,updated_at FROM executor_jobs
                   WHERE tenant_id=? AND project_id=? AND integration_id=?""",
                (scope.tenant_id, scope.project_id, scope.integration_id),
            )
            for row in rows:
                scanned += 1
                if scanned > max_jobs or time.monotonic() >= deadline:
                    raise JournalError("Input retention journal scan exceeded its safe work limit; no files were removed.")
                encoded = str(row["request_json"] or "")
                if len(encoded) > 2_000_000:
                    raise JournalError("Input retention found an oversized journal request; no files were removed.")
                try:
                    intent = ExecutionIntent.model_validate_json(encoded)
                except ValueError as exc:
                    raise JournalError("Input retention cannot interpret a journal request; no files were removed.") from exc
                needed = {item.sha256 for item in intent.input_artifacts} & digests
                if not needed:
                    continue
                if row["lifecycle"] not in {"succeeded", "failed", "cancelled"} or row["cleanup_state"] != "complete":
                    protected.update(needed)
                    continue
                try:
                    updated = datetime.fromisoformat(str(row["updated_at"]))
                    if updated.tzinfo is None:
                        raise ValueError("Missing timezone")
                    epoch = updated.timestamp()
                except (TypeError, ValueError, OverflowError) as exc:
                    raise JournalError("Input retention found an ambiguous job timestamp; no files were removed.") from exc
                for digest in needed:
                    latest[digest] = max(latest.get(digest, 0.0), epoch)
        return {"protected": protected, "latest": latest, "jobs_scanned": scanned}

    def claim_next(self, *, owner: str, lease_seconds: int) -> dict[str, Any] | None:
        now_epoch = time.time()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                """SELECT COUNT(*) AS count FROM executor_jobs
                   WHERE lifecycle IN ('accepted','preparing','running','exporting','cancellation_requested')
                     AND lease_expires_epoch>?""",
                (now_epoch,),
            ).fetchone()
            if int(active["count"]) >= self.max_concurrent_jobs:
                db.commit()
                return None
            row = db.execute(
                """SELECT * FROM executor_jobs
                   WHERE lifecycle IN ('accepted','preparing','running','exporting','cancellation_requested')
                     AND lease_expires_epoch<=?
                   ORDER BY created_at,job_id LIMIT 1""",
                (now_epoch,),
            ).fetchone()
            if row is None:
                db.commit()
                return None
            token = secrets.token_urlsafe(32)
            attempts = int(row["claim_attempts"]) + 1
            generation = int(row["claim_generation"]) + 1
            recovering = attempts > 1 or str(row["phase"]) not in {"accepted", "container_create_intent"}
            recovery_state = "reconciling" if recovering else "normal"
            db.execute(
                """UPDATE executor_jobs SET claim_owner=?,claim_token=?,claim_generation=?,claim_attempts=?,
                    lease_expires_epoch=?,recovery_state=?,updated_at=? WHERE job_id=? AND lease_expires_epoch<=?""",
                (owner, token, generation, attempts, now_epoch + lease_seconds, recovery_state, utc_now(),
                 str(row["job_id"]), now_epoch),
            )
            claimed = self._get_row(db, str(row["job_id"]))
            db.commit()
            result = self._public(claimed)
            result["claim_owner"] = owner
            result["claim_token"] = token
            result["claim_generation"] = generation
            result["claim_attempts"] = attempts
            return result

    def renew(self, job_id: str, *, token: str, lease_seconds: int) -> bool:
        with self._connection() as db:
            cursor = db.execute(
                "UPDATE executor_jobs SET lease_expires_epoch=?,updated_at=? WHERE job_id=? AND claim_token=? AND lifecycle IN ('accepted','preparing','running','exporting','cancellation_requested')",
                (time.time() + lease_seconds, utc_now(), job_id, token),
            )
            return cursor.rowcount == 1

    def defer(self, job_id: str, *, token: str, retry_after_seconds: float, reason: str,
              detail: dict[str, Any] | None = None) -> bool:
        """Put a claimed, never-started job back in the queue for a later re-check.

        The claim is given up without counting as an attempt. The job keeps
        its place at the head of the queue: nothing else starts before the
        re-check. The reason is journaled once per change, not on every pass.
        """
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                """UPDATE executor_jobs SET claim_owner='',claim_token='',lease_expires_epoch=?,
                    claim_attempts=MAX(0,claim_attempts-1),recovery_state='normal',updated_at=?
                   WHERE job_id=? AND claim_token=? AND lifecycle='accepted' AND phase='accepted'""",
                (time.time() + max(0.0, float(retry_after_seconds)), utc_now(), job_id, token),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return False
            if self._last_admission_reason(db, job_id) != reason:
                self._emit(db, job_id, "admission_waiting", {"reason": reason, **(detail or {})})
            db.commit()
            return True

    def admission_cleared(self, job_id: str, *, token: str) -> None:
        """Journal that a job which had been waiting for the host may now start."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT 1 FROM executor_jobs WHERE job_id=? AND claim_token=?", (job_id, token)).fetchone()
            if row is not None and self._last_admission_reason(db, job_id):
                self._emit(db, job_id, "admission_cleared")
            db.commit()

    @staticmethod
    def _last_admission_reason(db: sqlite3.Connection, job_id: str) -> str:
        row = db.execute(
            """SELECT event_type,payload_json FROM executor_events
               WHERE job_id=? AND event_type IN ('admission_waiting','admission_cleared')
               ORDER BY sequence DESC LIMIT 1""",
            (job_id,),
        ).fetchone()
        if row is None or str(row["event_type"]) != "admission_waiting":
            return ""
        try:
            return str(json.loads(str(row["payload_json"])).get("reason") or "")
        except (ValueError, AttributeError):
            return ""

    def admission_wait_reason(self, job_id: str) -> str:
        """Why the job is currently held in the queue; empty when it is not held."""
        with self._connection() as db:
            return self._last_admission_reason(db, job_id)

    def record_event(self, job_id: str, event_type: str, payload: dict[str, Any] | None = None) -> bool:
        """Append an operator-visible note to an existing job's event history."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._get_row(db, job_id) is None:
                db.rollback()
                return False
            self._emit(db, job_id, event_type, payload)
            db.commit()
            return True

    def events(self, job_id: str) -> list[dict[str, Any]]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT sequence,event_type,payload_json,created_at FROM executor_events WHERE job_id=? ORDER BY sequence",
                (job_id,),
            ).fetchall()
        return [
            {"sequence": int(row["sequence"]), "event_type": str(row["event_type"]),
             "payload": json.loads(str(row["payload_json"])), "created_at": str(row["created_at"])}
            for row in rows
        ]

    def set_phase(self, job_id: str, *, token: str, phase: str, recovery_state: str | None = None) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT phase FROM executor_jobs WHERE job_id=? AND claim_token=?", (job_id, token)).fetchone()
            if row is None:
                db.rollback()
                return False
            if str(row["phase"]) != phase:
                db.execute(
                    "UPDATE executor_jobs SET phase=?,recovery_state=?,updated_at=? WHERE job_id=? AND claim_token=?",
                    (phase, recovery_state or "normal", utc_now(), job_id, token),
                )
                self._emit(db, job_id, "phase_changed", {"phase": phase})
            else:
                db.execute(
                    "UPDATE executor_jobs SET recovery_state=?,updated_at=? WHERE job_id=? AND claim_token=?",
                    (recovery_state or "normal", utc_now(), job_id, token),
                )
            db.commit()
            return True

    def transition(self, job_id: str, *, token: str, lifecycle: str, phase: str | None = None, event: str | None = None) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT lifecycle,started_at,request_json,deadline_epoch FROM executor_jobs WHERE job_id=? AND claim_token=?",
                (job_id, token),
            ).fetchone()
            if row is None or str(row["lifecycle"]) in TERMINAL:
                db.rollback()
                return False
            effective_lifecycle = "cancellation_requested" if str(row["lifecycle"]) == "cancellation_requested" and lifecycle == "running" else lifecycle
            if lifecycle == "running":
                # The wall clock starts the first time the job runs, not at
                # submit. started_at marks that moment: once it is set, a
                # restart or recovery never moves the deadline again.
                deadline_epoch = float(row["deadline_epoch"])
                if row["started_at"] is None:
                    try:
                        wall_time = float(json.loads(str(row["request_json"]))["resources"]["wall_time_seconds"])
                    except (ValueError, TypeError, KeyError):
                        wall_time = None
                    if wall_time is not None and wall_time > 0:
                        deadline_epoch = time.time() + wall_time
                db.execute(
                    "UPDATE executor_jobs SET lifecycle=?,phase=?,recovery_state='normal',started_at=COALESCE(started_at,?),deadline_epoch=?,updated_at=? WHERE job_id=? AND claim_token=?",
                    (effective_lifecycle, phase or lifecycle, utc_now(), deadline_epoch, utc_now(), job_id, token),
                )
            else:
                db.execute(
                    "UPDATE executor_jobs SET lifecycle=?,phase=?,recovery_state='normal',updated_at=? WHERE job_id=? AND claim_token=?",
                    (effective_lifecycle, phase or lifecycle, utc_now(), job_id, token),
                )
            self._emit(db, job_id, event or effective_lifecycle, {"lifecycle": effective_lifecycle})
            db.commit()
            return True

    def record_sandbox(self, job_id: str, *, token: str, sandbox_id: str) -> bool:
        with self._connection() as db:
            cursor = db.execute(
                "UPDATE executor_jobs SET sandbox_id=?,updated_at=? WHERE job_id=? AND claim_token=? AND lifecycle NOT IN ('succeeded','failed','cancelled','indeterminate')",
                (sandbox_id, utc_now(), job_id, token),
            )
            return cursor.rowcount == 1

    def cancellation_requested(self, job_id: str) -> bool:
        with self._connection() as db:
            row = db.execute("SELECT cancellation_requested FROM executor_jobs WHERE job_id=?", (job_id,)).fetchone()
        return bool(row and row["cancellation_requested"])

    def record_task_outcome(self, job_id: str, *, token: str, exit_code: int | None, reason: str | None) -> bool:
        """Persist the receipt before freezing the sandbox; recovery needs no exec."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                """UPDATE executor_jobs SET exit_code=?,exit_reason=?,phase='task_finished',updated_at=?
                   WHERE job_id=? AND claim_token=?
                     AND lifecycle NOT IN ('succeeded','failed','cancelled','indeterminate')""",
                (exit_code, reason or "", utc_now(), job_id, token),
            )
            if cursor.rowcount != 1:
                db.rollback()
                return False
            self._emit(db, job_id, "task_outcome_recorded", {"exit_code": exit_code, "reason": reason})
            db.commit()
            return True

    def request_cancel(self, job_id: str, scope: Any) -> dict[str, Any] | None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM executor_jobs WHERE job_id=? AND tenant_id=? AND project_id=? AND integration_id=?",
                (job_id, scope.tenant_id, scope.project_id, scope.integration_id),
            ).fetchone()
            if row is None:
                db.rollback()
                return None
            if str(row["lifecycle"]) not in TERMINAL and not bool(row["cancellation_requested"]):
                db.execute(
                    "UPDATE executor_jobs SET lifecycle='cancellation_requested',cancellation_requested=1,updated_at=? WHERE job_id=? AND lifecycle NOT IN ('succeeded','failed','cancelled','indeterminate')",
                    (utc_now(), job_id),
                )
                self._emit(db, job_id, "cancellation_requested")
            db.commit()
            return self._public(self._get_row(db, job_id))

    def commit_manifest(self, job_id: str, *, token: str, manifest: ArtifactManifest, manifest_hash: str,
                        artifacts: list[dict[str, Any]]) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT manifest_json,manifest_sha256 FROM executor_jobs WHERE job_id=? AND claim_token=?", (job_id, token)).fetchone()
            if row is None:
                db.rollback()
                return False
            encoded = canonical_json(manifest)
            if row["manifest_json"]:
                if str(row["manifest_json"]) != encoded or str(row["manifest_sha256"]) != manifest_hash:
                    db.rollback()
                    raise JournalError("A committed artifact manifest is immutable.")
                db.commit()
                return True
            for artifact in artifacts:
                db.execute(
                    "INSERT INTO executor_artifacts(job_id,path,sha256,bytes,content_type,storage_path,artifact_ref) VALUES(?,?,?,?,?,?,?)",
                    (job_id, artifact["path"], artifact["sha256"], artifact["bytes"], artifact["content_type"], artifact["storage_path"], artifact["artifact_ref"]),
                )
            db.execute(
                "UPDATE executor_jobs SET manifest_json=?,manifest_sha256=?,updated_at=? WHERE job_id=? AND claim_token=?",
                (encoded, manifest_hash, utc_now(), job_id, token),
            )
            self._emit(db, job_id, "manifest_committed", {"manifest_sha256": manifest_hash, "artifact_count": len(artifacts)})
            db.commit()
            return True

    def get_artifact(self, job_id: str, path: str, scope: Any) -> dict[str, Any] | None:
        with self._connection() as db:
            row = db.execute(
                """SELECT a.* FROM executor_artifacts a JOIN executor_jobs j ON j.job_id=a.job_id
                   WHERE a.job_id=? AND a.path=? AND j.tenant_id=? AND j.project_id=? AND j.integration_id=?""",
                (job_id, path, scope.tenant_id, scope.project_id, scope.integration_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def acknowledge_artifacts(
        self, acknowledgement: ArtifactAcknowledgement, *, scope: Any,
    ) -> dict[str, Any] | None:
        normalized_acknowledgement = acknowledgement.model_copy(
            update={"entries": sorted(acknowledgement.entries, key=lambda entry: entry.path)},
        )
        payload = canonical_json(normalized_acknowledgement)
        entries_by_path = {entry.path: entry for entry in acknowledgement.entries}
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT lifecycle,manifest_json,manifest_sha256 FROM executor_jobs
                   WHERE job_id=? AND tenant_id=? AND project_id=? AND integration_id=?""",
                (acknowledgement.job_id, scope.tenant_id, scope.project_id, scope.integration_id),
            ).fetchone()
            if row is None:
                db.rollback()
                return None
            if str(row["lifecycle"]) not in TERMINAL or not row["manifest_json"]:
                db.rollback()
                raise JournalError("Artifacts cannot be acknowledged before a terminal manifest is committed.")
            if str(row["manifest_sha256"] or "") != acknowledgement.manifest_sha256:
                db.rollback()
                raise IdempotencyConflict("Artifact acknowledgement refers to a different manifest.")
            manifest = ArtifactManifest.model_validate(json.loads(str(row["manifest_json"])))
            expected = {entry.path: entry for entry in manifest.entries}
            if set(expected) != set(entries_by_path):
                db.rollback()
                raise IdempotencyConflict("Artifact acknowledgement must include every manifest entry exactly once.")
            for path, expected_entry in expected.items():
                supplied = entries_by_path[path]
                if supplied.sha256 != expected_entry.sha256 or supplied.bytes != expected_entry.bytes:
                    db.rollback()
                    raise IdempotencyConflict("Artifact acknowledgement does not match the committed manifest.")
            existing = db.execute(
                "SELECT payload_json FROM executor_delivery_acknowledgements WHERE job_id=?",
                (acknowledgement.job_id,),
            ).fetchone()
            if existing is not None:
                if str(existing["payload_json"]) != payload:
                    db.rollback()
                    raise IdempotencyConflict("A different artifact acknowledgement was already committed.")
                db.commit()
                return {
                    "job_id": acknowledgement.job_id,
                    "manifest_sha256": acknowledgement.manifest_sha256,
                    "acknowledged": True,
                    "duplicate": True,
                }
            db.execute(
                """INSERT INTO executor_delivery_acknowledgements
                   (job_id,tenant_id,project_id,integration_id,manifest_sha256,payload_json,acknowledged_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    acknowledgement.job_id, scope.tenant_id, scope.project_id,
                    scope.integration_id, acknowledgement.manifest_sha256,
                    payload, utc_now(),
                ),
            )
            self._emit(db, acknowledgement.job_id, "delivery_acknowledged", {
                "manifest_sha256": acknowledgement.manifest_sha256,
                "artifact_count": len(acknowledgement.entries),
            })
            db.commit()
            return {
                "job_id": acknowledgement.job_id,
                "manifest_sha256": acknowledgement.manifest_sha256,
                "acknowledged": True,
                "duplicate": False,
            }

    def prune_acknowledged_before(self, cutoff: str, *, max_bytes: int | None = None) -> dict[str, int]:
        """Remove durable exports after their scoped recipient acknowledged import.

        "Acknowledged" means a row in executor_delivery_acknowledgements: the
        recipient posted a receipt naming every manifest entry with matching
        hash and size after importing them. Exports without that receipt are
        never selected here, whatever their age.

        Job rows, request hashes and delivery receipts remain as idempotency
        tombstones. Files are removed before artifact rows so an interrupted
        prune can be safely retried and still accounts for any retained bytes.
        Oldest acknowledgements go first; with max_bytes the pass stops as
        soon as at least that many bytes were released.
        """
        with _PRUNE_LOCK:
            return self._prune_acknowledged_before(cutoff, max_bytes=max_bytes)

    def _prune_acknowledged_before(self, cutoff: str, *, max_bytes: int | None) -> dict[str, int]:
        with self._connection() as db:
            jobs = db.execute(
                """SELECT j.job_id FROM executor_jobs j
                   JOIN executor_delivery_acknowledgements d ON d.job_id=j.job_id
                   WHERE j.lifecycle IN ('succeeded','failed','cancelled','indeterminate')
                     AND d.acknowledged_at<=?
                   ORDER BY d.acknowledged_at,j.job_id""",
                (cutoff,),
            ).fetchall()
        pruned_jobs = 0
        pruned_files = 0
        pruned_bytes = 0
        export_root = self.data_dir / "exports"
        if export_root.is_symlink():
            raise JournalError("Executor export root cannot be a symlink during retention.")
        resolved_export_root = export_root.resolve()
        for job_row in jobs:
            if max_bytes is not None and pruned_bytes >= max_bytes:
                break
            job_id = str(job_row["job_id"])
            if not job_id.startswith("ej_") or any(
                character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
                for character in job_id
            ):
                raise JournalError("Executor job identifier failed its retention path check.")
            safe_job_id = job_id
            with self._connection() as db:
                artifacts = db.execute(
                    "SELECT path,bytes,storage_path FROM executor_artifacts WHERE job_id=? ORDER BY path",
                    (job_id,),
                ).fetchall()
            if not artifacts:
                continue
            artifact_count = len(artifacts)
            artifact_bytes = sum(int(row["bytes"]) for row in artifacts)
            job_root = resolved_export_root / safe_job_id
            for artifact in artifacts:
                relative = PurePosixPath(str(artifact["storage_path"]))
                if (
                    relative.is_absolute() or "\\" in str(artifact["storage_path"])
                    or len(relative.parts) < 3
                    or relative.parts[:2] != ("exports", safe_job_id)
                    or any(part in {"", ".", ".."} for part in relative.parts)
                ):
                    raise JournalError("Executor artifact receipt failed its retention path check.")
                candidate = self.data_dir.joinpath(*relative.parts)
                current = candidate
                while current != export_root:
                    if current.is_symlink():
                        raise JournalError("Executor artifact path contains a symlink during retention.")
                    current = current.parent
                if resolved_export_root not in candidate.resolve().parents:
                    raise JournalError("Executor artifact path escaped export storage during retention.")
                if candidate.exists():
                    if not candidate.is_file():
                        raise JournalError("Executor artifact path is not a regular file during retention.")
                    candidate.unlink(missing_ok=True)
                directory = candidate.parent
                while directory == job_root or job_root in directory.parents:
                    try:
                        directory.rmdir()
                    except OSError:
                        break
                    if directory == job_root:
                        break
                    directory = directory.parent
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                acknowledged = db.execute(
                    """SELECT 1 FROM executor_delivery_acknowledgements
                       WHERE job_id=? AND acknowledged_at<=?""",
                    (job_id, cutoff),
                ).fetchone()
                if acknowledged is None:
                    db.rollback()
                    continue
                deleted = db.execute(
                    "DELETE FROM executor_artifacts WHERE job_id=?", (job_id,),
                ).rowcount
                if deleted:
                    self._emit(db, job_id, "artifacts_pruned", {
                        "manifest_sha256": str(db.execute(
                            "SELECT manifest_sha256 FROM executor_jobs WHERE job_id=?", (job_id,),
                        ).fetchone()[0]),
                        "artifact_count": artifact_count,
                        "artifact_bytes": artifact_bytes,
                    })
                    pruned_jobs += 1
                    pruned_files += int(deleted)
                    pruned_bytes += artifact_bytes
                db.commit()
        return {"jobs": pruned_jobs, "files": pruned_files, "bytes": pruned_bytes}

    def finalize(self, job_id: str, *, token: str, result: ExecutionResult) -> dict[str, Any] | None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM executor_jobs WHERE job_id=? AND claim_token=?", (job_id, token)).fetchone()
            if row is None:
                db.rollback()
                return None
            if str(row["lifecycle"]) in TERMINAL:
                result_doc = json.loads(str(row["result_json"])) if row["result_json"] else None
                db.commit()
                return self._public(row)
            final_result = result
            final_lifecycle = result.lifecycle
            if bool(row["cancellation_requested"]) and final_lifecycle == "succeeded":
                final_lifecycle = "cancelled"
                final_result = result.model_copy(update={"lifecycle": "cancelled", "reason": "cancellation_requested"})
            encoded = canonical_json(final_result)
            cleanup_state = "pending" if row["sandbox_id"] else "complete"
            db.execute(
                """UPDATE executor_jobs SET lifecycle=?,result_json=?,exit_code=?,exit_reason=?,cleanup_state=?,
                   updated_at=? WHERE job_id=? AND claim_token=? AND lifecycle NOT IN ('succeeded','failed','cancelled','indeterminate')""",
                (final_lifecycle, encoded, final_result.exit_code, final_result.reason, cleanup_state, utc_now(), job_id, token),
            )
            self._emit(db, job_id, "terminal", {"lifecycle": final_lifecycle, "reason": final_result.reason})
            db.commit()
            return self._public(self._get_row(db, job_id))

    def set_cleanup(self, job_id: str, *, state: str) -> None:
        if state not in {"pending", "complete", "failed"}:
            raise ValueError("Cleanup state is invalid.")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT lifecycle,result_json FROM executor_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row and str(row["lifecycle"]) in TERMINAL:
                current = db.execute("SELECT cleanup_state FROM executor_jobs WHERE job_id=?", (job_id,)).fetchone()
                if str(current["cleanup_state"]) != state:
                    db.execute("UPDATE executor_jobs SET cleanup_state=?,updated_at=? WHERE job_id=?",
                               (state, utc_now(), job_id))
                    self._emit(db, job_id, "cleanup_state_changed", {"cleanup_state": state})
            db.commit()

    def pending_cleanup(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM executor_jobs WHERE lifecycle IN ('succeeded','failed','cancelled','indeterminate') AND cleanup_state IN ('pending','failed') ORDER BY updated_at LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [self._public(row) for row in rows]

    def list_artifacts(self, job_id: str) -> list[dict[str, Any]]:
        with self._connection() as db:
            rows = db.execute("SELECT * FROM executor_artifacts WHERE job_id=? ORDER BY path", (job_id,)).fetchall()
        return [dict(row) for row in rows]

    def release_claim(self, job_id: str, *, token: str, retrying: bool = True) -> None:
        with self._connection() as db:
            db.execute(
                "UPDATE executor_jobs SET claim_owner='',claim_token='',lease_expires_epoch=0,recovery_state=?,updated_at=? WHERE job_id=? AND claim_token=? AND lifecycle IN ('accepted','preparing','running','exporting','cancellation_requested')",
                ("retrying" if retrying else "normal", utc_now(), job_id, token),
            )

    def result(self, job_id: str, scope: Any) -> dict[str, Any] | None:
        row = self.get(job_id, scope)
        if row is None or row["lifecycle"] not in TERMINAL:
            return None
        return row["result"]

