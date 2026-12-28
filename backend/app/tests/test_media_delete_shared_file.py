"""Deleting a media row must not remove a stored file that other rows still need."""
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
from app.security import require_tenant_context
from app.services.extension_registry import ExtensionRegistry
from app.services.integration_connections import ConnectionProfileService
from app.services.integration_contributions import ContributionRegistry
from app.services.integration_management import IntegrationManagementService
from app.services.integration_removal import IntegrationRemovalService
from app.services.managed_uploads import ManagedUploads
from app.services.media_links import MediaLinksService
from app.services.platform_services import MediaService, PlatformNotFoundError, PlatformStore
from app.services.project_workspaces import ProjectWorkspaces

TENANT = "tenant-a"
OTHER = "tenant-b"
SHARED_NAME = "artifact-" + "a" * 64 + ".stored"


class Env:
    def __init__(self, store: PlatformStore, root: Path, tmp: Path) -> None:
        self.store, self.root, self.tmp = store, root, tmp

    def media(self, *, tenant: str = TENANT, stored_as: str, body: bytes | None = b"shared-bytes",
              project: str = "project-a", extra: dict | None = None) -> dict:
        if body is not None and not (self.root / stored_as).exists() and "/" not in stored_as:
            (self.root / stored_as).write_bytes(body)
        metadata = {"stored_as": stored_as, "storage_kind": "managed_file", "bytes": len(body or b""),
                    "sha256": hashlib.sha256(body or b"").hexdigest(), **(extra or {})}
        return MediaService(self.store, tenant_id=tenant).create_managed(
            name="file.bin", content_type="application/octet-stream", project_id=project, metadata=metadata)

    def metadata(self, media_id: str) -> dict:
        with self.store.connection() as db:
            row = db.execute("SELECT metadata_json FROM platform_media WHERE id=?", (media_id,)).fetchone()
        return json.loads(row["metadata_json"])


@pytest.fixture()
def env(tmp_path, monkeypatch):
    root = tmp_path / "managed-media"
    root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    database = tmp_path / "delete.sqlite3"

    def connect():
        db = sqlite3.connect(database, timeout=20, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    ManagedUploads(store, TENANT, "project-a", "client-a")
    with store.connection() as db:
        MediaLinksService.ensure_schema(db)
        ProjectWorkspaces.schema(db)
        db.execute(
            """CREATE TABLE IF NOT EXISTS integration_source_artifacts(
              tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, artifact_key TEXT NOT NULL,
              media_id TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL,
              stored_as TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY(tenant_id,project_id,artifact_key), UNIQUE(tenant_id,media_id))""")
        db.commit()
    return Env(store, root, tmp_path)


def _client(env, monkeypatch, tenant=TENANT):
    monkeypatch.setattr(media_library, "PlatformStore", lambda: env.store)
    app = FastAPI()
    app.include_router(media_library.router)
    app.dependency_overrides[require_tenant_context] = lambda: {
        "tenant_id": tenant, "user_id": 1, "role": "admin", "synthetic": False,
    }
    return TestClient(app)


def _delete(client, media_id):
    return client.request("DELETE", f"/api/media/{media_id}", json={"confirm_media_id": media_id})


def test_shared_file_survives_until_last_live_row_is_deleted(env, monkeypatch):
    first = env.media(stored_as=SHARED_NAME)
    second = env.media(tenant=OTHER, stored_as=SHARED_NAME, project="project-b")
    third = env.media(stored_as=SHARED_NAME, project="project-c")
    path = env.root / SHARED_NAME

    response = _delete(_client(env, monkeypatch), first["id"])
    assert response.status_code == 200 and response.json() == {"id": first["id"], "deleted": True}
    assert path.read_bytes() == b"shared-bytes"
    assert MediaService(env.store, tenant_id=OTHER).get(second["id"])["id"] == second["id"]
    assert MediaService(env.store, tenant_id=TENANT).get(third["id"])["id"] == third["id"]
    assert "purged_at" not in env.metadata(first["id"])

    assert _delete(_client(env, monkeypatch), third["id"]).status_code == 200
    assert path.exists()  # the other tenant's row still needs it

    assert _delete(_client(env, monkeypatch, tenant=OTHER), second["id"]).status_code == 200
    assert not path.exists()
    # The row whose delete actually removed the file records the purge.
    assert "purged_at" in env.metadata(second["id"])
    with pytest.raises(PlatformNotFoundError):
        MediaService(env.store, tenant_id=OTHER).get(second["id"])


def test_file_referenced_by_a_source_artifact_survives(env, monkeypatch):
    item = env.media(stored_as=SHARED_NAME)
    with env.store.connection() as db:
        db.execute(
            "INSERT INTO integration_source_artifacts(tenant_id,project_id,artifact_key,media_id,sha256,size_bytes,stored_as)"
            " VALUES(?,?,?,?,?,?,?)",
            (OTHER, "project-z", "src", "med_someone_else", "a" * 64, 12, SHARED_NAME))
        db.commit()
    response = _delete(_client(env, monkeypatch), item["id"])
    assert response.status_code == 200 and response.json()["deleted"] is True
    assert (env.root / SHARED_NAME).read_bytes() == b"shared-bytes"
    assert "purged_at" not in env.metadata(item["id"])


def test_unshared_file_is_removed_recorded_and_not_in_purge_plan(env, monkeypatch):
    item = env.media(stored_as="upl_0001.stored", body=b"x" * 17)
    keep = env.media(stored_as="upl_0002.stored")
    assert _delete(_client(env, monkeypatch), item["id"]).status_code == 200
    assert not (env.root / "upl_0001.stored").exists()
    assert (env.root / "upl_0002.stored").exists()
    metadata = env.metadata(item["id"])
    assert metadata["purged_at"] and metadata["purged_bytes"] == 17
    assert MediaService(env.store, tenant_id=TENANT).plan_purge()["items"] == []
    assert MediaService(env.store, tenant_id=TENANT).get(keep["id"])["id"] == keep["id"]


def test_shared_row_kept_file_is_listed_by_purge_once_unneeded(env, monkeypatch):
    first = env.media(stored_as=SHARED_NAME)
    second = env.media(stored_as=SHARED_NAME)
    client = _client(env, monkeypatch)
    assert _delete(client, first["id"]).status_code == 200
    assert (env.root / SHARED_NAME).exists()
    # Soft-delete the second row only (no file removal) so the first becomes purgeable.
    MediaService(env.store, tenant_id=TENANT).delete(second["id"], confirm_media_id=second["id"])
    plan = MediaService(env.store, tenant_id=TENANT).plan_purge()
    assert {item["media_id"] for item in plan["items"]} == {first["id"], second["id"]}


def test_symlink_stored_file_is_not_followed(env, monkeypatch):
    outside = env.tmp / "outside.bin"
    outside.write_bytes(b"precious")
    link = env.root / "link.stored"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    item = env.media(stored_as="link.stored", body=None)
    assert _delete(_client(env, monkeypatch), item["id"]).status_code == 200
    assert outside.read_bytes() == b"precious"
    assert link.is_symlink()
    assert "purged_at" not in env.metadata(item["id"])


@pytest.mark.parametrize("name", ["../outside.bin", "sub/../../outside.bin", "..\\outside.bin"])
def test_path_traversal_stored_name_is_not_removed(env, monkeypatch, name):
    outside = env.tmp / "outside.bin"
    outside.write_bytes(b"precious")
    item = env.media(stored_as=name, body=None)
    assert _delete(_client(env, monkeypatch), item["id"]).status_code == 200
    assert outside.read_bytes() == b"precious"
    assert "purged_at" not in env.metadata(item["id"])


def test_non_managed_storage_kind_is_not_removed(env, monkeypatch):
    (env.root / "other.stored").write_bytes(b"kept")
    item = env.media(stored_as="other.stored", body=None, extra={"storage_kind": "external_url"})
    assert _delete(_client(env, monkeypatch), item["id"]).status_code == 200
    assert (env.root / "other.stored").read_bytes() == b"kept"


# ---- integration removal ------------------------------------------------------------------------

def test_integration_removal_keeps_a_file_other_live_media_still_uses(tmp_path, monkeypatch):
    integration_id = "lynewright.integration.remove-shared-file"
    root = tmp_path / "media"
    root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(root))
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    registry = ExtensionRegistry(store)
    registry.register({
        "schema_version": "1.2", "id": integration_id, "name": "Removal Fixture", "version": "1.0.0",
        "type": "native", "lynewright_version": ">=0.1.0,<1.0.0", "sdk_version": ">=1.0.0,<2.0.0",
    }, configuration={})
    connections = ConnectionProfileService(store, registry=registry, endpoint_validator=lambda _url: {})
    management = IntegrationManagementService(
        registry, connections, ContributionRegistry(registry, connections=connections), actor_id="admin-1")

    (root / SHARED_NAME).write_bytes(b"shared")
    (root / "own.stored").write_bytes(b"own")
    media = MediaService(store)
    media.create_managed(name="a.bin", content_type="image/png",
                         metadata={"stored_as": SHARED_NAME, "integration_id": integration_id, "bytes": 6})
    media.create_managed(name="own.bin", content_type="image/png",
                         metadata={"stored_as": "own.stored", "integration_id": integration_id, "bytes": 3})
    other = MediaService(store, tenant_id="other-tenant").create_managed(
        name="b.bin", content_type="image/png", metadata={"stored_as": SHARED_NAME, "bytes": 6})

    result = IntegrationRemovalService(management).remove(integration_id, confirm_name=integration_id)
    assert result["deleted_media"] == 2
    assert (root / SHARED_NAME).read_bytes() == b"shared"
    assert not (root / "own.stored").exists()
    assert MediaService(store, tenant_id="other-tenant").get(other["id"])["id"] == other["id"]
    db.close()
