from __future__ import annotations

import hashlib
import io
import os
import tarfile
from contextlib import closing, contextmanager

import pytest

from app.database import get_connection, init_db
from app.services.job_queue import DatabaseRuntimeJobQueue
from app.services.platform_services import PlatformConflictError
from app.services.source_acquisition_jobs import (
    SourceAcquisitionClaim, SourceAcquisitionJobStore, acquisition_workspace_lock,
    SOURCE_ARCHIVE_JOB_TYPE, SOURCE_DEPENDENCY_JOB_TYPE,
)


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "recovery.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    init_db()
    return SourceAcquisitionJobStore()


def enqueue(store, kind, digit="1", project="project-a"):
    scope = dict(tenant_id="ten_default", project_id=project, draft_id="drf_" + digit * 24)
    if kind == "archive":
        return store.enqueue_source_archive(**scope, repository="owner/repo", commit_sha="f" * 40)
    return store.enqueue(**scope, source_archive_sha256="a" * 64, lockfile_sha256="b" * 64, source_root=".")


def claim_job(kind, owner):
    job = DatabaseRuntimeJobQueue().claim_next(
        worker_id=owner, lease_seconds=60,
        job_types=(SOURCE_ARCHIVE_JOB_TYPE if kind == "archive" else SOURCE_DEPENDENCY_JOB_TYPE,),
    )
    assert job is not None
    return SourceAcquisitionClaim(int(job["id"]), owner, int(job["claim_version"]))


@pytest.mark.parametrize("kind", ["archive", "dependencies"])
def test_reclaimed_worker_cannot_change_progress_result_or_reservation(jobs, kind):
    item = enqueue(jobs, kind)
    old = claim_job(kind, "old")
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET lease_expires_at=datetime('now','-1 second') WHERE id=?", (item["job_id"],))
    current = claim_job(kind, "current")
    progress = jobs.progress_source_archive if kind == "archive" else jobs.progress
    complete = jobs.complete_source_archive if kind == "archive" else jobs.complete
    fail = jobs.fail_source_archive if kind == "archive" else jobs.fail
    args = {} if kind == "archive" else {"completed": 1, "total": 2}
    for mutation in (
        lambda: progress(job_id=item["job_id"], claim=old, phase="obsolete", **args),
        lambda: complete(job_id=item["job_id"], claim=old, result={"owner": "obsolete"}),
        lambda: fail(job_id=item["job_id"], claim=old, error_code="obsolete"),
    ):
        with pytest.raises(PlatformConflictError, match="claim"):
            mutation()
    read = jobs.get_source_archive if kind == "archive" else jobs.get
    before = read(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")
    assert before["result"] == {} and before["reserved_bytes"] == item["reserved_bytes"]
    complete(job_id=item["job_id"], claim=current, result={"owner": "current"})
    assert read(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")["result"] == {"owner": "current"}


def test_lease_expiry_at_commit_rolls_back_result_and_reservation(jobs):
    item = enqueue(jobs, "archive")
    current = claim_job("archive", "current")

    class ExpiringClaim:
        job_id = current.job_id
        checks = 0

        def assert_owned(self, db):
            self.checks += 1
            if self.checks == 2:
                db.execute("UPDATE runtime_jobs SET lease_expires_at=datetime('now','-1 second') WHERE id=?", (self.job_id,))
            current.assert_owned(db)

    with pytest.raises(PlatformConflictError, match="claim"):
        jobs.complete_source_archive(job_id=item["job_id"], claim=ExpiringClaim(), result={"owner": "expired"})
    result = jobs.get_source_archive(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")
    assert result["result"] == {} and result["reserved_bytes"] == item["reserved_bytes"]


@pytest.mark.parametrize("kind", ["archive", "dependencies"])
@pytest.mark.parametrize("limit", ["PROJECT", "TENANT", "GLOBAL"])
def test_retries_obey_all_active_limits(jobs, monkeypatch, kind, limit):
    import app.services.source_acquisition_jobs as module
    monkeypatch.setattr(module, "MAX_ACTIVE_SOURCE_JOBS_PER_PROJECT", 10)
    monkeypatch.setattr(module, "MAX_ACTIVE_SOURCE_JOBS_PER_TENANT", 10)
    monkeypatch.setattr(module, "MAX_ACTIVE_SOURCE_JOBS_GLOBAL", 10)
    name = "MAX_ACTIVE_SOURCE_JOBS_GLOBAL" if limit == "GLOBAL" else "MAX_ACTIVE_SOURCE_JOBS_PER_" + limit
    monkeypatch.setattr(module, name, 1)
    original = enqueue(jobs, kind)
    cancel = jobs.cancel_source_archive if kind == "archive" else jobs.cancel
    cancel(job_id=original["job_id"], tenant_id="ten_default", project_id="project-a")
    enqueue(jobs, kind, "2")
    with pytest.raises(PlatformConflictError, match="active source"):
        enqueue(jobs, kind)
    with closing(get_connection()) as db:
        assert db.execute("SELECT status FROM runtime_jobs WHERE id=?", (original["job_id"],)).fetchone()[0] == "cancelled"


@pytest.mark.parametrize("kind", ["archive", "dependencies"])
def test_runtime_retention_cascades_and_same_source_can_be_queued_again(jobs, kind):
    from app.services.runtime_job_cleanup import cleanup_runtime_jobs
    item = enqueue(jobs, kind)
    cancel = jobs.cancel_source_archive if kind == "archive" else jobs.cancel
    cancel(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET completed_at=datetime('now','-1000 days') WHERE id=?", (item["job_id"],))
    from app.workers.source_acquisition_worker import prune_source_acquisition_retained_data
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET updated_at=datetime('now','-1000 days') WHERE id=?", (item["job_id"],))
    prune_source_acquisition_retained_data()
    cleanup_runtime_jobs()
    table = "integration_source_archive_acquisition_jobs" if kind == "archive" else "integration_source_acquisition_jobs"
    with closing(get_connection()) as db:
        assert db.execute(f"SELECT 1 FROM {table} WHERE runtime_job_id=?", (item["job_id"],)).fetchone() is None
    assert enqueue(jobs, kind)["job_id"] != item["job_id"]


@pytest.mark.parametrize("kind", ["archive", "dependencies"])
def test_legacy_orphan_is_reconciled_before_requeue(jobs, kind):
    item = enqueue(jobs, kind)
    with closing(get_connection()) as db, db:
        db.execute("DROP TRIGGER source_acquisition_runtime_delete")
        db.execute("DELETE FROM runtime_jobs WHERE id=?", (item["job_id"],))
    assert enqueue(jobs, kind)["job_id"] != item["job_id"]


def test_runtime_cleanup_preserves_unmigrated_source_reservations(jobs):
    from app.services.runtime_job_cleanup import cleanup_runtime_jobs
    item = enqueue(jobs, "dependencies")
    jobs.cancel(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET completed_at=datetime('now','-1000 days') WHERE id=?", (item["job_id"],))
        db.execute("ALTER TABLE integration_source_acquisition_jobs DROP COLUMN reserved_bytes")
    cleanup_runtime_jobs()
    with closing(get_connection()) as db:
        assert db.execute("SELECT 1 FROM runtime_jobs WHERE id=?", (item["job_id"],)).fetchone() is not None
    # Access through the source service applies its additive migration.
    assert jobs.get(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")["reserved_bytes"] > 0


def service_and_draft():
    from app.services.integration_host import management_service
    from app.services.integration_drafts import IntegrationDraftService
    from app.tests.test_integration_drafts import COMMAND
    with closing(get_connection()) as db, db:
        db.execute("INSERT OR IGNORE INTO tenant_projects(project_id,tenant_id,name) VALUES('project-a','ten_default','Recovery fixture')")
    service = IntegrationDraftService(management_service("ten_default", "fixture"), project_id="project-a", actor_id="fixture")
    draft = service._insert(
        "github_repo", "https://github.com/owner/repo/tree/" + "f" * 40, "Pinned source", "", "cli_command", COMMAND, [],
        source_metadata={"repository": "owner/repo", "commit": "f" * 40,
                         "source_archive": {"sha256": "a" * 64},
                         "node_source_admission": {"lockfile_sha256": "b" * 64}},
    )
    return service, draft


@pytest.mark.parametrize("kind", ["archive", "dependencies"])
def test_publication_rechecks_claim_inside_transaction(jobs, kind, tmp_path):
    service, draft = service_and_draft()
    row = service._row(draft["id"])
    enqueue(jobs, kind)
    old = claim_job(kind, "old")
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET lease_expires_at=datetime('now','-1 second') WHERE id=?", (old.job_id,))
    claim_job(kind, "new")
    if kind == "dependencies":
        body = b"verified dependency bundle"
        metadata = {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
                    "source_archive_sha256": "a" * 64, "lockfile_sha256": "b" * 64}
        with pytest.raises(PlatformConflictError, match="claim"):
            service._persist_node_dependency_bundle(
                draft_id=draft["id"], row=row, repository="owner/repo", bundle_bytes=body,
                bundle_metadata=metadata, acquisition_claim=old,
            )
    else:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            member = tarfile.TarInfo("repo/package.json")
            member.size = 2
            archive.addfile(member, io.BytesIO(b"{}"))
        body = buffer.getvalue()

        class HTTP:
            @contextmanager
            def stream_to_temp_file(self, *args, **kwargs):
                path = tmp_path / "source.tar.gz"
                path.write_bytes(body)
                yield {"path": path, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}

        service.http = HTTP()
        with pytest.raises(PlatformConflictError, match="claim"):
            service.acquire_source_archive_for_worker(draft["id"], cancel_check=lambda: None, acquisition_claim=old)
    with closing(get_connection()) as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media WHERE project_id='project-a'").fetchone()[0] == 0
    assert service.get(draft["id"])["source_metadata"] == draft["source_metadata"]


def test_checkpoint_lock_blocks_overlap_and_orphan_cleanup_waits(jobs, tmp_path):
    from app.workers.source_acquisition_worker import prune_source_acquisition_retained_data
    item = enqueue(jobs, "dependencies")
    checkpoint = tmp_path / "media" / ".source-acquisition" / f"job-{item['job_id']}"
    checkpoint.mkdir(parents=True)
    (checkpoint / "verified.tgz").write_bytes(b"checkpoint")
    old = checkpoint.stat().st_mtime - 2 * 86_400
    os.utime(checkpoint, (old, old))
    with closing(get_connection()) as db, db:
        db.execute("DELETE FROM runtime_jobs WHERE id=?", (item["job_id"],))
    with acquisition_workspace_lock(item["job_id"], lambda: None, wait_seconds=0):
        with pytest.raises(PlatformConflictError, match="checkpoint"):
            with acquisition_workspace_lock(item["job_id"], lambda: None, wait_seconds=0):
                pytest.fail("Overlapping acquisition obtained the checkpoint lock")
        assert prune_source_acquisition_retained_data()["checkpoint_directories_removed"] == 0
        assert checkpoint.exists()
    assert prune_source_acquisition_retained_data()["checkpoint_directories_removed"] == 1
    assert not checkpoint.exists()


@pytest.mark.parametrize("kind", ["archive", "dependencies"])
def test_retention_keeps_locked_job_and_storage_reserved_until_cleanup(jobs, kind):
    from app.services.runtime_job_cleanup import cleanup_runtime_jobs
    from app.workers.source_acquisition_worker import prune_source_acquisition_retained_data
    item = enqueue(jobs, kind)
    cancel = jobs.cancel_source_archive if kind == "archive" else jobs.cancel
    cancel(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET updated_at=datetime('now','-1000 days'),completed_at=datetime('now','-1000 days') WHERE id=?", (item["job_id"],))
    with acquisition_workspace_lock(item["job_id"], lambda: None, wait_seconds=0):
        prune_source_acquisition_retained_data()
        cleanup_runtime_jobs()
        read = jobs.get_source_archive if kind == "archive" else jobs.get
        assert read(job_id=item["job_id"], tenant_id="ten_default", project_id="project-a")["reserved_bytes"] == item["reserved_bytes"]
        with closing(get_connection()) as db, db:
            with pytest.raises(PlatformConflictError, match="reserved storage"):
                jobs._check_storage_reservation(db, "ten_default", "project-a", additional_reservation_bytes=512_000_000)
    prune_source_acquisition_retained_data()
    cleanup_runtime_jobs()
    with closing(get_connection()) as db:
        assert db.execute("SELECT 1 FROM runtime_jobs WHERE id=?", (item["job_id"],)).fetchone() is None
