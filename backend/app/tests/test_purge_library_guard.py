from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.asset_library import AssetLibrary, referenced_media_ids
from app.services.managed_uploads import ManagedUploads
from app.services.media_links import MediaLinksService
from app.services.media_purge import MediaPurge, stored_file_still_needed
from app.services.platform_services import MediaService, PlatformStore
from app.services.project_workspaces import ProjectWorkspaces

TENANT = "tenant-a"


@pytest.fixture()
def purge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "managed-media"
    root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    database = tmp_path / "purge.sqlite3"
    access = {"deny_asset_reads": False}

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        if access["deny_asset_reads"]:
            def authorize(action, arg1, _arg2, _database, _trigger):
                if action == sqlite3.SQLITE_READ and arg1 in {"asset_items", "asset_versions", "asset_usage"}:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
        return db

    store = PlatformStore(connect)
    with store.connection() as db:
        MediaLinksService.ensure_schema(db)
        ProjectWorkspaces.schema(db)

    counter = 0

    def add_media(*, tenant: str = TENANT, project: str = "project-a", delete: bool = False) -> dict:
        nonlocal counter
        counter += 1
        body = (f"payload-{counter}-".encode()) * 10
        stored_as = f"upl_{counter:04d}.stored"
        (root / stored_as).write_bytes(body)
        ManagedUploads(store, tenant, project, "client-a")
        service = MediaService(store, tenant_id=tenant)
        media = service.create_managed(
            name=f"file-{counter}.bin", content_type="application/octet-stream", project_id=project,
            metadata={"stored_as": stored_as, "storage_kind": "managed_file", "bytes": len(body),
                      "sha256": hashlib.sha256(body).hexdigest()},
        )
        if delete:
            service.delete(media["id"], confirm_media_id=media["id"])
        return {**media, "stored_as": stored_as, "size": len(body)}

    return SimpleNamespace(store=store, root=root, media=add_media, access=access)


def _add_library_reference(env, media: dict, *, tenant: str = TENANT, project: str = "project-a") -> str:
    with env.store.connection() as db, db:
        AssetLibrary.ensure_schema(db)
        asset_id = "ast_" + hashlib.sha256(f"{tenant}:{project}:{media['id']}".encode()).hexdigest()[:24]
        db.execute(
            """INSERT INTO asset_items
               (tenant_id,project_id,asset_id,media_id,sha256,phash,mime,bytes,width,height,kind,status)
               VALUES (?,?,?,?,?,NULL,?,?,NULL,NULL,'illustration','active')""",
            (tenant, project, asset_id, media["id"],
             hashlib.sha256(media["id"].encode()).hexdigest(), "image/png", media["size"]),
        )
    return asset_id


def _add_library_version_reference(env, asset_id: str, media: dict, *, project: str = "project-a") -> None:
    version_id = "asv_" + hashlib.sha256(media["id"].encode()).hexdigest()[:24]
    with env.store.connection() as db, db:
        db.execute(
            """INSERT INTO asset_versions
               (tenant_id,project_id,version_id,asset_id,parent_version_id,transform,style_profile,media_id,sha256)
               VALUES (?, ?, ?, ?, NULL, 'source', NULL, ?, ?)""",
            (TENANT, project, version_id, asset_id, media["id"], hashlib.sha256(media["id"].encode()).hexdigest()),
        )


def test_asset_library_reference_keeps_media_file(purge_env):
    victim = purge_env.media(delete=True)
    _add_library_reference(purge_env, victim)
    assert victim["id"] in referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)
    with purge_env.store.connection() as db:
        assert stored_file_still_needed(db, victim["id"], victim["stored_as"])

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert (purge_env.root / victim["stored_as"]).exists(), f"purge result: {result!r}"
    assert plan["items"] == [] and result["purged"] == 0


def test_unreferenced_media_is_purged_when_library_is_enabled(purge_env):
    referenced = purge_env.media(delete=True)
    unreferenced = purge_env.media(delete=True)
    _add_library_reference(purge_env, referenced)

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert [item["media_id"] for item in plan["items"]] == [unreferenced["id"]]
    assert result["purged"] == 1
    assert (purge_env.root / referenced["stored_as"]).exists()
    assert not (purge_env.root / unreferenced["stored_as"]).exists()


def test_asset_library_version_reference_keeps_media_file(purge_env):
    item_media = purge_env.media(delete=True)
    version_media = purge_env.media(delete=True)
    asset_id = _add_library_reference(purge_env, item_media)
    _add_library_version_reference(purge_env, asset_id, version_media)
    assert version_media["id"] in referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert plan["items"] == [] and result["purged"] == 0
    assert (purge_env.root / item_media["stored_as"]).exists()
    assert (purge_env.root / version_media["stored_as"]).exists()


def test_missing_library_tables_preserve_existing_purge_behavior(purge_env):
    victim = purge_env.media(delete=True)
    with purge_env.store.connection() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='asset_items'").fetchone() is None

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert result["purged"] == 1
    assert not (purge_env.root / victim["stored_as"]).exists()


def test_unreadable_library_tables_fail_closed(purge_env):
    victim = purge_env.media(delete=True)
    _add_library_reference(purge_env, victim)
    purge_env.access["deny_asset_reads"] = True

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert plan["items"] == [] and result["purged"] == 0
    assert (purge_env.root / victim["stored_as"]).exists()


def test_project_and_tenant_scoping_matches_asset_library(purge_env):
    project_a_ref = purge_env.media(project="project-a", delete=True)
    project_b_ref = purge_env.media(project="project-b", delete=True)
    project_a_cross = purge_env.media(project="project-a", delete=True)
    project_b_cross = purge_env.media(project="project-b", delete=True)
    other_tenant_cross = purge_env.media(tenant="tenant-a", project="project-a", delete=True)

    _add_library_reference(purge_env, project_a_ref, project="project-a")
    _add_library_reference(purge_env, project_b_ref, project="project-b")
    _add_library_reference(purge_env, project_a_cross, project="project-b")
    _add_library_reference(purge_env, project_b_cross, project="project-a")
    _add_library_reference(purge_env, other_tenant_cross, tenant="tenant-b", project="project-a")

    assert project_a_ref["id"] in referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)
    assert project_b_ref["id"] in referenced_media_ids("project-b", store=purge_env.store, tenant_id=TENANT)
    assert project_a_cross["id"] not in referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)
    assert project_b_cross["id"] not in referenced_media_ids("project-b", store=purge_env.store, tenant_id=TENANT)
    assert other_tenant_cross["id"] not in referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)
    assert other_tenant_cross["id"] in referenced_media_ids("project-a", store=purge_env.store, tenant_id="tenant-b")

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])
    purged = {entry["media_id"] for entry in plan["items"]}

    assert purged == {project_a_cross["id"], project_b_cross["id"], other_tenant_cross["id"]}
    assert result["purged"] == 3
    assert (purge_env.root / project_a_ref["stored_as"]).exists()
    assert (purge_env.root / project_b_ref["stored_as"]).exists()
    assert not (purge_env.root / project_a_cross["stored_as"]).exists()
    assert not (purge_env.root / project_b_cross["stored_as"]).exists()
    assert not (purge_env.root / other_tenant_cross["stored_as"]).exists()


def _add_sibling_media(env, original: dict, *, project: str = "project-a", delete: bool = True) -> dict:
    """Another media row backed by the same content-addressed stored file."""
    service = MediaService(env.store, tenant_id=TENANT)
    body = (env.root / original["stored_as"]).read_bytes()
    media = service.create_managed(
        name="sibling.bin", content_type="application/octet-stream", project_id=project,
        metadata={"stored_as": original["stored_as"], "storage_kind": "managed_file", "bytes": len(body),
                  "sha256": hashlib.sha256(body).hexdigest()},
    )
    if delete:
        service.delete(media["id"], confirm_media_id=media["id"])
    return {**media, "stored_as": original["stored_as"], "size": len(body)}


def test_library_reference_on_deleted_sibling_keeps_shared_file_in_purge(purge_env):
    # Review fix: the library references a soft-deleted media row; a second
    # soft-deleted row shares its content-addressed file. Purging the second row
    # must not unlink the file the library still needs.
    library_media = purge_env.media(delete=True)
    _add_library_reference(purge_env, library_media)
    sibling = _add_sibling_media(purge_env, library_media)

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert plan["items"] == [] and result["purged"] == 0
    assert {entry["media_id"] for entry in plan["skipped"]} == {library_media["id"], sibling["id"]}
    assert (purge_env.root / library_media["stored_as"]).exists()


def test_library_reference_on_deleted_sibling_keeps_shared_file_in_single_remove(purge_env):
    from app.services.media_purge import remove_file_if_unused

    library_media = purge_env.media(delete=True)
    _add_library_reference(purge_env, library_media)
    sibling = _add_sibling_media(purge_env, library_media)

    with purge_env.store.connection() as db:
        assert stored_file_still_needed(db, sibling["id"], sibling["stored_as"])
    assert remove_file_if_unused(purge_env.store, TENANT, sibling["id"]) == "shared"
    assert remove_file_if_unused(purge_env.store, TENANT, library_media["id"]) == "shared"
    assert (purge_env.root / library_media["stored_as"]).exists()


def test_sibling_in_other_project_reference_scope_still_follows_library_scoping(purge_env):
    # A library reference scoped to the wrong project protects neither row.
    media = purge_env.media(project="project-a", delete=True)
    _add_library_reference(purge_env, media, project="project-b")
    sibling = _add_sibling_media(purge_env, media, project="project-a")

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert {entry["media_id"] for entry in plan["items"]} == {media["id"], sibling["id"]}
    assert result["purged"] == 2
    assert not (purge_env.root / media["stored_as"]).exists()


def test_unreadable_media_scope_lookup_fails_closed(purge_env):
    victim = purge_env.media(delete=True)
    with purge_env.store.connection() as db, db:
        AssetLibrary.ensure_schema(db)

    class FailingScopeDb:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, params=()):
            if "SELECT id,tenant_id,project_id,metadata_json FROM platform_media" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self.inner.execute(sql, params)

    from app.services.media_purge import _asset_library_referenced

    with purge_env.store.connection() as db:
        assert not _asset_library_referenced(db, victim["id"], victim["stored_as"])
        assert _asset_library_referenced(FailingScopeDb(db), victim["id"], victim["stored_as"])


# ----------------------------------------------------------------------------- quarantine and use
def _quarantine(env, asset_id: str, *, used_by_media: dict | None = None) -> None:
    with env.store.connection() as db, db:
        db.execute("UPDATE asset_items SET status='quarantined' WHERE asset_id=?", (asset_id,))
    if used_by_media is not None:
        _add_library_version_reference(env, asset_id, used_by_media)
        version_id = "asv_" + hashlib.sha256(used_by_media["id"].encode()).hexdigest()[:24]
        with env.store.connection() as db, db:
            db.execute(
                """INSERT INTO asset_usage (tenant_id,project_id,usage_id,asset_id,version_id,run_id,beat_id,line_id)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (TENANT, "project-a", "use_" + asset_id[4:], asset_id, version_id, "run-1", "n-01", "line-1"),
            )


def test_library_reference_is_reported_with_its_own_skip_reason(purge_env):
    victim = purge_env.media(delete=True)
    _add_library_reference(purge_env, victim)

    plan = MediaPurge(purge_env.store, tenant_id=TENANT).plan()

    assert plan["items"] == []
    assert plan["skipped"] == [{"media_id": victim["id"], "reason": "asset_library_reference"}]


def test_library_ingest_between_plan_and_unlink_keeps_the_file(purge_env, monkeypatch):
    """Race: the library ingests the media after purge() recomputed and accepted the plan, before the unlink."""
    victim = purge_env.media(delete=True)
    other = purge_env.media(delete=True)
    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    assert {item["media_id"] for item in plan["items"]} == {victim["id"], other["id"]}

    original = MediaPurge._recompute

    def recompute_then_ingest(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        _add_library_reference(purge_env, victim)
        return result

    monkeypatch.setattr(MediaPurge, "_recompute", recompute_then_ingest)
    result = purge.purge(plan_id=plan["plan_id"])

    assert result["purged"] == 1
    assert result["failed"] == [{"media_id": victim["id"], "reason": "asset_library_reference"}]
    assert (purge_env.root / victim["stored_as"]).exists()
    assert not (purge_env.root / other["stored_as"]).exists()
    with purge_env.store.connection() as db:
        metadata = db.execute("SELECT metadata_json FROM platform_media WHERE id=?", (victim["id"],)).fetchone()[0]
    assert "purged_at" not in metadata


def test_quarantined_asset_without_usage_stays_purgeable(purge_env):
    """Quarantine alone does not keep the bytes; only active items or used items do."""
    victim = purge_env.media(delete=True)
    asset_id = _add_library_reference(purge_env, victim)
    _quarantine(purge_env, asset_id)
    assert victim["id"] not in referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert [item["media_id"] for item in plan["items"]] == [victim["id"]]
    assert result["purged"] == 1 and result["failed"] == []
    assert not (purge_env.root / victim["stored_as"]).exists()


def test_quarantined_asset_with_usage_keeps_its_files(purge_env):
    item_media = purge_env.media(delete=True)
    version_media = purge_env.media(delete=True)
    asset_id = _add_library_reference(purge_env, item_media)
    _quarantine(purge_env, asset_id, used_by_media=version_media)
    assert {item_media["id"], version_media["id"]} <= referenced_media_ids("project-a", store=purge_env.store, tenant_id=TENANT)

    purge = MediaPurge(purge_env.store, tenant_id=TENANT)
    plan = purge.plan()
    result = purge.purge(plan_id=plan["plan_id"])

    assert plan["items"] == [] and result["purged"] == 0
    assert {entry["reason"] for entry in plan["skipped"]} == {"asset_library_reference"}
    assert (purge_env.root / item_media["stored_as"]).exists()
    assert (purge_env.root / version_media["stored_as"]).exists()
