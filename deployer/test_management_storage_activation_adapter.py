import hashlib
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from backend.app import storage_identity
from deployer import management_storage_activation_adapter as adapter
from deployer.management_config import SnapshotStore
from deployer.management_journal import canonical


@pytest.fixture
def source(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    volume = tmp_path / "source"
    volume.mkdir(mode=0o700)
    database = volume / "source.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE source (value TEXT)")
        db.execute("INSERT INTO source VALUES ('private')")
    media = volume / "media"
    media.mkdir(mode=0o700)
    (media / "sample.txt").write_text("private content")
    monkeypatch.setattr(storage_identity, "observe", lambda path: {"object": Path(path).name})
    generation = {"generation": {"id": "legacy"}}
    monkeypatch.setattr(adapter, "contract_value", lambda _: generation)
    config = SimpleNamespace(
        database_path=str(database),
        snapshot_stores=[SnapshotStore(volume="lynewright-data", name="source.sqlite3", kind="sqlite"),
                         SnapshotStore(volume="lynewright-data", name="media", kind="files")],
        generation=SimpleNamespace(members=[SimpleNamespace(container_id="member")], volumes=["lynewright-data"],
                                   storage_identity_protocol=None),
    )
    observation = {"contract_sha256": hashlib.sha256(canonical(generation)).hexdigest(),
                   "members": {"member": {"running": False}}, "_volume_paths": {"lynewright-data": str(volume)}}
    host = SimpleNamespace(observe=lambda _, *, include_paths: observation)
    return tmp_path / "management.json", config, host, database, observation


def test_stage_preserves_source_and_recovers_receipt_without_replay(source):
    config_path, config, host, database, _ = source
    contract = adapter.source_contract(config, host)
    operation_id, fence_id = "a" * 32, "b" * 32
    source_before = database.read_bytes()
    evidence = adapter.capture_v2(config_path, config, operation_id, fence_id, contract, host, lambda: None)
    assert evidence["cutover_authorized"] is False
    assert database.read_bytes() == source_before
    assert adapter.read_v2(config_path, operation_id, fence_id, contract) == evidence
    with pytest.raises(FileExistsError):
        adapter.capture_v2(config_path, config, operation_id, fence_id, contract, host, lambda: None)
    with pytest.raises(ValueError, match="receipt changed"):
        adapter.read_v2(config_path, operation_id, "c" * 32, contract)
    artifact = config_path.parent / "generation-snapshots" / operation_id
    with sqlite3.connect(artifact / "state.sqlite3") as db:
        assert db.execute("SELECT value FROM source").fetchone() == ("private",)
    (artifact / "lynewright-data" / "media" / "sample.txt").write_text("tampered")
    with pytest.raises(ValueError, match="artifact changed"):
        adapter.read_v2(config_path, operation_id, fence_id, contract)


def test_stage_refuses_sidecars_and_missing_fence_without_writes(source):
    config_path, config, host, database, observation = source
    contract = adapter.source_contract(config, host)
    sidecar = database.with_name(database.name + "-wal")
    sidecar.write_bytes(b"retain this sidecar")
    with pytest.raises(ValueError, match="sidecars"):
        adapter.capture_v2(config_path, config, "a" * 32, "b" * 32, contract, host, lambda: None)
    assert sidecar.read_bytes() == b"retain this sidecar"
    assert not (config_path.parent / "generation-snapshots").exists()
    observation["members"]["member"]["running"] = True
    with pytest.raises(ValueError, match="fence changed"):
        adapter.source_contract(config, host)


def test_stage_does_not_publish_a_receipt_after_guard_failure(source):
    config_path, config, host, _, _ = source
    contract = adapter.source_contract(config, host)
    operation_id, fence_id = "a" * 32, "b" * 32
    checks = iter((None, None, None))

    def guard():
        if next(checks, False) is False:
            raise ValueError("approval expired")

    with pytest.raises(ValueError, match="approval expired"):
        adapter.capture_v2(config_path, config, operation_id, fence_id, contract, host, guard)
    with pytest.raises(FileNotFoundError):
        adapter.read_v2(config_path, operation_id, fence_id, contract)
