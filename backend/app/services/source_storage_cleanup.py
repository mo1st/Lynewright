"""Approval-gated cleanup of unused retained source storage and disabled setup drafts.

The plan is a pure read. The cleanup recomputes the same plan inside a
BEGIN IMMEDIATE transaction, refuses when its hash differs, deletes rows and
records a durable journal entry in that one transaction, and only then removes
files. A retry after a crash finishes the journalled file removals.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from app.services.platform_services import (
    PlatformConflictError, PlatformStore, PlatformValidationError,
)

CLEANUP_PLAN_VERSION = 2
MEDIA_ID = re.compile(r"med_[a-f0-9]{24}")
DRAFT_ID = re.compile(r"drf_[a-f0-9]{24}")
STORED_AS = re.compile(r"[a-z0-9-]{1,80}-[a-f0-9]{64}\.stored")
ARCHIVE_ORIGIN = "lynewright-source-archive://"
# Build and runtime states that no longer need their retained inputs.
RELEASED_BUILD_STATES = frozenset({"failed", "cancelled", "released"})
FINISHED_RUNTIME_STATES = frozenset({"stopped", "cancelled", "failed"})
FINISHED_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})
# Unreferenced storage might belong to a publisher that has not committed yet.
ORPHAN_GRACE = "-1 hour"
MAX_DRAFT_FILTER = 100
MAX_EXCLUDED_REPORTED = 50

NEVER_DELETED = (
    "enabled or enable-locked drafts",
    "anything referenced by a source build that is not failed, cancelled or released",
    "anything referenced by a source runtime that is not stopped, cancelled or failed",
    "drafts and storage of queued or running acquisition jobs",
    "drafts that are a source workspace's base or current revision",
    "storage still referenced by a draft that is not being deleted",
    "files that remain referenced by other managed media",
)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _table(db: Any, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def normalize_draft_ids(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, (list, tuple)) or len(value) > MAX_DRAFT_FILTER:
        raise PlatformValidationError(f"draft_ids must be a list of at most {MAX_DRAFT_FILTER} draft ids.")
    cleaned = sorted({str(item) for item in value})
    if any(DRAFT_ID.fullmatch(item) is None for item in cleaned):
        raise PlatformValidationError("draft_ids must contain valid draft ids.")
    return cleaned


def approval_subject(plan: dict[str, Any]) -> dict[str, Any]:
    """Exact set a human approves; compared for equality before any deletion."""
    candidates = plan["candidates"]
    return {
        "tenant_id": plan["tenant_id"], "project_id": plan["project_id"],
        "cleanup_hash": plan["cleanup_hash"],
        "draft_ids": sorted(item["id"] for item in candidates["drafts"]),
        "artifact_keys": sorted(item["artifact_key"] for item in candidates["artifacts"]),
        "archive_media_ids": sorted(item["media_id"] for item in candidates["archives"]),
        "bytes_freed": int(plan["storage"]["bytes_freed"]),
        "held_reservations": list(plan["held_reservations"]),
        "held_reservation_bytes": int(plan["storage"]["held_reservation_bytes"]),
        "released_reservation_bytes": int(plan["storage"]["released_reservation_bytes"]),
    }


class SourceStorageCleanup:
    def __init__(self, store: PlatformStore, *, tenant_id: str, project_id: str) -> None:
        if not tenant_id or not project_id:
            raise PlatformValidationError("A tenant and project are required.")
        self.store = store
        self.tenant_id = str(tenant_id)
        self.project_id = str(project_id)

    @staticmethod
    def ensure_schema(db: Any) -> None:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source_storage_cleanups(
          id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
          cleanup_hash TEXT NOT NULL, approved_by TEXT NOT NULL DEFAULT '',
          result_json TEXT NOT NULL, files_json TEXT NOT NULL,
          created_at REAL NOT NULL, files_removed_at REAL,
          UNIQUE(tenant_id,project_id,cleanup_hash)
        );
        """)

    # ------------------------------------------------------------------ plan
    def plan(self, draft_ids: Any = None) -> dict[str, Any]:
        """Read-only candidate computation; never writes."""
        wanted = normalize_draft_ids(draft_ids)
        with self.store.connection() as db:
            return self._plan(db, wanted)

    def _scoped(self, db: Any, sql: str, *params: Any) -> list[Any]:
        return db.execute(sql, (self.tenant_id, self.project_id, *params)).fetchall()

    def _protection(self, db: Any) -> tuple[dict[str, list[str]], set[str], set[str], set[str]]:
        """Draft ids and media ids that must not be deleted, plus the active runtime and build ids."""
        drafts: dict[str, list[str]] = {}
        media: set[str] = set()

        def protect(draft_id: str, reason: str) -> None:
            if draft_id and reason not in drafts.setdefault(draft_id, []):
                drafts[draft_id].append(reason)

        builds: dict[str, Any] = {}
        blocking_builds: set[str] = set()
        if _table(db, "integration_source_builds"):
            for row in self._scoped(db, "SELECT id,draft_id,state,intent_json,result_json FROM integration_source_builds WHERE tenant_id=? AND project_id=?"):
                builds[str(row["id"])] = row
                if str(row["state"]) not in RELEASED_BUILD_STATES:
                    blocking_builds.add(str(row["id"]))
        blocking_runtimes: dict[str, Any] = {}
        if _table(db, "source_runtimes"):
            for row in self._scoped(db, "SELECT id,build_id,state,intent_json FROM source_runtimes WHERE tenant_id=? AND project_id=?"):
                if str(row["state"]) not in FINISHED_RUNTIME_STATES:
                    blocking_runtimes[str(row["id"])] = row
                    blocking_builds.add(str(row["build_id"]))
                    media.update(MEDIA_ID.findall(str(row["intent_json"] or "")))
        for build_id in blocking_builds:
            row = builds.get(build_id)
            if row is None:
                continue
            reason = "referenced_by_build:" + str(row["state"])
            if any(str(item["build_id"]) == build_id for item in blocking_runtimes.values()):
                reason = "referenced_by_active_runtime"
            protect(str(row["draft_id"]), reason)
            media.update(MEDIA_ID.findall(str(row["intent_json"] or "") + str(row["result_json"] or "")))
        for table in ("integration_source_acquisition_jobs", "integration_source_archive_acquisition_jobs"):
            if _table(db, table) and _table(db, "runtime_jobs"):
                for row in self._scoped(db, f"""SELECT s.draft_id FROM {table} s JOIN runtime_jobs q ON q.id=s.runtime_job_id
                        WHERE s.tenant_id=? AND s.project_id=? AND q.status NOT IN ('completed','failed','cancelled')"""):
                    protect(str(row["draft_id"]), "in_flight_acquisition")
        if _table(db, "source_workspaces"):
            for row in self._scoped(db, "SELECT base_draft_id,current_draft_id FROM source_workspaces WHERE tenant_id=? AND project_id=?"):
                protect(str(row["base_draft_id"]), "source_workspace")
                protect(str(row["current_draft_id"]), "source_workspace")
        if _table(db, "integration_source_artifact_reservations"):
            for row in self._scoped(db, "SELECT artifact_key FROM integration_source_artifact_reservations WHERE tenant_id=? AND project_id=?"):
                media.add("artifact_reservation:" + str(row["artifact_key"]))
        return drafts, media, set(blocking_runtimes), blocking_builds

    @staticmethod
    def _worker_lock_status(path: Path) -> str:
        if path.is_symlink() or path.parent.is_symlink():
            return "worker claim lock cannot be verified"
        if not path.exists():
            return ""
        try:
            with path.open("r+b" if os.name == "nt" else "rb") as stream:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError:
            return "worker claim lock is active or cannot be verified"
        return ""

    @staticmethod
    def _checkpoint_has_output(path: Path) -> bool:
        if path.is_symlink() or path.parent.is_symlink():
            return True
        if not path.exists():
            return False
        if not path.is_dir():
            return True
        try:
            for base, dirs, files in os.walk(path, followlinks=False):
                if any((Path(base) / name).is_symlink() for name in dirs + files):
                    return True
                if files:
                    return True
        except OSError:
            return True
        return False

    def _has_partial_output(self, db: Any, row: Any, kind: str, root: Path) -> bool:
        job_id = int(row["runtime_job_id"])
        if self._checkpoint_has_output(root / ".source-acquisition" / f"job-{job_id}"):
            return True
        if kind == "dependency":
            prefix = f"lynewright-source-dependencies://{row['source_archive_sha256']}/{row['lockfile_sha256']}/"
        else:
            prefix = f"lynewright-source-archive://{row['repository']}/{row['commit_sha']}/"
        output_key = "dependency_bundle" if kind == "dependency" else "source_archive"
        try:
            result = json.loads(row["result_json"] or "{}")
        except (TypeError, ValueError):
            result = {}
        result_output = result.get(output_key) if isinstance(result, dict) else None
        result_media_id = str(result_output.get("media_id") or "") if isinstance(result_output, dict) else ""
        media_ids: set[str] = set()
        if _table(db, "platform_media"):
            for media in db.execute(
                "SELECT id,metadata_json FROM platform_media WHERE tenant_id=? AND project_id=?",
                (self.tenant_id, self.project_id),
            ):
                try:
                    metadata = json.loads(media["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(metadata, dict) or not str(metadata.get("origin_url") or "").startswith(prefix):
                    continue
                media_ids.add(str(media["id"]))
                stored_as = str(metadata.get("stored_as") or "")
                path = root / stored_as
                try:
                    size = int(metadata.get("bytes", metadata.get("size_bytes", -1)))
                except (TypeError, ValueError):
                    size = -1
                try:
                    complete_file = (STORED_AS.fullmatch(stored_as) is not None and not path.is_symlink()
                                     and path.is_file() and size >= 0 and path.stat().st_size == size)
                except OSError:
                    complete_file = False
                if not complete_file:
                    return True
        if kind == "dependency" and media_ids and _table(db, "integration_source_artifacts"):
            for media_id in media_ids:
                artifact = db.execute(
                    "SELECT stored_as,size_bytes FROM integration_source_artifacts WHERE tenant_id=? AND project_id=? AND media_id=?",
                    (self.tenant_id, self.project_id, media_id),
                ).fetchone()
                if artifact is None:
                    return True
                path = root / str(artifact["stored_as"] or "")
                try:
                    complete_file = (STORED_AS.fullmatch(str(artifact["stored_as"] or "")) is not None
                                     and not path.is_symlink() and path.is_file()
                                     and path.stat().st_size == int(artifact["size_bytes"]))
                except OSError:
                    complete_file = False
                if not complete_file:
                    return True
        if result_media_id and result_media_id not in media_ids:
            return True
        if _table(db, "integration_drafts"):
            draft = db.execute(
                "SELECT source_metadata_json FROM integration_drafts WHERE tenant_id=? AND project_id=? AND id=?",
                (self.tenant_id, self.project_id, row["draft_id"]),
            ).fetchone()
            try:
                metadata = json.loads(draft["source_metadata_json"] or "{}") if draft is not None else {}
            except (TypeError, ValueError):
                metadata = {}
            draft_output = metadata.get(output_key) if isinstance(metadata, dict) else None
            if isinstance(draft_output, dict):
                matches = (draft_output.get("source_archive_sha256") == row["source_archive_sha256"]
                           and draft_output.get("lockfile_sha256") == row["lockfile_sha256"]) if kind == "dependency" else (
                           str(draft_output.get("commit") or "").lower() == str(row["commit_sha"]).lower())
                draft_media_id = str(draft_output.get("media_id") or "")
                if matches and draft_media_id and draft_media_id not in media_ids:
                    return True
        # An unreferenced published file cannot be attributed safely to one job.
        prefixes = ("source-dependencies-",) if kind == "dependency" else ("source-archive-",)
        referenced: set[str] = set()
        if _table(db, "integration_source_artifacts"):
            referenced.update(str(item[0]) for item in db.execute(
                "SELECT stored_as FROM integration_source_artifacts WHERE stored_as<>''"
            ))
        if _table(db, "platform_media"):
            for media in db.execute("SELECT metadata_json FROM platform_media"):
                try:
                    metadata = json.loads(media[0] or "{}")
                except (TypeError, ValueError):
                    continue
                if isinstance(metadata, dict) and metadata.get("stored_as"):
                    referenced.add(str(metadata["stored_as"]))
        try:
            if root.is_symlink() or (root.exists() and not root.is_dir()):
                return True
            if root.is_dir():
                for path in root.iterdir():
                    if not path.name.startswith(prefixes) or not path.name.endswith(".stored"):
                        continue
                    if path.is_symlink() or path.is_file() and path.name not in referenced:
                        return True
        except OSError:
            return True
        return False

    def _held_reservations(self, db: Any) -> list[dict[str, Any]]:
        from app.services.integration_media_transfer import managed_media_root

        root = managed_media_root()
        held: list[dict[str, Any]] = []
        for table, kind, job_type in (
            ("integration_source_acquisition_jobs", "dependency", "integration.source_dependency_acquisition"),
            ("integration_source_archive_acquisition_jobs", "archive", "integration.source_archive_acquisition"),
        ):
            if not _table(db, table) or not _table(db, "runtime_jobs"):
                continue
            specific = "s.source_archive_sha256,s.lockfile_sha256,s.result_json" if kind == "dependency" else "s.repository,s.commit_sha,s.result_json"
            rows = self._scoped(db, f"""SELECT s.runtime_job_id,s.draft_id,s.reserved_bytes,s.phase,s.updated_at,
                    q.status,q.job_type,q.deduplication_key,q.locked_by,q.locked_at,q.lease_expires_at,
                    q.updated_at AS runtime_updated_at,{specific},
                    MAX(s.updated_at,q.updated_at) AS last_updated,
                    CASE WHEN datetime(MAX(s.updated_at,q.updated_at))<=datetime('now','-1 hour') THEN 1 ELSE 0 END AS old_enough
                FROM {table} s JOIN runtime_jobs q ON q.id=s.runtime_job_id
                WHERE s.tenant_id=? AND s.project_id=? AND s.reserved_bytes>0
                  AND q.status IN ('failed','cancelled') ORDER BY s.runtime_job_id""")
            for row in rows:
                job_id = int(row["runtime_job_id"])
                reasons: list[str] = []
                retry_pending = str(row["phase"]) in {"queued", "retrying"} or db.execute(
                    """SELECT 1 FROM runtime_jobs WHERE job_type=? AND deduplication_key=?
                       AND id<>? AND status IN ('pending','running') LIMIT 1""",
                    (job_type, row["deduplication_key"], job_id),
                ).fetchone() is not None
                if retry_pending:
                    reasons.append("a retry is pending")
                if row["locked_by"] or row["locked_at"] or row["lease_expires_at"]:
                    reasons.append("a worker claim or lease is present")
                lock_reason = self._worker_lock_status(root / ".source-acquisition" / f"job-{job_id}.lock")
                if lock_reason:
                    reasons.append(lock_reason)
                if not bool(row["old_enough"]):
                    reasons.append("last update is less than one hour old or invalid")
                if self._has_partial_output(db, row, kind, root):
                    reasons.append("partial output rows or files remain")
                held.append({
                    "kind": kind, "job_id": job_id, "draft_id": str(row["draft_id"]),
                    "status": str(row["status"]), "bytes": int(row["reserved_bytes"]),
                    "updated_at": str(row["last_updated"] or ""),
                    "releasable": not reasons,
                    "reason": "; ".join(reasons) if reasons else
                        "terminal for at least one hour; no pending retry, worker claim, or partial output",
                })
        return held

    def _plan(self, db: Any, wanted: list[str]) -> dict[str, Any]:
        from app.services.source_acquisition_jobs import (
            SOURCE_DEPENDENCY_RESERVATION_BYTES, SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES,
            SourceAcquisitionJobStore,
        )

        protected_drafts, protected_media, active_runtimes, active_builds = self._protection(db)
        rows = self._scoped(db, """SELECT id,status,enable_lock,enabled_integration_id,source_kind,source_metadata_json,
            draft_json,created_at FROM integration_drafts WHERE tenant_id=? AND project_id=? ORDER BY id""")
        draft_media: dict[str, set[str]] = {}
        media_refs: dict[str, set[str]] = {}
        details: dict[str, Any] = {}
        reasons: dict[str, list[str]] = {key: list(value) for key, value in protected_drafts.items()}
        for row in rows:
            draft_id = str(row["id"])
            details[draft_id] = row
            found = set(MEDIA_ID.findall(str(row["source_metadata_json"] or "") + str(row["draft_json"] or "")))
            draft_media[draft_id] = found
            for media_id in found:
                media_refs.setdefault(media_id, set()).add(draft_id)
            own = reasons.setdefault(draft_id, [])
            if str(row["status"]) == "enabled" or str(row["enabled_integration_id"] or ""):
                own.append("enabled")
            if int(row["enable_lock"] or 0):
                own.append("enable_in_progress")
            try:
                metadata = json.loads(row["source_metadata_json"] or "{}")
            except ValueError:
                metadata = {}
            linked_runtime = str(metadata.get("source_runtime_id") or "") if isinstance(metadata, dict) else ""
            linked_build = str(metadata.get("build_id") or "") if isinstance(metadata, dict) else ""
            if linked_runtime and linked_runtime in active_runtimes:
                own.append("source_runtime_active")
            if linked_build and linked_build in active_builds:
                own.append("source_build_active")
        eligible = sorted(draft_id for draft_id, own in reasons.items() if draft_id in details and not own)
        candidate_ids = sorted(set(eligible) & set(wanted)) if wanted else eligible
        candidate_set = set(candidate_ids)

        artifact_rows = db.execute("""SELECT a.artifact_key,a.media_id,a.sha256,a.size_bytes,a.stored_as,
            a.created_at<=datetime('now',?) AS old_enough
            FROM integration_source_artifacts a WHERE a.tenant_id=? AND a.project_id=? ORDER BY a.artifact_key""",
            (ORPHAN_GRACE, self.tenant_id, self.project_id)).fetchall()
        media_rows = db.execute("""SELECT id,name,metadata_json,created_at<=datetime('now',?) AS old_enough
            FROM platform_media WHERE tenant_id=? AND project_id=? AND deleted_at IS NULL ORDER BY id""",
            (ORPHAN_GRACE, self.tenant_id, self.project_id)).fetchall()

        def releasable(media_id: str, old_enough: bool, artifact_key: str = "") -> bool:
            if media_id in protected_media or ("artifact_reservation:" + artifact_key) in protected_media:
                return False
            holders = media_refs.get(media_id, set())
            if holders:
                return holders <= candidate_set
            return old_enough and not wanted

        artifacts: list[dict[str, Any]] = []
        for row in artifact_rows:
            if releasable(str(row["media_id"]), bool(row["old_enough"]), str(row["artifact_key"])):
                artifacts.append({"artifact_key": str(row["artifact_key"]), "media_id": str(row["media_id"]),
                                  "sha256": str(row["sha256"]), "bytes": int(row["size_bytes"]),
                                  "stored_as": str(row["stored_as"])})
        bound_media = {str(row["media_id"]) for row in artifact_rows}
        archives: list[dict[str, Any]] = []
        for row in media_rows:
            media_id = str(row["id"])
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except ValueError:
                continue
            if not isinstance(metadata, dict) or not str(metadata.get("origin_url") or "").startswith(ARCHIVE_ORIGIN):
                continue
            if media_id in bound_media or not releasable(media_id, bool(row["old_enough"])):
                continue
            try:
                size = max(0, int(metadata.get("bytes", metadata.get("size_bytes", 50_000_000))))
            except (TypeError, ValueError):
                size = 50_000_000
            archives.append({"media_id": media_id, "name": str(row["name"])[:160], "bytes": size,
                             "sha256": str(metadata.get("sha256") or ""), "stored_as": str(metadata.get("stored_as") or "")})

        removed_keys = {item["artifact_key"] for item in artifacts}
        held_reservations = self._held_reservations(db)
        releasable_dependency_ids = frozenset(
            item["job_id"] for item in held_reservations if item["kind"] == "dependency" and item["releasable"]
        )
        releasable_archive_ids = frozenset(
            item["job_id"] for item in held_reservations if item["kind"] == "archive" and item["releasable"]
        )
        released_reservation_bytes = sum(item["bytes"] for item in held_reservations if item["releasable"])
        held_reservation_bytes = sum(item["bytes"] for item in held_reservations)
        before_usage = SourceAcquisitionJobStore._storage_accounting(db, self.tenant_id, self.project_id)
        after_usage = SourceAcquisitionJobStore._storage_accounting(
            db, self.tenant_id, self.project_id,
            exclude_artifact_keys=frozenset(removed_keys),
            exclude_media_ids=frozenset(
                [item["media_id"] for item in artifacts] + [item["media_id"] for item in archives]
            ),
            exclude_dependency_job_ids=releasable_dependency_ids,
            exclude_archive_job_ids=releasable_archive_ids,
        )
        usage_before = before_usage["project_total_bytes"]
        usage_after = after_usage["project_total_bytes"]
        stored_before = before_usage["project_artifact_bytes"] + before_usage["project_archive_bytes"]
        stored_after = after_usage["project_artifact_bytes"] + after_usage["project_archive_bytes"]
        reservations_before = usage_before - stored_before
        reservations_after = usage_after - stored_after
        limit = SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES

        draft_items = []
        for draft_id in candidate_ids:
            row = details[draft_id]
            try:
                metadata = json.loads(row["source_metadata_json"] or "{}")
            except ValueError:
                metadata = {}
            repository = metadata.get("repository") if isinstance(metadata, dict) else ""
            draft_items.append({
                "id": draft_id, "status": str(row["status"]), "source_kind": str(row["source_kind"]),
                "repository": repository[:200] if isinstance(repository, str) else "",
                "created_at": str(row["created_at"]), "media_ids": sorted(draft_media.get(draft_id, set())),
            })
        excluded = [{"draft_id": draft_id, "reasons": own} for draft_id, own in sorted(reasons.items())
                    if draft_id in details and own and (not wanted or draft_id in wanted)]
        plan = {
            "tenant_id": self.tenant_id, "project_id": self.project_id,
            "candidates": {"drafts": draft_items, "artifacts": artifacts, "archives": archives},
            "held_reservations": held_reservations,
            "storage": {
                "limit_bytes": limit, "usage_before_bytes": usage_before, "usage_after_bytes": usage_after,
                "bytes_freed": usage_before - usage_after, "headroom_after_bytes": max(0, limit - usage_after),
                "stored_usage_before_bytes": stored_before, "stored_usage_after_bytes": stored_after,
                "reservations_before_bytes": reservations_before, "reservations_after_bytes": reservations_after,
                "held_reservation_bytes": held_reservation_bytes,
                "released_reservation_bytes": released_reservation_bytes,
                "dependency_acquisition_reserves_bytes": SOURCE_DEPENDENCY_RESERVATION_BYTES,
                "fits_dependency_acquisition_after": usage_after + SOURCE_DEPENDENCY_RESERVATION_BYTES <= limit,
            },
            "not_deletable_drafts": excluded[:MAX_EXCLUDED_REPORTED],
            "not_deletable_draft_count": len(excluded),
            "never_deleted": list(NEVER_DELETED),
            "filter_draft_ids": wanted,
        }
        identity = {
            "v": CLEANUP_PLAN_VERSION, "tenant_id": self.tenant_id, "project_id": self.project_id,
            "drafts": candidate_ids,
            "artifacts": sorted([item["artifact_key"], item["media_id"], item["sha256"], item["bytes"]] for item in artifacts),
            "archives": sorted([item["media_id"], item["sha256"], item["bytes"]] for item in archives),
            "held_reservations": held_reservations,
            "storage_accounting": {"before": before_usage, "after": after_usage},
        }
        plan["cleanup_hash"] = hashlib.sha256(_canonical(identity).encode("utf-8")).hexdigest()
        plan["empty"] = not (candidate_ids or artifacts or archives or releasable_dependency_ids or releasable_archive_ids)
        return plan

    # --------------------------------------------------------------- cleanup
    def find_applied(self, cleanup_hash: str) -> dict[str, Any] | None:
        with self.store.connection() as db:
            self.ensure_schema(db)
            row = db.execute("SELECT * FROM source_storage_cleanups WHERE tenant_id=? AND project_id=? AND cleanup_hash=?",
                             (self.tenant_id, self.project_id, cleanup_hash)).fetchone()
        return dict(row) if row is not None else None

    def execute(
        self, cleanup_hash: str, *, draft_ids: Any = None, approval_subject_value: dict[str, Any] | None,
        approved_by: str = "",
    ) -> dict[str, Any]:
        """Delete exactly the approved plan, or refuse.

        ``approval_subject_value`` is the subject the human approved; ``None`` is
        accepted only to resume a cleanup whose journal entry already exists.
        """
        if not re.fullmatch(r"[a-f0-9]{64}", str(cleanup_hash or "")):
            raise PlatformValidationError("cleanup_hash must be the hash returned by source_storage.plan_cleanup.")
        wanted = normalize_draft_ids(draft_ids)
        with self.store.connection() as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                journal = db.execute("SELECT * FROM source_storage_cleanups WHERE tenant_id=? AND project_id=? AND cleanup_hash=?",
                                     (self.tenant_id, self.project_id, cleanup_hash)).fetchone()
                if journal is not None:
                    db.rollback()
                    return self._finish(dict(journal), already_applied=True)
                if approval_subject_value is None:
                    raise PlatformConflictError("A human approval of this exact cleanup is required.")
                plan = self._plan(db, wanted)
                if plan["cleanup_hash"] != cleanup_hash or approval_subject(plan) != approval_subject_value:
                    raise PlatformConflictError("Retained source storage changed after the plan was approved; plan the cleanup again.")
                if plan["empty"]:
                    raise PlatformConflictError("There is nothing to clean up.")
                draft_list = [item["id"] for item in plan["candidates"]["drafts"]]
                artifact_keys = [item["artifact_key"] for item in plan["candidates"]["artifacts"]]
                media_ids = sorted({item["media_id"] for item in plan["candidates"]["artifacts"]}
                                   | {item["media_id"] for item in plan["candidates"]["archives"]})
                files = sorted({item["stored_as"] for item in plan["candidates"]["artifacts"] + plan["candidates"]["archives"]
                                if STORED_AS.fullmatch(item["stored_as"])})
                for draft_id in draft_list:
                    changed = db.execute("""DELETE FROM integration_drafts WHERE tenant_id=? AND project_id=? AND id=?
                        AND status!='enabled' AND enable_lock=0 AND enabled_integration_id=''""",
                        (self.tenant_id, self.project_id, draft_id)).rowcount
                    if changed != 1:
                        raise PlatformConflictError("A draft changed during cleanup; plan the cleanup again.")
                for key in artifact_keys:
                    db.execute("DELETE FROM integration_source_artifacts WHERE tenant_id=? AND project_id=? AND artifact_key=?",
                               (self.tenant_id, self.project_id, key))
                now = time.time()
                for media_id in media_ids:
                    db.execute("UPDATE platform_media SET deleted_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND project_id=? AND id=? AND deleted_at IS NULL",
                               (self.tenant_id, self.project_id, media_id))
                    if _table(db, "platform_media_links"):
                        db.execute("UPDATE platform_media_links SET revoked_at=? WHERE tenant_id=? AND media_id=? AND revoked_at IS NULL",
                                   (now, self.tenant_id, media_id))
                released_reservations: list[dict[str, Any]] = []
                for item in plan["held_reservations"]:
                    if not item["releasable"]:
                        continue
                    table = "integration_source_acquisition_jobs" if item["kind"] == "dependency" else "integration_source_archive_acquisition_jobs"
                    changed = db.execute(
                        f"UPDATE {table} SET reserved_bytes=0 WHERE tenant_id=? AND project_id=? AND runtime_job_id=? AND reserved_bytes=?",
                        (self.tenant_id, self.project_id, item["job_id"], item["bytes"]),
                    ).rowcount
                    if changed != 1:
                        raise PlatformConflictError("A held source reservation changed during cleanup; plan the cleanup again.")
                    released_reservations.append({
                        "kind": item["kind"], "job_id": item["job_id"], "bytes": item["bytes"],
                    })
                result = {
                    "status": "deleted", "project_id": self.project_id, "cleanup_hash": cleanup_hash,
                    "deleted_draft_ids": draft_list, "deleted_artifact_keys": artifact_keys,
                    "deleted_archive_media_ids": [item["media_id"] for item in plan["candidates"]["archives"]],
                    "bytes_freed": plan["storage"]["bytes_freed"], "usage_after_bytes": plan["storage"]["usage_after_bytes"],
                    "limit_bytes": plan["storage"]["limit_bytes"],
                    "released_reservations": released_reservations,
                    "released_reservation_bytes": sum(item["bytes"] for item in released_reservations),
                }
                entry = {"id": "ssc_" + hashlib.sha256(f"{self.tenant_id}:{self.project_id}:{cleanup_hash}".encode()).hexdigest()[:24],
                         "tenant_id": self.tenant_id, "project_id": self.project_id, "cleanup_hash": cleanup_hash,
                         "approved_by": str(approved_by)[:200], "result_json": _canonical(result),
                         "files_json": _canonical(files), "created_at": now, "files_removed_at": None}
                db.execute("""INSERT INTO source_storage_cleanups
                    (id,tenant_id,project_id,cleanup_hash,approved_by,result_json,files_json,created_at)
                    VALUES(:id,:tenant_id,:project_id,:cleanup_hash,:approved_by,:result_json,:files_json,:created_at)""", entry)
                db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
        return self._finish(entry, already_applied=False)

    def _finish(self, entry: dict[str, Any], *, already_applied: bool) -> dict[str, Any]:
        """Remove journalled files after the row deletions committed; safe to repeat."""
        result = json.loads(entry["result_json"])
        removed = kept = 0
        if entry.get("files_removed_at") is None:
            from app.services.integration_media_transfer import managed_media_root
            root = managed_media_root()
            for stored_as in json.loads(entry["files_json"]):
                outcome = self._remove_file(root, str(stored_as))
                removed += outcome == "removed"
                kept += outcome == "kept"
            with self.store.connection() as db, db:
                db.execute("UPDATE source_storage_cleanups SET files_removed_at=? WHERE id=? AND files_removed_at IS NULL",
                           (time.time(), entry["id"]))
        return {**result, "already_applied": already_applied, "files_removed": removed, "files_kept_shared": kept}

    def _remove_file(self, root: Path, stored_as: str) -> str:
        if STORED_AS.fullmatch(stored_as) is None:
            return "skipped"
        target = root / stored_as
        digest = stored_as.rsplit("-", 1)[1].removesuffix(".stored")
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for row in db.execute("SELECT metadata_json FROM platform_media WHERE deleted_at IS NULL AND metadata_json LIKE ?",
                                      ("%" + digest + "%",)).fetchall():
                    try:
                        details = json.loads(row["metadata_json"] or "{}")
                    except ValueError:
                        continue
                    if isinstance(details, dict) and str(details.get("stored_as") or "") == stored_as:
                        return "kept"
                if db.execute("SELECT 1 FROM integration_source_artifacts WHERE stored_as=? LIMIT 1", (stored_as,)).fetchone():
                    return "kept"
                try:
                    if target.is_symlink() or target.resolve().parent != root.resolve():
                        return "skipped"
                    existed = target.exists()
                    target.unlink(missing_ok=True)
                except OSError:
                    return "skipped"
                return "removed" if existed else "missing"
            finally:
                if db.in_transaction:
                    db.rollback()
