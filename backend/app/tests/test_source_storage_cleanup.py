"""Approval-gated cleanup of unused retained source storage and disabled drafts."""
from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import mcp_server
from app.database import get_connection, init_db
from app.services.assistant_tools import register_assistant_tools
from app.services.core_tools import CoreToolRuntime
from app.services.integration_drafts import IntegrationDraftStore
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import (
    PlatformConflictError, PlatformOperationError, PlatformStore, PlatformValidationError,
)
from app.services.source_acquisition_jobs import (
    SOURCE_ARCHIVE_RESERVATION_BYTES, SOURCE_DEPENDENCY_RESERVATION_BYTES,
    SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES, SourceAcquisitionJobStore,
)
from app.services.source_runtimes import SourceRuntimes
from app.services.source_storage_cleanup import SourceStorageCleanup, approval_subject
from app.services.source_workspaces import SourceWorkspaceService

TENANT = "ten_cleanup"
PROJECT = "prj_a"
MB = 1_000_000


def _hex(n: int) -> str:
    return secrets.token_hex(n // 2)


class World:
    """Rows and files for one throwaway database and managed media directory."""

    def __init__(self, media_dir) -> None:
        self.media_dir = media_dir
        self.store = PlatformStore()
        self.small = False

    def db(self):
        return closing(get_connection())

    def draft(self, *, project=PROJECT, tenant=TENANT, status="draft", media=(), lock=0, enabled_id="", metadata=None) -> str:
        draft_id = "drf_" + _hex(24)
        body = {"source_archive": {"media_id": media[0]}} if media else {}
        body.update(metadata or {})
        for index, media_id in enumerate(media[1:]):
            body.setdefault("dependency_bundle", {})["media_id"] = media_id
        with self.db() as db, db:
            db.execute(
                """INSERT INTO integration_drafts(id,tenant_id,project_id,source_kind,source_ref,draft_kind,draft_json,
                   status,enable_lock,enabled_integration_id,source_metadata_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (draft_id, tenant, project, "github_repo", "https://example.test/r", "integration_file", "{}",
                 status, lock, enabled_id, json.dumps(body)))
        return draft_id

    def _file(self, stored_as: str, text: bytes = b"retained") -> None:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        (self.media_dir / stored_as).write_bytes(text)

    def archive(self, *, project=PROJECT, tenant=TENANT, size=None, digest="", old=True) -> str:
        size = size if size is not None else (MB if self.small else 50 * MB)
        digest = digest or _hex(64)
        media_id = "med_" + _hex(24)
        stored_as = f"source-archive-{digest}.stored"
        meta = {"transfer": "source_archive", "bytes": size, "size_bytes": size, "sha256": digest, "stored_as": stored_as,
                "origin_url": f"lynewright-source-archive://acme/tool/{'a' * 40}/{digest}"}
        self._media(media_id, tenant, project, meta, old)
        self._file(stored_as)
        return media_id

    def bundle(self, *, project=PROJECT, tenant=TENANT, size=None, digest="", old=True) -> str:
        size = size if size is not None else (MB if self.small else 100 * MB)
        digest = digest or _hex(64)
        media_id = "med_" + _hex(24)
        stored_as = f"source-dependencies-{digest}.stored"
        meta = {"transfer": "source_dependency_bundle", "bytes": size, "size_bytes": size, "sha256": digest, "stored_as": stored_as}
        self._media(media_id, tenant, project, meta, old)
        with self.db() as db, db:
            db.execute(
                """INSERT INTO integration_source_artifacts(tenant_id,project_id,artifact_key,media_id,sha256,size_bytes,stored_as,created_at)
                   VALUES(?,?,?,?,?,?,?,datetime('now',?))""",
                (tenant, project, f"npm:{digest}", media_id, digest, size, stored_as, "-2 hours" if old else "0 seconds"))
        self._file(stored_as)
        return media_id

    def _media(self, media_id, tenant, project, meta, old) -> None:
        with self.db() as db, db:
            db.execute(
                """INSERT INTO platform_media(id,tenant_id,project_id,name,url,content_type,metadata_json,created_at)
                   VALUES(?,?,?,?,?,?,?,datetime('now',?))""",
                (media_id, tenant, project, "retained", f"managed://{media_id}", "application/octet-stream",
                 json.dumps(meta), "-2 hours" if old else "0 seconds"))

    def build(self, draft_id, media_ids, state, *, project=PROJECT) -> str:
        build_id = "bld_" + _hex(32)
        with self.db() as db, db:
            db.execute(
                """INSERT INTO integration_source_builds(id,tenant_id,project_id,client_id,draft_id,worker_id,intent_json,
                   intent_hash,state,created_by,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (build_id, TENANT, project, "client", draft_id, "dw_" + _hex(32),
                 json.dumps({"source": {"media_id": media_ids[0]}, "dependencies": {"media_id": media_ids[-1]}}),
                 "h" * 64, state, "tester", 1.0, 2.0))
        return build_id

    def runtime(self, build_id, state, media_ids=()) -> str:
        runtime_id = "run_" + _hex(24)
        with self.db() as db, db:
            db.execute(
                """INSERT INTO source_runtimes(id,tenant_id,project_id,client_id,worker_id,build_id,intent_json,intent_hash,
                   state,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (runtime_id, TENANT, PROJECT, "client", "dw_" + _hex(32), build_id,
                 json.dumps({"build_intent": {"media": list(media_ids)}}), "h" * 64, state, 1.0, 2.0))
        return runtime_id

    def workspace(self, draft_id) -> None:
        with self.db() as db, db:
            db.execute(
                """INSERT INTO source_workspaces(id,tenant_id,project_id,client_id,base_draft_id,current_draft_id,
                   base_archive_sha256,current_archive_sha256,source_root,worker_id,toolchain_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("wsp_" + _hex(24), TENANT, PROJECT, "client", draft_id, draft_id, "a" * 64, "a" * 64, ".", "dw_x", "{}", 1.0, 1.0))

    def service(self, project=PROJECT, tenant=TENANT) -> SourceStorageCleanup:
        return SourceStorageCleanup(self.store, tenant_id=tenant, project_id=project)

    def count(self, table, where="1=1", params=()):
        with self.db() as db:
            return db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]

    def media_live(self, media_id) -> bool:
        return self.count("platform_media", "id=? AND deleted_at IS NULL", (media_id,)) == 1

    def file(self, kind, media_id=None):
        return list(self.media_dir.glob(f"{kind}-*.stored"))


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "cleanup.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    init_db()
    with closing(get_connection()) as db, db:
        IntegrationDraftStore.ensure_schema(db)
        SourceRuntimes.schema(db)
        SourceAcquisitionJobStore.ensure_schema(db)
        SourceWorkspaceService.schema(db)
        SourceStorageCleanup.ensure_schema(db)
    return World(tmp_path / "media")


def _approved(service, plan, **extra):
    return {"decision": "approve", "approved_by": "human:test", "approval_project_id": service.project_id,
            "approval_subject": approval_subject(plan), **extra}


def _ids(plan):
    c = plan["candidates"]
    return ({d["id"] for d in c["drafts"]}, {a["media_id"] for a in c["artifacts"]}, {a["media_id"] for a in c["archives"]})


def _terminalize(world, job_id: int, table: str, *, status="failed", phase="failed", age="-2 hours", claimed=False):
    with world.db() as db, db:
        db.execute(
            "UPDATE runtime_jobs SET status=?,updated_at=datetime('now',?),locked_by='',locked_at=NULL,lease_expires_at=NULL WHERE id=?",
            (status, age, job_id),
        )
        if claimed:
            db.execute(
                "UPDATE runtime_jobs SET locked_by='worker',locked_at=CURRENT_TIMESTAMP,lease_expires_at=datetime('now','+1 hour') WHERE id=?",
                (job_id,),
            )
        db.execute(
            f"UPDATE {table} SET phase=?,updated_at=datetime('now',?) WHERE runtime_job_id=?",
            (phase, age, job_id),
        )


def test_plan_lists_unreferenced_draft_with_archive_bundle_and_usage(world):
    archive, bundle = world.archive(size=50 * MB), world.bundle(size=300 * MB)
    draft = world.draft(media=(archive, bundle), status="probed")
    plan = world.service().plan()
    assert _ids(plan) == ({draft}, {bundle}, {archive})
    assert plan["candidates"]["drafts"][0]["media_ids"] == sorted([archive, bundle])
    storage = plan["storage"]
    assert storage["usage_before_bytes"] == 350 * MB and storage["usage_after_bytes"] == 0
    assert storage["bytes_freed"] == 350 * MB and storage["limit_bytes"] == SOURCE_DEPENDENCY_STORAGE_PER_PROJECT_BYTES
    assert storage["fits_dependency_acquisition_after"] is True
    assert len(plan["cleanup_hash"]) == 64 and plan["cleanup_hash"] == world.service().plan()["cleanup_hash"]
    assert plan["candidates"]["artifacts"][0]["bytes"] == 300 * MB
    assert plan["candidates"]["archives"][0]["bytes"] == 50 * MB


def test_plan_never_lists_referenced_enabled_locked_or_in_flight_items(world):
    world.small = True  # the job enqueue below checks the real project quota
    keep = {}
    for label, state in (("built", "built"), ("building", "building"), ("approval", "awaiting_approval"),
                         ("attention", "needs_attention"), ("release", "release_requested")):
        archive, bundle = world.archive(), world.bundle()
        draft = world.draft(media=(archive, bundle))
        world.build(draft, (archive, bundle), state)
        keep[label] = (draft, archive, bundle)
    archive, bundle = world.archive(), world.bundle()
    draft = world.draft(media=(archive, bundle))
    build = world.build(draft, (archive, bundle), "released")
    world.runtime(build, "running")
    keep["runtime"] = (draft, archive, bundle)
    enabled_archive = world.archive()
    keep["enabled"] = (world.draft(status="enabled", enabled_id="int.x", media=(enabled_archive,)), enabled_archive)
    locked_archive = world.archive()
    keep["locked"] = (world.draft(lock=1, media=(locked_archive,)), locked_archive)
    workspace_archive = world.archive()
    workspace_draft = world.draft(media=(workspace_archive,))
    world.workspace(workspace_draft)
    keep["workspace"] = (workspace_draft, workspace_archive)
    job_archive = world.archive()
    job_draft = world.draft(media=(job_archive,))
    SourceAcquisitionJobStore().enqueue_source_archive(
        tenant_id=TENANT, project_id=PROJECT, draft_id=job_draft, repository="acme/tool", commit_sha="f" * 40)
    keep["job"] = (job_draft, job_archive)
    shared = world.archive()
    retained_draft = world.draft(media=(shared,), status="enabled", enabled_id="int.y")
    sharing_draft = world.draft(media=(shared,))
    keep["shared"] = (retained_draft, shared)
    plan = world.service().plan()
    drafts, artifacts, archives = _ids(plan)
    protected = {item for values in keep.values() for item in values}
    assert not (protected & (drafts | artifacts | archives))
    assert drafts == {sharing_draft} and not artifacts and not archives
    reasons = {item["draft_id"]: item["reasons"] for item in plan["not_deletable_drafts"]}
    assert "referenced_by_build:built" in reasons[keep["built"][0]]
    assert "referenced_by_active_runtime" in reasons[keep["runtime"][0]]
    assert "in_flight_acquisition" in reasons[job_draft] and "source_workspace" in reasons[workspace_draft]


def test_failed_cancelled_released_builds_and_stopped_runtimes_do_not_block(world):
    expected = set()
    for state in ("failed", "cancelled", "released"):
        archive, bundle = world.archive(), world.bundle()
        draft = world.draft(media=(archive, bundle))
        build = world.build(draft, (archive, bundle), state)
        world.runtime(build, "stopped")
        expected.add(draft)
    assert _ids(world.service().plan())[0] == expected


def test_orphan_storage_needs_age_and_is_excluded_by_a_draft_filter(world):
    old_bundle, fresh_bundle, old_archive = world.bundle(), world.bundle(old=False), world.archive()
    draft = world.draft()
    plan = world.service().plan()
    assert _ids(plan) == ({draft}, {old_bundle}, {old_archive})
    assert _ids(world.service().plan([draft])) == ({draft}, set(), set())
    assert fresh_bundle not in _ids(plan)[1]


def test_cleanup_with_stale_hash_is_refused_and_deletes_nothing(world):
    archive, bundle = world.archive(), world.bundle()
    draft = world.draft(media=(archive, bundle))
    service = world.service()
    plan = service.plan()
    with pytest.raises(PlatformConflictError, match="changed"):
        service.execute("0" * 64, approval_subject_value=approval_subject(plan))
    assert world.count("integration_drafts", "id=?", (draft,)) == 1 and world.media_live(archive) and world.media_live(bundle)
    assert len(world.file("source-archive")) == 1 and len(world.file("source-dependencies")) == 1
    with pytest.raises(PlatformValidationError):
        service.execute("not-a-hash", approval_subject_value=approval_subject(plan))


def test_cleanup_without_matching_approval_subject_is_refused(world):
    draft = world.draft(media=(world.archive(),))
    service = world.service()
    plan = service.plan()
    with pytest.raises(PlatformConflictError, match="human approval"):
        service.execute(plan["cleanup_hash"], approval_subject_value=None)
    wrong = {**approval_subject(plan), "draft_ids": []}
    with pytest.raises(PlatformConflictError, match="changed"):
        service.execute(plan["cleanup_hash"], approval_subject_value=wrong)
    assert world.count("integration_drafts", "id=?", (draft,)) == 1


def test_approved_cleanup_deletes_exactly_the_plan_frees_quota_and_is_idempotent(world):
    archive, bundle = world.archive(size=50 * MB), world.bundle(size=450 * MB)
    draft = world.draft(media=(archive, bundle))
    kept_archive = world.archive(size=1 * MB)
    kept = world.draft(media=(kept_archive,), status="enabled", enabled_id="int.k")
    service = world.service()
    with world.db() as db:
        with pytest.raises(PlatformConflictError, match="lacks the reserved storage"):
            SourceAcquisitionJobStore._check_storage_reservation(db, TENANT, PROJECT)
    plan = service.plan()
    assert _ids(plan) == ({draft}, {bundle}, {archive})
    result = service.execute(plan["cleanup_hash"], approval_subject_value=approval_subject(plan), approved_by="human:test")
    assert result["status"] == "deleted" and result["already_applied"] is False
    assert result["deleted_draft_ids"] == [draft] and result["bytes_freed"] == 500 * MB
    assert result["files_removed"] == 2 and result["files_kept_shared"] == 0
    assert world.count("integration_drafts", "id=?", (draft,)) == 0 and world.count("integration_drafts", "id=?", (kept,)) == 1
    assert world.count("integration_source_artifacts") == 0
    assert not world.media_live(archive) and not world.media_live(bundle) and world.media_live(kept_archive)
    assert world.file("source-dependencies") == [] and len(world.file("source-archive")) == 1
    with world.db() as db:
        SourceAcquisitionJobStore._check_storage_reservation(db, TENANT, PROJECT)
    assert service.plan()["empty"] is True
    # A replay of the applied hash is a no-op; it never deletes anything new.
    again = service.execute(plan["cleanup_hash"], approval_subject_value=None)
    assert again["already_applied"] is True and again["deleted_draft_ids"] == [draft] and again["files_removed"] == 0
    assert world.count("integration_drafts") == 1


def test_cleanup_accounts_for_and_releases_old_reservations_atomically(world):
    bundle = world.bundle(size=260 * MB)
    draft = world.draft(media=(bundle,))
    world.workspace(draft)
    store = SourceAcquisitionJobStore()
    dependency = store.enqueue(
        tenant_id=TENANT, project_id=PROJECT, draft_id=draft,
        source_archive_sha256="a" * 64, lockfile_sha256="b" * 64, source_root=".",
    )
    _terminalize(world, dependency["job_id"], "integration_source_acquisition_jobs")
    archive = store.enqueue_source_archive(
        tenant_id=TENANT, project_id=PROJECT, draft_id="drf_" + "c" * 24,
        repository="acme/unused", commit_sha="d" * 40,
    )
    _terminalize(world, archive["job_id"], "integration_source_archive_acquisition_jobs")

    with world.db() as db:
        with pytest.raises(PlatformConflictError, match="lacks the reserved storage"):
            SourceAcquisitionJobStore._check_storage_reservation(db, TENANT, PROJECT)

    service = world.service()
    plan = service.plan()
    assert [(item["kind"], item["job_id"], item["bytes"], item["releasable"])
            for item in plan["held_reservations"]] == [
        ("dependency", dependency["job_id"], SOURCE_DEPENDENCY_RESERVATION_BYTES, True),
        ("archive", archive["job_id"], SOURCE_ARCHIVE_RESERVATION_BYTES, True),
    ]
    assert plan["storage"]["usage_before_bytes"] == 512 * MB
    assert plan["storage"]["stored_usage_before_bytes"] == 260 * MB
    assert plan["storage"]["reservations_before_bytes"] == 252 * MB
    assert plan["storage"]["usage_after_bytes"] == 260 * MB
    assert plan["storage"]["reservations_after_bytes"] == 0
    assert plan["storage"]["released_reservation_bytes"] == 252 * MB
    assert plan["storage"]["fits_dependency_acquisition_after"] is True
    subject = approval_subject(plan)
    assert subject["held_reservation_bytes"] == 252 * MB

    result = service.execute(plan["cleanup_hash"], approval_subject_value=subject, approved_by="human:test")
    expected = [
        {"kind": "dependency", "job_id": dependency["job_id"], "bytes": SOURCE_DEPENDENCY_RESERVATION_BYTES},
        {"kind": "archive", "job_id": archive["job_id"], "bytes": SOURCE_ARCHIVE_RESERVATION_BYTES},
    ]
    assert result["released_reservations"] == expected
    assert result["released_reservation_bytes"] == 252 * MB
    with world.db() as db:
        SourceAcquisitionJobStore._check_storage_reservation(db, TENANT, PROJECT)
        journal = db.execute("SELECT result_json FROM source_storage_cleanups").fetchone()
        assert json.loads(journal["result_json"])["released_reservations"] == expected

    retried = store.enqueue(
        tenant_id=TENANT, project_id=PROJECT, draft_id=draft,
        source_archive_sha256="a" * 64, lockfile_sha256="b" * 64, source_root=".",
    )
    assert retried["job_id"] == dependency["job_id"]
    assert retried["status"] == "pending" and retried["reserved_bytes"] == SOURCE_DEPENDENCY_RESERVATION_BYTES
    with world.db() as db:
        with pytest.raises(PlatformConflictError, match="lacks the reserved storage"):
            SourceAcquisitionJobStore._check_storage_reservation(db, TENANT, PROJECT)
    replay = service.execute(plan["cleanup_hash"], approval_subject_value=None)
    assert replay["already_applied"] is True
    assert store.get(job_id=dependency["job_id"], tenant_id=TENANT, project_id=PROJECT)["reserved_bytes"] == SOURCE_DEPENDENCY_RESERVATION_BYTES


def test_held_reservations_require_stale_unclaimed_jobs_without_partial_output(world):
    store = SourceAcquisitionJobStore()
    jobs = {}
    for index, label in enumerate(("free", "recent", "retrying", "claimed", "partial"), start=1):
        job = store.enqueue_source_archive(
            tenant_id=TENANT, project_id=PROJECT, draft_id="drf_" + f"{index:024x}",
            repository=f"acme/repo{index}", commit_sha=f"{index:x}" * 40,
        )
        jobs[label] = job
        _terminalize(
            world, job["job_id"], "integration_source_archive_acquisition_jobs",
            status="cancelled" if label == "free" else "failed",
            phase="cancelled" if label == "free" else "retrying" if label == "retrying" else "failed",
            age="-10 minutes" if label == "recent" else "-2 hours",
            claimed=label == "claimed",
        )

    dependency = store.enqueue(
        tenant_id=TENANT, project_id=PROJECT, draft_id="drf_" + "f" * 24,
        source_archive_sha256="a" * 64, lockfile_sha256="e" * 64, source_root=".",
    )
    _terminalize(world, dependency["job_id"], "integration_source_acquisition_jobs")
    checkpoint = world.media_dir / ".source-acquisition" / f"job-{dependency['job_id']}"
    checkpoint.mkdir(parents=True)
    (checkpoint / "partial.tgz").write_bytes(b"partial")

    partial_job = jobs["partial"]
    partial_metadata = {
        "origin_url": f"lynewright-source-archive://acme/repo5/{'5' * 40}/" + "9" * 64,
        "bytes": 7, "sha256": "9" * 64, "stored_as": "source-archive-" + "9" * 64 + ".stored",
    }
    world._media("med_" + "9" * 24, TENANT, PROJECT, partial_metadata, True)

    held = {item["job_id"]: item for item in world.service().plan()["held_reservations"]}
    assert set(held) == {job["job_id"] for job in jobs.values()} | {dependency["job_id"]}
    assert held[jobs["free"]["job_id"]]["releasable"] is True
    assert held[jobs["free"]["job_id"]]["status"] == "cancelled"
    assert "one hour" in held[jobs["recent"]["job_id"]]["reason"]
    assert "retry is pending" in held[jobs["retrying"]["job_id"]]["reason"]
    assert "worker claim or lease" in held[jobs["claimed"]["job_id"]]["reason"]
    assert "partial output rows or files" in held[partial_job["job_id"]]["reason"]
    assert "partial output rows or files" in held[dependency["job_id"]]["reason"]


def test_cleanup_hash_binds_reservation_amount(world):
    store = SourceAcquisitionJobStore()
    job = store.enqueue_source_archive(
        tenant_id=TENANT, project_id=PROJECT, draft_id="drf_" + "1" * 24,
        repository="acme/hash-test", commit_sha="a" * 40,
    )
    _terminalize(world, job["job_id"], "integration_source_archive_acquisition_jobs")
    first = world.service().plan()
    with world.db() as db, db:
        db.execute(
            "UPDATE integration_source_archive_acquisition_jobs SET reserved_bytes=reserved_bytes-1 WHERE runtime_job_id=?",
            (job["job_id"],),
        )
    second = world.service().plan()
    assert first["cleanup_hash"] != second["cleanup_hash"]
    with pytest.raises(PlatformConflictError, match="changed"):
        world.service().execute(first["cleanup_hash"], approval_subject_value=approval_subject(first))
    assert world.count("integration_source_archive_acquisition_jobs", "runtime_job_id=? AND reserved_bytes=49999999",
                        (job["job_id"],)) == 1

    with world.db() as db, db:
        db.execute("UPDATE runtime_jobs SET status='pending' WHERE id=?", (job["job_id"],))
        db.execute("UPDATE integration_source_archive_acquisition_jobs SET reserved_bytes=50000000 WHERE runtime_job_id=?",
                   (job["job_id"],))
    active_before = world.service().plan()
    with world.db() as db, db:
        db.execute("UPDATE integration_source_archive_acquisition_jobs SET reserved_bytes=49999999 WHERE runtime_job_id=?",
                   (job["job_id"],))
    active_after = world.service().plan()
    assert active_before["cleanup_hash"] != active_after["cleanup_hash"]


def test_crash_after_commit_leaves_files_that_a_retry_removes(world, monkeypatch):
    archive, bundle = world.archive(), world.bundle()
    world.draft(media=(archive, bundle))
    service = world.service()
    plan = service.plan()
    with monkeypatch.context() as crash:
        crash.setattr(SourceStorageCleanup, "_remove_file", lambda *_a: (_ for _ in ()).throw(OSError("simulated crash")))
        with pytest.raises(OSError):
            service.execute(plan["cleanup_hash"], approval_subject_value=approval_subject(plan))
    assert world.count("integration_drafts") == 0 and not world.media_live(bundle)
    assert len(world.file("source-archive")) == 1 and len(world.file("source-dependencies")) == 1
    # One file was already gone; a missing file is fine.
    for path in world.file("source-archive"):
        path.unlink()
    retry = service.execute(plan["cleanup_hash"], approval_subject_value=None)
    assert retry["already_applied"] is True and world.file("source-dependencies") == []
    assert world.count("source_storage_cleanups", "files_removed_at IS NOT NULL") == 1


def test_isolation_between_projects_and_tenants(world):
    shared_digest = _hex(64)
    mine = world.archive(digest=shared_digest)
    my_draft = world.draft(media=(mine,))
    other_project = world.archive(project="prj_b", digest=shared_digest)
    other_project_draft = world.draft(project="prj_b", media=(other_project,))
    other_tenant = world.archive(tenant="ten_other", digest=shared_digest)
    other_tenant_draft = world.draft(tenant="ten_other", media=(other_tenant,))
    other_bundle = world.bundle(project="prj_b")
    service = world.service()
    plan = service.plan()
    assert _ids(plan) == ({my_draft}, set(), {mine})
    assert world.service("prj_b").plan()["candidates"]["drafts"][0]["id"] == other_project_draft
    result = service.execute(plan["cleanup_hash"], approval_subject_value=approval_subject(plan))
    assert result["deleted_draft_ids"] == [my_draft]
    # The identical content-addressed file is still used by the other project and tenant.
    assert result["files_removed"] == 0 and result["files_kept_shared"] == 1
    assert len(world.file("source-archive")) == 1
    assert world.count("integration_drafts", "id IN (?,?)", (other_project_draft, other_tenant_draft)) == 2
    assert world.media_live(other_project) and world.media_live(other_tenant) and world.media_live(other_bundle)
    assert world.count("integration_source_artifacts") == 1
    with pytest.raises(PlatformConflictError):
        service.execute(world.service("prj_b").plan()["cleanup_hash"], approval_subject_value=approval_subject(plan))


def test_item_that_becomes_referenced_after_the_plan_is_not_deleted(world):
    archive, bundle = world.archive(), world.bundle()
    draft = world.draft(media=(archive, bundle))
    service = world.service()
    plan = service.plan()
    world.build(draft, (archive, bundle), "built")
    with pytest.raises(PlatformConflictError, match="changed"):
        service.execute(plan["cleanup_hash"], approval_subject_value=approval_subject(plan))
    assert world.count("integration_drafts", "id=?", (draft,)) == 1 and world.media_live(archive) and world.media_live(bundle)
    assert len(world.file("source-archive")) == 1 and len(world.file("source-dependencies")) == 1
    assert world.count("source_storage_cleanups") == 0


def test_draft_that_gets_enabled_after_the_plan_is_not_deleted(world):
    draft = world.draft()
    service = world.service()
    plan = service.plan()
    with world.db() as db, db:
        db.execute("UPDATE integration_drafts SET enable_lock=1 WHERE id=?", (draft,))
    with pytest.raises(PlatformConflictError):
        service.execute(plan["cleanup_hash"], approval_subject_value=approval_subject(plan))
    assert world.count("integration_drafts") == 1


def test_draft_filter_restricts_the_set_and_must_match_between_plan_and_cleanup(world):
    first_archive, second_archive = world.archive(), world.archive()
    first, second = world.draft(media=(first_archive,)), world.draft(media=(second_archive,))
    service = world.service()
    plan = service.plan([first])
    assert _ids(plan) == ({first}, set(), {first_archive})
    with pytest.raises(PlatformConflictError):
        service.execute(plan["cleanup_hash"], approval_subject_value=approval_subject(plan))  # filter omitted
    service.execute(plan["cleanup_hash"], draft_ids=[first], approval_subject_value=approval_subject(plan))
    assert world.count("integration_drafts", "id=?", (second,)) == 1 and world.media_live(second_archive)
    with pytest.raises(PlatformValidationError):
        service.plan(["not-a-draft"])


# ---------------------------------------------------------------- MCP wiring
def _actor(*capabilities):
    return CapabilityActor(
        client_id="client-cleanup", name="Cleanup", client_type="mcp", permission_mode="custom",
        granted_capabilities=frozenset(capabilities), tenant_id=TENANT, project_ids=(PROJECT,))


@pytest.fixture
def mcp(world, monkeypatch):
    actor = _actor("connections:request-setup", "media:delete", "integrations:discover")
    registry = mcp_server.MCPToolRegistry(world.store)
    register_assistant_tools(registry, include_automation=True)
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    monkeypatch.setattr("app.services.assistant_tools._project", lambda _actor, _requested="": (TENANT, PROJECT))
    return registry, actor


def _cleanup_call(registry, plan, **extra):
    args = {"cleanup_hash": plan["cleanup_hash"], **extra}
    return asyncio.run(mcp_server._invoke_with_human_approval(registry, "source_storage.cleanup", args, None))


def test_mcp_stale_hash_never_requests_approval(world, mcp, monkeypatch):
    registry, _ = mcp
    world.draft(media=(world.archive(),))
    called = []

    async def approve(**kwargs):
        called.append(kwargs)
        return {"status": "approved", "decision": "approve", "approved_by": "human:test"}

    monkeypatch.setattr(mcp_server, "request_human_approval", approve)
    plan = world.service().plan()
    world.draft()  # state changes after the plan
    with pytest.raises(ValueError, match="changed since the plan"):
        _cleanup_call(registry, plan)
    assert not called and world.count("integration_drafts") == 2


@pytest.mark.parametrize("answer", [
    {"status": "declined", "decision": "reject"}, {"status": "cancelled"},
    {"status": "approved", "decision": "reject", "approved_by": "human:test"},
    {"status": "awaiting_telegram_approval"},
])
def test_mcp_rejected_or_pending_approval_deletes_nothing(world, mcp, monkeypatch, answer):
    registry, _ = mcp
    archive, bundle = world.archive(), world.bundle()
    draft = world.draft(media=(archive, bundle))
    subjects = []

    async def decide(**kwargs):
        subjects.append(kwargs["subject"])
        return answer

    monkeypatch.setattr(mcp_server, "request_human_approval", decide)
    plan = world.service().plan()
    _cleanup_call(registry, plan)
    assert subjects == [approval_subject(plan)]
    assert subjects[0]["draft_ids"] == [draft] and subjects[0]["archive_media_ids"] == [archive]
    assert world.count("integration_drafts") == 1 and world.media_live(archive) and world.media_live(bundle)
    assert len(world.file("source-archive")) == 1 and world.count("source_storage_cleanups") == 0


def test_mcp_approved_cleanup_deletes_and_replay_needs_no_second_approval(world, mcp, monkeypatch):
    registry, _ = mcp
    archive, bundle = world.archive(), world.bundle()
    draft = world.draft(media=(archive, bundle))
    prompts = []

    async def approve(**kwargs):
        prompts.append(kwargs["prompt"])
        return {"status": "approved", "decision": "approve", "approved_by": "human:test"}

    monkeypatch.setattr(mcp_server, "request_human_approval", approve)
    plan = world.service().plan()
    result = _cleanup_call(registry, plan)
    assert result["status"] == "deleted" and result["deleted_draft_ids"] == [draft]
    assert "PERMANENTLY" in prompts[0] and draft in prompts[0] and plan["cleanup_hash"] in prompts[0]
    assert "0 held reservations, 0 MB" in prompts[0]
    assert world.count("integration_drafts") == 0 and not world.media_live(archive)
    assert _cleanup_call(registry, plan)["already_applied"] is True and len(prompts) == 1
    with world.db() as db:
        assert db.execute("SELECT approved_by FROM source_storage_cleanups").fetchone()[0] == "human:test"


def test_mcp_item_referenced_during_the_approval_wait_is_not_deleted(world, mcp, monkeypatch):
    registry, _ = mcp
    archive, bundle = world.archive(), world.bundle()
    draft = world.draft(media=(archive, bundle))

    async def approve_then_build(**_kwargs):
        world.build(draft, (archive, bundle), "queued")
        return {"status": "approved", "decision": "approve", "approved_by": "human:test"}

    monkeypatch.setattr(mcp_server, "request_human_approval", approve_then_build)
    with pytest.raises(PlatformConflictError, match="changed"):
        _cleanup_call(registry, world.service().plan())
    assert world.count("integration_drafts") == 1 and world.media_live(archive) and world.media_live(bundle)
    assert len(world.file("source-archive")) == 1


def test_tool_handler_needs_human_approval_and_media_delete(world, mcp):
    registry, actor = mcp
    world.draft(media=(world.archive(),))
    plan = world.service().plan()
    args = {"cleanup_hash": plan["cleanup_hash"]}
    with pytest.raises(PlatformOperationError, match="human approval"):
        registry.invoke("source_storage.cleanup", actor, args)
    no_delete = replace(actor, granted_capabilities=frozenset({"connections:request-setup", "integrations:discover"}))
    with pytest.raises(PlatformOperationError, match="not authorized"):
        registry.invoke("source_storage.cleanup", no_delete, args)
    reader = replace(actor, granted_capabilities=frozenset({"integrations:discover"}))
    assert registry.invoke("source_storage.plan_cleanup", reader, {})["cleanup_hash"] == plan["cleanup_hash"]
    with pytest.raises(PlatformOperationError, match="not authorized"):
        registry.invoke("source_storage.cleanup", reader, args)
    assert world.count("integration_drafts") == 1


def test_tool_registration_contract():
    runtime = CoreToolRuntime()
    register_assistant_tools(runtime, include_automation=True)
    definitions = {item.name: item for item in runtime.definitions()}
    plan, cleanup = definitions["source_storage.plan_cleanup"], definitions["source_storage.cleanup"]
    assert plan.read_only is True and plan.destructive is False
    assert cleanup.destructive is True and cleanup.read_only is False
    assert "permanent" in cleanup.description.lower() and "approval" in cleanup.description.lower()
    assert "never" in cleanup.description.lower()
    assert "deletes nothing" in plan.description.lower()
    assert cleanup.input_schema["required"] == ["cleanup_hash"]
    assert "source_storage.cleanup" in mcp_server._HUMAN_APPROVAL_TOOL_NAMES
    assert "source_storage.plan_cleanup" not in mcp_server._HUMAN_APPROVAL_TOOL_NAMES
    assert {"source_storage.cleanup", "source_storage.plan_cleanup"} <= mcp_server._ASSISTANT_TOOL_NAMES
    schema = mcp_server._assistant_tool_input_schema(cleanup)
    assert schema["properties"]["approval_channel"]["enum"] == ["auto", "client", "telegram"]
