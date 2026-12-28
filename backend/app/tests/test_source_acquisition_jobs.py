from __future__ import annotations

import os
from contextlib import closing, contextmanager
import hashlib
import io
import tarfile

import pytest

from app.database import get_connection, init_db
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError
from app.services.source_acquisition_jobs import (
    SOURCE_DEPENDENCY_RESERVATION_BYTES,
    SOURCE_ARCHIVE_RESERVATION_BYTES,
    SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES,
    SourceAcquisitionJobStore, SourceAcquisitionClaim,
)
from app.workers.source_acquisition_worker import prune_source_acquisition_retained_data


def _enqueue(store: SourceAcquisitionJobStore, *, draft_id: str = "drf_" + "1" * 24, lock: str = "b" * 64):
    return store.enqueue(
        tenant_id="tenant-a", project_id="project-a", draft_id=draft_id,
        source_archive_sha256="a" * 64, lockfile_sha256=lock, source_root=".",
    )


def _enqueue_archive(store: SourceAcquisitionJobStore, *, draft_id: str = "drf_" + "1" * 24):
    return store.enqueue_source_archive(
        tenant_id="tenant-a", project_id="project-a", draft_id=draft_id,
        repository="acme/search-server", commit_sha="f" * 40,
    )


def test_acquisition_targets_have_distinct_job_and_checkpoint_identities(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "targets.sqlite3"))
    init_db()
    store = SourceAcquisitionJobStore()
    original = _enqueue(store)
    scope = dict(tenant_id="tenant-a", project_id="project-a", draft_id="drf_" + "1" * 24,
                 source_archive_sha256="a" * 64, lockfile_sha256="b" * 64, source_root=".", target_platform="linux/amd64")
    linux = store.enqueue(**scope)
    assert linux["job_id"] != original["job_id"]
    assert linux["target_platform"] == "linux/amd64" and original["target_platform"] == "all"
    assert store.enqueue(**scope)["job_id"] == linux["job_id"]
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET status='failed',last_error='Aggregate dependency budget exceeded' WHERE id=?", (original["job_id"],))
        db.execute("UPDATE integration_source_acquisition_jobs SET error_code='dependency_bundle_budget_exceeded' WHERE runtime_job_id=?", (original["job_id"],))
    failed = store.get(job_id=original["job_id"], tenant_id="tenant-a", project_id="project-a")
    assert failed["blockers"][0]["code"] == "dependency_bundle_budget_exceeded"
    assert "Do not repeat" in failed["next_action"] and failed["acquisition_only"]


def test_source_acquisition_jobs_are_scoped_idempotent_and_track_progress(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "jobs.sqlite3"))
    init_db()
    store = SourceAcquisitionJobStore()
    first = _enqueue(store)
    repeated = _enqueue(store)
    assert first["job_id"] == repeated["job_id"]
    assert first["status"] == "pending"

    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET status='running',locked_by='fixture',claim_version=1,lease_expires_at=datetime('now','+60 seconds') WHERE id=?", (first["job_id"],))
    store.progress(job_id=first["job_id"], claim=SourceAcquisitionClaim(first["job_id"], "fixture", 1), phase="downloading", completed=3, total=8)
    running = store.get(job_id=first["job_id"], tenant_id="tenant-a", project_id="project-a")
    assert running["progress"] == 37
    assert running["completed_packages"] == 3
    with pytest.raises(PlatformNotFoundError):
        store.get(job_id=first["job_id"], tenant_id="tenant-a", project_id="project-b")

    store.complete(job_id=first["job_id"], claim=SourceAcquisitionClaim(first["job_id"], "fixture", 1), result={"dependency_bundle": {"sha256": "c" * 64}})
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET status='completed' WHERE id=?", (first["job_id"],))
    completed = store.get(job_id=first["job_id"], tenant_id="tenant-a", project_id="project-a")
    assert completed["status"] == "completed"
    assert completed["progress"] == 100
    assert completed["result"]["dependency_bundle"]["sha256"] == "c" * 64


def test_source_acquisition_jobs_enforce_project_quota_cancel_and_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "quota.sqlite3"))
    init_db()
    store = SourceAcquisitionJobStore()
    first = _enqueue(store, draft_id="drf_" + "1" * 24)
    second = _enqueue(store, draft_id="drf_" + "2" * 24, lock="c" * 64)
    with pytest.raises(PlatformConflictError, match="two active"):
        _enqueue(store, draft_id="drf_" + "3" * 24, lock="d" * 64)

    cancelled = store.cancel(job_id=first["job_id"], tenant_id="tenant-a", project_id="project-a")
    assert cancelled["status"] == "cancelled"

    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET status='failed' WHERE id=?", (second["job_id"],))
    retried = _enqueue(store, draft_id="drf_" + "2" * 24, lock="c" * 64)
    assert retried["job_id"] == second["job_id"]
    assert retried["status"] == "pending"
    assert retried["phase"] == "queued"


def test_source_archive_jobs_are_scoped_idempotent_and_cancellable(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "archive-jobs.sqlite3"))
    init_db()
    store = SourceAcquisitionJobStore()
    first = _enqueue_archive(store)
    repeated = _enqueue_archive(store)
    assert first["job_id"] == repeated["job_id"]
    assert first["status"] == "pending" and first["reserved_bytes"] == SOURCE_ARCHIVE_RESERVATION_BYTES
    with pytest.raises(PlatformNotFoundError):
        store.get_source_archive(job_id=first["job_id"], tenant_id="tenant-a", project_id="project-b")
    cancelled = store.cancel_source_archive(job_id=first["job_id"], tenant_id="tenant-a", project_id="project-a")
    assert cancelled["status"] == "cancelled"
    retried = _enqueue_archive(store)
    assert retried["job_id"] == first["job_id"] and retried["status"] == "pending"


def test_source_archive_worker_runs_the_queued_job_and_retains_verified_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "archive-worker.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    init_db()
    from app.services.integration_drafts import IntegrationDraftService
    from app.services.job_queue import DatabaseRuntimeJobQueue, complete_claimed_job_in_connection
    from app.services.source_acquisition_jobs import SOURCE_ARCHIVE_JOB_TYPE
    from app.tests.test_integration_drafts import COMMAND, FakeHTTP, manager_for
    from app.workers.source_acquisition_worker import _handle_source_archive_job
    from threading import Event

    from app.services.integration_host import management_service
    manager = management_service("ten_default", "fixture")
    store = manager.store
    with closing(get_connection()) as db, db:
        db.execute("INSERT OR IGNORE INTO tenant_projects(project_id,tenant_id,name) VALUES('prj_1','ten_default','Archive fixture')")
    service = IntegrationDraftService(manager, project_id="prj_1", actor_id="fixture", store=store)
    commit = "f" * 40
    archive_buffer = io.BytesIO()
    with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
        content = b"package source"
        member = tarfile.TarInfo(f"search-server-{commit}/package.json")
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    body = archive_buffer.getvalue()

    class StreamingHTTP(FakeHTTP):
        @contextmanager
        def stream_to_temp_file(self, _url, *, max_bytes, timeout_seconds):
            assert max_bytes == SOURCE_ARCHIVE_RESERVATION_BYTES and timeout_seconds == 45
            path = tmp_path / "download.tar.gz"
            path.write_bytes(body)
            yield {"path": path, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}

    draft = service._insert(
        "github_repo", f"https://github.com/acme/search-server/tree/{commit}", "Pinned source.", "",
        "cli_command", COMMAND, [],
        source_metadata={"repository": "acme/search-server", "commit": commit},
    )
    monkeypatch.setattr("app.services.integration_drafts.HTTPService", StreamingHTTP)
    monkeypatch.setattr("app.services.integration_host.management_service", lambda *_args: manager)
    queued = SourceAcquisitionJobStore().enqueue_source_archive(
        tenant_id="ten_default", project_id="prj_1", draft_id=draft["id"],
        repository="acme/search-server", commit_sha=commit,
    )
    claimed = DatabaseRuntimeJobQueue().claim_next(
        worker_id="archive-worker-test", lease_seconds=60, job_types=(SOURCE_ARCHIVE_JOB_TYPE,),
    )
    assert claimed is not None and int(claimed["id"]) == queued["job_id"]
    result = _handle_source_archive_job(
        claimed, "archive-worker-test", int(claimed["claim_version"]), Event(),
    )
    with closing(get_connection()) as db, db:
        assert complete_claimed_job_in_connection(
            db, job_id=queued["job_id"], worker_id="archive-worker-test",
            claim_version=int(claimed["claim_version"]),
        )
    status = SourceAcquisitionJobStore().get_source_archive(
        job_id=queued["job_id"], tenant_id="ten_default", project_id="prj_1",
    )
    assert status["status"] == "completed"
    assert status["result"]["source_archive"]["sha256"] == hashlib.sha256(body).hexdigest()
    assert result["source_archive"]["media_id"] == status["result"]["source_archive"]["media_id"]
    assert service.get(draft["id"])["source_metadata"]["source_archive"]["bytes"] == len(body)


def test_durable_archive_and_dependency_jobs_share_active_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "combined-durable.sqlite3"))
    init_db()
    store = SourceAcquisitionJobStore()
    archive = _enqueue_archive(store)
    dependency = _enqueue(store, draft_id="drf_" + "2" * 24)
    assert archive["status"] == dependency["status"] == "pending"
    with pytest.raises(PlatformConflictError, match="two active"):
        _enqueue(store, draft_id="drf_" + "3" * 24, lock="c" * 64)


def test_durable_source_archive_reservation_counts_toward_storage_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "archive-storage.sqlite3"))
    init_db()
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO integration_source_artifacts(tenant_id,project_id,artifact_key,media_id,sha256,size_bytes,stored_as) VALUES(?,?,?,?,?,?,?)",
            ("tenant-a", "project-a", "npm:" + "a" * 64, "med_" + "1" * 24, "a" * 64,
             SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES - SOURCE_ARCHIVE_RESERVATION_BYTES - 1,
             "source-dependencies-a.stored"),
        )
    store = SourceAcquisitionJobStore()
    archive = _enqueue_archive(store)
    assert archive["status"] == "pending"
    with pytest.raises(PlatformConflictError, match="reserved storage"):
        _enqueue(store, draft_id="drf_" + "2" * 24)


def test_source_acquisition_storage_quota_includes_retained_bytes_and_active_reservations(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "storage.sqlite3"))
    init_db()
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO integration_source_artifacts(tenant_id,project_id,artifact_key,media_id,sha256,size_bytes,stored_as) VALUES(?,?,?,?,?,?,?)",
            ("tenant-a", "project-a", "npm:" + "a" * 64, "med_" + "1" * 24, "a" * 64,
             SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES - SOURCE_DEPENDENCY_RESERVATION_BYTES + 1,
             "source-dependencies-a.stored"),
        )
    with pytest.raises(PlatformConflictError, match="reserved storage"):
        _enqueue(SourceAcquisitionJobStore())


def test_missing_bundle_recovery_replaces_its_old_storage_charge(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "replacement.sqlite3"))
    init_db()
    replace_key = "npm:" + "f" * 64
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO integration_source_artifacts(tenant_id,project_id,artifact_key,media_id,sha256,size_bytes,stored_as) VALUES(?,?,?,?,?,?,?)",
            ("tenant-a", "project-a", replace_key, "med_" + "1" * 24, "f" * 64,
             SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES - SOURCE_DEPENDENCY_RESERVATION_BYTES + 1,
             "source-dependencies-f.stored"),
        )
    recovered = SourceAcquisitionJobStore().enqueue(
        tenant_id="tenant-a", project_id="project-a", draft_id="drf_" + "1" * 24,
        source_archive_sha256="a" * 64, lockfile_sha256="b" * 64, source_root=".",
        replace_artifact_key=replace_key,
    )
    assert recovered["status"] == "pending"


def test_storage_reservation_counts_pinned_source_archives(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "source-archive-quota.sqlite3"))
    init_db()
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO platform_media(id,tenant_id,project_id,name,url,content_type,metadata_json,deleted_at) VALUES(?,?,?,?,?,?,?,NULL)",
            ("med_" + "1" * 24, "tenant-a", "project-a", "source.tar.gz", "", "application/gzip",
             '{"origin_url":"lynewright-source-archive://owner/repo/commit/digest","sha256":"' + "a" * 64 + '","bytes":400000000}'),
        )
    with pytest.raises(PlatformConflictError, match="reserved storage"):
        _enqueue(SourceAcquisitionJobStore())


def test_source_archive_download_reservations_share_the_acquisition_storage_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "source-reservation-quota.sqlite3"))
    init_db()
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO integration_source_archive_reservations(id,tenant_id,project_id,reserved_bytes) VALUES(?,?,?,?)",
            ("sar_test", "tenant-a", "project-a", 350_000_000),
        )
    with pytest.raises(PlatformConflictError, match="reserved storage"):
        _enqueue(SourceAcquisitionJobStore())


def test_archive_reservations_and_dependency_jobs_share_active_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "combined-concurrency.sqlite3"))
    init_db()
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO integration_source_archive_reservations(id,tenant_id,project_id,reserved_bytes) VALUES(?,?,?,?)",
            ("sar_active", "tenant-a", "project-a", 50_000_000),
        )
    store = SourceAcquisitionJobStore()
    first = _enqueue(store, draft_id="drf_" + "1" * 24)
    assert first["status"] == "pending"
    with pytest.raises(PlatformConflictError, match="two active"):
        _enqueue(store, draft_id="drf_" + "2" * 24, lock="c" * 64)


def test_expired_archive_reservation_does_not_consume_active_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "expired-reservation.sqlite3"))
    init_db()
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO integration_source_archive_reservations(id,tenant_id,project_id,reserved_bytes,created_at) VALUES(?,?,?,?,datetime('now','-2 hours'))",
            ("sar_expired", "tenant-a", "project-a", 50_000_000),
        )
    store = SourceAcquisitionJobStore()
    first = _enqueue(store, draft_id="drf_" + "1" * 24)
    second = _enqueue(store, draft_id="drf_" + "2" * 24, lock="c" * 64)
    assert first["status"] == second["status"] == "pending"
    with pytest.raises(PlatformConflictError, match="two active"):
        _enqueue(store, draft_id="drf_" + "3" * 24, lock="d" * 64)


def test_completed_acquisition_can_be_requeued_when_retained_bundle_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "recovery.sqlite3"))
    init_db()
    store = SourceAcquisitionJobStore()
    first = _enqueue(store)
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET status='completed' WHERE id=?", (first["job_id"],))
        db.execute("UPDATE integration_source_acquisition_jobs SET phase='completed',reserved_bytes=0 WHERE runtime_job_id=?", (first["job_id"],))
    same = store.enqueue(
        tenant_id="tenant-a", project_id="project-a", draft_id="drf_" + "1" * 24,
        source_archive_sha256="a" * 64, lockfile_sha256="b" * 64, source_root=".", force_restart=True,
    )
    assert same["job_id"] == first["job_id"]
    assert same["status"] == "pending"
    assert same["phase"] == "queued"
    assert same["reserved_bytes"] == SOURCE_DEPENDENCY_RESERVATION_BYTES


def test_retention_cleanup_removes_only_expired_checkpoints_and_orphan_bundle_files(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "cleanup.sqlite3"))
    media_root = tmp_path / "media"
    media_root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(media_root))
    init_db()
    store = SourceAcquisitionJobStore()
    item = _enqueue(store)
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET status='cancelled',updated_at=datetime('now','-2 days') WHERE id=?", (item["job_id"],))
        db.execute("UPDATE integration_source_acquisition_jobs SET phase='cancelled' WHERE runtime_job_id=?", (item["job_id"],))

    checkpoint = media_root / ".source-acquisition" / f"job-{item['job_id']}"
    checkpoint.mkdir(parents=True)
    checkpoint_file = checkpoint / "verified.tgz"
    checkpoint_file.write_bytes(b"checkpoint")
    orphan = media_root / ("source-dependencies-" + "a" * 64 + ".stored")
    orphan.write_bytes(b"orphan")
    old = os.path.getmtime(orphan) - 2 * 86_400
    os.utime(orphan, (old, old))

    result = prune_source_acquisition_retained_data()
    assert result == {"checkpoint_directories_removed": 1, "orphan_bundle_files_removed": 1, "bytes_removed": 16}
    assert not checkpoint.exists()
    assert not orphan.exists()
