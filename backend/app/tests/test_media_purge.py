from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.media_library as media_library
import app.services.media_purge as media_purge
from app.security import require_tenant_context
from app.services.managed_uploads import ManagedUploads
from app.services.media_links import MediaLinksService
from app.services.platform_services import MediaService, PlatformConflictError, PlatformStore, PlatformValidationError
from app.services.project_workspaces import ProjectWorkspaces

TENANT = "tenant-a"
OTHER = "tenant-b"


class Env:
    def __init__(self, store: PlatformStore, root: Path, tmp: Path) -> None:
        self.store, self.root, self.tmp = store, root, tmp
        self.service = MediaService(store, tenant_id=TENANT)
        self.counter = 0

    def media(self, *, tenant: str = TENANT, body: bytes | None = None, stored_as: str | None = None,
              write: bool = True, delete: bool = False, deleted_ago: int = 60,
              project: str = "project-a", storage_kind: str = "managed_file") -> dict:
        self.counter += 1
        body = body if body is not None else (b"payload-%d-" % self.counter) * 10
        stored_as = stored_as or f"upl_{self.counter:04d}.stored"
        if write:
            (self.root / stored_as).write_bytes(body)
        item = MediaService(self.store, tenant_id=tenant).create_managed(
            name=f"file-{self.counter}.bin", content_type="application/octet-stream", project_id=project,
            metadata={"stored_as": stored_as, "storage_kind": storage_kind, "bytes": len(body),
                      "sha256": hashlib.sha256(body).hexdigest()},
        )
        if delete:
            MediaService(self.store, tenant_id=tenant).delete(item["id"], confirm_media_id=item["id"])
            # A minute ago by default: a clock that is set back a little must not hide the file from the plan.
            with self.store.connection() as db, db:
                db.execute("UPDATE platform_media SET deleted_at=datetime('now',?) WHERE id=?",
                           (f"-{deleted_ago} seconds", item["id"]))
        item["size"] = len(body)
        item["stored_as"] = stored_as
        return item

    def row(self, media_id: str) -> dict:
        with self.store.connection() as db:
            row = db.execute("SELECT * FROM platform_media WHERE id=?", (media_id,)).fetchone()
        return json.loads(row["metadata_json"])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "managed-media"
    root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    database = tmp_path / "purge.sqlite3"

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    ManagedUploads(store, TENANT, "project-a", "client-a")
    with store.connection() as db:
        MediaLinksService.ensure_schema(db)
        ProjectWorkspaces.schema(db)
    events: list[dict] = []
    monkeypatch.setattr(media_purge, "log_event", lambda **event: events.append(event))
    result = Env(store, root, tmp_path)
    result.events = events
    return result


def test_plan_lists_only_deleted_files_of_this_tenant_with_bytes(env):
    deleted = env.media(delete=True)
    env.media()  # live
    env.media(tenant=OTHER, delete=True)  # another tenant's deleted media
    plan = env.service.plan_purge()
    assert [item["media_id"] for item in plan["items"]] == [deleted["id"]]
    item = plan["items"][0]
    assert item["bytes"] == deleted["size"] and item["project_id"] == "project-a" and item["name"] == deleted["name"]
    assert item["deleted_at"]
    assert plan["count"] == 1 and plan["bytes"] == deleted["size"] and plan["skipped"] == []
    assert len(plan["plan_id"]) == 64
    assert str(env.root) not in json.dumps(plan) and deleted["stored_as"] not in json.dumps(plan)
    assert (env.root / deleted["stored_as"]).exists()  # planning never deletes


def test_non_file_storage_kinds_are_never_candidates(env, monkeypatch):
    from app.services import platform_services
    # The suite runs without network; a URL row only needs to exist, not resolve.
    monkeypatch.setattr(platform_services.HTTPService, "validate_public_url", lambda self, url: None)
    env.media(storage_kind="external_url", delete=True)
    url_row =env.service.create({"name": "remote", "url": "https://example.com/a.png", "content_type": "image/png", "metadata": {}})
    env.service.delete(url_row["id"], confirm_media_id=url_row["id"])
    assert env.service.plan_purge()["items"] == []


def test_purge_with_matching_plan_removes_exactly_planned_files(env):
    first = env.media(delete=True)
    second = env.media(delete=True)
    live = env.media()
    other = env.media(tenant=OTHER, delete=True)
    plan = env.service.plan_purge()
    result = env.service.purge(plan_id=plan["plan_id"])
    assert result["plan_id"] == plan["plan_id"]
    assert result["purged"] == 2 and result["missing"] == 0 and result["failed"] == []
    assert result["bytes"] == first["size"] + second["size"]
    assert not (env.root / first["stored_as"]).exists() and not (env.root / second["stored_as"]).exists()
    assert (env.root / live["stored_as"]).exists() and (env.root / other["stored_as"]).exists()
    metadata = env.row(first["id"])
    assert metadata["purged_at"] and metadata["purged_bytes"] == first["size"]
    again = env.service.plan_purge()
    assert again["items"] == [] and again["count"] == 0 and again["bytes"] == 0


def test_purge_with_stale_or_wrong_plan_id_conflicts_and_deletes_nothing(env):
    first = env.media(delete=True)
    plan = env.service.plan_purge()
    with pytest.raises(PlatformConflictError):
        env.service.purge(plan_id="0" * 64)
    second = env.media(delete=True)  # plan is now stale
    with pytest.raises(PlatformConflictError):
        env.service.purge(plan_id=plan["plan_id"])
    assert (env.root / first["stored_as"]).exists() and (env.root / second["stored_as"]).exists()
    assert "purged_at" not in env.row(first["id"])
    assert env.events == []


def test_file_shared_with_live_row_in_any_tenant_is_skipped(env):
    shared = env.media(delete=True, stored_as="shared-aaaa.stored")
    env.media(tenant=OTHER, stored_as="shared-aaaa.stored", write=False)  # live row in another tenant
    plan = env.service.plan_purge()
    assert plan["items"] == []
    assert plan["skipped"] == [{"media_id": shared["id"], "reason": "file is used by live media"}]
    result = env.service.purge(plan_id=plan["plan_id"])
    assert result["purged"] == 0
    assert (env.root / "shared-aaaa.stored").exists()


def test_deleted_rows_sharing_one_file_purge_it_once(env):
    first = env.media(delete=True, stored_as="dup-bbbb.stored")
    second = env.media(delete=True, stored_as="dup-bbbb.stored", write=False)
    plan = env.service.plan_purge()
    assert {item["media_id"] for item in plan["items"]} == {first["id"], second["id"]}
    assert plan["bytes"] == first["size"]
    result = env.service.purge(plan_id=plan["plan_id"])
    assert result["purged"] == 2 and result["missing"] == 0 and result["bytes"] == first["size"]
    assert not (env.root / "dup-bbbb.stored").exists()


def test_workspace_reference_blocks_purge(env):
    referenced = env.media(delete=True)
    pending = env.media(delete=True)
    with env.store.connection() as db, db:
        db.execute("INSERT INTO project_workspaces(id,tenant_id,project_id,subject,name,head,created_at) VALUES('ws1',?,?,?,?,1,0)",
                   (TENANT, "project-a", "client-a", "ws"))
        db.execute("INSERT INTO project_workspace_files(workspace_id,revision,path,sha256,content_type,body,media_id,size) VALUES('ws1',1,'a.bin',?, 'application/octet-stream',x'',?,?)",
                   ("a" * 64, referenced["id"], referenced["size"]))
        db.execute("INSERT INTO project_workspace_change_files(change_id,path,before_sha256,after_sha256,content_type,body,media_id) VALUES('chg1','b.bin',NULL,?, 'application/octet-stream',x'',?)",
                   ("b" * 64, pending["id"]))
    plan = env.service.plan_purge()
    assert plan["items"] == []
    assert {entry["media_id"] for entry in plan["skipped"]} == {referenced["id"], pending["id"]}
    assert all(entry["reason"] == "referenced by a workspace or integration artifact" for entry in plan["skipped"])
    env.service.purge(plan_id=plan["plan_id"])
    assert (env.root / referenced["stored_as"]).exists() and (env.root / pending["stored_as"]).exists()


def test_reference_created_after_plan_is_rechecked_before_unlink(env):
    victim = env.media(delete=True)
    plan = env.service.plan_purge()
    original = media_purge.MediaPurge._recompute
    def recompute_then_reference(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        with self.store.connection() as db, db:
            db.execute("INSERT INTO integration_artifact_bindings(tenant_id,project_scope,integration_id,source_system,remote_job_id,manifest_sha256,artifact_path,artifact_sha256,artifact_bytes,media_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (TENANT, "project-a", "int", "sys", "job", "m" * 64, "p", "s" * 64, 1, victim["id"]))
        return value
    media_purge.MediaPurge._recompute = recompute_then_reference
    try:
        result = env.service.purge(plan_id=plan["plan_id"])
    finally:
        media_purge.MediaPurge._recompute = original
    assert result["purged"] == 0 and result["failed"] == [{"media_id": victim["id"], "reason": "no longer eligible"}]
    assert (env.root / victim["stored_as"]).exists()


def test_traversal_and_symlink_paths_are_skipped_and_outside_files_survive(env):
    outside = env.tmp / "outside.bin"
    outside.write_bytes(b"do not touch")
    traversal = env.media(delete=True, stored_as="../outside.bin", write=False)
    nested = env.media(delete=True, stored_as="sub/dir.stored", write=False)
    (env.root / "link.stored").symlink_to(outside)
    link = env.media(delete=True, stored_as="link.stored", write=False)
    (env.root / "adir.stored").mkdir()
    directory = env.media(delete=True, stored_as="adir.stored", write=False)
    plan = env.service.plan_purge()
    assert plan["items"] == []
    reasons = {entry["media_id"]: entry["reason"] for entry in plan["skipped"]}
    assert set(reasons) == {traversal["id"], nested["id"], link["id"], directory["id"]}
    assert reasons[traversal["id"]] == reasons[nested["id"]] == "path is outside the managed media directory"
    assert reasons[link["id"]] == "path is a symbolic link"
    assert reasons[directory["id"]] == "path is not a regular file"
    env.service.purge(plan_id=plan["plan_id"])
    assert outside.read_bytes() == b"do not touch" and (env.root / "link.stored").is_symlink()
    assert (env.root / "adir.stored").is_dir()


def test_symlink_swapped_in_after_plan_is_not_followed(env):
    victim = env.media(delete=True)
    outside = env.tmp / "outside.bin"
    outside.write_bytes(b"keep")
    plan = env.service.plan_purge()
    path = env.root / victim["stored_as"]
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(PlatformConflictError):  # the plan no longer matches
        env.service.purge(plan_id=plan["plan_id"])
    assert outside.read_bytes() == b"keep"


def test_older_than_seconds_excludes_recent_deletions(env):
    old = env.media(delete=True, deleted_ago=7200)
    recent = env.media(delete=True)
    plan = env.service.plan_purge(older_than_seconds=3600)
    assert [item["media_id"] for item in plan["items"]] == [old["id"]]
    assert {item["media_id"] for item in env.service.plan_purge()["items"]} == {old["id"], recent["id"]}
    env.service.purge(plan_id=plan["plan_id"], older_than_seconds=3600)
    assert not (env.root / old["stored_as"]).exists() and (env.root / recent["stored_as"]).exists()


def test_limit_bounds_the_plan_and_inputs_are_validated(env):
    for _ in range(3):
        env.media(delete=True)
    assert env.service.plan_purge(limit=2)["count"] == 2
    for bad in ({"limit": 0}, {"limit": 100001}, {"older_than_seconds": -1}):
        with pytest.raises(PlatformValidationError):
            env.service.plan_purge(**bad)


def test_missing_file_at_purge_time_is_recorded_as_missing(env):
    victim = env.media(delete=True)
    other = env.media(delete=True)
    plan = env.service.plan_purge()
    original = media_purge.MediaPurge._recompute
    def recompute_then_remove(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        (self.root / victim["stored_as"]).unlink()
        return value
    media_purge.MediaPurge._recompute = recompute_then_remove
    try:
        result = env.service.purge(plan_id=plan["plan_id"])
    finally:
        media_purge.MediaPurge._recompute = original
    assert result["missing"] == 1 and result["purged"] == 1 and result["bytes"] == other["size"]
    assert env.row(victim["id"])["purged_bytes"] == 0 and "purged_at" in env.row(victim["id"])


def test_purge_log_event_has_counts_and_bytes_but_no_paths(env):
    victim = env.media(delete=True)
    plan = env.service.plan_purge()
    env.service.purge(plan_id=plan["plan_id"])
    assert len(env.events) == 1
    event = env.events[0]
    assert event["category"] == "media" and event["source"] == "media.purge"
    assert event["details"]["purged"] == 1 and event["details"]["bytes"] == victim["size"]
    blob = json.dumps(event, default=str)
    assert str(env.root) not in blob and victim["stored_as"] not in blob and os.sep + "tmp" not in blob


# ---- routes -------------------------------------------------------------------------------------

def _client(env, monkeypatch, role="admin", enforce_auth=False):
    monkeypatch.setattr(media_library, "PlatformStore", lambda: env.store)
    app = FastAPI()
    app.include_router(media_library.router)
    if enforce_auth:
        monkeypatch.setattr("app.security._auth_enforced", lambda: True)
    else:
        app.dependency_overrides[require_tenant_context] = lambda: {
            "tenant_id": TENANT, "user_id": 1, "role": role, "synthetic": False,
        }
    return TestClient(app)


def test_routes_admin_plan_and_purge_and_existing_routes_keep_working(env, monkeypatch):
    victim = env.media(delete=True)
    live = env.media()
    droppable = env.media()
    client = _client(env, monkeypatch)
    listed = client.get("/api/media")
    assert listed.status_code == 200 and {item["id"] for item in listed.json()["items"]} == {live["id"], droppable["id"]}

    plan = client.get("/api/media/purge-plan", params={"older_than_seconds": 0, "limit": 10})
    assert plan.status_code == 200, plan.text
    body = plan.json()
    assert [item["media_id"] for item in body["items"]] == [victim["id"]]
    assert str(env.root) not in plan.text

    bad = client.post("/api/media/purge", json={"plan_id": "1" * 64, "older_than_seconds": 0, "limit": 10})
    assert bad.status_code == 409 and (env.root / victim["stored_as"]).exists()
    extra = client.post("/api/media/purge", json={"plan_id": body["plan_id"], "surprise": 1})
    assert extra.status_code == 422

    done = client.post("/api/media/purge", json={"plan_id": body["plan_id"], "older_than_seconds": 0, "limit": 10})
    assert done.status_code == 200, done.text
    assert done.json()["purged"] == 1 and not (env.root / victim["stored_as"]).exists()

    # Route order: the fixed paths must not shadow, or be shadowed by, the id-based delete route.
    removed = client.request("DELETE", f"/api/media/{droppable['id']}", json={"confirm_media_id": droppable["id"]})
    assert removed.status_code == 200 and removed.json()["deleted"] is True
    relisted = client.get("/api/media")
    assert [item["id"] for item in relisted.json()["items"]] == [live["id"]]
    assert client.request("DELETE", "/api/media/purge-plan", json={"confirm_media_id": "purge-plan"}).status_code == 404


def test_routes_reject_non_admin_and_unauthenticated(env, monkeypatch):
    victim = env.media(delete=True)
    for role in ("viewer", "editor"):
        client = _client(env, monkeypatch, role=role)
        assert client.get("/api/media/purge-plan").status_code == 403
        assert client.post("/api/media/purge", json={"plan_id": "0" * 64}).status_code == 403
    anonymous = _client(env, monkeypatch, enforce_auth=True)
    assert anonymous.get("/api/media/purge-plan").status_code == 401
    assert anonymous.post("/api/media/purge", json={"plan_id": "0" * 64}).status_code == 401
    assert (env.root / victim["stored_as"]).exists()
