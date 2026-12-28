import json
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from deployer.management_journal import canonical, expected_decision
from deployer.management_config import SnapshotStore
from deployer.test_management_generation import installed, transport, result, approve
from deployer.test_management_service import rpc


def _v2_snapshot_fixture(tmp_path, monkeypatch):
    from deployer import management_generation_snapshot as snapshots
    from backend.app import storage_identity
    volume = tmp_path / "volume"
    volume.mkdir()
    database = volume / "lynewright.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records (value TEXT)")
        db.execute("INSERT INTO records VALUES ('private')")
    media = volume / "media"
    media.mkdir()
    (media / "sample.txt").write_text("private media")
    observations = {str(volume): {"protocol": "lynewright.ext4-storage-object.v2", "filesystem": "ext4",
                                  "filesystem_id": "0000000000000001", "inode": 10, "kind": "directory"},
                   str(database): {"protocol": "lynewright.ext4-storage-object.v2", "filesystem": "ext4",
                                   "filesystem_id": "0000000000000001", "inode": 11, "kind": "file"}}
    monkeypatch.setattr(storage_identity, "observe", lambda path: observations[str(Path(path))])
    monkeypatch.setattr(snapshots, "contract_value", lambda config: {"generation": {
        "storage_identity_protocol": "lynewright.ext4-storage-object.v2"}})
    config = SimpleNamespace(generation=SimpleNamespace(storage_identity_protocol="lynewright.ext4-storage-object.v2"),
        snapshot_stores=[SnapshotStore(volume="lynewright-data", name="lynewright.sqlite3", kind="sqlite"),
                         SnapshotStore(volume="lynewright-data", name="media", kind="files")],
        database_path=str(database))
    paths = {"lynewright-data": str(volume)}
    return snapshots, config, paths, database


def test_v2_snapshot_contract_capture_and_verification_use_stable_identity(tmp_path, monkeypatch):
    snapshots, config, paths, database = _v2_snapshot_fixture(tmp_path, monkeypatch)
    observation = {"_volume_paths": paths}
    contract = snapshots.snapshot_contract(config, observation)
    volume_object = {"protocol": "lynewright.ext4-storage-object.v2", "filesystem": "ext4",
                     "filesystem_id": "0000000000000001", "inode": 10, "kind": "directory"}
    database_object = {"protocol": "lynewright.ext4-storage-object.v2", "filesystem": "ext4",
                       "filesystem_id": "0000000000000001", "inode": 11, "kind": "file"}
    assert contract["volume_identity"]["lynewright-data"] == hashlib.sha256(canonical({
        "protocol": "lynewright.ext4-storage-object.v2", "path": str(Path(paths["lynewright-data"])),
        "object": volume_object})).hexdigest()
    assert contract["database_file_identity_sha256"] == hashlib.sha256(canonical({
        "protocol": "lynewright.ext4-storage-object.v2", "object": database_object})).hexdigest()

    config_path = tmp_path / "management.json"
    config_path.write_text("{}")
    config_path.chmod(0o600)
    class Host:
        def observe(self, _config, *, include_paths=False):
            assert include_paths
            return {"members": {}, "_volume_paths": paths}
    evidence = snapshots.capture(config_path, config, "a" * 32, "f" * 32, contract, Host(), lambda: None)
    with pytest.raises(ValueError, match="identity protocol changed"):
        snapshots.verify_artifact(config_path, "a" * 32, evidence)
    snapshots.verify_artifact(config_path, "a" * 32, evidence,
                              identity_protocol="lynewright.ext4-storage-object.v2")
    manifest = json.loads((tmp_path / "generation-snapshots" / ("a" * 32) / "manifest.json").read_bytes())
    assert manifest["storage_identity_protocol"] == "lynewright.ext4-storage-object.v2"
    assert all(metadata is None for store in manifest["stores"] for _, metadata, _ in store["entries"])


def test_v1_snapshot_identity_contract_keeps_legacy_hash_shapes(tmp_path, monkeypatch):
    snapshots, config, paths, database = _v2_snapshot_fixture(tmp_path, monkeypatch)
    config.generation.storage_identity_protocol = None
    monkeypatch.setattr(snapshots, "contract_value", lambda _config: {"generation": {"protocol": "legacy"}})
    contract = snapshots.snapshot_contract(config, {"_volume_paths": paths})
    volume = Path(paths["lynewright-data"])
    database_info = database.stat()
    assert contract["volume_identity"] == {"lynewright-data": hashlib.sha256(canonical({
        "path": str(volume), "device": volume.stat().st_dev, "inode": volume.stat().st_ino})).hexdigest()}
    assert contract["database_file_identity_sha256"] == hashlib.sha256(canonical({
        "device": database_info.st_dev, "inode": database_info.st_ino})).hexdigest()


@pytest.fixture
def fenced(installed):
    path, data, key, containers, volumes, calls, save = installed
    store = Path(volumes[0]["Mountpoint"])
    database = store / "lynewright.sqlite3"
    db = sqlite3.connect(database)
    db.execute("CREATE TABLE records (value TEXT)")
    db.execute("INSERT INTO records VALUES ('private')")
    db.commit()
    db.close()
    (store / "media").mkdir()
    (store / "media" / "sample.txt").write_text("private media")
    (path.parent / "generation-snapshots").mkdir(mode=0o700)
    data["database_path"] = str(database)
    data["snapshot_stores"] = [{"volume": "lynewright-state", "name": "lynewright.sqlite3", "kind": "sqlite"},
                               {"volume": "lynewright-state", "name": "media", "kind": "files"}]
    data["clients"][0]["generation_snapshot"] = True
    save()
    with transport(path) as client:
        record = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, record)
        assert result(rpc(client, "management.generation_fence_apply", {"operation_id": record["id"]}))["status"] == "fenced"
    return path, data, key, containers, volumes, calls, save, database, record


def sign(client, key, record):
    payload = expected_decision(record["intent"], record["digest"], "approve")
    return rpc(client, "management.generation_snapshot_decide", {"operation_id": record["id"], "choice": "approve",
               "signature_hex": key.sign(canonical(payload)).hex()})


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_complete_snapshot_and_fresh_verification(fenced, mode):
    path, _, key, _, _, calls, _, database, fence = fenced
    before_stops = sum(call[0] == "stop" for call in calls)
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA journal_mode=" + mode).fetchone()[0] == mode
        db.execute("INSERT INTO records VALUES ('committed WAL')")
        db.commit()
        with transport(path) as client:
            prepared = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
            assert "private media" not in repr(prepared) and str(database) not in repr(prepared)
            assert result(sign(client, key, prepared))["status"] == "approved"
            captured = result(rpc(client, "management.generation_snapshot_apply", {"operation_id": prepared["id"]}))
            assert captured["status"] == "captured"
            assert json.loads(captured["evidence"])["cutover_authorized"] is False
        with transport(path) as fresh:
            readback = result(rpc(fresh, "management.generation_snapshot_verify", {"operation_id": prepared["id"]}))
            assert readback["artifact_verified"] is True
        snapshot = path.parent / "generation-snapshots" / prepared["id"]
        with sqlite3.connect(snapshot / "state.sqlite3") as copied:
            assert copied.execute("SELECT count(*) FROM records").fetchone()[0] == 2
            assert copied.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert (snapshot / "lynewright-state" / "media" / "sample.txt").read_text() == "private media"
    assert sum(call[0] == "stop" for call in calls) == before_stops
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as journal:
        assert journal.execute("SELECT count(*) FROM service_claims WHERE operation_id=?", (fence["id"],)).fetchone()[0] == 3


def test_unknown_volume_entry_refuses_before_reservation(fenced):
    path, _, _, _, volumes, calls, _, _, fence = fenced
    (Path(volumes[0]["Mountpoint"]) / "unknown").write_text("unaccounted")
    with transport(path) as client:
        assert rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}).json()["result"]["isError"]


def test_sqlite_writer_contention_preserves_fence(fenced):
    path, _, key, _, _, calls, _, database, fence = fenced
    writer = sqlite3.connect(database, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        with transport(path) as client:
            prepared = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
            sign(client, key, prepared)
            assert rpc(client, "management.generation_snapshot_apply", {"operation_id": prepared["id"]}).json()["result"]["isError"]
            assert result(rpc(client, "management.generation_snapshot_get", {"operation_id": prepared["id"]}))["status"] == "uncertain"
    finally:
        writer.close()
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as journal:
        assert journal.execute("SELECT count(*) FROM service_claims WHERE operation_id=?", (fence["id"],)).fetchone()[0] == 3


def test_snapshot_artifact_substitution_is_refused(fenced):
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        prepared = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, prepared)
        result(rpc(client, "management.generation_snapshot_apply", {"operation_id": prepared["id"]}))
        snapshot = path.parent / "generation-snapshots" / prepared["id"]
        (snapshot / "lynewright-state" / "media" / "sample.txt").write_text("substituted")
        assert rpc(client, "management.generation_snapshot_verify", {"operation_id": prepared["id"]}).json()["result"]["isError"]


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_sqlite_writer_is_excluded_during_file_capture(fenced, monkeypatch, mode):
    from deployer import management_generation_snapshot as snapshots
    path, _, key, _, _, _, _, database, fence = fenced
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA journal_mode=" + mode).fetchone()[0] == mode
    original = snapshots._read_file
    blocked = []
    def competing(path, info, destination, deadline, budget):
        if destination is not None:
            with sqlite3.connect(database, timeout=0.1, isolation_level=None) as other:
                try:
                    other.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError:
                    blocked.append(True)
                else:
                    other.rollback()
        return original(path, info, destination, deadline, budget)
    monkeypatch.setattr(snapshots, "_read_file", competing)
    with transport(path) as client:
        prepared = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, prepared)
        assert result(rpc(client, "management.generation_snapshot_apply", {"operation_id": prepared["id"]}))["status"] == "captured"
    assert blocked == [True]


def test_changed_file_during_capture_is_uncertain(fenced, monkeypatch):
    from deployer import management_generation_snapshot as snapshots
    path, _, key, _, _, _, _, _, fence = fenced
    original = snapshots._read_file
    def modify(source, info, destination, deadline, budget):
        value = original(source, info, destination, deadline, budget)
        if destination is not None:
            source.write_text("changed during capture")
        return value
    monkeypatch.setattr(snapshots, "_read_file", modify)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
        assert result(rpc(client, "management.generation_snapshot_get", {"operation_id": record["id"]}))["status"] == "uncertain"


def test_snapshot_is_scoped_to_owner_and_current_grant(fenced):
    path, data, key, _, _, calls, save, _, fence = fenced
    other = "lwm_" + "b" * 43
    with transport(path) as client:
        assert rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}, token=other).json()["result"]["isError"]
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        data["clients"][0]["generation_snapshot"] = False
        save()
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as journal:
        assert journal.execute("SELECT count(*) FROM generation_snapshots").fetchone()[0] == 0


def test_competing_snapshot_reservations_are_serialized(fenced):
    import concurrent.futures
    from deployer.management_config import load_config
    from deployer.management_service import ManagementIdentity, RestartManager
    from deployer.test_management_service import TOKEN, Inspector
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        first = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        second = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, first)
        sign(client, key, second)
    identity = ManagementIdentity(path)
    config, client = identity.authenticate(TOKEN)
    journal = RestartManager(identity, Inspector()).journal(config)
    barrier = threading.Barrier(2)
    def claim(record):
        barrier.wait()
        try:
            return journal.claim_snapshot(client.id, record["id"])["status"]
        except ValueError:
            return "blocked"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, [first, second])) == ["blocked", "executing"]
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM service_claims WHERE operation_id=?", (fence["id"],)).fetchone()[0] == 3


def test_signer_validates_snapshot_contract(fenced, monkeypatch, capsys):
    import sys
    from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, BestAvailableEncryption
    from deployer import management_sign
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
    request, secret = path.parent / "request.json", path.parent / "private.pem"
    request.write_text(json.dumps(record))
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"disposable")))
    monkeypatch.setattr(sys, "argv", ["management_sign", str(request), str(secret)])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "approve")
    monkeypatch.setattr(management_sign.getpass, "getpass", lambda _: "disposable")
    management_sign.main()
    output = capsys.readouterr().out
    assert "Generation snapshot contract:" in output
    signed = json.loads(output.splitlines()[-1])
    key.public_key().verify(bytes.fromhex(signed["signature_hex"]), canonical(expected_decision(record["intent"], record["digest"], "approve")))


def test_snapshot_quota_refuses_without_claim_change(fenced):
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
            db.executemany("INSERT INTO generation_snapshots VALUES(?,?,'captured')", [("prior-" + str(i), fence["id"]) for i in range(8)])
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM service_claims WHERE operation_id=?", (fence["id"],)).fetchone()[0] == 3
        assert db.execute("SELECT status FROM operations WHERE id=?", (record["id"],)).fetchone()[0] == "approved"


def test_legacy_fence_cannot_be_adopted_by_another_client(fenced):
    path, data, _, _, _, calls, save, _, fence = fenced
    data["clients"][1]["generation_snapshot"] = True
    save()
    with transport(path) as client:
        other = "lwm_" + "b" * 43
        assert rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}, token=other).json()["result"]["isError"]


@pytest.mark.parametrize("kind", ["database", "sidecar"])
def test_additional_sqlite_in_file_store_is_refused(fenced, kind):
    path, _, key, _, volumes, _, _, _, fence = fenced
    media = Path(volumes[0]["Mountpoint"]) / "media"
    if kind == "database":
        with sqlite3.connect(media / "extra.sqlite3") as db:
            db.execute("CREATE TABLE data (x TEXT)")
    else:
        (media / "extra.sqlite3-wal").write_bytes(b"unlocked")
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
        assert result(rpc(client, "management.generation_snapshot_get", {"operation_id": record["id"]}))["status"] == "uncertain"


def test_top_level_inventory_limit_refuses_before_copy(fenced, monkeypatch):
    from deployer import management_generation_snapshot as snapshots
    path, _, _, _, _, _, _, _, fence = fenced
    monkeypatch.setitem(snapshots.POLICY, "max_files", 1)
    with transport(path) as client:
        assert rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}).json()["result"]["isError"]


def test_manifest_limit_fails_closed(fenced, monkeypatch):
    from deployer import management_generation_snapshot as snapshots
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        monkeypatch.setattr(snapshots, "MAX_MANIFEST", 1)
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
        assert result(rpc(client, "management.generation_snapshot_get", {"operation_id": record["id"]}))["status"] == "uncertain"


def test_resumed_member_during_capture_refuses_receipt(fenced, monkeypatch):
    from deployer import management_generation_snapshot as snapshots
    path, _, key, containers, _, _, _, _, fence = fenced
    original = snapshots._read_file
    def resume(source, info, destination, deadline, budget):
        value = original(source, info, destination, deadline, budget)
        if destination is not None:
            containers["2" * 64]["State"].update(Running=True, Pid=202)
        return value
    monkeypatch.setattr(snapshots, "_read_file", resume)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
        assert result(rpc(client, "management.generation_snapshot_get", {"operation_id": record["id"]}))["status"] == "uncertain"


def test_snapshot_sqlite_sidecar_substitution_refused(fenced):
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        result(rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}))
        snapshot = path.parent / "generation-snapshots" / record["id"]
        (snapshot / "state.sqlite3-wal").write_bytes(b"unverified")
        assert rpc(client, "management.generation_snapshot_verify", {"operation_id": record["id"]}).json()["result"]["isError"]


def test_cross_request_concurrency_keeps_one_snapshot_reservation(fenced, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from deployer import management_generation_snapshot as snapshots
    path, _, key, _, _, _, _, _, fence = fenced
    started, proceed = threading.Event(), threading.Event()
    original = snapshots.capture
    def held(*args, **kwargs):
        started.set()
        if not proceed.wait(5):
            raise RuntimeError("test synchronization failed")
        return original(*args, **kwargs)
    monkeypatch.setattr(snapshots, "capture", held)
    with transport(path) as client:
        first = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        second = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, first)
        sign(client, key, second)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(rpc, client, "management.generation_snapshot_apply", {"operation_id": first["id"]})
            try:
                assert started.wait(5)
                assert rpc(client, "management.generation_snapshot_apply", {"operation_id": second["id"]}).json()["result"]["isError"]
            finally:
                proceed.set()
            assert result(future.result())["status"] == "captured"


def test_symlink_file_store_is_refused(fenced):
    path, _, key, _, volumes, _, _, _, fence = fenced
    media = Path(volumes[0]["Mountpoint"]) / "media"
    try:
        (media / "alias").symlink_to(media / "sample.txt")
    except OSError:
        pytest.skip("local account cannot create symlinks")
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]


def test_database_path_change_during_capture_is_refused(fenced, monkeypatch):
    from deployer import management_generation_snapshot as snapshots
    path, data, key, _, _, _, save, database, fence = fenced
    original = snapshots._read_file
    def change(source, info, destination, deadline, budget):
        result = original(source, info, destination, deadline, budget)
        if destination is not None:
            data["database_path"] = str(database.parent / "other.sqlite3")
            save()
        return result
    monkeypatch.setattr(snapshots, "_read_file", change)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
        assert rpc(client, "management.generation_snapshot_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
        data["database_path"] = str(database)
        save()
        assert result(rpc(client, "management.generation_snapshot_get", {"operation_id": record["id"]}))["status"] == "uncertain"


@pytest.mark.parametrize("operation_id", ["..", "../outside", "a" * 33])
def test_snapshot_helpers_refuse_invalid_output_identity(tmp_path, operation_id):
    from deployer.management_generation_snapshot import capture, verify_artifact
    with pytest.raises(ValueError, match="identity"):
        capture(tmp_path / "config", None, operation_id, "fence", {}, None, lambda: None)
    with pytest.raises(ValueError, match="identity"):
        verify_artifact(tmp_path / "config", operation_id, {})


def test_snapshot_readback_denies_foreign_installation(fenced):
    path, data, key, _, _, _, save, _, fence = fenced
    with transport(path) as client:
        record = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        sign(client, key, record)
    data["installation_id"] = "foreign"
    save()
    with transport(path) as client:
        assert rpc(client, "management.generation_snapshot_get", {"operation_id": record["id"]}).json()["result"]["isError"]


def test_nested_mount_refused_by_mount_inventory(tmp_path, monkeypatch):
    import io
    from deployer import management_generation_snapshot as snapshots
    root = tmp_path / "volume"
    nested = root / "nested"
    line = "1 0 0:1 / " + str(nested).replace("\\", "/") + " rw - tmpfs tmpfs rw\n"
    monkeypatch.setattr(snapshots.sys, "platform", "linux")
    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: io.StringIO(line))
    with pytest.raises(ValueError, match="Nested"):
        snapshots._mounted_below([root])


def test_snapshot_signature_substitution_and_expiry_refuse(fenced, monkeypatch):
    path, _, key, _, _, _, _, _, fence = fenced
    with transport(path) as client:
        first = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        second = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": fence["id"]}))
        payload = expected_decision(first["intent"], first["digest"], "approve")
        assert rpc(client, "management.generation_snapshot_decide", {"operation_id": second["id"], "choice": "approve",
                   "signature_hex": key.sign(canonical(payload)).hex()}).json()["result"]["isError"]
        sign(client, key, first)
        with monkeypatch.context() as scoped:
            scoped.setattr(time, "time", lambda: first["intent"]["expires_at"])
            assert rpc(client, "management.generation_snapshot_apply", {"operation_id": first["id"]}).json()["result"]["isError"]
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM generation_snapshots").fetchone()[0] == 0
