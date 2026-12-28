from pathlib import Path
from unittest.mock import patch

from app.services.managed_uploads import fsync_directory


def test_fsync_directory_windows_and_posix():
    with patch("app.services.managed_uploads.os.name", "nt"), patch("app.services.managed_uploads.os.open") as opened:
        fsync_directory(Path("."))
        opened.assert_not_called()
    with patch("app.services.managed_uploads.os.name", "posix"), patch("app.services.managed_uploads.os.open", return_value=99) as opened, patch("app.services.managed_uploads.os.fsync") as sync, patch("app.services.managed_uploads.os.close") as close:
        fsync_directory(Path("."))
        opened.assert_called_once()
        sync.assert_called_once_with(99)
        close.assert_called_once_with(99)

import base64
import hashlib
import sqlite3
import pytest

from app.services.managed_uploads import ManagedUploads
from app.services.platform_services import PlatformStore, PlatformValidationError, PlatformConflictError, PlatformNotFoundError


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    database = tmp_path / "upload.sqlite"
    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db
    store = PlatformStore(connect)
    return ManagedUploads(store, "tenant", "project", "client")


def _begin(service, body=b"sample text", key="request-01", content_type="text/plain", declared=None):
    return service.begin(name="scene.txt", size=len(body), sha256=declared or hashlib.sha256(body).hexdigest(), content_type=content_type, idempotency_key=key)


def test_upload_idempotency_scope_and_finalize(uploads):
    body = b"hello world"
    session = _begin(uploads, body)
    assert _begin(uploads, body)["id"] == session["id"]
    chunk = base64.b64encode(body).decode()
    assert uploads.append(session["id"], 0, chunk)["received"] == len(body)
    assert uploads.append(session["id"], 0, chunk)["received"] == len(body)
    with pytest.raises(PlatformConflictError):
        uploads.append(session["id"], 0, base64.b64encode(b"other").decode())
    result = uploads.finalize(session["id"], session["sha256"])
    assert result["media_id"].startswith("med_")
    assert uploads.finalize(session["id"], session["sha256"])["media_id"] == result["media_id"]
    assert uploads._final(session["id"]).read_bytes() == body
    other = ManagedUploads(uploads.store, "tenant", "project", "other")
    with pytest.raises(PlatformNotFoundError):
        other.finalize(session["id"], session["sha256"])
    with pytest.raises(PlatformConflictError):
        uploads.cancel(session["id"])


def test_upload_refuses_size_hash_type_and_cancelled(uploads):
    body = b"data"
    session = _begin(uploads, body, declared="0" * 64)
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    with pytest.raises(PlatformValidationError, match="SHA-256"):
        uploads.finalize(session["id"], session["sha256"])
    assert not uploads._final(session["id"]).exists()
    session = _begin(uploads, body, key="request-02", content_type="image/png")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    with pytest.raises(PlatformValidationError, match="content type"):
        uploads.finalize(session["id"], session["sha256"])
    session = _begin(uploads, body, key="request-03")
    uploads.cancel(session["id"])
    with pytest.raises(PlatformConflictError):
        uploads.finalize(session["id"], session["sha256"])


def test_recovery_after_staging_rename_commit_and_corruption(uploads, monkeypatch):
    import app.services.managed_uploads as module
    body = b"file contents"
    first = _begin(uploads, body, key="crash-stage")
    uploads.append(first["id"], 0, base64.b64encode(body).decode())
    with uploads._stage(first["id"]).open("ab") as f:
        f.write(b"uncommitted")
    ManagedUploads.recover(uploads.store, grace_seconds=0)
    result = uploads.finalize(first["id"], first["sha256"])
    ManagedUploads.recover(uploads.store, grace_seconds=0)
    assert uploads.finalize(first["id"], first["sha256"])["media_id"] == result["media_id"]

    second = _begin(uploads, body, key="crash-rename")
    uploads.append(second["id"], 0, base64.b64encode(body).decode())
    original = module.fsync_directory
    def crash(path):
        if path == uploads.root:
            raise OSError("simulated crash after rename")
        original(path)
    monkeypatch.setattr(module, "fsync_directory", crash)
    with pytest.raises(OSError):
        uploads.finalize(second["id"], second["sha256"])
    monkeypatch.setattr(module, "fsync_directory", original)
    assert uploads._final(second["id"]).exists()
    import os
    os.utime(uploads._final(second["id"]), (1, 1))
    recovered = ManagedUploads.recover(uploads.store, grace_seconds=0)
    assert recovered["failed"] == 0
    assert uploads._final(second["id"]).exists()
    assert uploads.finalize(second["id"], second["sha256"])["state"] == "completed"

    uploads._final(first["id"]).write_bytes(b"corrupt")
    assert ManagedUploads.recover(uploads.store, grace_seconds=0)["failed"] == 1
    with uploads.store.connection() as db:
        assert db.execute("SELECT deleted_at FROM platform_media WHERE id=?", (result["media_id"],)).fetchone()[0]
    ManagedUploads.recover(uploads.store, grace_seconds=0)
    assert uploads._final(first["id"]).exists()


def test_concurrent_quota_and_cancel_finalize(uploads, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import app.services.managed_uploads as module
    monkeypatch.setattr(module, "PROJECT_QUOTA_BYTES", 7)
    barrier = threading.Barrier(2)
    def reserve(key):
        barrier.wait()
        try:
            return _begin(uploads, b"four", key=key)
        except PlatformConflictError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, ["quota-key-1", "quota-key-2"]))
    selected = [r for r in results if r]
    assert len(selected) == 1
    upload_id = selected[0]["id"]
    uploads.append(upload_id, 0, base64.b64encode(b"four").decode())
    barrier = threading.Barrier(2)
    def race(op):
        barrier.wait()
        try:
            return (uploads.finalize(upload_id, selected[0]["sha256"]) if op == "finalize" else uploads.cancel(upload_id))["state"]
        except PlatformConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(race, ["cancel", "finalize"]))
    assert sorted(states) in (["cancelled", "conflict"], ["completed", "conflict"])


def test_png_detection_rejects_corruption_and_foreign_project(uploads):
    import struct
    import zlib
    def png_chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    png = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
           + png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + png_chunk(b"IEND", b""))
    session = _begin(uploads, png, key="png-test-1", content_type="image/png")
    uploads.append(session["id"], 0, base64.b64encode(png).decode())
    assert uploads.finalize(session["id"], session["sha256"])["state"] == "completed"
    broken = png[:-1] + bytes([png[-1] ^ 1])
    session = _begin(uploads, broken, key="png-test-2", content_type="image/png")
    uploads.append(session["id"], 0, base64.b64encode(broken).decode())
    with pytest.raises(PlatformValidationError, match="content type"):
        uploads.finalize(session["id"], session["sha256"])
    foreign = ManagedUploads(uploads.store, "tenant", "other-project", "client")
    with pytest.raises(PlatformNotFoundError):
        foreign.cancel(session["id"])


def test_mcp_tools_scope_permissions_and_status(uploads, monkeypatch):
    from dataclasses import replace
    from app.services.core_tools import CoreToolRuntime
    from app.services.media_tools import register_media_tools
    from app.services.platform_capabilities import CapabilityActor
    from app.services.platform_services import PlatformOperationError
    from app.services.media_links import MediaLinksService
    import app.services.media_tools as media_tools
    monkeypatch.setattr(media_tools, "_project", lambda actor, requested: ("tenant", requested or "project") if (requested or "project") in actor.project_ids else (_ for _ in ()).throw(PlatformNotFoundError("Project not found")))
    monkeypatch.setattr(MediaLinksService, "_trace", lambda *a, **k: None)
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **kwargs: None)
    runtime = CoreToolRuntime(store=uploads.store)
    register_media_tools(runtime)
    actor = CapabilityActor("client", "Client", "mcp", "custom", frozenset({"media:create", "media:read"}), tenant_id="tenant", project_ids=("project",))
    data = b"hello upload"
    request = {"name": "scene.txt", "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "content_type": "text/plain", "idempotency_key": "test-request"}
    session = runtime.invoke("media.upload_begin", actor, request)
    runtime.invoke("media.upload_append", actor, {"upload_id": session["id"], "offset": 0, "content_base64": base64.b64encode(data).decode()})
    artifact = runtime.invoke("media.upload_finalize", actor, {"upload_id": session["id"], "sha256": session["sha256"]})
    offered = runtime.invoke("media.download", actor, {"upload_id": session["id"]})
    assert offered["media_id"] == artifact["media_id"]
    status = runtime.invoke("media.transfer_status", actor, {"upload_id": session["id"]})
    assert status["delivery_state"] == "access_offered"
    assert status["delivery_events"][0]["state"] == "access_offered"
    assert offered["url"] not in str(status)
    from app.tests.test_media_links import _client, _path
    with _client(monkeypatch, uploads.store) as http:
        assert http.get(_path(offered["url"])).content == data
        from urllib.parse import urlsplit
        token = urlsplit(offered["url"]).path.rsplit("/", 1)[-1]
        with uploads.store.connection() as db, db:
            db.execute("UPDATE platform_media_links SET expires_at=0 WHERE token_hash=?", (MediaLinksService.token_hash(token),))
        assert http.get(_path(offered["url"])).status_code == 404
        with uploads.store.connection() as db:
            link_id = db.execute("SELECT id FROM platform_media_links WHERE token_hash=?", (MediaLinksService.token_hash(token),)).fetchone()[0]
        MediaLinksService(uploads.store, tenant_id="tenant").record_delivery(link_id, "project", artifact["media_id"], "transfer_started")
        restarted = CoreToolRuntime(store=uploads.store)
        register_media_tools(restarted)
        unknown = restarted.invoke("media.transfer_status", actor, {"upload_id": session["id"]})
        assert unknown["delivery_state"] == "transfer_in_progress_or_unknown"
        reissued = restarted.invoke("media.download", actor, {"upload_id": session["id"]})
        assert http.get(_path(reissued["url"])).content == data
    status = restarted.invoke("media.transfer_status", actor, {"upload_id": session["id"]})
    assert any(event["state"] == "transfer_completed" for event in status["delivery_events"])
    assert token not in str(status)
    for target in (replace(actor, client_id="foreign"), replace(actor, project_ids=("other",))):
        with pytest.raises(PlatformNotFoundError):
            runtime.invoke("media.transfer_status", target, {"upload_id": session["id"]})
    with pytest.raises(PlatformOperationError):
        runtime.invoke("media.download", replace(actor, granted_capabilities=frozenset({"media:create"})), {"upload_id": session["id"]})
    # Status trusts the stored digest (no per-poll hashing): same-size tampering is caught when bytes are served,
    # while a size change is visible to status immediately.
    uploads._final(session["id"]).write_bytes(b"X" * len(data))
    assert runtime.invoke("media.transfer_status", actor, {"upload_id": session["id"]})["delivery_state"] != "unavailable"
    uploads._final(session["id"]).write_bytes(b"X" * (len(data) + 1))
    assert runtime.invoke("media.transfer_status", actor, {"upload_id": session["id"]})["delivery_state"] == "unavailable"
    with pytest.raises(PlatformNotFoundError):
        runtime.invoke("media.download", actor, {"upload_id": session["id"]})


def test_mcp_media_wire_schemas():
    from app.mcp_server import create_mcp_server
    server, _ = create_mcp_server()
    tools = {tool.name: tool for tool in server._tool_manager.list_tools()}
    assert "content_base64" in tools["media.upload_append"].parameters["properties"]
    assert "arguments" not in tools["media.upload_append"].parameters["properties"]
    assert set(tools["media.upload_finalize"].parameters["required"]) == {"upload_id", "sha256"}


def test_crash_during_staging_and_after_commit(uploads, monkeypatch):
    import app.services.managed_uploads as module
    body = b"recoverable bytes"
    session = _begin(uploads, body, key="crash-stage-write")
    original = module.os.fsync
    def crash(_fd):
        raise OSError("simulated staging crash")
    monkeypatch.setattr(module.os, "fsync", crash)
    with pytest.raises(OSError):
        uploads.append(session["id"], 0, base64.b64encode(body).decode())
    monkeypatch.setattr(module.os, "fsync", original)
    ManagedUploads.recover(uploads.store, grace_seconds=0)
    assert uploads._stage(session["id"]).read_bytes() == b""
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    def commit_then_disconnect():
        result = uploads.finalize(session["id"], session["sha256"])
        assert result["state"] == "completed"
        raise ConnectionError("simulated lost response")
    with pytest.raises(ConnectionError):
        commit_then_disconnect()
    ManagedUploads.recover(uploads.store, grace_seconds=0)
    result = uploads.finalize(session["id"], session["sha256"])
    assert result["state"] == "completed"
    with pytest.raises(PlatformConflictError, match="digest"):
        uploads.finalize(session["id"], "0" * 64)


def test_mcp_transport_upload_and_reconnect(uploads, monkeypatch):
    from starlette.testclient import TestClient
    from app.mcp_server import create_mcp_server
    from app.services.platform_capabilities import CapabilityActor
    from app.tests.test_mcp_oauth_transport import _tool_result
    from app.tests.test_media_links import _Limiter
    import app.services.media_tools as media_tools
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")
    monkeypatch.setenv("LYNEWRIGHT_MCP_PLUGINS", "")
    monkeypatch.setattr("app.services.rate_limiter.get_rate_limiter", lambda: _Limiter())
    monkeypatch.setattr(media_tools, "_project", lambda actor, requested: (actor.tenant_id, requested or actor.project_ids[0]))
    mcp, registry = create_mcp_server(uploads.store)
    client = registry.clients.create_client(
        {"name": "Transfer test", "permission_mode": "custom", "granted_capabilities": ["media:create", "media:read"]},
        actor=CapabilityActor.platform_manager(), tenant_id="tenant", project_ids=["project"],
    )
    headers = {"Authorization": "Bearer " + client["access_token"], "Accept": "application/json, text/event-stream"}
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}}
    payload = b"MCP upload"
    digest = hashlib.sha256(payload).hexdigest()
    def call(http, name, arguments):
        response = http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        assert response.status_code == 200
        return _tool_result(response)
    with TestClient(mcp.streamable_http_app(), base_url="http://127.0.0.1:8000") as http:
        response = http.post("/mcp", headers=headers, json=initialize)
        headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        session = call(http, "media.upload_begin", {"name": "scene.txt", "size": len(payload), "sha256": digest, "content_type": "text/plain", "idempotency_key": "wire-test-01"})
        assert session["state"] == "prepared"
        call(http, "media.upload_append", {"upload_id": session["id"], "offset": 0, "content_base64": base64.b64encode(payload).decode()})
        result = call(http, "media.upload_finalize", {"upload_id": session["id"], "sha256": digest})
        assert result["media_id"].startswith("med_")
        headers.pop("Mcp-Session-Id")
        response = http.post("/mcp", headers=headers, json=initialize)
        headers["Mcp-Session-Id"] = response.headers["mcp-session-id"]
        resumed = call(http, "media.transfer_status", {"upload_id": session["id"]})
        assert resumed["media_id"] == result["media_id"]


def test_orphan_bytes_hold_quota_until_recovery_removes_them(uploads, monkeypatch):
    import app.services.managed_uploads as module
    monkeypatch.setattr(module, "PROJECT_QUOTA_BYTES", 4)
    first = _begin(uploads, b"four", key="orphan-key-1")
    uploads.append(first["id"], 0, base64.b64encode(b"four").decode())
    original = module.fsync_directory
    def crash(path):
        if path == uploads.root:
            raise OSError("crash after rename")
        original(path)
    monkeypatch.setattr(module, "fsync_directory", crash)
    with pytest.raises(OSError):
        uploads.finalize(first["id"], first["sha256"])
    monkeypatch.setattr(module, "fsync_directory", original)
    ManagedUploads.recover(uploads.store, grace_seconds=3600)
    with pytest.raises(PlatformConflictError, match="quota"):
        _begin(uploads, b"more", key="orphan-key-2")
    import os
    os.utime(uploads._final(first["id"]), (1, 1))
    with uploads.store.connection() as db, db:
        db.execute("UPDATE managed_upload_sessions SET expires_at=0 WHERE id=?", (first["id"],))
    ManagedUploads.recover(uploads.store, grace_seconds=0)
    assert _begin(uploads, b"more", key="orphan-key-2")["state"] == "prepared"


def test_wrong_size_offset_and_changed_intent_are_refused(uploads):
    session = _begin(uploads, b"length", key="size-test-1")
    with pytest.raises(PlatformConflictError):
        uploads.append(session["id"], 1, base64.b64encode(b"x").decode())
    with pytest.raises(PlatformConflictError):
        uploads.append(session["id"], 0, base64.b64encode(b"overlong").decode())
    with pytest.raises(PlatformValidationError):
        uploads.finalize(session["id"], session["sha256"])
    with pytest.raises(PlatformConflictError):
        _begin(uploads, b"changed", key="size-test-1")


def test_deleted_media_is_not_reported_as_available(uploads):
    from app.services.platform_services import MediaService
    body = b"deletable"
    session = _begin(uploads, body, key="delete-test")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    result = uploads.finalize(session["id"], session["sha256"])
    MediaService(uploads.store, tenant_id="tenant").delete(result["media_id"], confirm_media_id=result["media_id"])
    with pytest.raises(PlatformNotFoundError):
        uploads.finalize(session["id"], session["sha256"])


def test_concurrent_overlapping_chunks_and_invalid_names(uploads):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    for name in ("../escape", "bad\x01name", "line\r\nname", "spoof\u202ename"):
        with pytest.raises(PlatformValidationError):
            uploads.begin(name=name, size=1, sha256=hashlib.sha256(b"x").hexdigest(), content_type="text/plain", idempotency_key="invalid-name")
    session = _begin(uploads, b"aaaa", key="chunks-race")
    barrier = threading.Barrier(2)
    def append(chunk):
        barrier.wait()
        try:
            return uploads.append(session["id"], 0, base64.b64encode(chunk).decode())["received"]
        except PlatformConflictError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(append, [b"aaaa", b"bbbb"]))
    assert sorted([result is None for result in results]) == [False, True]
    assert uploads._stage(session["id"]).stat().st_size == 4


def test_upload_transactions_request_full_sqlite_synchronization(tmp_path, monkeypatch):
    from app.services.managed_uploads import _begin_durable
    db = sqlite3.connect(tmp_path / "sync.sqlite")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    _begin_durable(db)
    assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
    db.rollback()
    db.close()


def test_empty_uploads_cannot_exhaust_unbounded_sessions(uploads, monkeypatch):
    import app.services.managed_uploads as module
    monkeypatch.setattr(module, "MAX_ACTIVE_PROJECT_UPLOADS", 1)
    first = _begin(uploads, b"", key="empty-first")
    with pytest.raises(PlatformConflictError, match="active uploads"):
        _begin(uploads, b"", key="empty-second")
    uploads.cancel(first["id"])
    assert _begin(uploads, b"", key="empty-second")["state"] == "prepared"


def test_periodic_worker_invokes_upload_recovery_and_event_retention(monkeypatch):
    from app.workers.runtime_job_worker import _sweep_stale_review_deliveries_safely
    from app.services.media_links import MediaLinksService
    monkeypatch.setattr("app.services.image_review_channel.recover_stale_deliveries", lambda: [])
    monkeypatch.setattr("app.services.choice_channel.recover_stale_deliveries", lambda: [])
    monkeypatch.setattr(MediaLinksService, "sweep_expired_all", lambda self: 0)
    monkeypatch.setattr(MediaLinksService, "sweep_delivery_events", lambda self: 3)
    recovery_options = []
    monkeypatch.setattr(
        ManagedUploads, "recover",
        classmethod(lambda cls, store, **kwargs: recovery_options.append(kwargs) or {"removed": 2, "failed": 1}),
    )
    from app.services.project_workspaces import ProjectWorkspaces
    monkeypatch.setattr(ProjectWorkspaces, "recover", classmethod(lambda cls, store: 4))
    result = _sweep_stale_review_deliveries_safely("test-worker")
    assert result["managed_upload_recovery"] == 3
    assert recovery_options == [{"verify_completed_https": False}]
    assert result["media_delivery_retention"] == 3
    assert result["workspace_change_retention"] == 4


@pytest.mark.parametrize(("content_type", "body", "accepted"), [
    ("application/pdf", b"%PDF-1.7\n\xff", True),
    ("application/pdf", b"<html>not a document</html>", False),
    ("application/epub+zip", b"PK\x03\x04\xff\xfe", True),
    ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", b"PK\x03\x04\xff\xfe", True),
    ("application/zip", b"\x7fELF\xff\xfe", False),
    ("text/csv", b"name,value\na,1\n", True),
    ("text/markdown", b"# Title\n", True),
    ("text/csv", b"\x00\xff\xfe", False),
    ("application/octet-stream", b"<html>any file at all</html>", True),
])
def test_documents_data_and_unknown_files_can_be_uploaded(uploads, content_type, body, accepted):
    session = _begin(uploads, body, key="document-01", content_type=content_type)
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    if accepted:
        assert uploads.finalize(session["id"], session["sha256"])["state"] == "completed"
    else:
        with pytest.raises(PlatformValidationError, match="content type"):
            uploads.finalize(session["id"], session["sha256"])


@pytest.mark.parametrize("content_type", ["text/html", "image/svg+xml", "application/javascript"])
def test_types_a_browser_would_run_are_not_kept(uploads, content_type):
    with pytest.raises(PlatformValidationError, match="not supported"):
        _begin(uploads, b"<svg/>", key="active-001", content_type=content_type)


def test_nonfinite_json_is_not_accepted_as_json(uploads):
    body = b'{"value": NaN}'
    session = _begin(uploads, body, key="json-invalid", content_type="application/json")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    with pytest.raises(PlatformValidationError, match="content type"):
        uploads.finalize(session["id"], session["sha256"])


def test_concurrent_finalize_returns_one_artifact(uploads):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    body = b"one artifact"
    session = _begin(uploads, body, key="finalize-race")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    barrier = threading.Barrier(2)
    def finalize(_):
        barrier.wait()
        return uploads.finalize(session["id"], session["sha256"])["media_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        media_ids = list(pool.map(finalize, range(2)))
    assert media_ids[0] == media_ids[1]
    with uploads.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media WHERE id=?", (media_ids[0],)).fetchone()[0] == 1


def test_upload_name_rejects_unicode_surrogates(uploads):
    with pytest.raises(PlatformValidationError):
        uploads.begin(name="bad\ud800name", size=0, sha256=hashlib.sha256(b"").hexdigest(), content_type="text/plain", idempotency_key="surrogate-test")


def test_periodic_recovery_tasks_are_independent(monkeypatch):
    from app.workers.runtime_job_worker import _sweep_stale_review_deliveries_safely
    from app.services.media_links import MediaLinksService
    from app.services.project_workspaces import ProjectWorkspaces
    monkeypatch.setattr("app.services.image_review_channel.recover_stale_deliveries", lambda: [])
    monkeypatch.setattr("app.services.choice_channel.recover_stale_deliveries", lambda: [])
    monkeypatch.setattr(MediaLinksService, "sweep_expired_all", lambda self: 0)
    monkeypatch.setattr(MediaLinksService, "sweep_delivery_events", lambda self: 3)
    def fail(_cls, _store):
        raise RuntimeError("simulated recovery failure")
    monkeypatch.setattr(ManagedUploads, "recover", classmethod(fail))
    monkeypatch.setattr(ProjectWorkspaces, "recover", classmethod(lambda cls, store: 4))
    monkeypatch.setattr("app.workers.runtime_job_worker._log", lambda *args, **kwargs: None)
    result = _sweep_stale_review_deliveries_safely("test-worker")
    assert result["managed_upload_recovery"] == 0
    assert result["workspace_change_retention"] == 4
    assert result["media_delivery_retention"] == 3


def test_corrupted_managed_bytes_are_not_offered_or_transferred(uploads, monkeypatch):
    from app.services.media_links import MediaLinksService
    from app.tests.test_media_links import _client, _path
    monkeypatch.setattr(MediaLinksService, "_trace", lambda *a, **k: None)
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **kwargs: None)
    body = b"original"
    session = _begin(uploads, body, key="corrupt-download")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    artifact = uploads.finalize(session["id"], session["sha256"])
    links = MediaLinksService(uploads.store, tenant_id="tenant")
    token = links.issue(artifact["media_id"], project_id="project", purpose="test")
    url = links.public_url(token, tenant_id="tenant")
    uploads._final(session["id"]).write_bytes(b"tampered")
    with pytest.raises(PlatformNotFoundError):
        links.issue(artifact["media_id"], project_id="project", purpose="test")
    with _client(monkeypatch, uploads.store) as http:
        assert http.get(_path(url)).status_code == 404
    assert ManagedUploads.recover(uploads.store)["failed"] == 1
    with pytest.raises(PlatformConflictError):
        uploads.finalize(session["id"], session["sha256"])


def test_mcp_storage_failure_does_not_expose_host_paths(uploads, monkeypatch):
    import asyncio
    from app.mcp_server import MCPToolRegistry
    from app.services.media_tools import register_media_tools
    from app.services.platform_capabilities import CapabilityActor
    from app.services.platform_services import PlatformOperationError
    import app.services.media_tools as tools
    actor = CapabilityActor("client", "Client", "mcp", "custom", frozenset({"media:create"}), tenant_id="tenant", project_ids=("project",))
    runtime = MCPToolRegistry(uploads.store)
    register_media_tools(runtime)
    monkeypatch.setattr(runtime, "current_actor", lambda: actor)
    monkeypatch.setattr(runtime, "consume_actor_call", lambda _actor: None)
    monkeypatch.setattr(tools, "_project", lambda *_: ("tenant", "project"))
    def fail(*_args, **_kwargs):
        raise OSError("private-host-path")
    monkeypatch.setattr(ManagedUploads, "begin", fail)
    args = {"name": "x.txt", "size": 1, "sha256": hashlib.sha256(b"x").hexdigest(), "content_type": "text/plain", "idempotency_key": "failure-key"}
    with pytest.raises(PlatformOperationError) as error:
        asyncio.run(runtime.invoke_current("media.upload_begin", args))
    assert "private-host-path" not in str(error.value)


def test_managed_download_rejects_hardlinks_and_pins_open_bytes(uploads):
    import os
    from app.services.media_links import _open_verified_managed
    body = b"safe bytes"
    session = _begin(uploads, body, key="pinned-download")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    uploads.finalize(session["id"], session["sha256"])
    path = uploads._final(session["id"])
    metadata = {"transfer": "mcp_upload", "sha256": session["sha256"], "bytes": len(body)}
    alias = path.with_name("hardlink-test")
    os.link(path, alias)
    with pytest.raises(OSError):
        _open_verified_managed(path, metadata)
    alias.unlink()
    with _open_verified_managed(path, metadata) as stream:
        if os.name == "posix":
            path.rename(alias)
            path.write_bytes(b"other data")
        assert stream.read() == body


def test_managed_download_rejects_symlink(uploads):
    import os
    from app.services.media_links import _open_verified_managed
    if os.name != "posix":
        pytest.skip("Windows symlink creation requires special privileges")
    body = b"safe bytes"
    session = _begin(uploads, body, key="symlink-download")
    uploads.append(session["id"], 0, base64.b64encode(body).decode())
    uploads.finalize(session["id"], session["sha256"])
    path = uploads._final(session["id"])
    actual = path.with_name("actual-file")
    path.rename(actual)
    path.symlink_to(actual)
    metadata = {"transfer": "mcp_upload", "sha256": session["sha256"], "bytes": len(body)}
    with pytest.raises(OSError):
        _open_verified_managed(path, metadata)


def test_recovery_missing_root_and_file_errors_leave_records_intact(uploads, monkeypatch):
    import app.services.managed_uploads as module
    body = b'available later'
    session = _begin(uploads, body, key='unavailable-test')
    uploads.append(session['id'], 0, base64.b64encode(body).decode())
    media = uploads.finalize(session['id'], session['sha256'])
    root, parked = uploads.root, uploads.root.with_name('parked-media')
    root.rename(parked)
    assert ManagedUploads.recover(uploads.store)['unavailable'] == 1
    assert not root.exists()
    parked.rename(root)
    final = uploads._final(session['id'])
    parked_file = final.with_suffix('.offline')
    final.rename(parked_file)
    assert ManagedUploads.recover(uploads.store)['unavailable'] == 1
    parked_file.rename(final)
    original = module._read_managed
    monkeypatch.setattr(module, '_read_managed', lambda *a: (_ for _ in ()).throw(PermissionError('inaccessible')))
    assert ManagedUploads.recover(uploads.store)['unavailable'] == 1
    monkeypatch.setattr(module, '_read_managed', original)
    with uploads.store.connection() as db:
        row = db.execute('SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?', (session['id'],)).fetchone()
        assert tuple(row) == ('completed', 1)
        assert db.execute('SELECT deleted_at FROM platform_media WHERE id=?', (media['media_id'],)).fetchone()[0] is None
    assert uploads.finalize(session['id'], session['sha256'])['media_id'] == media['media_id']


def test_cancel_commits_before_stage_unlink(uploads, monkeypatch):
    session = _begin(uploads, b'cancel', key='cancel-crash')
    original = Path.unlink
    def crash(path, *a, **kw):
        if path == uploads._stage(session['id']):
            raise OSError('simulated crash')
        return original(path, *a, **kw)
    monkeypatch.setattr(Path, 'unlink', crash)
    with pytest.raises(OSError):
        uploads.cancel(session['id'])
    with uploads.store.connection() as db:
        assert db.execute('SELECT state FROM managed_upload_sessions WHERE id=?', (session['id'],)).fetchone()[0] == 'cancelled'
    with pytest.raises(PlatformConflictError):
        uploads.finalize(session['id'], session['sha256'])


def test_soft_deleted_and_failed_uploads_release_quota(uploads, monkeypatch):
    import app.services.managed_uploads as module
    from app.services.platform_services import MediaService
    monkeypatch.setattr(module, 'PROJECT_QUOTA_BYTES', 4)
    first = _begin(uploads, b'1234', key='deleted-quota')
    uploads.append(first['id'], 0, base64.b64encode(b'1234').decode())
    artifact = uploads.finalize(first['id'], first['sha256'])
    MediaService(uploads.store, tenant_id='tenant').delete(artifact['media_id'], confirm_media_id=artifact['media_id'])
    second = _begin(uploads, b'5678', key='failed-quota')
    uploads.append(second['id'], 0, base64.b64encode(b'5678').decode())
    uploads.finalize(second['id'], second['sha256'])
    uploads._final(second['id']).write_bytes(b'xxxx')
    assert ManagedUploads.recover(uploads.store)['failed'] == 1
    assert _begin(uploads, b'7890', key='released-quota')['state'] == 'prepared'


def test_text_plain_may_contain_json(uploads):
    body = b'{"valid":"json"}'
    session = _begin(uploads, body, key='json-as-text', content_type='text/plain')
    uploads.append(session['id'], 0, base64.b64encode(body).decode())
    assert uploads.finalize(session['id'], session['sha256'])['content_type'] == 'text/plain'


def test_recovery_and_finalize_hash_without_write_lock(uploads, monkeypatch):
    import app.services.managed_uploads as module
    body = b'outside-lock'
    session = _begin(uploads, body, key='outside-lock-test')
    uploads.append(session['id'], 0, base64.b64encode(body).decode())
    original = module._digest
    checks = []
    def checking(data):
        with uploads.store.connection() as db:
            path = db.execute('PRAGMA database_list').fetchone()[2]
        other = sqlite3.connect(path, timeout=.1)
        try:
            other.execute('BEGIN IMMEDIATE')
            other.rollback()
        finally:
            other.close()
        checks.append(True)
        return original(data)
    monkeypatch.setattr(module, '_digest', checking)
    uploads.finalize(session['id'], session['sha256'])
    ManagedUploads.recover(uploads.store)
    assert len(checks) >= 2


def test_finalize_retries_immediately_after_rename_before_commit(uploads, monkeypatch):
    import app.services.managed_uploads as module
    body = b'retry after rename'
    session = _begin(uploads, body, key='immediate-retry')
    uploads.append(session['id'], 0, base64.b64encode(body).decode())
    original = module.fsync_directory
    def crash(path):
        if path == uploads.root:
            raise OSError('simulated post-rename crash')
        return original(path)
    monkeypatch.setattr(module, 'fsync_directory', crash)
    with pytest.raises(OSError):
        uploads.finalize(session['id'], session['sha256'])
    calls = []
    def sync(path):
        calls.append(path)
        return original(path)
    monkeypatch.setattr(module, 'fsync_directory', sync)
    assert not uploads._stage(session['id']).exists() and uploads._final(session['id']).exists()
    result = uploads.finalize(session['id'], session['sha256'])
    assert uploads.root in calls and uploads.staging in calls
    assert uploads.finalize(session['id'], session['sha256'])['media_id'] == result['media_id']


def test_recovery_unreadable_root_aborts_without_mutation(uploads, monkeypatch):
    import app.services.managed_uploads as module
    session = _begin(uploads, b'x', key='unreadable-root')
    original = module.os.scandir
    def denied(path):
        if path == uploads.root:
            raise PermissionError('unavailable')
        return original(path)
    monkeypatch.setattr(module.os, 'scandir', denied)
    assert ManagedUploads.recover(uploads.store)['unavailable'] == 1
    with uploads.store.connection() as db:
        assert db.execute('SELECT state FROM managed_upload_sessions WHERE id=?', (session['id'],)).fetchone()[0] == 'prepared'


def test_database_soft_delete_also_releases_quota(uploads, monkeypatch):
    import app.services.managed_uploads as module
    monkeypatch.setattr(module, 'PROJECT_QUOTA_BYTES', 4)
    session = _begin(uploads, b'four', key='sql-delete')
    uploads.append(session['id'], 0, base64.b64encode(b'four').decode())
    media = uploads.finalize(session['id'], session['sha256'])
    with uploads.store.connection() as db, db:
        db.execute('UPDATE platform_media SET deleted_at=CURRENT_TIMESTAMP WHERE id=?', (media['media_id'],))
    assert _begin(uploads, b'more', key='sql-delete-next')['state'] == 'prepared'


def test_expired_upload_with_missing_stage_remains_unchanged(uploads):
    session = _begin(uploads, b'x', key='expired-missing')
    uploads._stage(session['id']).unlink()
    with uploads.store.connection() as db, db:
        db.execute('UPDATE managed_upload_sessions SET expires_at=0 WHERE id=?', (session['id'],))
    assert ManagedUploads.recover(uploads.store)['unavailable'] == 1
    with uploads.store.connection() as db:
        assert tuple(db.execute('SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?', (session['id'],)).fetchone()) == ('prepared', 1)


def test_finalized_transfer_status_is_scoped_to_client_and_on_behalf_of(uploads, monkeypatch):
    from dataclasses import replace
    from app.services.core_tools import CoreToolRuntime
    from app.services.media_tools import register_media_tools
    from app.services.platform_capabilities import CapabilityActor
    import app.services.media_tools as media_tools

    monkeypatch.setattr(media_tools, "_project", lambda actor, requested: ("tenant", requested or "project"))
    runtime = CoreToolRuntime(store=uploads.store)
    register_media_tools(runtime)
    owner = CapabilityActor("client-a", "Client A", "mcp", "custom", frozenset({"media:create", "media:read"}),
                            tenant_id="tenant", project_ids=("project",), on_behalf_of="principal-a")
    body = b"finished upload"
    session = runtime.invoke("media.upload_begin", owner, {
        "name": "scope.txt", "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
        "content_type": "text/plain", "idempotency_key": "scoped-status-01",
    })
    runtime.invoke("media.upload_append", owner, {
        "upload_id": session["id"], "offset": 0, "content_base64": base64.b64encode(body).decode(),
    })
    runtime.invoke("media.upload_finalize", owner, {"upload_id": session["id"], "sha256": session["sha256"]})

    for other in (replace(owner, client_id="client-b"), replace(owner, on_behalf_of="principal-b")):
        with pytest.raises(PlatformNotFoundError, match="Upload not found"):
            runtime.invoke("media.transfer_status", other, {"upload_id": session["id"]})
