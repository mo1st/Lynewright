from __future__ import annotations

import base64
import hashlib
import io
import json
import zipfile
from dataclasses import replace

import pytest

from app.services.core_tools import CoreToolRuntime
from app.services.managed_uploads import ManagedUploads
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformValidationError
from app.services.project_workspaces import ProjectWorkspaces
from app.services.workspace_exports import create_workspace_media, register_workspace_export
from app.tests.test_project_workspaces import workspace, _apply


def _create_revision(service, wid):
    change = service.prepare(wid, 0, [{"path": "manifest.json", "before_sha256": None, "content": "scene file"}, {"path": "nested/scene.txt", "before_sha256": None, "content": "edited scene"}])
    return _apply(service, wid, change)["revision"]


def test_pinned_export_manifest_download_and_idempotent_reconnect(workspace, monkeypatch):
    from app.services.media_tools import register_media_tools
    from app.services.media_links import MediaLinksService
    from app.tests.test_media_links import _client, _path
    import app.services.media_tools as media_tools
    import app.services.workspace_exports as exports
    service, _ = workspace
    subject = "client\x1f"
    service = ProjectWorkspaces(service.store, "tenant", "project", subject)
    wid = service.create("export")['workspace_id']
    revision = _create_revision(service, wid)
    monkeypatch.setattr(media_tools, "_project", lambda actor, requested: ("tenant", requested or "project"))
    monkeypatch.setattr(exports, "_project", lambda actor, requested: ("tenant", requested or "project"))
    monkeypatch.setattr(MediaLinksService, "_trace", lambda *a, **k: None)
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **kwargs: None)
    runtime = CoreToolRuntime(store=service.store)
    register_media_tools(runtime)
    register_workspace_export(runtime)
    actor = CapabilityActor("client", "Client", "mcp", "custom", frozenset({"storage:read", "media:create", "media:read"}), tenant_id="tenant", project_ids=("project",))
    args = {"workspace_id": wid, "revision": revision, "idempotency_key": "export-key-1"}
    exported = runtime.invoke("media.create", actor, args)
    assert exported["media_id"].startswith("med_")
    assert exported["delivery_state"] == "persisted"
    offered = runtime.invoke("media.download", actor, {"upload_id": exported["upload_id"]})
    with _client(monkeypatch, service.store) as http:
        response = http.get(_path(offered["url"]))
        assert response.status_code == 200
        archive_bytes = response.content
    assert hashlib.sha256(archive_bytes).hexdigest() == exported["sha256"]
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        assert set(archive.namelist()) == {"manifest.json", "files/manifest.json", "files/nested/scene.txt"}
        import stat
        assert all(stat.S_ISREG(info.external_attr >> 16) for info in archive.infolist())
        manifest_bytes = archive.read("manifest.json")
        manifest = json.loads(manifest_bytes)
        assert manifest == exported["manifest"]
        assert hashlib.sha256(manifest_bytes).hexdigest() == exported["manifest_sha256"]
        for entry in manifest["files"]:
            body = archive.read("files/" + entry["path"])
            assert hashlib.sha256(body).hexdigest() == entry["sha256"] and len(body) == entry["size"]
    assert "url" not in str(exported["manifest"]).lower()
    old = service.read(wid, revision, "nested/scene.txt")
    change = service.prepare(wid, revision, [{"path": "nested/scene.txt", "before_sha256": old["sha256"], "content": "new head"}])
    _apply(service, wid, change, "next-revision")
    restarted = CoreToolRuntime(store=service.store)
    register_workspace_export(restarted)
    assert restarted.invoke("media.create", actor, args)["media_id"] == exported["media_id"]
    with pytest.raises(PlatformConflictError):
        restarted.invoke("media.create", actor, {**args, "revision": 2})
    with pytest.raises(PlatformOperationError):
        runtime.invoke("media.create", replace(actor, granted_capabilities=frozenset({"media:create"})), args)
    with pytest.raises(PlatformNotFoundError):
        runtime.invoke("media.create", replace(actor, client_id="foreign"), args)


def test_unknown_mode_and_corrupt_or_oversized_revision_do_not_create_media(workspace, monkeypatch):
    import app.services.workspace_exports as exports
    service, wid = workspace
    revision = _create_revision(service, wid)
    with pytest.raises(PlatformValidationError, match="Unsupported"):
        create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "render-key-1", "render")
    with pytest.raises(PlatformNotFoundError):
        create_workspace_media(service.store, "tenant", "other", "client", wid, revision, "wrong-project")
    monkeypatch.setattr(exports, "MAX_EXPORT_BYTES", 20)
    with pytest.raises(PlatformValidationError, match="exceeds"):
        create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "big-export-1")
    with service.store.connection() as db, db:
        db.execute("UPDATE project_workspace_blobs SET body=? WHERE sha256=(SELECT sha256 FROM project_workspace_files WHERE workspace_id=? AND revision=? AND path='manifest.json')", (b"corrupt", wid, revision))
    with pytest.raises(PlatformConflictError, match="integrity"):
        create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "bad-export-1")
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0


def test_export_retries_interrupted_ingestion_without_duplicate_artifacts(workspace, monkeypatch):
    service, wid = workspace
    revision = _create_revision(service, wid)
    original = ManagedUploads.append
    calls = [0]
    def interrupted(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        calls[0] += 1
        if calls[0] == 1:
            raise ConnectionError("simulated lost response")
        return result
    monkeypatch.setattr(ManagedUploads, "append", interrupted)
    with pytest.raises(ConnectionError):
        create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "retry-export")
    result = create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "retry-export")
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media WHERE id=?", (result["media_id"],)).fetchone()[0] == 1
        row = db.execute("SELECT metadata_json FROM platform_media WHERE id=?", (result["media_id"],)).fetchone()
    source = json.loads(row["metadata_json"])["provenance"]
    assert source["kind"] == "workspace_export" and source["revision"] == revision
    assert source["manifest_sha256"] == result["manifest_sha256"]


def test_mcp_fixture_png_scene_edit_export_reconnect(workspace, monkeypatch):
    import struct
    import zlib
    from starlette.testclient import TestClient
    from app.mcp_server import create_mcp_server
    from app.services.media_links import MediaLinksService
    from app.tests.test_media_links import _Limiter, _client, _path
    from app.tests.test_mcp_oauth_transport import _tool_result
    import app.services.media_tools as media_tools
    import app.services.workspace_tools as workspace_tools
    import app.services.workspace_exports as exports
    service, _ = workspace
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")
    monkeypatch.setenv("LYNEWRIGHT_MCP_PLUGINS", "")
    monkeypatch.setattr("app.services.rate_limiter.get_rate_limiter", lambda: _Limiter())
    monkeypatch.setattr(MediaLinksService, "_trace", lambda *a, **k: None)
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **kwargs: None)
    scope = lambda actor, requested: (actor.tenant_id, requested or actor.project_ids[0])
    monkeypatch.setattr(media_tools, "_project", scope)
    monkeypatch.setattr(workspace_tools, "_project", scope)
    monkeypatch.setattr(exports, "_project", scope)
    mcp, registry = create_mcp_server(service.store)
    client = registry.clients.create_client(
        {"name": "Full file fixture", "permission_mode": "custom", "granted_capabilities": ["storage:read", "storage:write", "media:create", "media:read"]},
        actor=CapabilityActor.platform_manager(), tenant_id="tenant", project_ids=["project"],
    )
    headers = {"Authorization": "Bearer " + client["access_token"], "Accept": "application/json, text/event-stream"}
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}}
    def png_chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    png = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + png_chunk(b"IEND", b"")
    scene = b'{"title":"before"}'
    def call(http, name, arguments):
        response = http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        assert response.status_code == 200
        result = _tool_result(response)
        assert result, response.text
        return result
    def upload(http, name, content_type, body, key):
        digest = hashlib.sha256(body).hexdigest()
        session = call(http, "media.upload_begin", {"name": name, "size": len(body), "sha256": digest, "content_type": content_type, "idempotency_key": key})
        call(http, "media.upload_append", {"upload_id": session["id"], "offset": 0, "content_base64": base64.b64encode(body).decode()})
        return call(http, "media.upload_finalize", {"upload_id": session["id"], "sha256": digest})["media_id"]
    with TestClient(mcp.streamable_http_app(), base_url="http://127.0.0.1:8000") as http:
        response = http.post("/mcp", headers=headers, json=initialize)
        headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        image_id = upload(http, "image.png", "image/png", png, "wire-png-01")
        scene_id = upload(http, "scene.json", "application/json", scene, "wire-scene-01")
        wid = call(http, "workspace.create", {"name": "MCP asset"})["workspace_id"]
        prepared = call(http, "workspace.prepare", {"workspace_id": wid, "base_revision": 0, "changes": [{"path": "image.png", "before_sha256": None, "media_id": image_id}, {"path": "scene.json", "before_sha256": None, "media_id": scene_id}]})
        call(http, "workspace.apply", {"workspace_id": wid, "change_id": prepared["change_id"], "change_hash": prepared["change_hash"], "expected_revision": 0, "idempotency_key": "wire-import-01"})
        old = call(http, "workspace.read", {"workspace_id": wid, "revision": 1, "path": "scene.json"})
        edited = b'{"title":"after"}'
        prepared = call(http, "workspace.prepare", {"workspace_id": wid, "base_revision": 1, "changes": [{"path": "scene.json", "before_sha256": old["sha256"], "content": edited.decode()}]})
        call(http, "workspace.apply", {"workspace_id": wid, "change_id": prepared["change_id"], "change_hash": prepared["change_hash"], "expected_revision": 1, "idempotency_key": "wire-edit-01"})
        assert call(http, "workspace.read", {"workspace_id": wid, "revision": 2, "path": "scene.json"})["content"] == edited.decode()
        result = call(http, "media.create", {"workspace_id": wid, "revision": 2, "idempotency_key": "wire-export-01"})
        headers.pop("Mcp-Session-Id")
        response = http.post("/mcp", headers=headers, json=initialize)
        headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        offered = call(http, "media.download", {"upload_id": result["upload_id"]})
    with _client(monkeypatch, service.store) as http:
        payload = http.get(_path(offered["url"])).content
    assert hashlib.sha256(payload).hexdigest() == result["sha256"]
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert archive.read("files/image.png") == png
        assert archive.read("files/scene.json") == edited
        assert json.loads(archive.read("manifest.json")) == result["manifest"]


def test_internal_export_limit_is_distinct_from_external_upload(workspace, monkeypatch):
    import app.services.managed_uploads as uploads_module
    service, wid = workspace
    monkeypatch.setattr(uploads_module, "MAX_UPLOAD_BYTES", 2)
    monkeypatch.setattr(uploads_module, "MAX_EXPORT_BYTES", 32)
    upload = ManagedUploads(service.store, "tenant", "project", "client")
    body = b"\x00\xff\x01"
    digest = hashlib.sha256(body).hexdigest()
    with pytest.raises(PlatformValidationError, match="size"):
        upload.begin(name="external.bin", size=len(body), sha256=digest, content_type="application/octet-stream", idempotency_key="external-key")
    source = {"kind": "workspace_export", "workspace_id": wid, "revision": 0, "manifest_sha256": "0" * 64}
    result = upload.ingest(name="export.zip", body=body, content_type="application/octet-stream", idempotency_key="internal-key", provenance=source)
    assert result["state"] == "completed" and result["source"] == source


def test_export_rejects_tampered_paths_before_artifact_creation(workspace):
    service, wid = workspace
    revision = _create_revision(service, wid)
    with service.store.connection() as db, db:
        db.execute("UPDATE project_workspace_files SET path='../escape' WHERE workspace_id=? AND revision=? AND path='manifest.json'", (wid, revision))
    with pytest.raises(PlatformValidationError):
        create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "unsafe-export")
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0


def test_export_uses_internal_bound_when_external_upload_bound_is_lower(workspace, monkeypatch):
    import app.services.managed_uploads as uploads_module
    import app.services.workspace_exports as exports
    service, wid = workspace
    revision = _create_revision(service, wid)
    monkeypatch.setattr(uploads_module, "MAX_UPLOAD_BYTES", 2)
    monkeypatch.setattr(uploads_module, "MAX_EXPORT_BYTES", 5000)
    monkeypatch.setattr(exports, "MAX_EXPORT_BYTES", 5000)
    result = create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "internal-export")
    assert 2 < result["size"] <= 5000


def test_concurrent_identical_exports_share_one_artifact(workspace, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    service, wid = workspace
    revision = _create_revision(service, wid)
    original = ManagedUploads.begin
    barrier = threading.Barrier(2)
    calls = [0]
    lock = threading.Lock()
    def synchronized(self, **kwargs):
        result = original(self, **kwargs)
        with lock:
            calls[0] += 1
            first = calls[0] <= 2
        if first:
            barrier.wait(timeout=10)
        return result
    monkeypatch.setattr(ManagedUploads, "begin", synchronized)
    def export(_):
        return create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "concurrent-export")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(export, range(2)))
    assert results[0]["media_id"] == results[1]["media_id"]
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 1


def test_legacy_upload_session_migrates_and_remains_resumable(tmp_path, monkeypatch):
    import sqlite3
    import time
    from app.services.platform_services import PlatformStore
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    database = tmp_path / "legacy.sqlite"
    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db
    store = PlatformStore(connect)
    upload_id = "upl_" + "1" * 32
    body = b"legacy"
    digest = hashlib.sha256(body).hexdigest()
    with store.connection() as db, db:
        db.execute("""CREATE TABLE managed_upload_sessions (
          id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
          subject TEXT NOT NULL, idempotency_key TEXT NOT NULL, name TEXT NOT NULL,
          size INTEGER NOT NULL, sha256 TEXT NOT NULL, content_type TEXT NOT NULL,
          state TEXT NOT NULL, received INTEGER NOT NULL DEFAULT 0, reservation_active INTEGER NOT NULL DEFAULT 1,
          media_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL,
          UNIQUE(tenant_id,project_id,subject,idempotency_key))""")
        db.execute("INSERT INTO managed_upload_sessions(id,tenant_id,project_id,subject,idempotency_key,name,size,sha256,content_type,state,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,'prepared',?,?)",
                   (upload_id, "tenant", "project", "client", "legacy-key", "legacy.txt", len(body), digest, "text/plain", time.time(), time.time()+3600))
    stage = tmp_path / "media" / ".mcp-uploads"
    stage.mkdir(parents=True)
    (stage / (upload_id + ".part")).write_bytes(b"")
    upload = ManagedUploads(store, "tenant", "project", "client")
    same = upload.begin(name="legacy.txt", size=len(body), sha256=digest, content_type="text/plain", idempotency_key="legacy-key")
    assert same["id"] == upload_id
    upload.append(upload_id, 0, base64.b64encode(body).decode())
    result = upload.finalize(upload_id, digest)
    assert result["provenance"] == "mcp_upload" and result["media_id"].startswith("med_")


def test_oversized_corrupt_revision_is_rejected_before_export(workspace, monkeypatch):
    import app.services.project_workspaces as workspaces
    service, wid = workspace
    revision = _create_revision(service, wid)
    monkeypatch.setattr(workspaces, "MAX_REVISION_BYTES", 4)
    with pytest.raises(PlatformConflictError, match="safe storage limits"):
        service.read(wid, revision, "manifest.json")
    with pytest.raises(PlatformConflictError, match="safe storage limits"):
        service.search(wid, revision, "scene")
    with pytest.raises(PlatformConflictError, match="safe storage limits"):
        service.prepare(wid, revision, [{"path": "manifest.json", "before_sha256": hashlib.sha256(b"scene file").hexdigest(), "content": "x"}])
    with pytest.raises(PlatformConflictError, match="safe storage limits"):
        create_workspace_media(service.store, "tenant", "project", "client", wid, revision, "unsafe-size")
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0


def test_export_lists_references_without_adding_them_to_the_zip(workspace, monkeypatch):
    from app.tests.test_project_workspaces import _https_media
    import app.services.workspace_exports as exports
    service, wid = workspace
    media_id, digest, _ = _https_media(service)
    change = service.prepare(wid, 0, [
        {"path": "large.mp4", "before_sha256": None, "media_id": media_id},
        {"path": "notes.txt", "before_sha256": None, "content": "inline note"},
    ], media_read=True)
    service.apply(wid, change["change_id"], change["change_hash"], 0, "export-reference-01", media_read=True)
    monkeypatch.setattr(exports, "MAX_EXPORT_BYTES", 5_000)
    result = create_workspace_media(service.store, "tenant", "project", "client", wid, 1, "export-reference-02")
    reference = next(item for item in result["manifest"]["files"] if item["path"] == "large.mp4")
    assert reference == {"path": "large.mp4", "media_id": media_id, "sha256": digest, "size": 8_000_001, "content_type": "video/mp4", "kind": "reference"}
    path = ManagedUploads(service.store, "tenant", "project", "client")._final(result["upload_id"])
    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {"manifest.json", "files/notes.txt"}
        assert archive.read("files/notes.txt") == b"inline note"
