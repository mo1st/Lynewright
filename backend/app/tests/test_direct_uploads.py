from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import struct
import zlib
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.media_links as media_router
import app.services.managed_uploads as uploads_module
from app.services.managed_uploads import ManagedUploads
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError


class _Limiter:
    def consume(self, **_kwargs):
        return True


@pytest.fixture
def direct_uploads(tmp_path, monkeypatch):
    media_root = tmp_path / "media"
    media_root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(media_root))
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "https://lynewright.test")
    database = tmp_path / "direct-uploads.sqlite3"

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    service = ManagedUploads(store, "tenant-a", "project-a", "client-a")
    yield service, media_root


def _client(monkeypatch, service):
    app = _app(monkeypatch, service)
    return TestClient(app)


def _app(monkeypatch, service):
    monkeypatch.setattr(media_router, "PlatformStore", lambda: service.store)
    import app.services.rate_limiter as rate_limiter

    monkeypatch.setattr(rate_limiter, "get_rate_limiter", lambda: _Limiter())
    app = FastAPI()
    app.include_router(media_router.router)
    return app


def _begin_https(service, *, size, sha256, content_type="text/plain", key="upload-key-001", name="artifact"):
    session = service.begin(
        name=name, size=size, sha256=sha256, content_type=content_type,
        idempotency_key=key, transport="https",
    )
    token, _ttl = service.issue_grant(session["id"])
    return session, token


def test_https_idle_settings_default_and_minimum(monkeypatch):
    from app.config import get_settings

    monkeypatch.delenv("LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_IDLE_SECONDS", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_SESSIONS_PER_PROJECT", raising=False)
    settings = get_settings()
    assert settings.media_upload_https_idle_seconds == 3600
    assert settings.media_upload_https_sessions_per_project == 8
    monkeypatch.setenv("LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_IDLE_SECONDS", "30")
    assert get_settings().media_upload_https_idle_seconds == 60


def _read_chunks(path: Path, *, sample_rss=None):
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if sample_rss is not None:
                sample_rss()
            yield chunk


def _write_png(path: Path, size: int) -> str:
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    payload_size = size - 57
    assert payload_size > 0
    digest = hashlib.sha256()
    with path.open("wb") as stream:
        def write(data: bytes):
            stream.write(data)
            digest.update(data)

        write(signature)
        write(struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr)))
        write(struct.pack(">I", payload_size) + b"IDAT")
        crc = zlib.crc32(b"IDAT")
        block = bytes(1024 * 1024)
        remaining = payload_size
        while remaining:
            data = block[:min(len(block), remaining)]
            write(data)
            crc = zlib.crc32(data, crc)
            remaining -= len(data)
        write(struct.pack(">I", crc))
        write(struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND")))
    return digest.hexdigest()


def _write_mp4(path: Path, size: int) -> str:
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0x200)
    moov = struct.pack(">I4s", 8, b"moov")
    mdat_header = struct.pack(">I4s", size - 24, b"mdat")
    payload_size = size - len(ftyp) - len(moov) - len(mdat_header)
    digest = hashlib.sha256()
    with path.open("wb") as stream:
        for data in (ftyp, moov, mdat_header):
            stream.write(data)
            digest.update(data)
        block = bytes(1024 * 1024)
        remaining = payload_size
        while remaining:
            data = block[:min(len(block), remaining)]
            stream.write(data)
            digest.update(data)
            remaining -= len(data)
    return digest.hexdigest()


def _rss_bytes() -> int | None:
    status = Path("/proc/self/status")
    if not status.exists():
        return None
    for line in status.read_text(encoding="ascii").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None


def _streaming_asgi_put(app, grant: str, fixture: Path, size: int, sample_rss):
    path = f"/api/media/u/{grant}"
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "PUT", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", b"127.0.0.1"), (b"content-length", str(size).encode())],
        "client": ("127.0.0.1", 43123), "server": ("127.0.0.1", 8000),
    }
    messages = []
    with fixture.open("rb") as stream:
        async def receive():
            sample_rss()
            chunk = await asyncio.to_thread(stream.read, 1024 * 1024)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

        async def send(message):
            messages.append(message)

        asyncio.run(app(scope, receive, send))
    response = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    status = next(message["status"] for message in messages if message["type"] == "http.response.start")
    return status, response


def _allow_large_upload(monkeypatch, size):
    monkeypatch.setattr(uploads_module, "HTTPS_MAX_UPLOAD_BYTES", max(100_000_000, size))
    monkeypatch.setattr(uploads_module, "PROJECT_QUOTA_BYTES", max(200_000_000, size * 2))
    monkeypatch.setattr(uploads_module, "TENANT_QUOTA_BYTES", max(400_000_000, size * 4))
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)


@pytest.mark.large_upload
def test_25mb_png_streams_and_commits_with_matching_hash(direct_uploads, tmp_path, monkeypatch):
    service, _root = direct_uploads
    size = 25_000_000
    _allow_large_upload(monkeypatch, size)
    fixture = tmp_path / "25mb.png"
    expected_hash = _write_png(fixture, size)
    session, grant = _begin_https(service, size=size, sha256=expected_hash, content_type="image/png", name="large.png")

    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{grant}", content=_read_chunks(fixture), headers={"Content-Length": str(size)})

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["state"] == "completed" and result["media_id"]
    assert result["sha256"] == expected_hash
    assert service._final(session["id"]).stat().st_size == size
    print(f"server_sha256={result['sha256']} fixture_sha256={expected_hash}")


@pytest.mark.large_upload
def test_100mb_mp4_streams_with_bounded_rss(direct_uploads, tmp_path, monkeypatch):
    service, _root = direct_uploads
    size = 100_000_000
    _allow_large_upload(monkeypatch, size)
    fixture = tmp_path / "100mb.mp4"
    expected_hash = _write_mp4(fixture, size)
    session, grant = _begin_https(service, size=size, sha256=expected_hash, content_type="video/mp4", name="large.mp4")
    before = _rss_bytes()
    peak = [before or 0]
    largest_request_chunk = [0]
    original_writer = media_router.write_upload_stream

    async def observe_chunks(chunks):
        async for chunk in chunks:
            largest_request_chunk[0] = max(largest_request_chunk[0], len(chunk))
            yield chunk

    async def observed_writer(chunks, path, **kwargs):
        return await original_writer(observe_chunks(chunks), path, **kwargs)

    monkeypatch.setattr(media_router, "write_upload_stream", observed_writer)

    def sample_rss():
        current = _rss_bytes()
        if current is not None:
            peak[0] = max(peak[0], current)

    status, response_body = _streaming_asgi_put(_app(monkeypatch, service), grant, fixture, size, sample_rss)
    assert status == 200, response_body
    result = json.loads(response_body)
    assert result["state"] == "completed" and result["media_id"]
    assert result["sha256"] == expected_hash
    assert service._final(session["id"]).stat().st_size == size
    sample_rss()
    assert largest_request_chunk[0] <= 1024 * 1024
    from app.services.media_links import _managed_file_verified
    with service.store.connection() as db:
        metadata = json.loads(db.execute("SELECT metadata_json FROM platform_media WHERE id=?", (result["media_id"],)).fetchone()[0])
    assert _managed_file_verified(service._final(session["id"]), metadata, hash_content=False)
    if before is not None:
        assert peak[0] - before < 64 * 1024 * 1024
    print(f"server_sha256={result['sha256']} fixture_sha256={expected_hash} peak_rss_delta={peak[0] - before if before is not None else 'unavailable'}")


def test_large_https_range_download_does_not_hash_the_file(direct_uploads, tmp_path, monkeypatch):
    from app.services.media_links import MediaLinksService

    service, _root = direct_uploads
    size = uploads_module.MAX_EXPORT_BYTES + 1
    _allow_large_upload(monkeypatch, size)
    body = b"x" * size
    fixture = tmp_path / "large.txt"
    fixture.write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    _session, grant = _begin_https(service, size=size, sha256=digest, name="large.txt")

    with _client(monkeypatch, service) as client:
        uploaded = client.put(f"/api/media/u/{grant}", content=_read_chunks(fixture), headers={"Content-Length": str(size)})
        assert uploaded.status_code == 200, uploaded.text
        links = MediaLinksService(service.store, tenant_id="tenant-a")
        token = links.issue(uploaded.json()["media_id"], project_id="project-a", purpose="range-test")
        url = urlsplit(links.public_url(token, tenant_id="tenant-a"))

        import app.services.media_links as links_module
        real_sha256 = links_module.hashlib.sha256
        file_hashes = []

        def counting_sha256(*args, **kwargs):
            if not args:
                file_hashes.append(True)
            return real_sha256(*args, **kwargs)

        class Hashlib:
            sha256 = staticmethod(counting_sha256)

        monkeypatch.setattr(links_module, "hashlib", Hashlib)
        response = client.get(url.path + "?" + url.query, headers={"Range": "bytes=0-15"})

    assert response.status_code == 206
    assert response.content == body[:16]
    assert file_hashes == []


def test_expired_and_revoked_grants_write_nothing(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"x"
    digest = hashlib.sha256(body).hexdigest()
    expired, expired_token = _begin_https(service, size=1, sha256=digest, key="expired-key-01")
    with service.store.connection() as db, db:
        db.execute("UPDATE managed_upload_grants SET expires_at=0 WHERE upload_id=?", (expired["id"],))
    revoked, revoked_token = _begin_https(service, size=1, sha256=digest, key="revoked-key-01")
    service.cancel(revoked["id"])

    with _client(monkeypatch, service) as client:
        expired_response = client.put(f"/api/media/u/{expired_token}", content=body, headers={"Content-Length": "1"})
        revoked_response = client.put(f"/api/media/u/{revoked_token}", content=body, headers={"Content-Length": "1"})

    assert expired_response.status_code == 410
    assert revoked_response.status_code == 403
    assert not service._stage(expired["id"]).read_bytes()
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0


def test_content_length_retry_and_hash_failure_release_reservations(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    monkeypatch.setattr(uploads_module, "PROJECT_QUOTA_BYTES", 10)
    monkeypatch.setattr(uploads_module, "TENANT_QUOTA_BYTES", 10)
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)
    expected = hashlib.sha256(b"right").hexdigest()
    short, short_token = _begin_https(service, size=5, sha256=expected, key="short-key-001")
    mismatch, mismatch_token = _begin_https(service, size=5, sha256="0" * 64, key="hash-key-001")

    with _client(monkeypatch, service) as client:
        short_response = client.put(f"/api/media/u/{short_token}", content=b"bad", headers={"Content-Length": "3"})
        hash_response = client.put(f"/api/media/u/{mismatch_token}", content=b"wrong", headers={"Content-Length": "5"})

    assert short_response.status_code == 400
    assert hash_response.status_code == 409
    with service.store.connection() as db:
        rows = db.execute("SELECT id,state,reservation_active FROM managed_upload_sessions WHERE id IN (?,?)", (short["id"], mismatch["id"])).fetchall()
        states = {row["id"]: (row["state"], row["reservation_active"]) for row in rows}
        assert states == {short["id"]: ("prepared", 1), mismatch["id"]: ("failed", 0)}
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0
    assert service._stage(short["id"]).stat().st_size == 0
    assert not service._stage(mismatch["id"]).exists()

    released = service.begin(
        name="released.txt", size=5, sha256=expected, content_type="text/plain",
        idempotency_key="released-key-01", transport="https",
    )
    assert released["state"] == "prepared"


def test_wrong_content_length_keeps_grant_issued_for_correct_put(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"same grant, corrected length"
    session, token = _begin_https(
        service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="length-retry-key",
    )
    stage = service._stage(session["id"])
    with service.store.connection() as db:
        before_session = tuple(db.execute(
            "SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?",
            (session["id"],),
        ).fetchone())
        before_grant = tuple(db.execute(
            "SELECT state,attempt_updated_at FROM managed_upload_grants WHERE upload_id=?",
            (session["id"],),
        ).fetchone())
    before_stage = uploads_module._file_identity(stage)

    with _client(monkeypatch, service) as client:
        wrong = client.put(
            f"/api/media/u/{token}", content=b"bad", headers={"Content-Length": str(len(body) - 1)},
        )
        with service.store.connection() as db:
            after_session = tuple(db.execute(
                "SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?",
                (session["id"],),
            ).fetchone())
            after_grant = tuple(db.execute(
                "SELECT state,attempt_updated_at FROM managed_upload_grants WHERE upload_id=?",
                (session["id"],),
            ).fetchone())
        after_stage = uploads_module._file_identity(stage)
        correct = client.put(
            f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))},
        )

    assert wrong.status_code == 400
    assert (after_session, after_grant, after_stage) == (before_session, before_grant, before_stage)
    assert correct.status_code == 200 and correct.json()["sha256"] == hashlib.sha256(body).hexdigest()


def test_short_https_body_is_retryable(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    expected = hashlib.sha256(b"right").hexdigest()
    session, token = _begin_https(service, size=5, sha256=expected, key="short-body-key")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=b"bad", headers={"Content-Length": "5"})
    assert response.status_code == 400
    with service.store.connection() as db:
        row = db.execute("SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert (row["state"], row["received"], row["reservation_active"]) == ("prepared", 0, 1)
    assert grant["state"] == "revoked"
    assert service._stage(session["id"]).stat().st_size == 0


def test_same_https_idempotency_key_returns_same_session(direct_uploads):
    service, _root = direct_uploads
    digest = hashlib.sha256(b"same").hexdigest()
    first, _token = _begin_https(service, size=4, sha256=digest, key="same-key-001")
    second = service.begin(name="artifact", size=4, sha256=digest, content_type="text/plain",
                           idempotency_key="same-key-001", transport="https")
    assert second["id"] == first["id"]


def test_same_idempotency_key_with_different_parameters_conflicts(direct_uploads):
    service, _root = direct_uploads
    service.begin(name="artifact", size=4, sha256=hashlib.sha256(b"same").hexdigest(),
                  content_type="text/plain", idempotency_key="different-key-01", transport="https")
    with pytest.raises(PlatformConflictError, match="different upload"):
        service.begin(name="artifact", size=5, sha256=hashlib.sha256(b"other").hexdigest(),
                      content_type="text/plain", idempotency_key="different-key-01", transport="https")


def test_project_quota_refuses_reservation(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    monkeypatch.setattr(uploads_module, "PROJECT_QUOTA_BYTES", 4)
    monkeypatch.setattr(uploads_module, "TENANT_QUOTA_BYTES", 16)
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)
    with pytest.raises(PlatformConflictError, match="quota"):
        service.begin(name="large.txt", size=5, sha256=hashlib.sha256(b"12345").hexdigest(),
                      content_type="text/plain", idempotency_key="quota-key-001", transport="https")


def test_https_free_disk_floor_rejects_before_reservation(direct_uploads, monkeypatch):
    from types import SimpleNamespace

    service, _root = direct_uploads
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 100)
    monkeypatch.setattr(uploads_module.shutil, "disk_usage", lambda _path: SimpleNamespace(free=50))
    with pytest.raises(PlatformConflictError, match="free-space floor"):
        service.begin(name="disk.txt", size=10, sha256=hashlib.sha256(b"0123456789").hexdigest(),
                      content_type="text/plain", idempotency_key="disk-key-001", transport="https")
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM managed_upload_sessions").fetchone()[0] == 0


def test_existing_chunk_upload_remains_unchanged(direct_uploads):
    service, _root = direct_uploads
    body = b"small chunk upload"
    session = service.begin(name="small.txt", size=len(body), sha256=hashlib.sha256(body).hexdigest(),
                            content_type="text/plain", idempotency_key="chunk-key-001")
    import base64

    service.append(session["id"], 0, base64.b64encode(body).decode("ascii"))
    result = service.finalize(session["id"], session["sha256"])
    assert result["state"] == "completed" and "transport" not in result
    assert service._final(session["id"]).read_bytes() == body
    with service.store.connection() as db:
        assert db.execute("SELECT transport FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()[0] == "mcp_chunks"


def test_upload_begin_schema_uses_configured_https_ceiling(direct_uploads, monkeypatch):
    from types import SimpleNamespace
    from app.services.core_tools import CoreToolRuntime
    from app.services.media_tools import register_media_tools
    import app.services.media_tools as media_tools

    service, _root = direct_uploads
    monkeypatch.setattr(media_tools, "get_settings", lambda: SimpleNamespace(media_upload_https_max_bytes=1234))
    runtime = CoreToolRuntime(store=service.store)
    register_media_tools(runtime)
    definition = next(item for item in runtime.definitions() if item.name == "media.upload_begin")
    assert definition.input_schema["properties"]["size"]["maximum"] == 1234
    content_types = set(definition.input_schema["properties"]["content_type"]["enum"])
    assert {"image/jpeg", "image/webp"} <= content_types
    assert "image/jpeg" not in uploads_module.CHUNK_UPLOAD_CONTENT_TYPES
    assert {"image/jpeg", "image/webp"} <= uploads_module.HTTPS_UPLOAD_CONTENT_TYPES


def test_upload_begin_https_tool_returns_fresh_put_url_after_retry(direct_uploads, monkeypatch):
    from app.services.core_tools import CoreToolRuntime
    from app.services.media_tools import register_media_tools
    from app.services.platform_capabilities import CapabilityActor
    import app.services.media_tools as media_tools

    service, _root = direct_uploads
    monkeypatch.setattr(media_tools, "_project", lambda _actor, _requested: ("tenant-a", "project-a"))
    runtime = CoreToolRuntime(store=service.store)
    register_media_tools(runtime)
    actor = CapabilityActor("client-a", "Client", "mcp", "custom", frozenset({"media:create", "media:read"}),
                            tenant_id="tenant-a", project_ids=("project-a",))
    body = b"x"
    args = {
        "name": "small.txt", "size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "content_type": "text/plain",
        "idempotency_key": "tool-key-001", "transport": "https", "client_put": True,
    }
    result = runtime.invoke("media.upload_begin", actor, args)
    assert result["upload_page_url"].startswith("https://lynewright.test/settings/media?")
    assert "/api/media/u/" in result["put_url"] and result["expires_in_seconds"] == 900
    token = urlsplit(result["put_url"]).path.rsplit("/", 1)[-1]
    original_writer = media_router.write_upload_stream

    async def interrupted(chunks, path, **_kwargs):
        async for chunk in chunks:
            path.write_bytes(chunk[:1])
            raise OSError("simulated client disconnect")
        raise AssertionError("expected an upload chunk")

    monkeypatch.setattr(media_router, "write_upload_stream", interrupted)
    with _client(monkeypatch, service) as client:
        failed = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
        assert failed.status_code == 500
        retry = runtime.invoke("media.upload_begin", actor, args)
        assert retry["id"] == result["id"] and retry["put_url"] != result["put_url"]
        fresh_token = urlsplit(retry["put_url"]).path.rsplit("/", 1)[-1]
        monkeypatch.setattr(media_router, "write_upload_stream", original_writer)
        committed = client.put(
            f"/api/media/u/{fresh_token}", content=body, headers={"Content-Length": str(len(body))},
        )

    assert committed.status_code == 200
    assert committed.json()["sha256"] == args["sha256"]
    with service.store.connection() as db:
        grants = db.execute(
            "SELECT token_hash,state FROM managed_upload_grants WHERE upload_id=? ORDER BY created_at,id",
            (result["id"],),
        ).fetchall()
    hashes = {row["token_hash"]: row["state"] for row in grants}
    assert hashes[hashlib.sha256(token.encode()).hexdigest()] == "revoked"
    assert hashes[hashlib.sha256(fresh_token.encode()).hexdigest()] == "used"
    assert token not in str(grants) and fresh_token not in str(grants)
    status = runtime.invoke("media.transfer_status", actor, {"upload_id": result["id"]})
    assert status["received_bytes"] == len(body)


def test_delete_grant_cancels_and_releases_reservation(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    session, token = _begin_https(service, size=1, sha256=hashlib.sha256(b"x").hexdigest(), key="delete-key-01")
    with _client(monkeypatch, service) as client:
        response = client.delete(f"/api/media/u/{token}")
    assert response.status_code == 200 and response.json()["state"] == "cancelled"
    with service.store.connection() as db:
        row = db.execute("SELECT reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
    assert row["reservation_active"] == 0


def test_S1_used_grant_retries_only_the_committed_bytes(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"first"
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="retry-key-001")
    with _client(monkeypatch, service) as client:
        first = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
        same = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
        changed = client.put(f"/api/media/u/{token}", content=b"other", headers={"Content-Length": str(len(body))})
    assert first.status_code == 200 and same.status_code == 200
    assert same.json()["media_id"] == first.json()["media_id"]
    assert changed.status_code == 409
    with service.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM platform_media WHERE project_id='project-a'").fetchone()[0] == 1
        metadata_json = db.execute(
            "SELECT metadata_json FROM platform_media WHERE id=?", (first.json()["media_id"],),
        ).fetchone()[0]
    metadata = json.loads(metadata_json)
    assert metadata["transfer"] == "mcp_upload" and metadata["transport"] == "https"
    assert service._final(session["id"]).read_bytes() == body


def test_S2_oversize_content_length_is_rejected_before_body_read(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    session, token = _begin_https(service, size=1_000_000, sha256="0" * 64, key="oversize-key-01")
    consumed = []

    def body():
        consumed.append(True)
        yield b"x" * 5_000_000

    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body(), headers={"Content-Length": "5000000"})
    assert response.status_code == 413
    assert consumed == []
    assert service._stage(session["id"]).exists()
    assert service._stage(session["id"]).stat().st_size == 0
    with service.store.connection() as db:
        row = db.execute("SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
    assert (row["state"], row["received"], row["reservation_active"]) == ("prepared", 0, 1)


def test_S3_expired_abandoned_sessions_are_recovered_and_staging_removed(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    monkeypatch.setattr(uploads_module, "MAX_ACTIVE_HTTPS_PROJECT_UPLOADS", 10)
    sessions = [
        service.begin(name=f"unused-{n}.txt", size=1, sha256="0" * 64, content_type="text/plain",
                      idempotency_key=f"unused-key-{n:04d}", transport="https")
        for n in range(10)
    ]
    for session in sessions:
        service.issue_grant(session["id"])
    with service.store.connection() as db, db:
        db.execute("UPDATE managed_upload_sessions SET expires_at=0 WHERE transport='https'")
    with service.store.connection() as db:
        assert db.execute("SELECT MIN(expires_at) FROM managed_upload_sessions WHERE transport='https'").fetchone()[0] == 0
    recovered = ManagedUploads.recover(service.store, now=lambda: service.now() + 5, grace_seconds=0)
    assert recovered["removed"] >= 10
    assert sum(path.stat().st_size for path in service.staging.glob("*.part")) == 0
    with service.store.connection() as db:
        rows = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE transport='https'").fetchall()
    assert len(rows) == 10 and all(row["state"] == "expired" and row["reservation_active"] == 0 for row in rows)


def test_https_idle_expiry_releases_abandoned_sessions_and_reuses_expired_idempotency(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    monkeypatch.setattr(uploads_module, "HTTPS_IDLE_SECONDS", 60)
    monkeypatch.setattr(uploads_module, "MAX_ACTIVE_HTTPS_PROJECT_UPLOADS", 2)
    monkeypatch.setattr(uploads_module, "PROJECT_QUOTA_BYTES", 2)
    monkeypatch.setattr(uploads_module, "TENANT_QUOTA_BYTES", 2)
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)
    now = [1_000.0]
    clocked = ManagedUploads(service.store, "tenant-a", "project-a", "client-a", now=lambda: now[0])
    digest = hashlib.sha256(b"x").hexdigest()
    first = clocked.begin(name="unused-1.txt", size=1, sha256=digest, content_type="text/plain",
                          idempotency_key="idle-unused-001", transport="https")
    second = clocked.begin(name="unused-2.txt", size=1, sha256=digest, content_type="text/plain",
                           idempotency_key="idle-unused-002", transport="https")
    clocked.issue_grant(first["id"])
    clocked.issue_grant(second["id"])
    assert first["expires_at"] == now[0] + 60
    with pytest.raises(PlatformConflictError, match=r"2 HTTPS uploads are open.*unused uploads expire after 60 seconds"):
        clocked.begin(name="blocked.txt", size=1, sha256=digest, content_type="text/plain",
                      idempotency_key="idle-blocked-001", transport="https")

    now[0] += 61
    ManagedUploads.recover(service.store, now=lambda: now[0], grace_seconds=0)
    with service.store.connection() as db:
        rows = db.execute(
            "SELECT id,state,reservation_active FROM managed_upload_sessions WHERE id IN (?,?)",
            (first["id"], second["id"]),
        ).fetchall()
        grants = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id IN (?,?)", (first["id"], second["id"])).fetchall()
    assert all(row["state"] == "expired" and row["reservation_active"] == 0 for row in rows), [
        (row["state"], row["reservation_active"]) for row in rows
    ]
    assert len(grants) == 2 and all(row["state"] == "revoked" for row in grants)

    repeated = clocked.begin(name="unused-1.txt", size=1, sha256=digest, content_type="text/plain",
                             idempotency_key="idle-unused-001", transport="https")
    assert repeated["id"] == first["id"] and repeated["state"] == "expired"
    reopened = clocked.begin(name="reopened.txt", size=1, sha256=digest, content_type="text/plain",
                             idempotency_key="idle-reopened-001", transport="https")
    assert reopened["state"] == "prepared"


def test_https_idle_extension_cap_active_completion_and_chunk_ttl(direct_uploads, monkeypatch):
    import base64

    service, _root = direct_uploads
    monkeypatch.setattr(uploads_module, "HTTPS_IDLE_SECONDS", 60)
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)
    body = b"ab"
    digest = hashlib.sha256(body).hexdigest()
    now = [2_000_000.0]
    clocked = ManagedUploads(service.store, "tenant-a", "project-a", "client-a", now=lambda: now[0])
    session = clocked.begin(name="slow.txt", size=2, sha256=digest, content_type="text/plain",
                            idempotency_key="idle-slow-001", transport="https")
    assert session["expires_at"] == now[0] + 60
    now[0] += 50
    token, _ttl = clocked.issue_grant(session["id"])
    with service.store.connection() as db:
        assert db.execute("SELECT expires_at FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()[0] == now[0] + 60
    now[0] += 50
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    clocked.claim_grant(token_hash)
    with service.store.connection() as db:
        assert db.execute("SELECT expires_at FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()[0] == now[0] + 60

    now[0] += 61
    clocked._stage(session["id"]).write_bytes(body[:1])
    clocked.update_https_progress(session["id"], token_hash, 1)
    with service.store.connection() as db:
        row = db.execute("SELECT expires_at FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
    assert row["expires_at"] == now[0] + 60
    ManagedUploads.recover(service.store, now=lambda: now[0] + 1, grace_seconds=0)
    with service.store.connection() as db:
        row = db.execute("SELECT state FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert (row["state"], grant["state"]) == ("prepared", "in_progress")

    cap = session["created_at"] + uploads_module.SESSION_SECONDS
    now[0] = cap - 10
    clocked._stage(session["id"]).write_bytes(body)
    clocked.update_https_progress(session["id"], token_hash, len(body))
    now[0] = cap + 5
    clocked.update_https_progress(session["id"], token_hash, len(body))
    with service.store.connection() as db:
        assert db.execute("SELECT expires_at FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()[0] == cap
    ManagedUploads.recover(service.store, now=lambda: now[0], grace_seconds=0)
    identity = uploads_module._file_identity(clocked._stage(session["id"]))
    committed = clocked.commit_https(session["id"], token_hash, digest, identity)
    assert committed["state"] == "completed"

    chunk = clocked.begin(name="chunk.txt", size=1, sha256=hashlib.sha256(b"x").hexdigest(),
                          content_type="text/plain", idempotency_key="idle-chunk-001")  # gitleaks:allow
    chunk_expiry = chunk["expires_at"]
    clocked.append(chunk["id"], 0, base64.b64encode(b"x").decode())
    with service.store.connection() as db:
        row = db.execute("SELECT expires_at FROM managed_upload_sessions WHERE id=?", (chunk["id"],)).fetchone()
    assert chunk_expiry == chunk["created_at"] + uploads_module.SESSION_SECONDS == row["expires_at"]


def test_S4_project_a_media_reference_is_rejected_in_project_b(direct_uploads, monkeypatch):
    from app.services.project_workspaces import ProjectWorkspaces

    service, _root = direct_uploads
    body = b"project scoped media"
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="scope-key-001")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 200
    workspace = ProjectWorkspaces(service.store, "tenant-a", "project-b", "client-a")
    workspace_id = workspace.create("Foreign media ref")["workspace_id"]
    with pytest.raises(PlatformNotFoundError, match="not found"):
        workspace.prepare(workspace_id, 0, [{"path": "video.mp4", "before_sha256": None, "media_id": response.json()["media_id"]}], media_read=True)


def test_S5_png_cannot_be_declared_as_mp4(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    body = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b"")
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), content_type="video/mp4", key="spoof-key-001")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 415
    assert not service._stage(session["id"]).exists()
    with service.store.connection() as db:
        row = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0
    assert (row["state"], row["reservation_active"]) == ("failed", 0)


def test_https_jpeg_and_webp_commit_and_malformed_images_are_rejected(direct_uploads, monkeypatch, tmp_path):
    import runpy

    service, _root = direct_uploads
    smoke = runpy.run_path(str(Path(__file__).resolve().parents[3] / "scripts" / "direct_upload_smoke.py"))
    images = {}
    for content_type in ("image/jpeg", "image/webp"):
        path = tmp_path / ("sample.jpg" if content_type == "image/jpeg" else "sample.webp")
        smoke["_write_generated"](path, 4096, content_type)
        assert path.stat().st_size == 4096
        images[content_type] = path.read_bytes()

    def begin_and_put(client, body, content_type, key):
        session, token = _begin_https(
            service, size=len(body), sha256=hashlib.sha256(body).hexdigest(),
            content_type=content_type, key=key, name="image-test",
        )
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
        return session, response

    with _client(monkeypatch, service) as client:
        for content_type, body in images.items():
            session, response = begin_and_put(client, body, content_type, f"valid-{content_type[-4:]}-001")
            assert response.status_code == 200
            with service.store.connection() as db:
                media = db.execute("SELECT content_type FROM platform_media WHERE id=?", (response.json()["media_id"],)).fetchone()
                row = db.execute("SELECT state FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
            assert media["content_type"] == content_type and row["state"] == "completed"

        jpeg, webp = images["image/jpeg"], images["image/webp"]
        oversized_jpeg = bytearray(jpeg)
        sof = oversized_jpeg.index(b"\xff\xc0")
        oversized_jpeg[sof + 7:sof + 9] = struct.pack(">H", 16385)
        truncated_webp = bytearray(webp[:25])
        truncated_webp[4:8] = struct.pack("<I", len(truncated_webp) - 8)
        wrong_riff_size = bytearray(webp)
        wrong_riff_size[4:8] = struct.pack("<I", len(wrong_riff_size) - 9)
        invalid = (
            (jpeg, "image/webp"), (jpeg, "image/png"), (webp, "image/jpeg"), (webp, "image/png"),
            (jpeg[:-2], "image/jpeg"), (bytes(truncated_webp), "image/webp"),
            (bytes(oversized_jpeg), "image/jpeg"), (bytes(wrong_riff_size), "image/webp"),
            (jpeg + b"trailing garbage", "image/jpeg"),
        )
        for index, (body, content_type) in enumerate(invalid):
            session, response = begin_and_put(client, body, content_type, f"invalid-image-{index:03d}")
            assert response.status_code == 415
            with service.store.connection() as db:
                row = db.execute(
                    "SELECT state,reservation_active,media_id FROM managed_upload_sessions WHERE id=?", (session["id"],),
                ).fetchone()
                assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 2
            assert (row["state"], row["reservation_active"], row["media_id"]) == ("failed", 0, None)
            assert not service._stage(session["id"]).exists() and not service._final(session["id"]).exists()


def test_S6_stream_failure_is_retryable_and_commits_with_the_declared_hash(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"retry after a dropped connection"
    monkeypatch.setattr(uploads_module, "PROJECT_QUOTA_BYTES", len(body))
    monkeypatch.setattr(uploads_module, "TENANT_QUOTA_BYTES", len(body))
    monkeypatch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)
    expected = hashlib.sha256(body).hexdigest()
    session, token = _begin_https(service, size=len(body), sha256=expected, key="disconnect-key-01")

    async def interrupted(chunks, path, **kwargs):
        async for chunk in chunks:
            path.write_bytes(chunk[:4])
            kwargs["progress"](4)
            raise OSError("simulated client disconnect")
        raise AssertionError("expected an upload chunk")

    original_writer = media_router.write_upload_stream
    monkeypatch.setattr(media_router, "write_upload_stream", interrupted)
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 500
    with service.store.connection() as db:
        row = db.execute("SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert (row["state"], row["received"], row["reservation_active"]) == ("prepared", 0, 1)
    assert grant["state"] == "revoked"
    assert service._stage(session["id"]).exists() and service._stage(session["id"]).stat().st_size == 0
    recovered = ManagedUploads.recover(service.store)
    assert recovered["failed"] == 0 and recovered["unavailable"] == 0
    with service.store.connection() as db:
        recovered_row = db.execute("SELECT state,received FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
    assert (recovered_row["state"], recovered_row["received"]) == ("prepared", 0)

    with pytest.raises(PlatformConflictError, match="quota"):
        service.begin(name="blocked.txt", size=1, sha256="0" * 64, content_type="text/plain",
                      idempotency_key="blocked-key-01", transport="https")

    monkeypatch.setattr(media_router, "write_upload_stream", original_writer)
    fresh_token, _ttl = service.issue_grant(session["id"])
    with _client(monkeypatch, service) as client:
        committed = client.put(
            f"/api/media/u/{fresh_token}", content=body, headers={"Content-Length": str(len(body))},
        )
    assert committed.status_code == 200
    assert committed.json()["sha256"] == expected


def test_cancelled_session_does_not_mask_retryable_upload_error(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"body declared before cancellation"
    session, token = _begin_https(
        service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="cancel-during-put",
    )

    async def cancel_before_short_body_error(_chunks, _path, **_kwargs):
        service.cancel(session["id"])
        raise PlatformValidationError("Upload size does not match its declaration.")

    monkeypatch.setattr(media_router, "write_upload_stream", cancel_before_short_body_error)
    with _client(monkeypatch, service) as client:
        response = client.put(
            f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Upload size does not match its declaration."
    with service.store.connection() as db:
        row = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert (row["state"], row["reservation_active"], grant["state"]) == ("cancelled", 0, "revoked")
    assert not service._stage(session["id"]).exists()


def test_S7_streamed_overrun_is_terminal(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    session, token = _begin_https(service, size=5, sha256="0" * 64, key="overrun-key-01")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=b"123456", headers={"Content-Length": "5"})
    assert response.status_code == 413
    with service.store.connection() as db:
        row = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        assert db.execute("SELECT COUNT(*) FROM platform_media").fetchone()[0] == 0
    assert (row["state"], row["reservation_active"]) == ("failed", 0)
    assert not service._stage(session["id"]).exists()


def test_cheap_recovery_does_not_hash_completed_https_files(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"healthy upload"
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="cheap-ok-key-01")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 200

    def unexpected_hash(_path):
        raise AssertionError("cheap recovery must not read completed HTTPS bytes")

    monkeypatch.setattr(uploads_module, "_hash_file", unexpected_hash)
    outcome = ManagedUploads.recover(service.store, verify_completed_https=False)
    assert outcome["failed"] == 0 and outcome["unavailable"] == 0
    assert service._final(session["id"]).stat().st_size == len(body)


def test_cheap_recovery_fails_a_truncated_completed_https_file(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"healthy upload"
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="cheap-short-key")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 200
    service._final(session["id"]).write_bytes(body[:-1])

    outcome = ManagedUploads.recover(service.store, verify_completed_https=False)
    with service.store.connection() as db:
        row = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        media = db.execute("SELECT deleted_at FROM platform_media WHERE id=?", (response.json()["media_id"],)).fetchone()
    assert outcome["failed"] == 1
    assert (row["state"], row["reservation_active"]) == ("failed", 0)
    assert media["deleted_at"] is not None


def test_full_recovery_fails_same_size_corrupted_completed_https_file(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"healthy upload"
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="full-corrupt-key")
    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 200
    service._final(session["id"]).write_bytes(b"x" * len(body))

    outcome = ManagedUploads.recover(service.store)
    with service.store.connection() as db:
        row = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        media = db.execute("SELECT deleted_at FROM platform_media WHERE id=?", (response.json()["media_id"],)).fetchone()
    assert outcome["failed"] == 1
    assert (row["state"], row["reservation_active"]) == ("failed", 0)
    assert media["deleted_at"] is not None


def test_https_recovery_commits_a_renamed_file_after_process_crash(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    now = [100_000.0]
    service = ManagedUploads(service.store, "tenant-a", "project-a", "client-a", now=lambda: now[0])
    body = b"recover after rename"
    session = service.begin(name="recover.txt", size=len(body), sha256=None, content_type="text/plain",
                            idempotency_key="recover-key-001", transport="https")
    token, _ttl = service.issue_grant(session["id"])
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    service.claim_grant(token_hash)
    service._stage(session["id"]).write_bytes(body)
    service.update_https_progress(session["id"], token_hash, len(body))
    digest = hashlib.sha256(body).hexdigest()
    identity = uploads_module._file_identity(service._stage(session["id"]))
    original = uploads_module.fsync_directory

    def crash_after_rename(path):
        if path == service.root:
            raise OSError("simulated process crash after rename")
        original(path)

    monkeypatch.setattr(uploads_module, "fsync_directory", crash_after_rename)
    with pytest.raises(OSError, match="process crash"):
        service.commit_https(session["id"], token_hash, digest, identity)
    monkeypatch.setattr(uploads_module, "fsync_directory", original)
    now[0] += uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 1
    ManagedUploads.recover(service.store, now=lambda: now[0], grace_seconds=0)
    with service.store.connection() as db:
        row = db.execute("SELECT state,sha256,media_id FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert row["state"] == "completed" and row["sha256"] == digest and row["media_id"]
    assert grant["state"] == "used"


def _assert_recovered_media_files_are_complete(service):
    with service.store.connection() as db:
        rows = db.execute("SELECT metadata_json FROM platform_media WHERE tenant_id=?", (service.tenant_id,)).fetchall()
    for row in rows:
        metadata = json.loads(row["metadata_json"])
        size, digest, _identity = uploads_module._hash_file(service.root / metadata["stored_as"])
        assert (size, digest) == (metadata["bytes"], metadata["sha256"])
    return len(rows)


def test_T13a_recovery_resets_partial_https_attempt_for_a_full_put(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"complete body after restart"
    expected = hashlib.sha256(body).hexdigest()
    session, token = _begin_https(service, size=len(body), sha256=expected, key="t13a-mid-body")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    service.claim_grant(token_hash)
    received = 8
    service._stage(session["id"]).write_bytes(body[:received] + b"unrecorded")
    service.update_https_progress(session["id"], token_hash, received)

    now = service.now() + uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 5
    outcome = ManagedUploads.recover(service.store, now=lambda: now, grace_seconds=0)
    with service.store.connection() as db:
        row = db.execute("SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert outcome["failed"] == 0 and outcome["unavailable"] == 0
    assert (row["state"], row["received"], row["reservation_active"], grant["state"]) == ("prepared", received, 1, "issued")
    assert service._stage(session["id"]).read_bytes() == body[:received]
    assert _assert_recovered_media_files_are_complete(service) == 0

    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 200 and response.json()["sha256"] == expected
    assert service._final(session["id"]).read_bytes() == body
    assert _assert_recovered_media_files_are_complete(service) == 1


def test_T13b_recovery_finishes_https_commit_after_stage_rename(direct_uploads):
    service, _root = direct_uploads
    body = b"renamed before database commit"
    digest = hashlib.sha256(body).hexdigest()
    session, token = _begin_https(service, size=len(body), sha256=digest, key="t13b-after-rename")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    service.claim_grant(token_hash)
    service._stage(session["id"]).write_bytes(body)
    service.update_https_progress(session["id"], token_hash, len(body))
    service._stage(session["id"]).replace(service._final(session["id"]))

    now = service.now() + uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 5
    outcome = ManagedUploads.recover(service.store, now=lambda: now, grace_seconds=0)
    with service.store.connection() as db:
        row = db.execute("SELECT state,sha256,media_id FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        count = db.execute("SELECT COUNT(*) FROM platform_media WHERE tenant_id=?", (service.tenant_id,)).fetchone()[0]
    assert outcome["failed"] == 0 and outcome["unavailable"] == 0
    assert row["state"] == "completed" and row["sha256"] == digest and row["media_id"]
    assert count == 1 and _assert_recovered_media_files_are_complete(service) == 1


def test_T13c_recovery_leaves_committed_https_upload_unchanged_and_used_grant_replays(direct_uploads, monkeypatch):
    service, _root = direct_uploads
    body = b"already committed before restart"
    digest = hashlib.sha256(body).hexdigest()
    session, token = _begin_https(service, size=len(body), sha256=digest, key="t13c-after-commit")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    service.claim_grant(token_hash)
    service._stage(session["id"]).write_bytes(body)
    service.update_https_progress(session["id"], token_hash, len(body))
    identity = uploads_module._file_identity(service._stage(session["id"]))
    committed = service.commit_https(session["id"], token_hash, digest, identity)

    def snapshot():
        with service.store.connection() as db:
            session_row = tuple(db.execute("SELECT state,received,reservation_active,sha256,media_id FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone())
            grant_state = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()[0]
            media = [tuple(row) for row in db.execute("SELECT id,metadata_json FROM platform_media WHERE tenant_id=?", (service.tenant_id,))]
        return session_row, grant_state, media

    before = snapshot()
    now = service.now() + uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 5
    outcome = ManagedUploads.recover(service.store, now=lambda: now, grace_seconds=0)
    assert outcome["failed"] == 0 and outcome["unavailable"] == 0 and snapshot() == before
    assert _assert_recovered_media_files_are_complete(service) == 1

    with _client(monkeypatch, service) as client:
        response = client.put(f"/api/media/u/{token}", content=body, headers={"Content-Length": str(len(body))})
    assert response.status_code == 200 and response.json()["media_id"] == committed["media_id"]
    assert snapshot() == before and _assert_recovered_media_files_are_complete(service) == 1


def test_T13d_recovery_fails_prepared_https_upload_with_missing_partial_stage(direct_uploads):
    service, _root = direct_uploads
    body = b"partial body expected on disk"
    session, token = _begin_https(service, size=len(body), sha256=hashlib.sha256(body).hexdigest(), key="t13d-missing-stage")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    service.claim_grant(token_hash)
    received = 7
    service._stage(session["id"]).write_bytes(body[:received])
    service.update_https_progress(session["id"], token_hash, received)
    service._stage(session["id"]).unlink()

    now = service.now() + uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 5
    outcome = ManagedUploads.recover(service.store, now=lambda: now, grace_seconds=0)
    with service.store.connection() as db:
        row = db.execute("SELECT state,received,reservation_active FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
        grant = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (session["id"],)).fetchone()
    assert outcome["failed"] == 1 and outcome["unavailable"] == 0
    assert (row["state"], row["received"], row["reservation_active"], grant["state"]) == ("failed", received, 0, "revoked")
    assert _assert_recovered_media_files_are_complete(service) == 0
