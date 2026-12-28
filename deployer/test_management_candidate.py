import json
import sqlite3

import pytest

from deployer.management_candidate import prepare_candidate, verify_candidate
from deployer.management_config import load_config
from deployer.test_management_release_staging import staging, release


def test_candidate_snapshot_includes_committed_wal_and_never_runs(staging):
    path, data, bundle, put = staging
    bundle_id = put(bundle)
    (path.parent / "candidates").mkdir(mode=0o700)
    database = path.parent / "live.sqlite3"
    with sqlite3.connect(database) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE records (value TEXT)")
        writer.execute("INSERT INTO records VALUES ('committed')")
        writer.commit()
        data["database_path"] = str(database)
        path.write_text(json.dumps(data))
        result = prepare_candidate(path, load_config(path), bundle_id, mutable_stores=("sqlite",))
        candidate = path.parent / "candidates" / result["candidate_id"]
        with sqlite3.connect(candidate / "state.sqlite3") as copied:
            assert copied.execute("SELECT value FROM records").fetchone() == ("committed",)
            assert copied.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert result["status"] == "prepared_not_runnable"
        assert verify_candidate(path, result["candidate_id"]) == result
        assert result["artifact_digest"] == bundle["manifest"]["artifact_digest"]
        assert json.loads((candidate / "launch.json").read_text())["database"] == "state.sqlite3"
        with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as journal:
            assert journal.execute("SELECT status FROM candidates").fetchone()[0] == "prepared"
        (candidate / "launch.json").write_text('{}')
        with pytest.raises(ValueError, match="changed"):
            verify_candidate(path, result["candidate_id"])


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_candidate_rejects_unhashed_snapshot_sidecars(staging, suffix):
    path, data, bundle, put = staging
    bundle_id = put(bundle)
    (path.parent / "candidates").mkdir(mode=0o700)
    database = path.parent / "live.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records (value TEXT)")
    data["database_path"] = str(database)
    path.write_text(json.dumps(data))
    result = prepare_candidate(path, load_config(path), bundle_id, mutable_stores=("sqlite",))
    candidate = path.parent / "candidates" / result["candidate_id"]
    (candidate / ("state.sqlite3" + suffix)).write_bytes(b"unhashed SQLite state")
    with pytest.raises(ValueError, match="sidecars"):
        verify_candidate(path, result["candidate_id"])


def test_wal_snapshot_header_is_rejected_even_without_sidecars(tmp_path):
    from deployer.management_candidate import _snapshot_bytes
    tmp_path.chmod(0o700)
    snapshot = tmp_path / "state.sqlite3"
    db = sqlite3.connect(snapshot)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE records (value TEXT)")
        db.commit()
    finally:
        db.close()
    snapshot.chmod(0o600)
    assert snapshot.read_bytes()[18:20] == b"\x02\x02"
    with pytest.raises(ValueError, match="self-contained"):
        _snapshot_bytes(snapshot)


def test_candidate_refuses_unknown_stores_and_tampering(staging):
    path, data, bundle, put = staging
    bundle_id = put(bundle)
    (path.parent / "candidates").mkdir(mode=0o700)
    database = path.parent / "live.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records (value TEXT)")
    data["database_path"] = str(database)
    path.write_text(json.dumps(data))
    config = load_config(path)
    with pytest.raises(ValueError, match="stores"):
        prepare_candidate(path, config, bundle_id, mutable_stores=("sqlite", "media"))
    inbox = path.parent / "release-inbox" / (bundle_id + ".json")
    inbox.write_bytes(inbox.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest"):
        prepare_candidate(path, config, bundle_id, mutable_stores=("sqlite",))
    assert not (path.parent / "candidates" / "reservations.sqlite3").exists()


def test_failed_snapshot_keeps_durable_uncertain_reservation(staging, monkeypatch):
    from deployer import management_candidate
    path, data, bundle, put = staging
    bundle_id = put(bundle)
    (path.parent / "candidates").mkdir(mode=0o700)
    database = path.parent / "live.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records (value TEXT)")
    data["database_path"] = str(database)
    path.write_text(json.dumps(data))
    monkeypatch.setattr(management_candidate, "MAX_SNAPSHOT", 1)
    with pytest.raises(ValueError, match="limit"):
        prepare_candidate(path, load_config(path), bundle_id, mutable_stores=("sqlite",))
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as journal:
        candidate_id, status = journal.execute("SELECT id,status FROM candidates").fetchone()
    assert status == "uncertain"
    with pytest.raises(ValueError, match="unavailable"):
        verify_candidate(path, candidate_id)
