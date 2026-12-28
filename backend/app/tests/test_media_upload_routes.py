from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.media_links as media_links
import app.routers.media_uploads as media_uploads
from app.security import require_tenant_context
from app.services.managed_uploads import ManagedUploads
from app.services.platform_services import PlatformStore


class _Limiter:
    def consume(self, **_kwargs):
        return True


@pytest.fixture
def upload_routes(tmp_path, monkeypatch):
    media_root = tmp_path / "media"
    media_root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(media_root))
    database = tmp_path / "uploads.sqlite3"

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    ManagedUploads(store, "tenant-a", "project-a", "fixture")
    monkeypatch.setattr(media_uploads, "PlatformStore", lambda: store)
    monkeypatch.setattr(media_links, "PlatformStore", lambda: store)
    monkeypatch.setattr(media_uploads, "require_project_in_tenant", lambda **_kwargs: {})
    import app.services.rate_limiter as rate_limiter
    monkeypatch.setattr(rate_limiter, "get_rate_limiter", lambda: _Limiter())

    app = FastAPI()
    app.include_router(media_uploads.router)
    app.include_router(media_links.router)
    app.dependency_overrides[require_tenant_context] = lambda: {
        "tenant_id": "tenant-a", "user_id": 17, "role": "admin", "synthetic": False,
    }
    with TestClient(app) as client:
        yield client, store, app


def _start(client: TestClient, *, project_id="project-a"):
    return client.post(
        f"/api/projects/{project_id}/media/uploads",
        json={
            "name": "hello.txt", "size": 5, "content_type": "text/plain",
            "idempotency_key": "dashboard-upload-01",
        },
        headers={"Authorization": "Bearer dashboard-session"},
    )


def _assert_token_only_in_put_path(response_body: dict, caplog) -> None:
    token = response_body["put_path"].rsplit("/", 1)[-1]
    assert json.dumps(response_body).count(token) == 1
    assert token not in caplog.text


def test_dashboard_upload_begin_put_and_status(upload_routes, caplog):
    client, _store, _app = upload_routes
    payload = b"hello"
    started = _start(client)
    assert started.status_code == 200
    body = started.json()
    _assert_token_only_in_put_path(body, caplog)
    assert body["max_upload_bytes"] == media_uploads.HTTPS_MAX_UPLOAD_BYTES
    assert body["allowed_content_types"] == sorted(media_uploads.HTTPS_UPLOAD_CONTENT_TYPES)

    uploaded = client.put(body["put_path"], content=payload)
    assert uploaded.status_code == 200
    result = uploaded.json()
    assert result["state"] == "completed"
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()

    status = client.get(f"/api/projects/project-a/media/uploads/{body['id']}")
    assert status.status_code == 200
    assert status.json()["received"] == len(payload)
    assert status.json()["media_id"] == result["media_id"]
    assert status.json()["sha256"] == result["sha256"]
    assert status.json()["max_upload_bytes"] == media_uploads.HTTPS_MAX_UPLOAD_BYTES
    assert status.json()["allowed_content_types"] == sorted(media_uploads.HTTPS_UPLOAD_CONTENT_TYPES)


def test_upload_policy_returns_https_limits(upload_routes):
    client, _store, _app = upload_routes
    response = client.get("/api/media/uploads/policy", headers={"Authorization": "Bearer dashboard-session"})
    assert response.status_code == 200
    assert response.json() == {
        "max_upload_bytes": media_uploads.HTTPS_MAX_UPLOAD_BYTES,
        "allowed_content_types": sorted(media_uploads.HTTPS_UPLOAD_CONTENT_TYPES),
    }


def test_dashboard_grants_upload_created_by_another_subject(upload_routes, caplog):
    client, store, _app = upload_routes
    owner = ManagedUploads(store, "tenant-a", "project-a", "mcp-client\x1fassistant-7")
    session = owner.begin(
        name="hello.txt", size=5, sha256=None, content_type="text/plain",
        idempotency_key="mcp-upload-key-01", transport="https",
    )

    response = client.post(
        f"/api/projects/project-a/media/uploads/{session['id']}/grant",
        headers={"Authorization": "Bearer dashboard-session"},
    )
    assert response.status_code == 200
    body = response.json()
    _assert_token_only_in_put_path(body, caplog)
    uploaded = client.put(body["put_path"], content=b"hello")
    assert uploaded.status_code == 200
    assert uploaded.json()["state"] == "completed"


def test_upload_status_hides_sessions_in_another_project(upload_routes):
    client, _store, _app = upload_routes
    body = _start(client).json()
    response = client.get(f"/api/projects/project-b/media/uploads/{body['id']}")
    assert response.status_code == 404


def test_upload_routes_require_admin_role(upload_routes):
    client, _store, app = upload_routes
    app.dependency_overrides[require_tenant_context] = lambda: {
        "tenant_id": "tenant-a", "user_id": 18, "role": "viewer", "synthetic": False,
    }
    response = _start(client)
    assert response.status_code == 403
