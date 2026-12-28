from __future__ import annotations

import sqlite3
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.media_links as media_router
from app.middleware.request_logging import _safe_log_path
from app.services.integration_media_transfer import IntegrationMediaTransferService
from app.services.integration_artifacts import extract_media_refs, materialize_artifact_bytes
from app.services.line_engine import validate_definition
from app.services.media_links import MAX_TTL_SECONDS, MediaLinksService
from app.services.platform_services import MediaService, PlatformStore, PlatformValidationError


class _Limiter:
    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow
        self.calls: list[dict[str, object]] = []

    def consume(self, **kwargs: object) -> bool:
        self.calls.append(dict(kwargs))
        return self.allow

    def consume_many(self, **kwargs: object) -> bool:
        del kwargs
        return self.allow


@pytest.fixture()
def media_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database = tmp_path / "media-links.sqlite3"
    root = tmp_path / "managed-media"
    root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "https://lynewright.test")
    monkeypatch.setenv("LYNEWRIGHT_INTERNAL_MEDIA_URL", "http://lynewright-api:8000")
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        opened.append(db)
        return db

    store = PlatformStore(connect)
    with store.connection() as db:
        PlatformStore.ensure_schema(db)
        MediaLinksService.ensure_schema(db)
    body = b"0123456789abcdef"
    (root / "sample.stored").write_bytes(body)
    media = MediaService(store, tenant_id="tenant-a").create_managed(
        name="sample.png", content_type="image/png",
        metadata={"stored_as": "sample.stored", "storage_kind": "managed_file"},
        project_id="project-a",
    )
    yield store, root, media, body
    for db in opened:
        try:
            db.close()
        except sqlite3.Error:
            pass


def _client(monkeypatch: pytest.MonkeyPatch, store: PlatformStore, limiter: _Limiter | None = None) -> TestClient:
    monkeypatch.setattr(media_router, "PlatformStore", lambda: store)
    if limiter is None:
        limiter = _Limiter()
    import app.services.rate_limiter as rate_limiter

    monkeypatch.setattr(rate_limiter, "get_rate_limiter", lambda: limiter)
    app = FastAPI()
    app.include_router(media_router.router)
    return TestClient(app)


def _path(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + ("?" + parts.query if parts.query else "")


def _link(store: PlatformStore, media: dict[str, object], *, now=None) -> tuple[MediaLinksService, str, str]:
    service = MediaLinksService(store, tenant_id="tenant-a", now=now) if now else MediaLinksService(store, tenant_id="tenant-a")
    token = service.issue(
        str(media["id"]), purpose="test", project_id="project-a", actor={"user_id": "test-user"},
    )
    return service, token, service.public_url(token, tenant_id="tenant-a")


def test_media_link_get_head_range_and_trace_redaction(
    media_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _root, media, body = media_store
    events: list[dict[str, object]] = []
    import app.services.application_logging as application_logging

    monkeypatch.setattr(application_logging, "log_event", lambda **kwargs: events.append(kwargs))
    service, token, url = _link(store, media)
    assert len(token) >= 43
    with store.connection() as db:
        saved = db.execute("SELECT token_hash,access_count FROM platform_media_links").fetchone()
        assert saved["token_hash"] == service.token_hash(token)
        assert token not in saved["token_hash"]

    with _client(monkeypatch, store) as client:
        get = client.get(_path(url))
        assert get.status_code == 200
        assert get.content == body
        assert get.headers["content-type"] == "image/png"
        assert get.headers["content-length"] == str(len(body))
        assert get.headers["accept-ranges"] == "bytes"
        assert get.headers["content-disposition"].startswith("inline;")
        assert get.headers["cache-control"] == "private, no-store"
        assert get.headers["x-content-type-options"] == "nosniff"

        head = client.head(_path(url))
        assert head.status_code == 200 and head.content == b""
        assert head.headers["content-length"] == str(len(body))

        ranged = client.get(_path(url), headers={"Range": "bytes=3-7"})
        assert ranged.status_code == 206
        assert ranged.content == body[3:8]
        assert ranged.headers["content-range"] == f"bytes 3-7/{len(body)}"
    with store.connection() as db:
        row = db.execute("SELECT access_count FROM platform_media_links").fetchone()
        assert row["access_count"] == 3
        serialized_trace = " ".join(str(row[0]) for row in db.execute(
            "SELECT metadata_json FROM platform_operation_trace_events",
        ).fetchall())
        assert service.token_hash(token) in serialized_trace
        assert token not in serialized_trace
    assert events and all(token not in str(event) for event in events)
    assert all(event.get("details", {}).get("link_hash_sha256") == service.token_hash(token) for event in events)
    safe_path = _safe_log_path(f"/api/media/l/{token}")
    assert token not in safe_path and service.token_hash(token) in safe_path
    safe_upload_path = _safe_log_path(f"/api/media/u/{token}")
    assert token not in safe_upload_path and service.token_hash(token) in safe_upload_path


def test_expired_revoked_wrong_tenant_and_deleted_links_share_404(
    media_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, root, media, _body = media_store
    service, token, url = _link(store, media)
    with store.connection() as db, db:
        db.execute("UPDATE platform_media_links SET expires_at=0 WHERE token_hash=?", (service.token_hash(token),))
    revoked = service.issue(str(media["id"]), purpose="test", project_id="project-a")
    service.revoke(token=revoked)
    (root / "other-tenant.stored").write_bytes(b"other tenant")
    with store.connection() as db, db:
        db.execute("CREATE TABLE tenants (id TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT NOT NULL)")
        db.execute("CREATE TABLE tenant_projects (project_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL)")
        db.execute("INSERT INTO tenants (id,slug,name) VALUES ('tenant-b','tenant-b','Tenant B')")
        db.execute("INSERT INTO tenant_projects (project_id,tenant_id,name) VALUES ('project-b','tenant-b','Project B')")
    other_media = MediaService(store, tenant_id="tenant-b").create_managed(
        name="other-tenant.bin", content_type="application/octet-stream",
        metadata={"stored_as": "other-tenant.stored", "storage_kind": "managed_file"},
        project_id="project-b",
    )
    other_tenant_service = MediaLinksService(store, tenant_id="tenant-b")
    other_tenant_token = other_tenant_service.issue(
        str(other_media["id"]), purpose="other-tenant", project_id="project-b",
    )
    deleted = service.issue(str(media["id"]), purpose="test", project_id="project-a")
    MediaService(store, tenant_id="tenant-a").delete(str(media["id"]), confirm_media_id=str(media["id"]))

    with _client(monkeypatch, store) as client:
        wrong_tenant = url.replace("tenant_id=tenant-a", "tenant_id=tenant-b")
        another_tenants_token = other_tenant_service.public_url(other_tenant_token, tenant_id="tenant-a")
        responses = [
            client.get(_path(url)),
            client.get(_path(service.public_url(revoked, tenant_id="tenant-a"))),
            client.get(_path(wrong_tenant)),
            client.get(_path(another_tenants_token)),
            client.get(_path(service.public_url(deleted, tenant_id="tenant-a"))),
        ]
    assert [response.status_code for response in responses] == [404, 404, 404, 404, 404]
    assert len({response.content for response in responses}) == 1


def test_media_link_ttl_limit_expiry_sweep_and_rate_limit(
    media_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _root, media, _body = media_store
    with pytest.raises(PlatformValidationError, match="24 hours"):
        MediaLinksService(store, tenant_id="tenant-a").issue(
            str(media["id"]), ttl_seconds=MAX_TTL_SECONDS + 1, purpose="too-long", project_id="project-a",
        )

    now = [10.0]
    service = MediaLinksService(store, tenant_id="tenant-a", now=lambda: now[0])
    token = service.issue(
        str(media["id"]), ttl_seconds=1, purpose="expires", project_id="project-a",
    )
    now[0] = 12.0
    assert service.sweep_expired() == 1
    with pytest.raises(Exception, match="Media link not found"):
        service.lookup(token)

    live = MediaLinksService(store, tenant_id="tenant-a").issue(
        str(media["id"]), purpose="rate", project_id="project-a",
    )
    limiter = _Limiter(allow=False)
    with _client(monkeypatch, store, limiter) as client:
        response = client.get(_path(MediaLinksService.public_url(live, tenant_id="tenant-a")))
    assert response.status_code == 429
    assert {str(call["namespace"]) for call in limiter.calls} == {"media_link_token", "media_link_ip"}


def test_media_link_normalizes_untrusted_content_type_before_headers(
    media_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, root, _media, _body = media_store
    (root / "untrusted.stored").write_bytes(b"safe bytes")
    media = MediaService(store, tenant_id="tenant-a").create_managed(
        name="download.bin", content_type="image/png\r\nX-Injected: yes",
        metadata={"stored_as": "untrusted.stored", "storage_kind": "managed_file"},
        project_id="project-a",
    )
    service = MediaLinksService(store, tenant_id="tenant-a")
    token = service.issue(str(media["id"]), purpose="header-test", project_id="project-a")
    with _client(monkeypatch, store) as client:
        response = client.get(_path(service.public_url(token, tenant_id="tenant-a")))
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "x-injected" not in response.headers


def test_managed_path_traversal_escape_is_refused(media_store) -> None:
    _store, root, _media, _body = media_store
    transfer = IntegrationMediaTransferService(temp_dir=root)
    with pytest.raises(PlatformValidationError, match="confined"):
        transfer.resolve_managed_path("../outside.stored")


def test_managed_path_symlink_escape_is_refused(media_store) -> None:
    store, root, _media, _body = media_store
    outside = root.parent / "outside.stored"
    outside.write_bytes(b"outside")
    link = root / "escape.stored"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"This Windows host does not permit symlink creation: {exc}")
    escaped = MediaService(store, tenant_id="tenant-a").create_managed(
        name="escape.png", content_type="image/png",
        metadata={"stored_as": "escape.stored"}, project_id="project-a",
    )
    with pytest.raises(PlatformValidationError, match="confined"):
        MediaLinksService(store, tenant_id="tenant-a").issue(
            str(escaped["id"]), purpose="escape", project_id="project-a",
        )
    transfer = IntegrationMediaTransferService(temp_dir=root)
    with pytest.raises(PlatformValidationError, match="confined"):
        transfer.resolve_managed_path("escape.stored")


def test_artifact_bytes_materialize_once_as_managed_media(media_store, monkeypatch: pytest.MonkeyPatch) -> None:
    store, root, _media, _body = media_store
    import app.services.integration_artifacts as artifacts

    monkeypatch.setattr(artifacts, "PlatformStore", lambda: store)
    body = b"materialized artifact bytes"
    first = materialize_artifact_bytes(
        tenant_id="tenant-a", project_id="project-a", origin_url="https://artifact.example/file.bin",
        body=body, name="artifact.bin", content_type="application/octet-stream",
    )
    second = materialize_artifact_bytes(
        tenant_id="tenant-a", project_id="project-a", origin_url="https://artifact.example/file.bin",
        body=b"different repeated poll content", name="artifact.bin", content_type="application/octet-stream",
    )
    assert first["id"] == second["id"]
    assert first["metadata"]["sha256"] == hashlib.sha256(body).hexdigest()
    stored = IntegrationMediaTransferService(temp_dir=root).resolve_managed_path(first["metadata"]["stored_as"])
    assert stored.read_bytes() == body
    refs = extract_media_refs({
        "artifact_url": first["url"], "content_type": first["content_type"], "name": first["name"],
    })
    assert refs == [{"media_id": first["id"], "url": first["url"], "content_type": "application/octet-stream", "name": "artifact.bin"}]


def test_mcp_upload_format_is_rejected_when_saving_a_line() -> None:
    class _McpUploadDirectory:
        def resolve_operation(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            return {"descriptor": {
                "operation_id": "lynewright.integrations.operation.fixture",
                "kind": "mcp", "input_schema": {
                    "type": "object", "properties": {
                        "file": {"type": "string", "format": "lynewright-upload"},
                    }, "required": ["file"],
                },
            }}

    with pytest.raises(PlatformValidationError, match="MCP tools do not accept uploads"):
        validate_definition({"stages": [{
            "id": "upload", "kind": "operation", "contract": "lynewright.fixture",
            "operation": "upload", "args_template": {},
        }]}, operation_directory=_McpUploadDirectory(), actor=object(), project_id="project-a")


def test_delivery_records_only_full_success_and_interrupted_sends(media_store, monkeypatch):
    import asyncio

    store, _root, media, body = media_store
    service, _token, url = _link(store, media)
    with _client(monkeypatch, store) as client:
        assert client.get(_path(url)).content == body
        assert client.get(_path(url), headers={"Range": "bytes=0-2"}).status_code == 206
    with store.connection() as db:
        states = [row[0] for row in db.execute(
            "SELECT state FROM platform_media_delivery_events ORDER BY id"
        )]
    assert states == ["access_offered", "transfer_started", "transfer_completed", "transfer_started", "range_completed"]

    class Recorder:
        def __init__(self):
            self.states = []
        def record_delivery(self, _link, _project, _media, state):
            self.states.append(state)

    recorder = Recorder()
    response = media_router._DeliveryResponse(
        iter([b"first", b"second"]), service=recorder,
        link={"id": "link", "project_id": "project", "media_id": "media"},
        expected_bytes=11, complete_transfer=True,
    )
    sent = []
    async def send(message):
        if message["type"] == "http.response.body":
            sent.append(message.get("body", b""))
            if len(sent) == 2:
                raise OSError("client disconnected")
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    async def run():
        with pytest.raises(Exception):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    asyncio.run(run())
    assert recorder.states == ["transfer_started", "interrupted"]


def test_short_media_stream_is_not_recorded_as_transferred():
    import asyncio

    states = []
    class Recorder:
        def record_delivery(self, _link, _project, _media, state):
            states.append(state)
    response = media_router._DeliveryResponse(
        iter([b"short"]), service=Recorder(),
        link={"id": "link", "project_id": "project", "media_id": "media"},
        expected_bytes=10, complete_transfer=True,
    )
    async def send(_message):
        pass
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    asyncio.run(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    assert states == ["transfer_started", "interrupted"]


def test_delivery_retention_preserves_any_database_reference(media_store, monkeypatch):
    store, _root, media, _body = media_store
    service, _token, _url = _link(store, media)
    monkeypatch.setenv("LYNEWRIGHT_MEDIA_DELIVERY_RETENTION_DAYS", "2")
    with store.connection() as db, db:
        db.execute("UPDATE platform_media_delivery_events SET created_at=0")
        db.execute("CREATE TABLE retained_evidence (payload_json TEXT NOT NULL)")
        db.execute("INSERT INTO retained_evidence VALUES (?)", ('{"artifact_id":"med_referenced"}',))
        db.execute("CREATE TABLE retained_binary_evidence (data BLOB NOT NULL)")
        db.execute("INSERT INTO retained_binary_evidence VALUES (?)", (b'med_blob_ref',))
        db.execute("INSERT INTO platform_media_delivery_events(link_id,tenant_id,project_id,media_id,state,created_at) VALUES('c','tenant-a','project-a','med_blob_ref','interrupted',0)")
        db.execute("INSERT INTO platform_media_delivery_events(link_id,tenant_id,project_id,media_id,state,created_at) VALUES('a','tenant-a','project-a','med_referenced','interrupted',0)")
        db.execute("INSERT INTO platform_media_delivery_events(link_id,tenant_id,project_id,media_id,state,created_at) VALUES('b','tenant-a','project-a','med_orphan','interrupted',0)")
    assert service.sweep_delivery_events() == 1
    with store.connection() as db:
        ids = {row[0] for row in db.execute("SELECT media_id FROM platform_media_delivery_events")}
    assert ids == {str(media["id"]), "med_referenced", "med_blob_ref"}


def test_uvicorn_access_log_redacts_bearer_path():
    import logging
    from app.middleware.request_logging import MediaAccessLogFilter
    token = "sensitive-bearer-value"
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1", "GET", f"/api/media/l/{token}?tenant_id=t", "1.1", 200), None)
    assert MediaAccessLogFilter().filter(record)
    assert token not in record.getMessage()
    assert "sha256-" in record.getMessage()
    unusual = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, f"GET /api/media/l/{token}", (), None)
    assert not MediaAccessLogFilter().filter(unusual)
    upload_record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                      ("127.0.0.1", "PUT", f"/api/media/u/{token}", "1.1", 200), None)
    assert MediaAccessLogFilter().filter(upload_record)
    assert token not in upload_record.getMessage()
    assert "sha256-" in upload_record.getMessage()
    unusual_upload = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, f"PUT /api/media/u/{token}", (), None)
    assert not MediaAccessLogFilter().filter(unusual_upload)


def test_dashboard_proxy_does_not_log_media_bearer_links():
    from pathlib import Path
    conf = (Path(__file__).resolve().parents[3] / "docker" / "dashboard.conf").read_text(encoding="utf-8")
    block = conf.split("location ^~ /api/media/l/ {", 1)[1].split("}", 1)[0]
    assert "access_log off;" in block
    assert "error_log /dev/null crit;" in block
    assert "proxy_buffering off;" in block
    assert "proxy_pass http://lynewright_api;" in block
    upload = conf.split("location ^~ /api/media/u/ {", 1)[1].split("}", 1)[0]
    assert "# The application enforces the real per-file ceiling; this is only the proxy's outer bound." in upload
    assert "client_max_body_size 250m;" in upload
    assert "proxy_request_buffering off;" in upload
    assert "client_body_timeout 600s;" in upload
    assert "proxy_send_timeout 600s;" in upload
    assert "access_log off;" in upload
    assert "error_log /dev/null crit;" in upload
    assert "proxy_pass http://lynewright_api;" in upload


def test_retention_scans_without_write_lock_and_retries_if_references_change(media_store):
    store, _root, media, _body = media_store
    service, _token, _url = _link(store, media)
    with store.connection() as db, db:
        db.execute('CREATE TABLE new_evidence (body BLOB)')
        db.execute("INSERT INTO platform_media_delivery_events(link_id,tenant_id,project_id,media_id,state,created_at) VALUES('x','tenant-a','project-a','med_race','interrupted',0)")
    original_factory = store._connection_factory
    scans = []
    inserted = [False]
    def connect():
        db = original_factory()
        def trace(sql):
            if 'instr(CAST(' in sql:
                scans.append(db.in_transaction)
                if not inserted[0]:
                    inserted[0] = True
                    other = original_factory()
                    try:
                        with other:
                            other.execute('INSERT INTO new_evidence VALUES (?)', (b'med_race',))
                    finally:
                        other.close()
        db.set_trace_callback(trace)
        return db
    store._connection_factory = connect
    assert service.sweep_delivery_events(max_age_days=1) == 0
    assert scans and not any(scans) and inserted[0]
    with store.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM new_evidence').fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM platform_media_delivery_events WHERE media_id='med_race'").fetchone()[0] == 1
    assert service.sweep_delivery_events(max_age_days=1) == 0


def _managed_media(store, root, body: bytes = b"managed-bytes-0123456789"):
    name = "upl_" + "ab" * 16 + ".stored"
    (root / name).write_bytes(body)
    return MediaService(store, tenant_id="tenant-a").create_managed(
        name="managed.bin", content_type="application/octet-stream",
        metadata={"stored_as": name, "storage_kind": "managed_file", "transfer": "mcp_upload",
                  "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)},
        project_id="project-a",
    )


def test_download_request_hashes_managed_file_once(media_store, monkeypatch):
    store, root, _media, _body = media_store
    body = b"managed-bytes-0123456789"
    media = _managed_media(store, root, body)
    _service, _token, url = _link(store, media)
    import app.services.media_links as links

    real = links.hashlib.sha256
    counts = {"n": 0}

    def counting(*args, **kwargs):
        if not args:  # streaming content digests are created empty; token hashes pass their bytes
            counts["n"] += 1
        return real(*args, **kwargs)

    class _Hashlib:
        sha256 = staticmethod(counting)
    monkeypatch.setattr(links, "hashlib", _Hashlib)
    with _client(monkeypatch, store) as client:
        before = counts["n"]
        response = client.get(_path(url))
        used = counts["n"] - before
    assert response.content == body
    assert used == 1
    # HEAD also verifies once
    with _client(monkeypatch, store) as client:
        before = counts["n"]
        assert client.head(_path(url)).status_code == 200
        assert counts["n"] - before == 1


def test_corrupt_managed_file_is_refused_without_partial_download(media_store, monkeypatch):
    store, root, _media, _body = media_store
    media = _managed_media(store, root)
    _service, _token, url = _link(store, media)
    (root / ("upl_" + "ab" * 16 + ".stored")).write_bytes(b"X" * 24)
    with _client(monkeypatch, store) as client:
        assert client.get(_path(url)).status_code == 404


def test_transfer_status_uses_stored_digest_not_file_hash(media_store, monkeypatch):
    from app.services import media_links as links
    store, root, _media, _body = media_store
    media = _managed_media(store, root)
    metadata = {"transfer": "mcp_upload", "sha256": hashlib.sha256(b"managed-bytes-0123456789").hexdigest(), "bytes": 24}
    path = root / ("upl_" + "ab" * 16 + ".stored")

    def boom(*_a, **_k):
        raise AssertionError("status must not hash file content")
    monkeypatch.setattr(links.hashlib, "sha256", boom)
    assert links._managed_file_verified(path, metadata, hash_content=False) is True
    # size drift is still detected without hashing
    path.write_bytes(b"short")
    assert links._managed_file_verified(path, metadata, hash_content=False) is False
    assert media["id"]


def test_delivery_events_are_recorded_off_the_event_loop(media_store):
    import asyncio
    import threading

    threads = []

    class Recorder:
        def record_delivery(self, _link, _project, _media, state):
            threads.append((state, threading.get_ident()))

    response = media_router._DeliveryResponse(
        iter([b"abc"]), service=Recorder(), link={"id": "l", "project_id": "p", "media_id": "m"},
        expected_bytes=3, complete_transfer=True,
    )

    async def send(_message):
        pass

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def run():
        loop_thread = threading.get_ident()
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        return loop_thread

    loop_thread = asyncio.run(run())
    assert [s for s, _ in threads] == ["transfer_started", "transfer_completed"]
    assert all(t != loop_thread for _, t in threads)


def test_finalizer_failure_does_not_mask_original_error(media_store, caplog):
    import asyncio

    class Recorder:
        def record_delivery(self, _link, _project, _media, state):
            if state != "transfer_started":
                raise RuntimeError("secondary database failure token=SECRET")

    response = media_router._DeliveryResponse(
        iter([b"abc"]), service=Recorder(), link={"id": "l", "project_id": "p", "media_id": "m"},
        expected_bytes=3, complete_transfer=True,
    )

    async def send(message):
        if message["type"] == "http.response.body":
            raise ConnectionResetError("client gone")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def run():
        with pytest.raises(Exception) as caught:
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        assert type(caught.value).__name__ == "ClientDisconnect"
    with caplog.at_level("ERROR"):
        asyncio.run(run())
    assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text


@pytest.mark.large_upload
def test_T14_large_https_link_ranges_stream_with_bounded_rss(media_store, tmp_path, monkeypatch):
    import asyncio
    from app.services import managed_uploads as uploads_module
    from app.services.managed_uploads import MAX_EXPORT_BYTES, ManagedUploads

    store, root, _sample, _body = media_store
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)
    size = MAX_EXPORT_BYTES + 1
    pattern = b"0123456789abcdef"
    block = pattern * 4096
    fixture = tmp_path / "large-range-source.txt"
    digest = hashlib.sha256()
    with fixture.open("wb") as stream:
        remaining = size
        while remaining:
            chunk = block[:min(len(block), remaining)]
            stream.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    expected_digest = digest.hexdigest()

    uploads = ManagedUploads(store, "tenant-a", "project-a", "client-a")
    session = uploads.begin(
        name=fixture.name, size=size, sha256=expected_digest, content_type="text/plain",
        idempotency_key="large-range-download", transport="https",
    )
    grant, _ttl = uploads.issue_grant(session["id"])
    with _client(monkeypatch, store) as client:
        uploaded = client.put(
            f"/api/media/u/{grant}", content=_file_chunks(fixture),
            headers={"Content-Length": str(size)},
        )
        assert uploaded.status_code == 200, uploaded.text
        links = MediaLinksService(store, tenant_id="tenant-a")
        token = links.issue(uploaded.json()["media_id"], purpose="large-range-test", project_id="project-a", actor={"user_id": "test-user"})
        url = links.public_url(token, tenant_id="tenant-a")
        with store.connection() as db:
            metadata = json.loads(db.execute(
                "SELECT metadata_json FROM platform_media WHERE id=?", (uploaded.json()["media_id"],),
            ).fetchone()[0])
        assert metadata["bytes"] == size and metadata["sha256"] == expected_digest

        def expected_bytes(start, end):
            return bytes(pattern[(start + offset) % len(pattern)] for offset in range(end - start + 1))

        middle = size // 2
        ranges = (
            (0, 0, "bytes=0-0"),
            (middle, middle + 15, f"bytes={middle}-{middle + 15}"),
            (size - 1, size - 1, f"bytes={size - 1}-{size - 1}"),
            (size - 31, size - 1, f"bytes={size - 31}-"),
        )
        for start, end, value in ranges:
            response = client.get(_path(url), headers={"Range": value})
            assert response.status_code == 206
            assert response.headers["content-range"] == f"bytes {start}-{end}/{size}"
            assert response.content == expected_bytes(start, end)
        assert client.get(_path(url), headers={"Range": f"bytes={size}-"}).status_code == 416
        head = client.head(_path(url))
        assert head.status_code == 200 and head.headers["content-length"] == str(size)
        assert head.headers["accept-ranges"] == "bytes"

        parts = urlsplit(url)
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": parts.path, "raw_path": parts.path.encode(), "query_string": parts.query.encode(), "root_path": "",
            "headers": [(b"host", b"127.0.0.1")],
            "client": ("127.0.0.1", 43123), "server": ("127.0.0.1", 8000),
        }
        digest_stream = hashlib.sha256()
        streamed = {"status": None, "headers": {}, "bytes": 0}
        status_path = Path("/proc/self/status")

        def rss_bytes():
            if not status_path.exists():
                return None
            for line in status_path.read_text(encoding="ascii").splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
            return None

        before = rss_bytes()
        peak = [before or 0]

        def sample_rss():
            current = rss_bytes()
            if current is not None:
                peak[0] = max(peak[0], current)

        done = asyncio.Event()

        async def receive():
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                streamed["status"] = message["status"]
                streamed["headers"] = {key.decode().lower(): value.decode() for key, value in message["headers"]}
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                digest_stream.update(chunk)
                streamed["bytes"] += len(chunk)
                sample_rss()
                if not message.get("more_body", False):
                    done.set()

        asyncio.run(client.app(scope, receive, send))
        sample_rss()
        assert streamed["status"] == 200 and streamed["headers"]["content-length"] == str(size)
        assert streamed["bytes"] == size and digest_stream.hexdigest() == expected_digest
        if before is not None:
            assert peak[0] - before < 64 * 1024 * 1024

        path = root / metadata["stored_as"]
        with path.open("r+b") as stream:
            stream.truncate(size - 1)
        assert client.get(_path(url)).status_code == 404


def _file_chunks(path: Path):
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            yield chunk
