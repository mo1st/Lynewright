from contextlib import closing
import sqlite3
import threading

import pytest

from deployer import management_data_compatibility as compat

RELEASE = {"schema_effect": "none", "schema_min": 3, "schema_max": 3}


def _store(path, *, version=3, rows=("a",), wal=False):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute(f"PRAGMA user_version={version}")
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        db.executemany("INSERT INTO items(value) VALUES (?)", [(v,) for v in rows])
        db.commit()
    return path.resolve()


def _clone(source, target):
    target.write_bytes(source.read_bytes())
    return target.resolve()


def _write(path, value):
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO items(value) VALUES (?)", (value,))
        db.commit()


def test_same_schema_clone_is_compatible_and_rollback_admitted_without_writes(tmp_path):
    source = _store(tmp_path / "source.sqlite3")
    target = _clone(source, tmp_path / "target.sqlite3")
    cutover = compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), RELEASE)
    assert cutover["status"] == "compatible" and cutover["arbitrary_semantics_verified"] is False
    rollback = compat.rollback_compatibility(cutover, compat.observe_store(source), compat.observe_store(target), target_stopped=True, cutover_sha256=compat.evidence_sha256(cutover))
    assert rollback["post_cutover_writes_discarded"] is False and rollback["data_restored"] is False


@pytest.mark.parametrize("change,reason", [
    (lambda t: t.execute("ALTER TABLE items ADD COLUMN extra TEXT"), "schema_mismatch"),
    (lambda t: t.execute("PRAGMA user_version=4"), "schema_mismatch"),
])
def test_cutover_refuses_schema_difference(tmp_path, change, reason):
    source = _store(tmp_path / "source.sqlite3")
    target = _clone(source, tmp_path / "target.sqlite3")
    with closing(sqlite3.connect(target)) as db:
        change(db)
        db.commit()
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), RELEASE)
    assert refused.value.reason == reason


def test_cutover_refuses_version_outside_release_and_schema_effect(tmp_path):
    source = _store(tmp_path / "source.sqlite3", version=5)
    target = _clone(source, tmp_path / "target.sqlite3")
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), RELEASE)
    assert refused.value.reason == "schema_version_outside_release"
    with pytest.raises(ValueError, match="Invalid release"):
        compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), {**RELEASE, "schema_effect": "forward"})


def test_rollback_refuses_post_cutover_target_writes_including_wal(tmp_path):
    source = _store(tmp_path / "source.sqlite3", wal=True)
    target = _store(tmp_path / "target.sqlite3", wal=True)
    cutover = compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), RELEASE)
    holder = sqlite3.connect(target)  # keep the write in the WAL, uncheckpointed
    holder.execute("PRAGMA wal_autocheckpoint=0")
    holder.execute("INSERT INTO items(value) VALUES ('after-cutover')")
    holder.commit()
    try:
        with pytest.raises(compat.CompatibilityRefused) as refused:
            compat.rollback_compatibility(cutover, compat.observe_store(source), compat.observe_store(target), target_stopped=True, cutover_sha256=compat.evidence_sha256(cutover))
    finally:
        holder.close()
    assert refused.value.reason == "target_data_diverged"
    assert refused.value.evidence["target_content_sha256"] != refused.value.evidence["cutover_target_content_sha256"]


def test_rollback_refuses_running_target_and_changed_source(tmp_path):
    source = _store(tmp_path / "source.sqlite3")
    target = _clone(source, tmp_path / "target.sqlite3")
    cutover = compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), RELEASE)
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.rollback_compatibility(cutover, compat.observe_store(source), compat.observe_store(target), target_stopped=False, cutover_sha256=compat.evidence_sha256(cutover))
    assert refused.value.reason == "target_writer_not_stopped"
    _write(source, "fenced-source-write")
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.rollback_compatibility(cutover, compat.observe_store(source), compat.observe_store(target), target_stopped=True, cutover_sha256=compat.evidence_sha256(cutover))
    assert refused.value.reason == "source_data_changed_while_fenced"


def test_corrupt_store_refuses(tmp_path):
    source = _store(tmp_path / "source.sqlite3", rows=[str(i) * 200 for i in range(400)])
    target = _clone(source, tmp_path / "target.sqlite3")
    raw = bytearray(target.read_bytes())
    page = 4096
    raw[page * 2 + 100:page * 2 + 400] = b"\x00" * 300
    target.write_bytes(bytes(raw))
    observation = compat.observe_store(target)
    assert observation["integrity"] == "failed"
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.cutover_compatibility(compat.observe_store(source), observation, RELEASE)
    assert refused.value.reason == "store_integrity_failed"


def test_observation_is_read_only(tmp_path):
    source = _store(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    compat.observe_store(source)
    assert source.read_bytes() == before


def test_invalid_observation_and_evidence_refuse(tmp_path):
    source = _store(tmp_path / "source.sqlite3")
    good = compat.observe_store(source)
    for bad in ({**good, "extra": 1}, {**good, "content_sha256": "x"}, {**good, "user_version": True}):
        with pytest.raises(ValueError, match="Invalid store observation"):
            compat.cutover_compatibility(good, bad, RELEASE)
    with pytest.raises(ValueError, match="evidence unavailable"):
        compat.rollback_compatibility({"status": "compatible"}, good, good, target_stopped=True, cutover_sha256="0" * 64)


def _writer_db(tmp_path):
    db = sqlite3.connect(tmp_path / "journal.sqlite3", isolation_level=None, timeout=5)
    compat.ensure_writer_table(db)
    return db


def test_writer_handoff_is_exclusive_compare_and_swap(tmp_path):
    with closing(_writer_db(tmp_path)) as db:
        with pytest.raises(ValueError, match="Invalid writer"):
            compat.seed_writer(db, "inst", "source-01", "a" * 32)  # no transaction held
        db.execute("BEGIN IMMEDIATE")
        assert compat.seed_writer(db, "inst", "source-01", "a" * 32)["epoch"] == 1
        with pytest.raises(ValueError, match="changed"):
            compat.seed_writer(db, "inst", "source-01", "a" * 32)
        moved = compat.transfer_writer(db, "inst", source="source-01", target="target-02", operation_id="b" * 32, expected_epoch=1)
        assert moved == {"installation": "inst", "generation": "target-02", "operation_id": "b" * 32, "epoch": 2}
        for source, epoch in (("source-01", 2), ("target-02", 1)):
            with pytest.raises(ValueError, match="changed"):
                compat.transfer_writer(db, "inst", source=source, target="other-03", operation_id="c" * 32, expected_epoch=epoch)
        with pytest.raises(ValueError, match="Invalid writer"):
            compat.transfer_writer(db, "inst", source="target-02", target="target-02", operation_id="c" * 32, expected_epoch=2)
        db.execute("COMMIT")
        assert compat.current_writer(db, "inst")["generation"] == "target-02"


def test_concurrent_handoffs_admit_exactly_one(tmp_path):
    with closing(_writer_db(tmp_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        compat.seed_writer(db, "inst", "source-01", "a" * 32)
        db.execute("COMMIT")
    results, barrier = [], threading.Barrier(4)

    def race(index):
        with closing(sqlite3.connect(tmp_path / "journal.sqlite3", isolation_level=None, timeout=10)) as db:
            barrier.wait()
            db.execute("BEGIN IMMEDIATE")
            try:
                compat.transfer_writer(db, "inst", source="source-01", target=f"target-{index:02d}",
                                       operation_id=f"{index:032x}", expected_epoch=1)
                db.execute("COMMIT")
                results.append(True)
            except ValueError:
                db.execute("ROLLBACK")
                results.append(False)

    threads = [threading.Thread(target=race, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False, False, False, True]


def _compatible(tmp_path, *, wal=False):
    source = _store(tmp_path / "source.sqlite3", wal=wal)
    target = _store(tmp_path / "target.sqlite3", wal=wal)
    cutover = compat.cutover_compatibility(compat.observe_store(source), compat.observe_store(target), RELEASE)
    return source, target, cutover, compat.evidence_sha256(cutover)


def test_rollback_requires_exact_digest_bound_cutover_evidence(tmp_path):
    source, target, cutover, digest = _compatible(tmp_path)
    now = compat.observe_store(source), compat.observe_store(target)
    forged = {**cutover, "target_content_sha256": now[1]["content_sha256"][::-1]}
    missing = {k: v for k, v in cutover.items() if k != "source_snapshot"}
    extra_schema = {**cutover, "target": {**cutover["target"], "extra": 1}}
    for evidence, expected in ((forged, digest), (forged, compat.evidence_sha256(cutover)),
                               (missing, compat.evidence_sha256(missing)), (extra_schema, compat.evidence_sha256(extra_schema)),
                               (cutover, "1" * 64), (cutover, None)):
        with pytest.raises(ValueError, match="evidence unavailable"):
            compat.rollback_compatibility(evidence, *now, target_stopped=True, cutover_sha256=expected)


@pytest.mark.parametrize("stopped", [1, "yes", None])
def test_rollback_requires_literal_stopped_proof(tmp_path, stopped):
    source, target, cutover, digest = _compatible(tmp_path)
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.rollback_compatibility(cutover, compat.observe_store(source), compat.observe_store(target),
                                      target_stopped=stopped, cutover_sha256=digest)
    assert refused.value.reason == "target_writer_not_stopped"


def test_rollback_refuses_schema_change_after_cutover(tmp_path):
    source, target, cutover, digest = _compatible(tmp_path)
    with closing(sqlite3.connect(target)) as db:
        db.execute("CREATE INDEX later ON items(value)")
        db.commit()
    with pytest.raises(compat.CompatibilityRefused) as refused:
        compat.rollback_compatibility(cutover, compat.observe_store(source), compat.observe_store(target),
                                      target_stopped=True, cutover_sha256=digest)
    assert refused.value.reason == "schema_changed_after_cutover"


def test_wal_observation_preserves_committed_content(tmp_path):
    source, _, _, _ = _compatible(tmp_path, wal=True)
    first = compat.observe_store(source)
    with closing(sqlite3.connect(source)) as db:
        rows = db.execute("SELECT value FROM items").fetchall()
    assert compat.observe_store(source)["content_sha256"] == first["content_sha256"] and rows == [("a",)]
