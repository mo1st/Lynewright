import base64
import hashlib
import json
from pathlib import Path
import os
import sqlite3

import pytest

from deployer import management_generation
from deployer import management_full_payload
from deployer.test_management_generation import installed, transport, result, approve
from deployer.test_management_generation_snapshot import sign
from deployer.test_management_service import rpc


@pytest.fixture(autouse=True)
def supported_payload_capacity(monkeypatch):
    monkeypatch.setattr(management_full_payload, "require_host_memory_capacity", lambda: 256 * 1024 * 1024)


@pytest.fixture
def full_snapshot(installed, monkeypatch, tmp_path):
    lock = tmp_path / 'admission.lock'
    lock.write_bytes(b'0')
    monkeypatch.setattr(management_full_payload, '_open_admission', lambda: os.open(lock, os.O_RDWR))
    path, data, key, containers, volumes, calls, save = installed
    state = Path(volumes[0]["Mountpoint"])
    packages_volume = path.parent / "packages-volume"
    packages_volume.mkdir(mode=0o700)
    (packages_volume / "packages").mkdir()
    (packages_volume / "packages" / "module.txt").write_text("private package")
    (state / "media").mkdir()
    (state / "media" / "photo.dat").write_bytes(b"private media")
    database = state / "lynewright.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE private_state (value TEXT)")
        db.execute("INSERT INTO private_state VALUES ('private database')")
    volumes.append({"Name": "lynewright-packages", "Driver": "local", "Options": {}, "Mountpoint": str(packages_volume),
                    "Labels": {"lynewright.installation": "test", "lynewright.generation": "g1"}})
    data["generation"]["volumes"].append("lynewright-packages")
    for member in data["generation"]["members"]:
        if member["role"] in {"api", "mcp"}:
            container = containers[member["container_id"]]
            container["Config"]["Env"] = ["LYNEWRIGHT_DB_PATH=/data/lynewright.sqlite3",
                                          "LYNEWRIGHT_MANAGED_MEDIA_DIR=/data/media",
                                          "LYNEWRIGHT_PACKAGES_DIR=/packages/packages", "SECRET=redacted"]
            container["Mounts"].append({"Type": "volume", "Name": "lynewright-packages", "Source": str(packages_volume),
                                        "Destination": "/packages", "RW": True})
            member["runtime_sha256"] = management_generation.runtime_digest(container)
    data["database_path"] = str(database)
    data["clients"][0]["generation_snapshot"] = True
    data["snapshot_stores"] = [{"volume": "lynewright-state", "name": "lynewright.sqlite3", "kind": "sqlite"},
                               {"volume": "lynewright-state", "name": "media", "kind": "files"},
                               {"volume": "lynewright-packages", "name": "packages", "kind": "files"}]
    (path.parent / "generation-snapshots").mkdir(mode=0o700)
    save()
    with transport(path) as client:
        fence = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, fence)
        result(rpc(client, "management.generation_fence_apply", {"operation_id": fence["id"]}))
        snapshot = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, snapshot)
        assert result(rpc(client, "management.generation_snapshot_apply", {"operation_id": snapshot["id"]}))["status"] == "captured"
    return path, data, containers, snapshot, save


def build_full_payload(*args):
    with management_full_payload.payload_admission():
        return management_full_payload.build_full_payload(*args)


def test_payload_includes_actual_database_media_and_packages(full_snapshot):
    path, _, _, snapshot, _ = full_snapshot
    body, evidence = build_full_payload(path, snapshot["id"], "operator")
    payload = json.loads(body)
    assert payload["paths"] == {"database": "/data/lynewright.sqlite3", "media": "/data/media", "packages": "/packages/packages"}
    files = {item["path"]: base64.b64decode(item["base64"]) for item in payload["files"]}
    assert files["/data/media/photo.dat"] == b"private media"
    assert files["/packages/packages/module.txt"] == b"private package"
    assert files["/data/lynewright.sqlite3"].startswith(b"SQLite format 3\x00")
    assert evidence["payload_sha256"] == hashlib.sha256(body).hexdigest() and evidence["cutover_authorized"] is False


def test_payload_restores_with_image_probe_contract(full_snapshot, tmp_path):
    from backend.private_release_probe import restore_state
    path, _, _, snapshot, _ = full_snapshot
    body, _ = build_full_payload(path, snapshot["id"], "operator")
    restore_state(json.loads(body), tmp_path)
    assert (tmp_path / "data" / "media" / "photo.dat").read_bytes() == b"private media"
    assert (tmp_path / "packages" / "packages" / "module.txt").read_text() == "private package"
    with sqlite3.connect(tmp_path / "data" / "lynewright.sqlite3") as db:
        assert db.execute("SELECT value FROM private_state").fetchone() == ("private database",)


def test_payload_rejects_modified_snapshot(full_snapshot):
    path, _, _, snapshot, _ = full_snapshot
    (path.parent / "generation-snapshots" / snapshot["id"] / "lynewright-state" / "media" / "photo.dat").write_bytes(b"changed")
    with pytest.raises(ValueError):
        build_full_payload(path, snapshot["id"], "operator")


def test_payload_refuses_changed_member_layout(full_snapshot):
    path, _, containers, snapshot, _ = full_snapshot
    containers["2" * 64]["Config"]["Env"] = ["LYNEWRIGHT_DB_PATH=/untrusted"]
    with pytest.raises(ValueError):
        build_full_payload(path, snapshot["id"], "operator")


def test_payload_refuses_foreign_owner(full_snapshot):
    path, _, _, snapshot, _ = full_snapshot
    with pytest.raises(ValueError):
        build_full_payload(path, snapshot["id"], "other")
