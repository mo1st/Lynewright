"""Durable, project-scoped lifecycle for source dependency acquisitions."""
from __future__ import annotations

import hashlib
import os
import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Any

from app.database import get_connection, init_db
from app.services.job_queue import ensure_schema as ensure_runtime_job_schema
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError


SOURCE_DEPENDENCY_JOB_TYPE = "integration.source_dependency_acquisition"
SOURCE_ARCHIVE_JOB_TYPE = "integration.source_archive_acquisition"
MAX_ACTIVE_SOURCE_JOBS_PER_PROJECT = 2
MAX_ACTIVE_SOURCE_JOBS_PER_TENANT = 5
MAX_ACTIVE_SOURCE_JOBS_GLOBAL = 20
# One lockfile may retain up to 100 MB of tarballs plus a bounded 101 MB ZIP
# while publishing it. The on-disk job cap reserves both components together.
SOURCE_DEPENDENCY_RESERVATION_BYTES = 202_000_000
SOURCE_ARCHIVE_RESERVATION_BYTES = 50_000_000
SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES = int(os.environ.get("LYNEWRIGHT_SOURCE_STORAGE_PER_PROJECT_BYTES", "2000000000"))
SOURCE_DEPENDENCY_STORAGE_PER_TENANT_BYTES = int(os.environ.get("LYNEWRIGHT_SOURCE_STORAGE_PER_TENANT_BYTES", "20000000000"))


@dataclass(frozen=True)
class SourceAcquisitionClaim:
    job_id: int
    worker_id: str
    claim_version: int

    def assert_owned(self, db: Any) -> None:
        from app.services.job_queue import owns_claim
        if not owns_claim(db, job_id=self.job_id, worker_id=self.worker_id, claim_version=self.claim_version):
            raise PlatformConflictError("Source acquisition worker no longer owns this job claim.")


@contextmanager
def acquisition_workspace_lock(job_id: int, check_claim: Any, *, wait_seconds: float = 60):
    """Keep overlapping attempts and retention from mutating one checkpoint."""
    import os
    import time
    from app.services.integration_media_transfer import managed_media_root

    root = managed_media_root().resolve()
    directory = root / ".source-acquisition"
    if directory.is_symlink():
        raise PlatformConflictError("Source acquisition lock directory is a symbolic link.")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"job-{int(job_id)}.lock"
    if path.is_symlink():
        raise PlatformConflictError("Source acquisition lock file is a symbolic link.")
    deadline = time.monotonic() + wait_seconds
    with path.open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
        handle.flush()
        acquired = False
        try:
            while not acquired:
                check_claim()
                try:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise PlatformConflictError("A previous source acquisition attempt still owns its checkpoint.")
                    time.sleep(0.1)
            check_claim()
            yield
        finally:
            if acquired:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class SourceAcquisitionJobStore:
    @staticmethod
    @contextmanager
    def claimed_connection(job_id: int, claim: SourceAcquisitionClaim):
        if claim.job_id != int(job_id):
            raise PlatformConflictError("Source acquisition claim does not match the job.")
        init_db()
        with closing(get_connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            claim.assert_owned(db)
            yield db
            claim.assert_owned(db)

    @staticmethod
    def _check_active_limits(db: Any, tenant_id: str, project_id: str) -> None:
        counts = [0, 0, 0]
        for table in ("integration_source_acquisition_jobs", "integration_source_archive_acquisition_jobs"):
            for index, (scope, params) in enumerate((
                (" AND s.tenant_id=? AND s.project_id=?", (tenant_id, project_id)),
                (" AND s.tenant_id=?", (tenant_id,)), ("", ()),
            )):
                counts[index] += int(db.execute(
                    f"SELECT COUNT(*) FROM {table} s JOIN runtime_jobs q ON q.id=s.runtime_job_id "
                    "WHERE q.status IN ('pending','running')" + scope, params,
                ).fetchone()[0])
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='integration_source_archive_reservations'").fetchone():
            db.execute("DELETE FROM integration_source_archive_reservations WHERE created_at<=datetime('now','-1 hour')")
            for index, (scope, params) in enumerate((
                (" WHERE tenant_id=? AND project_id=?", (tenant_id, project_id)),
                (" WHERE tenant_id=?", (tenant_id,)), ("", ()),
            )):
                counts[index] += int(db.execute("SELECT COUNT(*) FROM integration_source_archive_reservations" + scope, params).fetchone()[0])
        for count, maximum, message in zip(counts, (MAX_ACTIVE_SOURCE_JOBS_PER_PROJECT, MAX_ACTIVE_SOURCE_JOBS_PER_TENANT, MAX_ACTIVE_SOURCE_JOBS_GLOBAL), (
            "This project already has two active source acquisitions.",
            "This tenant has reached its five active source acquisitions.",
            "The platform has reached its active source acquisition limit.",
        )):
            if count >= maximum:
                raise PlatformConflictError(message)

    @staticmethod
    def ensure_schema(db: Any) -> None:
        ensure_runtime_job_schema(db)
        db.executescript("""
        CREATE TABLE IF NOT EXISTS integration_source_acquisition_jobs(
          runtime_job_id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
          draft_id TEXT NOT NULL, input_key TEXT NOT NULL, source_archive_sha256 TEXT NOT NULL,
          lockfile_sha256 TEXT NOT NULL, source_root TEXT NOT NULL,
          phase TEXT NOT NULL DEFAULT 'queued', completed_packages INTEGER NOT NULL DEFAULT 0,
          total_packages INTEGER NOT NULL DEFAULT 0, result_json TEXT NOT NULL DEFAULT '{}',
          reserved_bytes INTEGER NOT NULL DEFAULT 202000000,
          error_code TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(tenant_id,project_id,input_key)
        );
        CREATE INDEX IF NOT EXISTS idx_source_acquisition_scope
          ON integration_source_acquisition_jobs(tenant_id,project_id,created_at DESC);
        CREATE TABLE IF NOT EXISTS integration_source_archive_acquisition_jobs(
          runtime_job_id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
          draft_id TEXT NOT NULL, input_key TEXT NOT NULL, repository TEXT NOT NULL, commit_sha TEXT NOT NULL,
          phase TEXT NOT NULL DEFAULT 'queued', result_json TEXT NOT NULL DEFAULT '{}',
          reserved_bytes INTEGER NOT NULL DEFAULT 50000000,
          error_code TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(tenant_id,project_id,input_key)
        );
        CREATE INDEX IF NOT EXISTS idx_source_archive_acquisition_scope
          ON integration_source_archive_acquisition_jobs(tenant_id,project_id,created_at DESC);
        """)
        db.executescript("""
        CREATE TRIGGER IF NOT EXISTS source_acquisition_runtime_delete
        AFTER DELETE ON runtime_jobs BEGIN
          DELETE FROM integration_source_acquisition_jobs WHERE runtime_job_id=OLD.id;
          DELETE FROM integration_source_archive_acquisition_jobs WHERE runtime_job_id=OLD.id;
        END;
        DELETE FROM integration_source_acquisition_jobs
          WHERE NOT EXISTS(SELECT 1 FROM runtime_jobs q WHERE q.id=runtime_job_id);
        DELETE FROM integration_source_archive_acquisition_jobs
          WHERE NOT EXISTS(SELECT 1 FROM runtime_jobs q WHERE q.id=runtime_job_id);
        """)
        columns = {str(row["name"]) for row in db.execute("PRAGMA table_info(integration_source_acquisition_jobs)").fetchall()}
        if "reserved_bytes" not in columns:
            try:
                db.execute("ALTER TABLE integration_source_acquisition_jobs ADD COLUMN reserved_bytes INTEGER NOT NULL DEFAULT 202000000")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).casefold():
                    raise

    @staticmethod
    def _migrate_reservations(db: Any) -> None:
        db.execute(
            """UPDATE integration_source_acquisition_jobs SET reserved_bytes=202000000
               WHERE reserved_bytes=101000000 AND runtime_job_id IN (
                 SELECT id FROM runtime_jobs WHERE status IN ('pending','running') OR
                   status IN ('failed','cancelled')
               )"""
        )
        db.execute(
            """UPDATE integration_source_acquisition_jobs SET reserved_bytes=0
               WHERE runtime_job_id IN (SELECT id FROM runtime_jobs WHERE status='completed')"""
        )

    def enqueue_source_archive(
        self, *, tenant_id: str, project_id: str, draft_id: str, repository: str, commit_sha: str,
        force_restart: bool = False,
    ) -> dict[str, Any]:
        identity = {
            "tenant_id": tenant_id, "project_id": project_id, "draft_id": draft_id,
            "repository": repository, "commit_sha": commit_sha.lower(),
        }
        input_key = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        payload = {**identity, "input_key": input_key}
        init_db()
        with closing(get_connection()) as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "DELETE FROM integration_source_archive_reservations WHERE created_at<=datetime('now','-1 hour')"
                )
                existing = db.execute(
                    """SELECT q.id,q.status FROM integration_source_archive_acquisition_jobs s
                       JOIN runtime_jobs q ON q.id=s.runtime_job_id
                       WHERE s.tenant_id=? AND s.project_id=? AND s.input_key=?""",
                    (tenant_id, project_id, input_key),
                ).fetchone()
                if existing is not None:
                    job_id, status = int(existing["id"]), str(existing["status"])
                    if status in {"failed", "cancelled"} or (status == "completed" and force_restart):
                        self._check_active_limits(db, tenant_id, project_id)
                        self._check_storage_reservation(
                            db, tenant_id, project_id, exclude_archive_job_id=job_id,
                            additional_reservation_bytes=SOURCE_ARCHIVE_RESERVATION_BYTES,
                        )
                        db.execute(
                            """UPDATE runtime_jobs SET status='pending',attempts=0,claim_version=claim_version+1,
                               last_error='',locked_at=NULL,lease_expires_at=NULL,locked_by='',completed_at=NULL,
                               available_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                            (job_id,),
                        )
                        db.execute(
                            """UPDATE integration_source_archive_acquisition_jobs SET phase='queued',result_json='{}',
                               reserved_bytes=?,error_code='',updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=?""",
                            (SOURCE_ARCHIVE_RESERVATION_BYTES, job_id),
                        )
                    db.commit()
                    return self._public_source_archive(db, job_id, tenant_id, project_id)

                self._check_active_limits(db, tenant_id, project_id)
                self._check_storage_reservation(
                    db, tenant_id, project_id, additional_reservation_bytes=SOURCE_ARCHIVE_RESERVATION_BYTES,
                )
                changed = db.execute(
                    """INSERT INTO runtime_jobs(job_type,deduplication_key,payload_json,status,priority,max_attempts)
                       VALUES(?,?,?,'pending',0,3)""",
                    ("integration.source_archive_acquisition", input_key, json.dumps(payload, sort_keys=True, separators=(",", ":"))),
                )
                job_id = int(changed.lastrowid)
                db.execute(
                    """INSERT INTO integration_source_archive_acquisition_jobs
                       (runtime_job_id,tenant_id,project_id,draft_id,input_key,repository,commit_sha,reserved_bytes)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (job_id, tenant_id, project_id, draft_id, input_key, repository, commit_sha.lower(), SOURCE_ARCHIVE_RESERVATION_BYTES),
                )
                db.commit()
                return self._public_source_archive(db, job_id, tenant_id, project_id)
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise

    def get_source_archive(self, *, job_id: int, tenant_id: str, project_id: str) -> dict[str, Any]:
        init_db()
        with closing(get_connection()) as db:
            self.ensure_schema(db)
            return self._public_source_archive(db, job_id, tenant_id, project_id)

    def cancel_source_archive(self, *, job_id: int, tenant_id: str, project_id: str) -> dict[str, Any]:
        init_db()
        with closing(get_connection()) as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    """SELECT q.status FROM integration_source_archive_acquisition_jobs s
                       JOIN runtime_jobs q ON q.id=s.runtime_job_id
                       WHERE s.runtime_job_id=? AND s.tenant_id=? AND s.project_id=?""",
                    (job_id, tenant_id, project_id),
                ).fetchone()
                if row is None:
                    raise PlatformNotFoundError("Source archive job was not found in this project.")
                if str(row["status"]) not in {"pending", "running"}:
                    raise PlatformConflictError("Only a queued or running source archive job can be cancelled.")
                db.execute(
                    """UPDATE runtime_jobs SET status='cancelled',claim_version=claim_version+1,
                       last_error='cancelled_by_authorized_caller',completed_at=CURRENT_TIMESTAMP,
                       locked_at=NULL,lease_expires_at=NULL,locked_by='',updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status IN ('pending','running')""",
                    (job_id,),
                )
                db.execute(
                    "UPDATE integration_source_archive_acquisition_jobs SET phase='cancelled',updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=?",
                    (job_id,),
                )
                db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
        return self.get_source_archive(job_id=job_id, tenant_id=tenant_id, project_id=project_id)

    def progress_source_archive(self, *, job_id: int, claim: SourceAcquisitionClaim, phase: str) -> None:
        with self.claimed_connection(job_id, claim) as db:
            changed = db.execute(
                """UPDATE integration_source_archive_acquisition_jobs SET phase=?,updated_at=CURRENT_TIMESTAMP
                   WHERE runtime_job_id=? AND EXISTS(
                     SELECT 1 FROM runtime_jobs WHERE id=? AND status='running')""",
                (phase[:40], int(job_id), int(job_id)),
            ).rowcount
            if not changed:
                raise PlatformConflictError("Source archive acquisition is no longer running; progress was not recorded.")

    def complete_source_archive(self, *, job_id: int, claim: SourceAcquisitionClaim, result: dict[str, Any]) -> None:
        with self.claimed_connection(job_id, claim) as db:
            changed = db.execute(
                """UPDATE integration_source_archive_acquisition_jobs SET phase='completed',result_json=?,
                   reserved_bytes=0,error_code='',updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=? AND EXISTS(
                     SELECT 1 FROM runtime_jobs WHERE id=? AND status='running')""",
                (json.dumps(result, sort_keys=True, separators=(",", ":")), int(job_id), int(job_id)),
            ).rowcount
            if not changed:
                raise PlatformConflictError("Source archive acquisition stopped before its result could be committed.")

    def fail_source_archive(self, *, job_id: int, claim: SourceAcquisitionClaim, error_code: str, retrying: bool = False) -> None:
        with self.claimed_connection(job_id, claim) as db:
            db.execute(
                """UPDATE integration_source_archive_acquisition_jobs SET phase=?,error_code=?,
                   updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=? AND EXISTS(
                     SELECT 1 FROM runtime_jobs WHERE id=? AND status<>'cancelled')""",
                ("retrying" if retrying else "failed", str(error_code)[:100], int(job_id), int(job_id)),
            )

    def enqueue(
        self, *, tenant_id: str, project_id: str, draft_id: str,
        source_archive_sha256: str, lockfile_sha256: str, source_root: str,
        force_restart: bool = False, replace_artifact_key: str = "",
        target_platform: str = "all",
    ) -> dict[str, Any]:
        from execution_contracts.npm_lock import ACQUISITION_TARGETS
        if target_platform not in ACQUISITION_TARGETS:
            raise PlatformValidationError("Unsupported dependency acquisition target.")
        if replace_artifact_key and re.fullmatch(r"npm:[a-f0-9]{64}", replace_artifact_key) is None:
            raise PlatformValidationError("A replaceable dependency artifact must be identified by its SHA-256 digest.")
        identity = {
            "tenant_id": tenant_id, "project_id": project_id, "draft_id": draft_id,
            "source_archive_sha256": source_archive_sha256,
            "lockfile_sha256": lockfile_sha256, "source_root": source_root,
        }
        # Preserve legacy all-platform job identities; targeted acquisitions
        # must never reuse an incompatible checkpoint or deduplication record.
        if target_platform != "all":
            identity["target_platform"] = target_platform
        input_key = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        payload = {**identity, "input_key": input_key}
        init_db()
        with closing(get_connection()) as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            self._migrate_reservations(db)
            try:
                existing = db.execute(
                    """SELECT q.id,q.status FROM integration_source_acquisition_jobs s
                       JOIN runtime_jobs q ON q.id=s.runtime_job_id
                       WHERE s.tenant_id=? AND s.project_id=? AND s.input_key=?""",
                    (tenant_id, project_id, input_key),
                ).fetchone()
                if existing is not None:
                    job_id, status = int(existing["id"]), str(existing["status"])
                    if status in {"failed", "cancelled"} or (status == "completed" and force_restart):
                        self._check_active_limits(db, tenant_id, project_id)
                        self._check_storage_reservation(
                            db, tenant_id, project_id, exclude_job_id=job_id,
                            replace_artifact_key=replace_artifact_key,
                        )
                        db.execute(
                            """UPDATE runtime_jobs SET status='pending',attempts=0,claim_version=claim_version+1,
                               last_error='',locked_at=NULL,lease_expires_at=NULL,locked_by='',completed_at=NULL,
                               available_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                            (job_id,),
                        )
                        db.execute(
                            """UPDATE integration_source_acquisition_jobs SET phase='queued',completed_packages=0,
                               total_packages=0,result_json='{}',reserved_bytes=?,error_code='',updated_at=CURRENT_TIMESTAMP
                               WHERE runtime_job_id=?""",
                            (SOURCE_DEPENDENCY_RESERVATION_BYTES, job_id),
                        )
                    db.commit()
                    return self._public(db, job_id, tenant_id, project_id)

                self._check_active_limits(db, tenant_id, project_id)
                self._check_storage_reservation(
                    db, tenant_id, project_id, replace_artifact_key=replace_artifact_key,
                )
                changed = db.execute(
                    """INSERT INTO runtime_jobs(job_type,deduplication_key,payload_json,status,priority,max_attempts)
                       VALUES(?,?,?,'pending',0,2)""",
                    (SOURCE_DEPENDENCY_JOB_TYPE, input_key, json.dumps(payload, sort_keys=True, separators=(",", ":"))),
                )
                job_id = int(changed.lastrowid)
                db.execute(
                    """INSERT INTO integration_source_acquisition_jobs
                       (runtime_job_id,tenant_id,project_id,draft_id,input_key,source_archive_sha256,lockfile_sha256,source_root,reserved_bytes)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (job_id, tenant_id, project_id, draft_id, input_key, source_archive_sha256, lockfile_sha256, source_root,
                     SOURCE_DEPENDENCY_RESERVATION_BYTES),
                )
                db.commit()
                return self._public(db, job_id, tenant_id, project_id)
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise

    def get(self, *, job_id: int, tenant_id: str, project_id: str) -> dict[str, Any]:
        init_db()
        with closing(get_connection()) as db:
            self.ensure_schema(db)
            return self._public(db, job_id, tenant_id, project_id)

    def cancel(self, *, job_id: int, tenant_id: str, project_id: str) -> dict[str, Any]:
        init_db()
        with closing(get_connection()) as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    """SELECT q.status FROM integration_source_acquisition_jobs s
                       JOIN runtime_jobs q ON q.id=s.runtime_job_id
                       WHERE s.runtime_job_id=? AND s.tenant_id=? AND s.project_id=?""",
                    (job_id, tenant_id, project_id),
                ).fetchone()
                if row is None:
                    raise PlatformNotFoundError("Source acquisition job was not found in this project.")
                status = str(row["status"])
                if status not in {"pending", "running"}:
                    raise PlatformConflictError("Only a queued or running source acquisition can be cancelled.")
                db.execute(
                    """UPDATE runtime_jobs SET status='cancelled',claim_version=claim_version+1,
                       last_error='cancelled_by_authorized_caller',completed_at=CURRENT_TIMESTAMP,
                       locked_at=NULL,lease_expires_at=NULL,locked_by='',updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status IN ('pending','running')""",
                    (job_id,),
                )
                db.execute(
                    "UPDATE integration_source_acquisition_jobs SET phase='cancelled',updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=?",
                    (job_id,),
                )
                db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
        return self.get(job_id=job_id, tenant_id=tenant_id, project_id=project_id)

    def progress(self, *, job_id: int, claim: SourceAcquisitionClaim, phase: str, completed: int, total: int) -> None:
        with self.claimed_connection(job_id, claim) as db:
            changed = db.execute(
                """UPDATE integration_source_acquisition_jobs SET phase=?,completed_packages=?,total_packages=?,
                   updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=? AND EXISTS(
                     SELECT 1 FROM runtime_jobs WHERE id=? AND status='running')""",
                (phase[:40], max(0, int(completed)), max(0, int(total)), int(job_id), int(job_id)),
            ).rowcount
            if not changed:
                raise PlatformConflictError("Source acquisition is no longer running; progress was not recorded.")

    def complete(self, *, job_id: int, claim: SourceAcquisitionClaim, result: dict[str, Any]) -> None:
        with self.claimed_connection(job_id, claim) as db:
            changed = db.execute(
                """UPDATE integration_source_acquisition_jobs SET phase='completed',completed_packages=total_packages,
                   result_json=?,reserved_bytes=0,error_code='',updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=? AND EXISTS(
                     SELECT 1 FROM runtime_jobs WHERE id=? AND status='running')""",
                (json.dumps(result, sort_keys=True, separators=(",", ":")), int(job_id), int(job_id)),
            ).rowcount
            if not changed:
                raise PlatformConflictError("Source acquisition stopped before its result could be committed.")

    def fail(self, *, job_id: int, claim: SourceAcquisitionClaim, error_code: str, retrying: bool = False) -> None:
        with self.claimed_connection(job_id, claim) as db:
            db.execute(
                """UPDATE integration_source_acquisition_jobs SET phase=?,error_code=?,
                   updated_at=CURRENT_TIMESTAMP WHERE runtime_job_id=? AND EXISTS(
                     SELECT 1 FROM runtime_jobs WHERE id=? AND status<>'cancelled')""",
                ("retrying" if retrying else "failed", str(error_code)[:100], int(job_id), int(job_id)),
            )

    @staticmethod
    def _storage_accounting(
        db: Any, tenant_id: str, project_id: str, *, replace_artifact_key: str = "",
        exclude_artifact_keys: frozenset[str] = frozenset(), exclude_media_ids: frozenset[str] = frozenset(),
        exclude_dependency_job_ids: frozenset[int] = frozenset(),
        exclude_archive_job_ids: frozenset[int] = frozenset(),
    ) -> dict[str, int]:
        """Return the single project and tenant accounting used by admission and cleanup."""
        def has_table(name: str) -> bool:
            return db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
            ).fetchone() is not None
        artifact_bytes = tenant_artifact_bytes = 0
        if has_table("integration_source_artifacts"):
            excluded_keys = sorted(set(exclude_artifact_keys) | ({replace_artifact_key} if replace_artifact_key else set()))
            exclusion = f" AND artifact_key NOT IN ({','.join('?' for _ in excluded_keys)})" if excluded_keys else ""
            artifact_bytes = int(db.execute(
                "SELECT COALESCE(SUM(size_bytes),0) FROM integration_source_artifacts WHERE tenant_id=? AND project_id=?" + exclusion,
                (tenant_id, project_id, *excluded_keys),
            ).fetchone()[0])
            tenant_exclusion = f" AND NOT (project_id=? AND artifact_key IN ({','.join('?' for _ in excluded_keys)}))" if excluded_keys else ""
            tenant_artifact_bytes = int(db.execute(
                "SELECT COALESCE(SUM(size_bytes),0) FROM integration_source_artifacts WHERE tenant_id=?" + tenant_exclusion,
                (tenant_id, project_id, *excluded_keys) if excluded_keys else (tenant_id,),
            ).fetchone()[0])

        archive_bytes, tenant_archive_bytes = SourceAcquisitionJobStore._source_archive_usage(
            db, tenant_id, project_id, exclude_media_ids=exclude_media_ids,
        )

        def job_reservations(table: str, tenant_scope: str, tenant_params: tuple[Any, ...], excluded_ids: frozenset[int]) -> int:
            if not has_table(table) or not has_table("runtime_jobs"):
                return 0
            excluded = sorted(excluded_ids)
            exclusion = f" AND s.runtime_job_id NOT IN ({','.join('?' for _ in excluded)})" if excluded else ""
            return int(db.execute(
                f"""SELECT COALESCE(SUM(s.reserved_bytes),0) FROM {table} s
                    JOIN runtime_jobs q ON q.id=s.runtime_job_id
                    WHERE s.reserved_bytes>0 AND q.status IN ('pending','running','failed','cancelled')
                    AND {tenant_scope}{exclusion}""",
                (*tenant_params, *excluded),
            ).fetchone()[0])

        dependency_exclusions = exclude_dependency_job_ids
        archive_exclusions = exclude_archive_job_ids
        dependency_project = job_reservations(
            "integration_source_acquisition_jobs", "s.tenant_id=? AND s.project_id=?",
            (tenant_id, project_id), dependency_exclusions,
        )
        dependency_tenant = job_reservations(
            "integration_source_acquisition_jobs", "s.tenant_id=?", (tenant_id,), dependency_exclusions,
        )
        artifact_reservations = artifact_tenant_reservations = 0
        if has_table("integration_source_artifact_reservations"):
            artifact_reservations = int(db.execute(
                "SELECT COALESCE(SUM(reserved_bytes),0) FROM integration_source_artifact_reservations WHERE tenant_id=? AND project_id=?",
                (tenant_id, project_id),
            ).fetchone()[0])
            artifact_tenant_reservations = int(db.execute(
                "SELECT COALESCE(SUM(reserved_bytes),0) FROM integration_source_artifact_reservations WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()[0])
        archive_reservations = archive_tenant_reservations = 0
        if has_table("integration_source_archive_reservations"):
            archive_reservations = int(db.execute(
                """SELECT COALESCE(SUM(reserved_bytes),0) FROM integration_source_archive_reservations
                   WHERE tenant_id=? AND project_id=? AND created_at>datetime('now','-1 hour')""",
                (tenant_id, project_id),
            ).fetchone()[0])
            archive_tenant_reservations = int(db.execute(
                """SELECT COALESCE(SUM(reserved_bytes),0) FROM integration_source_archive_reservations
                   WHERE tenant_id=? AND created_at>datetime('now','-1 hour')""",
                (tenant_id,),
            ).fetchone()[0])
        archive_job_reservations = job_reservations(
            "integration_source_archive_acquisition_jobs", "s.tenant_id=? AND s.project_id=?",
            (tenant_id, project_id), archive_exclusions,
        )
        archive_job_tenant_reservations = job_reservations(
            "integration_source_archive_acquisition_jobs", "s.tenant_id=?", (tenant_id,), archive_exclusions,
        )
        project_total = artifact_bytes + archive_bytes + dependency_project + artifact_reservations + archive_reservations + archive_job_reservations
        tenant_total = tenant_artifact_bytes + tenant_archive_bytes + dependency_tenant + artifact_tenant_reservations + archive_tenant_reservations + archive_job_tenant_reservations
        return {
            "project_artifact_bytes": artifact_bytes, "tenant_artifact_bytes": tenant_artifact_bytes,
            "project_archive_bytes": archive_bytes, "tenant_archive_bytes": tenant_archive_bytes,
            "project_dependency_reservations": dependency_project, "tenant_dependency_reservations": dependency_tenant,
            "project_artifact_reservations": artifact_reservations, "tenant_artifact_reservations": artifact_tenant_reservations,
            "project_archive_reservations": archive_reservations, "tenant_archive_reservations": archive_tenant_reservations,
            "project_archive_job_reservations": archive_job_reservations,
            "tenant_archive_job_reservations": archive_job_tenant_reservations,
            "project_total_bytes": project_total, "tenant_total_bytes": tenant_total,
        }

    @staticmethod
    def _check_storage_reservation(
        db: Any, tenant_id: str, project_id: str, *, exclude_job_id: int = 0,
        exclude_archive_job_id: int = 0, replace_artifact_key: str = "",
        additional_reservation_bytes: int = SOURCE_DEPENDENCY_RESERVATION_BYTES,
    ) -> None:
        """Reserve worst-case source storage alongside all retained project artifacts."""
        usage = SourceAcquisitionJobStore._storage_accounting(
            db, tenant_id, project_id, replace_artifact_key=replace_artifact_key,
            exclude_dependency_job_ids=frozenset({exclude_job_id}) if exclude_job_id else frozenset(),
            exclude_archive_job_ids=frozenset({exclude_archive_job_id}) if exclude_archive_job_id else frozenset(),
        )
        requested_bytes = max(1, int(additional_reservation_bytes))
        requested_mb = max(1, (requested_bytes + 999_999) // 1_000_000)
        if usage["project_total_bytes"] + requested_bytes > SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES:
            raise PlatformConflictError(f"This project lacks the reserved storage needed for an acquisition of up to {requested_mb} MB.")
        if usage["tenant_total_bytes"] + requested_bytes > SOURCE_DEPENDENCY_STORAGE_PER_TENANT_BYTES:
            raise PlatformConflictError(f"This tenant lacks the reserved storage needed for an acquisition of up to {requested_mb} MB.")

    @staticmethod
    def _source_archive_usage(
        db: Any, tenant_id: str, project_id: str, *, exclude_media_ids: frozenset[str] = frozenset(),
    ) -> tuple[int, int]:
        """Count retained pinned GitHub archives, including rows awaiting draft repair.

        ``exclude_media_ids`` lets a caller price a hypothetical removal without changing rows.
        """
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='platform_media'").fetchone() is None:
            return 0, 0
        rows = db.execute(
            "SELECT id,project_id,metadata_json FROM platform_media WHERE tenant_id=? AND deleted_at IS NULL",
            (tenant_id,),
        ).fetchall()
        tenant: dict[tuple[str, str], int] = {}
        project: dict[tuple[str, str], int] = {}
        for row in rows:
            if str(row["id"]) in exclude_media_ids:
                continue
            scope = str(row["project_id"] or "")
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(metadata, dict) or not str(metadata.get("origin_url") or "").startswith("lynewright-source-archive://"):
                continue
            digest = str(metadata.get("sha256") or metadata.get("origin_url") or "unknown")
            try:
                size = max(0, int(metadata.get("bytes", metadata.get("size_bytes", 50_000_000))))
            except (TypeError, ValueError):
                size = 50_000_000
            key = (scope, digest)
            tenant[key] = max(tenant.get(key, 0), size)
            if scope == project_id:
                project[key] = max(project.get(key, 0), size)
        return sum(project.values()), sum(tenant.values())

    @staticmethod
    def _public(db: Any, job_id: int, tenant_id: str, project_id: str) -> dict[str, Any]:
        row = db.execute(
            """SELECT q.id,q.status,q.attempts,q.created_at,q.updated_at,q.last_error,q.payload_json,
                      s.draft_id,s.source_root,s.source_archive_sha256,s.lockfile_sha256,
                      s.phase,s.completed_packages,s.total_packages,s.result_json,s.reserved_bytes,s.error_code
               FROM integration_source_acquisition_jobs s
               JOIN runtime_jobs q ON q.id=s.runtime_job_id
               WHERE s.runtime_job_id=? AND s.tenant_id=? AND s.project_id=?""",
            (int(job_id), tenant_id, project_id),
        ).fetchone()
        if row is None:
            raise PlatformNotFoundError("Source acquisition job was not found in this project.")
        value = dict(row)
        value["target_platform"] = json.loads(value.pop("payload_json") or "{}").get("target_platform", "all")
        value["job_id"] = int(value.pop("id"))
        if value["status"] in {"completed", "failed", "cancelled"}:
            value["phase"] = value["status"]
        value["progress"] = (
            int(value["completed_packages"] * 100 / value["total_packages"])
            if value["total_packages"] else (100 if value["status"] == "completed" else 0)
        )
        value["result"] = json.loads(value.pop("result_json") or "{}")
        value["last_error"] = str(value["last_error"] or "")[:300]
        value["acquisition_only"] = True
        if value["status"] == "failed" and value["error_code"] == "dependency_bundle_budget_exceeded":
            value["blockers"] = [{"code": value["error_code"], "message": value["last_error"]}]
            value["next_action"] = (
                "Do not repeat the unchanged acquisition. Select an explicit intended linux/amd64 or linux/arm64 "
                "deployment target to omit incompatible optional binaries, or use a smaller dependency graph. "
                "A selected acquisition target still needs worker compatibility verification before building."
            )
        elif value["status"] in {"pending", "running"}:
            value["next_action"] = "Poll integrations.source_dependency_status for this job; do not queue a duplicate."
        elif value["status"] == "completed":
            value["next_action"] = "Dependencies are retained. Inspect build and runtime blockers; acquisition is not an installed integration."
        return value

    @staticmethod
    def _public_source_archive(db: Any, job_id: int, tenant_id: str, project_id: str) -> dict[str, Any]:
        row = db.execute(
            """SELECT q.id,q.status,q.attempts,q.created_at,q.updated_at,q.last_error,
                      s.draft_id,s.repository,s.commit_sha,s.phase,s.result_json,s.reserved_bytes,s.error_code
               FROM integration_source_archive_acquisition_jobs s
               JOIN runtime_jobs q ON q.id=s.runtime_job_id
               WHERE s.runtime_job_id=? AND s.tenant_id=? AND s.project_id=?""",
            (int(job_id), tenant_id, project_id),
        ).fetchone()
        if row is None:
            raise PlatformNotFoundError("Source archive job was not found in this project.")
        value = dict(row)
        value["job_id"] = int(value.pop("id"))
        if value["status"] in {"completed", "failed", "cancelled"}:
            value["phase"] = value["status"]
        value["progress"] = 100 if value["status"] == "completed" else 0
        value["result"] = json.loads(value.pop("result_json") or "{}")
        value["last_error"] = str(value["last_error"] or "")[:300]
        return value
