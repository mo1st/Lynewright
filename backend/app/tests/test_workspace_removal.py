from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.workspace_removal as removal_router
import app.services.workspace_removal as removal
from app.security import require_tenant_context
from app.services.managed_uploads import ManagedUploads
from app.services.platform_services import (
    MediaService, PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError,
)
from app.services.project_workspaces import ProjectWorkspaces

TENANT, PROJECT, SUBJECT = "tenant", "project", "client"
SIZE = 8_000_001  # above the inline limit, so workspaces keep a reference, not the bytes


class Env:
    pass


def _media(store, *, tenant=TENANT, project=PROJECT):
    upload_id = "upl_" + secrets.token_hex(16)
    media_id = "med_" + secrets.token_hex(12)
    digest = hashlib.sha256(upload_id.encode()).hexdigest()
    now = time.time()
    path = ManagedUploads(store, tenant, project, SUBJECT)._final(upload_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(SIZE)
    metadata = {"stored_as": path.name, "storage_kind": "managed_file", "sha256": digest, "bytes": SIZE, "transfer": "https"}
    with store.connection() as db, db:
        db.execute("INSERT INTO platform_media(id,tenant_id,project_id,name,url,content_type,metadata_json) VALUES(?,?,?,?,?,?,?)",
                   (media_id, tenant, project, "large.mp4", "managed://" + media_id, "video/mp4", json.dumps(metadata)))
        db.execute("""INSERT INTO managed_upload_sessions(id,tenant_id,project_id,subject,idempotency_key,name,size,sha256,content_type,state,transport,received,reservation_active,media_id,created_at,expires_at)
                      VALUES(?,?,?,?,?,?,?,?,?,'completed','https',?,0,?,?,?)""",
                   (upload_id, tenant, project, SUBJECT, upload_id, "large.mp4", SIZE, digest, "video/mp4", SIZE, media_id, now, now + 3600))
    return media_id, digest, path


def _apply(service, workspace_id, change, key):
    return service.apply(workspace_id, change["change_id"], change["change_hash"], change["base_revision"], key, media_read=True)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    database = tmp_path / "removal.sqlite"

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    service = ProjectWorkspaces(store, TENANT, PROJECT, SUBJECT)
    result = Env()
    result.store, result.service, result.tmp = store, service, tmp_path
    result.events = []
    monkeypatch.setattr(removal, "log_event", lambda **event: result.events.append(event))

    # Target workspace: rev1 has an inline blob file and media A; rev2 replaces A with text and adds media B;
    # a pending (unapplied) change references media C.
    target = service.create("target")["workspace_id"]
    media_a, sha_a, _ = _media(store)
    media_b, _, _ = _media(store)
    media_c, _, _ = _media(store)
    first = service.prepare(target, 0, [
        {"path": "shared.txt", "before_sha256": None, "content": "same bytes in two workspaces"},
        {"path": "only-target.txt", "before_sha256": None, "content": "only in the target workspace"},
        {"path": "big.bin", "before_sha256": None, "media_id": media_a}], media_read=True)
    _apply(service, target, first, "apply-key-01")
    second = service.prepare(target, 1, [
        {"path": "big.bin", "before_sha256": sha_a, "content": "now a small text file"},
        {"path": "other.bin", "before_sha256": None, "media_id": media_b}], media_read=True)
    _apply(service, target, second, "apply-key-02")
    service.prepare(target, 2, [{"path": "later.bin", "before_sha256": None, "media_id": media_c}], media_read=True)

    # Neighbour workspace in the same project holds the same shared text blob and its own media.
    neighbour = service.create("neighbour")["workspace_id"]
    media_n, _, _ = _media(store)
    change = service.prepare(neighbour, 0, [
        {"path": "shared.txt", "before_sha256": None, "content": "same bytes in two workspaces"},
        {"path": "n.bin", "before_sha256": None, "media_id": media_n}], media_read=True)
    _apply(service, neighbour, change, "apply-key-03")

    result.target, result.neighbour = target, neighbour
    result.a, result.b, result.c, result.n = media_a, media_b, media_c, media_n
    return result


def _counts(env, workspace_id):
    with env.store.connection() as db:
        one = lambda sql, *args: db.execute(sql, args).fetchone()[0]
        change_ids = "(SELECT id FROM project_workspace_changes WHERE workspace_id=?)"
        return {
            "workspaces": one("SELECT COUNT(*) FROM project_workspaces WHERE id=?", workspace_id),
            "revisions": one("SELECT COUNT(*) FROM project_workspace_revisions WHERE workspace_id=?", workspace_id),
            "files": one("SELECT COUNT(*) FROM project_workspace_files WHERE workspace_id=?", workspace_id),
            "revision_hashes": one("SELECT COUNT(*) FROM project_workspace_revision_hashes WHERE workspace_id=?", workspace_id),
            "apply_keys": one("SELECT COUNT(*) FROM project_workspace_apply_keys WHERE workspace_id=?", workspace_id),
            "changes": one("SELECT COUNT(*) FROM project_workspace_changes WHERE workspace_id=?", workspace_id),
            "change_files": one(f"SELECT COUNT(*) FROM project_workspace_change_files WHERE change_id IN {change_ids}", workspace_id),
            "change_file_refs": one(f"SELECT COUNT(*) FROM project_workspace_change_file_refs WHERE change_id IN {change_ids}", workspace_id),
        }


def _blobs(env):
    with env.store.connection() as db:
        return db.execute("SELECT COUNT(*) FROM project_workspace_blobs").fetchone()[0]


def _service(env):
    return removal.WorkspaceRemoval(env.store, tenant_id=TENANT)


def test_plan_lists_revisions_files_media_references_and_is_read_only(env):
    before = (_counts(env, env.target), _counts(env, env.neighbour), _blobs(env))
    plan = _service(env).plan_removal(env.target)
    assert len(plan["plan_id"]) == 64
    assert plan["workspace_id"] == env.target and plan["project_id"] == PROJECT and plan["name"] == "target"
    assert plan["revisions"] == 3 and plan["files"] == 7  # rev0 none, rev1 three, rev2 four
    assert plan["pending_changes"] == 1
    references = {item["media_id"]: item["revisions"] for item in plan["media_references"]}
    assert references == {env.a: [1], env.b: [2], env.c: []}  # A only lives in an old revision
    assert plan["bytes"] >= 2 * SIZE  # media A and B, plus the unshared stored text
    assert (_counts(env, env.target), _counts(env, env.neighbour), _blobs(env)) == before
    assert _service(env).plan_removal(env.target)["plan_id"] == plan["plan_id"]


def test_remove_deletes_every_table_row_of_the_workspace_and_only_that_workspace(env):
    neighbour_before, blobs_before = _counts(env, env.neighbour), _blobs(env)
    assert all(value > 0 for key, value in _counts(env, env.target).items())
    plan = _service(env).plan_removal(env.target)
    result = _service(env).remove(env.target, plan["plan_id"])
    assert result["workspace_id"] == env.target and result["plan_id"] == plan["plan_id"]
    assert all(value == 0 for value in _counts(env, env.target).values())
    assert _counts(env, env.neighbour) == neighbour_before
    assert _blobs(env) == blobs_before - 2  # the two target-only text blobs went, the shared one stayed
    assert ProjectWorkspaces(env.store, TENANT, PROJECT, SUBJECT).get(env.neighbour)["revision"] == 1
    with pytest.raises(PlatformNotFoundError):
        ProjectWorkspaces(env.store, TENANT, PROJECT, SUBJECT).get(env.target)
    with env.store.connection() as db:  # media rows are never touched
        assert db.execute("SELECT COUNT(*) FROM platform_media WHERE deleted_at IS NULL").fetchone()[0] == 4


def test_media_becomes_deletable_and_purgeable_after_removal(env):
    media = MediaService(env.store, tenant_id=TENANT)
    for media_id in (env.a, env.b):
        with pytest.raises(PlatformConflictError):
            media.delete(media_id, confirm_media_id=media_id)
    _service(env).remove(env.target, _service(env).plan_removal(env.target)["plan_id"])
    for media_id in (env.a, env.b, env.c):
        assert media.delete(media_id, confirm_media_id=media_id)["deleted"] is True
    with pytest.raises(PlatformConflictError):  # still referenced by the neighbour workspace
        media.delete(env.n, confirm_media_id=env.n)
    listed = {item["media_id"] for item in media.plan_purge()["items"]}
    assert listed == {env.a, env.b, env.c}


def test_wrong_stale_plan_conflicts_and_scope_mismatches_are_not_found(env):
    service = _service(env)
    plan = service.plan_removal(env.target)
    before = _counts(env, env.target)
    with pytest.raises(PlatformConflictError):
        service.remove(env.target, "0" * 64)
    with pytest.raises(PlatformValidationError):
        service.remove(env.target, "not-a-digest")
    ProjectWorkspaces(env.store, TENANT, PROJECT, SUBJECT).prepare(
        env.target, 2, [{"path": "extra.txt", "before_sha256": None, "content": "x"}])  # a second pending change makes the plan stale
    with pytest.raises(PlatformConflictError):
        service.remove(env.target, plan["plan_id"])
    assert _counts(env, env.target)["workspaces"] == 1 and _counts(env, env.target)["revisions"] == before["revisions"]
    assert env.events == []
    with pytest.raises(PlatformNotFoundError):
        removal.WorkspaceRemoval(env.store, tenant_id="other-tenant").plan_removal(env.target)
    with pytest.raises(PlatformNotFoundError):
        removal.WorkspaceRemoval(env.store, tenant_id="other-tenant").remove(env.target, plan["plan_id"])
    with pytest.raises(PlatformNotFoundError):
        service.plan_removal(env.target, "other-project")
    with pytest.raises(PlatformNotFoundError):
        service.remove(env.target, plan["plan_id"], "other-project")
    with pytest.raises(PlatformNotFoundError):
        service.plan_removal("pws_" + "0" * 32)
    assert _counts(env, env.target)["workspaces"] == 1


def test_busy_database_is_a_conflict_and_deletes_nothing(env):
    plan = _service(env).plan_removal(env.target)
    holder = sqlite3.connect(env.tmp / "removal.sqlite", timeout=20, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # stands in for an apply in flight: it holds the write lock

    def fast_connect():
        db = sqlite3.connect(env.tmp / "removal.sqlite", timeout=0.05, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    try:
        with pytest.raises(PlatformConflictError):
            removal.WorkspaceRemoval(PlatformStore(fast_connect), tenant_id=TENANT).remove(env.target, plan["plan_id"])
    finally:
        holder.rollback()
        holder.close()
    assert _counts(env, env.target)["workspaces"] == 1


def _client(env, monkeypatch, role="admin", enforce_auth=False):
    monkeypatch.setattr(removal_router, "PlatformStore", lambda: env.store)
    app = FastAPI()
    app.include_router(removal_router.router)
    if enforce_auth:
        monkeypatch.setattr("app.security._auth_enforced", lambda: True)
    else:
        app.dependency_overrides[require_tenant_context] = lambda: {
            "tenant_id": TENANT, "user_id": 1, "role": role, "synthetic": False}
    return TestClient(app)


def test_routes_admin_plan_and_remove(env, monkeypatch):
    client = _client(env, monkeypatch)
    base = f"/api/projects/{PROJECT}/workspaces/{env.target}"
    plan = client.get(base + "/removal-plan")
    assert plan.status_code == 200, plan.text
    assert plan.json()["plan_id"] == _service(env).plan_removal(env.target)["plan_id"]
    assert client.post(base + "/remove", json={"plan_id": "1" * 64}).status_code == 409
    assert client.post(base + "/remove", json={"plan_id": "short"}).status_code == 422
    assert client.post(base + "/remove", json={"plan_id": plan.json()["plan_id"], "extra": 1}).status_code == 422
    assert client.get(f"/api/projects/other/workspaces/{env.target}/removal-plan").status_code == 404
    assert client.post(f"/api/projects/other/workspaces/{env.target}/remove", json={"plan_id": plan.json()["plan_id"]}).status_code == 404
    assert _counts(env, env.target)["workspaces"] == 1
    done = client.post(base + "/remove", json={"plan_id": plan.json()["plan_id"]})
    assert done.status_code == 200, done.text
    assert done.json()["workspace_id"] == env.target
    assert _counts(env, env.target)["workspaces"] == 0
    assert client.get(base + "/removal-plan").status_code == 404


def test_routes_reject_non_admin_and_unauthenticated(env, monkeypatch):
    base = f"/api/projects/{PROJECT}/workspaces/{env.target}"
    body = {"plan_id": "0" * 64}
    for role in ("viewer", "editor"):
        client = _client(env, monkeypatch, role=role)
        assert client.get(base + "/removal-plan").status_code == 403
        assert client.post(base + "/remove", json=body).status_code == 403
    anonymous = _client(env, monkeypatch, enforce_auth=True)
    assert anonymous.get(base + "/removal-plan").status_code == 401
    assert anonymous.post(base + "/remove", json=body).status_code == 401
    assert _counts(env, env.target)["workspaces"] == 1


def test_log_event_carries_ids_and_counts_only(env):
    plan = _service(env).plan_removal(env.target)
    _service(env).remove(env.target, plan["plan_id"])
    assert len(env.events) == 1
    event = env.events[0]
    assert event["category"] == "workspace" and event["source"] == "workspace.remove" and event["tenant_id"] == TENANT
    details = event["details"]
    assert details["workspace_id"] == env.target and details["project_id"] == PROJECT and details["plan_id"] == plan["plan_id"]
    assert details["removed"]["revisions"] == 3 and details["removed"]["workspaces"] == 1
    assert details["media_references"] == 3
    text = json.dumps(event)
    for secret in ("same bytes in two workspaces", "only in the target workspace", "shared.txt", "big.bin", "target", "stored_as", str(env.tmp)):
        assert secret not in text.replace(env.target, "")
