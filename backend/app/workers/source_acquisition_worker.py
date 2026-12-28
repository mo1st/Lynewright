"""Execute durable, bounded source dependency acquisition jobs."""
from __future__ import annotations

import json
import shutil
from contextlib import closing
from threading import Event
from typing import Any

from app.database import get_connection, init_db
from app.services.job_queue import owns_claim
from app.services.platform_services import PlatformConflictError, PlatformOperationError
from app.services.source_acquisition_jobs import (
    SourceAcquisitionJobStore, SourceAcquisitionClaim, acquisition_workspace_lock, SOURCE_ARCHIVE_JOB_TYPE, SOURCE_DEPENDENCY_JOB_TYPE,
)
from app.workers.runtime_job_worker import register_runtime_job_handler


def _handle_source_dependency_job(
    job: dict[str, Any], worker_id: str, claim_version: int, ownership_lost: Event,
) -> dict[str, Any]:
    job_id = int(job["id"])
    claim = SourceAcquisitionClaim(job_id, worker_id, claim_version)
    payload = json.loads(str(job.get("payload_json") or "{}"))
    tenant_id = str(payload.get("tenant_id") or "")
    project_id = str(payload.get("project_id") or "")
    draft_id = str(payload.get("draft_id") or "")
    source_root = str(payload.get("source_root") or ".")
    target_platform = str(payload.get("target_platform") or "all")
    if not tenant_id or not project_id or not draft_id:
        raise PlatformOperationError("Source acquisition job has incomplete project scope.")
    tracker = SourceAcquisitionJobStore()
    tracked = tracker.get(job_id=job_id, tenant_id=tenant_id, project_id=project_id)
    if (tracked["draft_id"] != draft_id or tracked["source_root"] != source_root
            or tracked["target_platform"] != target_platform
            or tracked["source_archive_sha256"] != payload.get("source_archive_sha256")
            or tracked["lockfile_sha256"] != payload.get("lockfile_sha256")):
        raise PlatformOperationError("Source acquisition job payload does not match its durable scoped record.")

    def ensure_claim() -> None:
        if ownership_lost.is_set():
            raise PlatformOperationError("Source acquisition worker lost its job lease.")
        init_db()
        with closing(get_connection()) as db:
            if not owns_claim(db, job_id=job_id, worker_id=worker_id, claim_version=claim_version):
                raise PlatformOperationError("Source acquisition job was cancelled or its lease expired.")

    def report_progress(completed: int, total: int) -> None:
        ensure_claim()
        tracker.progress(
            job_id=job_id, claim=claim, phase="downloading_and_verifying", completed=completed, total=total,
        )

    try:
        ensure_claim()
        from app.services.integration_drafts import IntegrationDraftService
        from app.services.integration_host import management_service

        actor_id = "source-acquisition-worker"
        service = IntegrationDraftService(
            management_service(tenant_id, actor_id), project_id=project_id, actor_id=actor_id,
        )
        draft = service.get(draft_id)
        source_metadata = draft.get("source_metadata") if isinstance(draft.get("source_metadata"), dict) else {}
        archive = source_metadata.get("source_archive") if isinstance(source_metadata.get("source_archive"), dict) else {}
        admission = source_metadata.get("node_source_admission") if isinstance(source_metadata.get("node_source_admission"), dict) else {}
        if (archive.get("sha256") != tracked["source_archive_sha256"]
                or admission.get("lockfile_sha256") != tracked["lockfile_sha256"]
                or admission.get("source_root") != source_root):
            raise PlatformOperationError("The source draft changed after this acquisition was queued; inspect it and start a new acquisition.")
        with acquisition_workspace_lock(job_id, ensure_claim):
            result = service.acquire_node_dependencies(
                draft_id, source_root=source_root,
                target_platform=target_platform,
                progress_callback=report_progress, cancel_check=ensure_claim,
                deadline_seconds=900, checkpoint_id=str(job_id), acquisition_claim=claim,
            )
            ensure_claim()
            from app.services.integration_media_transfer import managed_media_root
            media_root = managed_media_root().resolve()
            checkpoint_root = media_root / ".source-acquisition"
            checkpoint = checkpoint_root / f"job-{job_id}"
            if (not checkpoint_root.is_symlink() and checkpoint_root.resolve().parent == media_root
                    and not checkpoint.is_symlink() and checkpoint.resolve().parent == checkpoint_root.resolve()
                    and checkpoint.is_dir()):
                shutil.rmtree(checkpoint)
            tracker.complete(job_id=job_id, claim=claim, result=result)
            return result
    except BaseException as exc:
        error_code = str(getattr(exc, "code", "source_acquisition_failed"))
        try:
            tracker.fail(
                job_id=job_id, claim=claim, error_code=error_code,
                retrying=int(job.get("attempts") or 1) < int(job.get("max_attempts") or 1),
            )
        except PlatformConflictError:
            pass

        raise


def _handle_source_archive_job(
    job: dict[str, Any], worker_id: str, claim_version: int, ownership_lost: Event,
) -> dict[str, Any]:
    job_id = int(job["id"])
    claim = SourceAcquisitionClaim(job_id, worker_id, claim_version)
    payload = json.loads(str(job.get("payload_json") or "{}"))
    tenant_id = str(payload.get("tenant_id") or "")
    project_id = str(payload.get("project_id") or "")
    draft_id = str(payload.get("draft_id") or "")
    if not tenant_id or not project_id or not draft_id:
        raise PlatformOperationError("Source archive job has incomplete project scope.")
    tracker = SourceAcquisitionJobStore()
    tracked = tracker.get_source_archive(job_id=job_id, tenant_id=tenant_id, project_id=project_id)
    if (tracked["draft_id"] != draft_id or tracked["repository"] != payload.get("repository")
            or tracked["commit_sha"] != str(payload.get("commit_sha") or "").lower()):
        raise PlatformOperationError("Source archive job payload does not match its durable scoped record.")

    def ensure_claim() -> None:
        if ownership_lost.is_set():
            raise PlatformOperationError("Source archive worker lost its job lease.")
        init_db()
        with closing(get_connection()) as db:
            if not owns_claim(db, job_id=job_id, worker_id=worker_id, claim_version=claim_version):
                raise PlatformOperationError("Source archive acquisition was cancelled or its lease expired.")

    try:
        ensure_claim()
        from app.services.integration_drafts import IntegrationDraftService
        from app.services.integration_host import management_service

        actor_id = "source-archive-worker"
        service = IntegrationDraftService(
            management_service(tenant_id, actor_id), project_id=project_id, actor_id=actor_id,
        )
        draft = service.get(draft_id)
        metadata = draft.get("source_metadata") if isinstance(draft.get("source_metadata"), dict) else {}
        if (metadata.get("repository") != tracked["repository"]
                or str(metadata.get("commit") or "").lower() != tracked["commit_sha"]):
            raise PlatformOperationError("The repository draft changed after its source archive was queued; inspect it and start a new acquisition.")
        tracker.progress_source_archive(job_id=job_id, claim=claim, phase="downloading_and_validating")
        with acquisition_workspace_lock(job_id, ensure_claim):
            result = service.acquire_source_archive_for_worker(draft_id, cancel_check=ensure_claim, acquisition_claim=claim)
            ensure_claim()
            result_metadata = result.get("source_metadata") if isinstance(result.get("source_metadata"), dict) else {}
            archive = result_metadata.get("source_archive") if isinstance(result_metadata.get("source_archive"), dict) else {}
            if archive.get("commit") != tracked["commit_sha"]:
                raise PlatformOperationError("Source archive completion did not retain the requested immutable commit.")
            tracker.complete_source_archive(job_id=job_id, claim=claim, result={"source_archive": archive})
            return {"source_archive": archive}
    except BaseException as exc:
        try:
            tracker.fail_source_archive(
                job_id=job_id, claim=claim, error_code=str(getattr(exc, "code", "source_archive_acquisition_failed")),
                retrying=int(job.get("attempts") or 1) < int(job.get("max_attempts") or 1),
            )
        except PlatformConflictError:
            pass

        raise


def prune_source_acquisition_retained_data(*, retention_seconds: int = 86_400) -> dict[str, int]:
    """Remove expired terminal checkpoints and unreferenced bundle publish orphans."""
    from datetime import UTC, datetime

    retention_seconds = max(86_400, min(int(retention_seconds), 30 * 86_400))
    init_db()
    from app.services.integration_media_transfer import managed_media_root
    root = managed_media_root()
    checkpoint_root = root / ".source-acquisition"
    removed_dirs = removed_bytes = removed_orphans = 0
    with closing(get_connection()) as db, db:
        SourceAcquisitionJobStore.ensure_schema(db)
        from app.services.integration_drafts import IntegrationDraftStore
        IntegrationDraftStore.ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        SourceAcquisitionJobStore._migrate_reservations(db)
        db.execute(
            "DELETE FROM integration_source_archive_reservations WHERE created_at<=datetime('now','-1 hour')"
        )
        terminal_ids = {int(row[0]) for row in db.execute(
            """SELECT id FROM runtime_jobs WHERE job_type IN (?,?)
               AND status IN ('completed','failed','cancelled') AND updated_at<=datetime('now',?)""",
            (SOURCE_DEPENDENCY_JOB_TYPE, SOURCE_ARCHIVE_JOB_TYPE, f"-{retention_seconds} seconds"),
        ).fetchall()}
        candidates = set(terminal_ids)
        if checkpoint_root.exists() and not checkpoint_root.is_symlink() and checkpoint_root.resolve().parent == root.resolve():
            import re
            import time
            for path in checkpoint_root.iterdir():
                match = re.fullmatch(r"job-([0-9]+)", path.name)
                if (match and not path.is_symlink() and path.is_dir()
                        and time.time() - path.stat().st_mtime >= retention_seconds
                        and db.execute("SELECT 1 FROM runtime_jobs WHERE id=?", (int(match.group(1)),)).fetchone() is None):
                    candidates.add(int(match.group(1)))
        for job_id in candidates:
            checkpoint = checkpoint_root / f"job-{job_id}"
            try:
                with acquisition_workspace_lock(job_id, lambda: None, wait_seconds=0):
                    if (checkpoint.exists() and not checkpoint.is_symlink()
                            and checkpoint.resolve().parent == checkpoint_root.resolve() and checkpoint.is_dir()):
                        removed_bytes += sum(item.stat().st_size for item in checkpoint.rglob("*") if item.is_file() and not item.is_symlink())
                        shutil.rmtree(checkpoint)
                        removed_dirs += 1
                    for table in ("integration_source_acquisition_jobs", "integration_source_archive_acquisition_jobs"):
                        db.execute(f"UPDATE {table} SET reserved_bytes=0 WHERE runtime_job_id=?", (job_id,))
            except PlatformConflictError:
                continue

        active_jobs = int(db.execute(
            "SELECT COUNT(*) FROM runtime_jobs WHERE job_type IN (?,?) AND status IN ('pending','running')",
            (SOURCE_DEPENDENCY_JOB_TYPE, SOURCE_ARCHIVE_JOB_TYPE),
        ).fetchone()[0])
        if active_jobs == 0 and root.exists() and root.is_dir() and not root.is_symlink():
            referenced = {str(row[0]) for row in db.execute(
                "SELECT stored_as FROM integration_source_artifacts"
            ).fetchall()}
            for row in db.execute("SELECT metadata_json FROM platform_media WHERE deleted_at IS NULL").fetchall():
                try:
                    metadata = json.loads(row[0] or "{}")
                    if isinstance(metadata, dict) and str(metadata.get("origin_url", "")).startswith("lynewright-source-archive://"):
                        referenced.add(str(metadata.get("stored_as", "")))
                except (TypeError, ValueError):
                    continue
            now = datetime.now(UTC).timestamp()
            for path in root.iterdir():
                if path.is_symlink() or not path.is_file():
                    continue
                if not (path.name.startswith(("source-dependencies-", "source-archive-")) and path.name.endswith(".stored")):
                    continue
                if path.name in referenced or now - path.stat().st_mtime < retention_seconds:
                    continue
                file_bytes = path.stat().st_size
                path.unlink()
                removed_bytes += file_bytes
                removed_orphans += 1
    return {"checkpoint_directories_removed": removed_dirs, "orphan_bundle_files_removed": removed_orphans,
            "bytes_removed": removed_bytes}


def register_source_acquisition_handler() -> Any:
    dependency = register_runtime_job_handler(SOURCE_DEPENDENCY_JOB_TYPE, _handle_source_dependency_job)
    archive = register_runtime_job_handler(SOURCE_ARCHIVE_JOB_TYPE, _handle_source_archive_job)
    return dependency or archive
