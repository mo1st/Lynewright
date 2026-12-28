from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.routers.media_library as media_library
import app.routers.media_links as media_links
import app.routers.media_uploads as media_uploads
from app.security import require_tenant_context
from app.services.core_tools import CoreToolRuntime
from app.services.integration_capabilities import IntegrationAuthorizationService
from app.services.integration_registry import IntegrationRegistry
from app.services.integration_sdk import IntegrationSDKFactory
from app.services.managed_uploads import ManagedUploads
from app.services.media_links import MediaLinksService
from app.services.media_tools import register_media_tools
from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService
from app.services.platform_services import PlatformConflictError, PlatformStore
from app.services.workspace_exports import create_workspace_media
from app.services.workspace_tools import register_workspace_tools

TENANT = "ten_default"
PROJECT = "project-a"


class _Limiter:
    def consume(self, **_kwargs):
        return True


def _jpeg_with_scan(size: int) -> bytes:
    prefix = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    suffix = b"\xff\xd9"
    scan_size = size - len(prefix) - len(suffix)
    pattern = b"\x00lynewright"
    return prefix + (pattern * (scan_size // len(pattern) + 1))[:scan_size] + suffix


def test_dashboard_and_mcp_https_uploads_flow_through_workspace_and_media_services(tmp_path, monkeypatch):
    media_root = tmp_path / "media"
    media_root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(media_root))
    database = tmp_path / "transfer-e2e.sqlite3"

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    ManagedUploads(store, TENANT, PROJECT, "schema-init")
    with store.connection() as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS tenant_projects (
            project_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(tenant_id,name))""")
        db.execute("INSERT INTO tenant_projects (project_id,tenant_id,name) VALUES (?,?,?)", (PROJECT, TENANT, "Project A"))

    monkeypatch.setattr(media_uploads, "PlatformStore", lambda: store)
    monkeypatch.setattr(media_uploads, "require_project_in_tenant", lambda **_kwargs: None)
    monkeypatch.setattr(media_links, "PlatformStore", lambda: store)
    monkeypatch.setattr(media_library, "PlatformStore", lambda: store)
    import app.services.rate_limiter as rate_limiter
    import app.services.media_tools as media_tools
    import app.services.workspace_tools as workspace_tools
    monkeypatch.setattr(rate_limiter, "get_rate_limiter", lambda: _Limiter())
    scope = lambda actor, requested: (actor.tenant_id or TENANT, requested or PROJECT)
    monkeypatch.setattr(media_tools, "_project", scope)
    monkeypatch.setattr(workspace_tools, "_project", scope)

    app = FastAPI()
    app.include_router(media_uploads.router)
    app.include_router(media_links.router)
    app.include_router(media_library.router)
    app.dependency_overrides[require_tenant_context] = lambda: {
        "tenant_id": TENANT, "user_id": 17, "role": "admin", "synthetic": False,
    }

    with TestClient(app) as client:
        image = _jpeg_with_scan(8_000_001)
        image_hash = hashlib.sha256(image).hexdigest()
        started = client.post(
            f"/api/projects/{PROJECT}/media/uploads",
            json={"name": "large.jpg", "size": len(image), "content_type": "image/jpeg",
                  "sha256": image_hash, "idempotency_key": "dashboard-large-jpeg-01"},
        )
        assert started.status_code == 200, started.text
        uploaded = client.put(
            started.json()["put_path"], content=image,
            headers={"Content-Length": str(len(image))},
        )
        assert uploaded.status_code == 200, uploaded.text
        media_id = uploaded.json()["media_id"]
        assert uploaded.json()["state"] == "completed"
        assert uploaded.json()["sha256"] == image_hash

        workspace_actor = CapabilityActor(
            "workspace-reader", "Workspace Reader", "mcp", "custom",
            frozenset({"media:read", "storage:read", "storage:write"}),
            tenant_id=TENANT, project_ids=(PROJECT,),
        )
        runtime = CoreToolRuntime(store=store)
        register_workspace_tools(runtime)
        workspace = runtime.invoke("workspace.create", workspace_actor, {"project_id": PROJECT, "name": "Upload refs"})
        change = runtime.invoke("workspace.prepare", workspace_actor, {
            "project_id": PROJECT, "workspace_id": workspace["workspace_id"], "base_revision": 0,
            "changes": [{"path": "large.jpg", "before_sha256": None, "media_id": media_id}],
        })
        applied = runtime.invoke("workspace.apply", workspace_actor, {
            "project_id": PROJECT, "workspace_id": workspace["workspace_id"],
            "change_id": change["change_id"], "change_hash": change["change_hash"],
            "expected_revision": 0, "idempotency_key": "workspace-apply-01",
        })
        assert applied["revision"] == 1
        read = runtime.invoke("workspace.read", workspace_actor, {
            "project_id": PROJECT, "workspace_id": workspace["workspace_id"],
            "revision": 1, "path": "large.jpg",
        })
        assert read == {
            "path": "large.jpg", "revision": 1, "sha256": image_hash,
            "content_type": "image/jpeg", "size": len(image),
            "media_id": media_id, "kind": "reference",
        }
        with store.connection() as db:
            reference = db.execute(
                "SELECT body,media_id,size FROM project_workspace_files WHERE workspace_id=? AND revision=1",
                (workspace["workspace_id"],),
            ).fetchone()
        assert bytes(reference["body"]) == b"" and reference["media_id"] == media_id
        assert reference["size"] == len(image)

        subject = workspace_actor.client_id + "\x1f"
        exported = create_workspace_media(
            store, TENANT, PROJECT, subject, workspace["workspace_id"], 1, "workspace-export-01",
        )
        manifest_entry = exported["manifest"]["files"][0]
        assert manifest_entry == {
            "path": "large.jpg", "media_id": media_id, "sha256": image_hash,
            "size": len(image), "content_type": "image/jpeg", "kind": "reference",
        }
        export_path = ManagedUploads(store, TENANT, PROJECT, subject)._final(exported["upload_id"])
        with zipfile.ZipFile(export_path) as archive:
            assert archive.namelist() == ["manifest.json"]
            assert json.loads(archive.read("manifest.json"))["files"] == [manifest_entry]

        refused = client.request("DELETE", f"/api/media/{media_id}", json={"confirm_media_id": media_id})
        assert refused.status_code == 409
        assert workspace["workspace_id"] in refused.json()["detail"]

        integration_id = "lynewright.integration.sdk-mock"
        from app.tests.test_integration_sdk import caller, manifest
        registry = IntegrationRegistry(store)
        registry.register(manifest())
        registry.enable(integration_id)
        authorization = IntegrationAuthorizationService(registry)
        authorization.set_permissions(
            integration_id, permission_mode="full", granted_capabilities=[],
            actor=CapabilityActor.platform_manager(),
        )
        sdk = IntegrationSDKFactory(store, authorization=authorization).create(
            caller=caller(ClientAuthorizationService(store)), integration_id=integration_id,
            project_id=PROJECT,
        )
        with pytest.raises(PlatformConflictError, match=workspace["workspace_id"]):
            sdk.media.delete(media_id, confirm_media_id=media_id)
        with store.connection() as db:
            assert db.execute("SELECT deleted_at FROM platform_media WHERE id=?", (media_id,)).fetchone()[0] is None

        links = MediaLinksService(store, tenant_id=TENANT)
        download_url = links.public_url(
            links.issue(media_id, purpose="transfer-e2e", project_id=PROJECT, actor={"user_id": 17}),
            tenant_id=TENANT,
        )
        parts = urlsplit(download_url)
        ranged = client.get(parts.path + ("?" + parts.query if parts.query else ""),
                            headers={"Range": "bytes=100-199"})
        assert ranged.status_code == 206
        assert ranged.content == image[100:200]
        assert ranged.headers["content-range"] == f"bytes 100-199/{len(image)}"

        mcp_actor = CapabilityActor(
            "mcp-uploader", "MCP Uploader", "mcp", "custom",
            frozenset({"media:create", "media:read"}), tenant_id=TENANT, project_ids=(PROJECT,),
        )
        media_runtime = CoreToolRuntime(store=store)
        register_media_tools(media_runtime)
        mcp_body = b"MCP upload finished by dashboard"
        mcp_hash = hashlib.sha256(mcp_body).hexdigest()
        session = media_runtime.invoke("media.upload_begin", mcp_actor, {
            "project_id": PROJECT, "name": "mcp.txt", "size": len(mcp_body),
            "sha256": mcp_hash, "content_type": "text/plain",
            "idempotency_key": "mcp-dashboard-completes-01", "transport": "https",
        })
        assert session["state"] == "prepared" and "put_url" not in session
        grant = client.post(f"/api/projects/{PROJECT}/media/uploads/{session['id']}/grant")
        assert grant.status_code == 200, grant.text
        mcp_uploaded = client.put(
            grant.json()["put_path"], content=mcp_body,
            headers={"Content-Length": str(len(mcp_body))},
        )
        assert mcp_uploaded.status_code == 200, mcp_uploaded.text
        status = media_runtime.invoke("media.transfer_status", mcp_actor, {
            "project_id": PROJECT, "upload_id": session["id"],
        })
        assert status["state"] == "completed" and status["sha256"] == mcp_hash
        assert status["media_id"] == mcp_uploaded.json()["media_id"]