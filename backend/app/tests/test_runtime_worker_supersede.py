"""Stale runtime worker records left behind by SIGKILLed deploys are closed out."""
from __future__ import annotations

from contextlib import closing

import pytest

from app.database import get_connection, init_db
from app.services.job_queue import DatabaseRuntimeJobQueue

OLD = "2026-01-01 10:00:00"
MARKER = "superseded_after_restart"


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "workers.sqlite3"))
    init_db()
    return DatabaseRuntimeJobQueue()


def seed(worker_id, *, kind="worker", group="api", status="online", heartbeat=OLD, **extra):
    columns = {
        "worker_id": worker_id, "worker_kind": kind, "instance_group": group,
        "worker_status": status, "last_heartbeat_at": heartbeat, **extra,
    }
    with closing(get_connection()) as db, db:
        db.execute(
            f"INSERT INTO runtime_workers({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
            tuple(columns.values()),
        )


def row(worker_id):
    with closing(get_connection()) as db:
        return dict(db.execute("SELECT * FROM runtime_workers WHERE worker_id=?", (worker_id,)).fetchone())


def sweep(queue, worker_id="new", **kwargs):
    return queue.supersede_stale_workers(worker_id=worker_id, instance_group=kwargs.pop("instance_group", "api"), **kwargs)


def test_old_records_become_terminal_and_new_worker_stays_online(queue):
    for index in range(3):
        seed(f"old-{index}")
    queue.mark_worker_healthy(worker_id="new", instance_group="api")
    assert sweep(queue) == 3
    for index in range(3):
        record = row(f"old-{index}")
        assert record["worker_status"] == "offline"
        assert record["failure_reason"] == MARKER
        assert record["terminal_state_acknowledged_at"]
        assert record["last_heartbeat_at"] == OLD
    assert row("new")["worker_status"] == "online"
    with closing(get_connection()) as db:
        assert db.execute("SELECT COUNT(*) FROM runtime_workers").fetchone()[0] == 4
    assert sweep(queue) == 0


def test_recent_heartbeat_is_not_superseded(queue):
    with closing(get_connection()) as db:
        fresh = db.execute("SELECT datetime('now','-5 seconds')").fetchone()[0]
    seed("recent", heartbeat=fresh)
    assert sweep(queue) == 0
    assert row("recent")["worker_status"] == "online"


def test_other_kind_or_group_is_untouched(queue):
    seed("other-group", group="other")
    seed("other-kind", kind="supervisor", generation_id="g1")
    assert sweep(queue) == 0
    assert row("other-group")["worker_status"] == "online"
    assert row("other-kind")["worker_status"] == "online"


def test_job_holder_is_not_superseded_until_job_is_recovered(queue):
    seed("holder")
    with closing(get_connection()) as db, db:
        db.execute(
            "INSERT INTO runtime_jobs(job_type,payload_json,status,locked_by,lease_expires_at) "
            "VALUES('x','{}','running','holder',datetime('now','+60 seconds'))"
        )
    assert sweep(queue) == 0
    assert row("holder")["worker_status"] == "online"
    with closing(get_connection()) as db, db:
        db.execute("UPDATE runtime_jobs SET lease_expires_at=datetime('now','-5 seconds')")
    # An expired lease is still the job's recovery path; the record stays until it is reclaimed.
    assert sweep(queue) == 0
    claimed = queue.claim_next(worker_id="new", lease_seconds=60)
    assert claimed is not None and claimed["locked_by"] == "new"
    assert sweep(queue) == 1
    assert row("holder")["failure_reason"] == MARKER


def test_superseded_records_are_not_counted_as_stale_workers(queue):
    for index in range(3):
        seed(f"old-{index}")
    queue.mark_worker_healthy(worker_id="new", instance_group="api")
    assert queue.health()["workers"]["stale_count"] == 3
    sweep(queue)
    assert queue.health()["workers"]["stale_count"] == 0


def test_orphan_and_blocked_generations_are_left_for_the_existing_rules(queue):
    seed("orphan", kind="supervisor", generation_id="g1", orphan_worker_possible=1)
    seed("blocked", kind="supervisor", generation_id="g2", replacement_blocked=1)
    seed("limit", kind="supervisor", generation_id="g3", restart_limit_exceeded=1)
    seed("failed", kind="supervisor", generation_id="g4", status="failed")
    assert sweep(queue, worker_kind="supervisor") == 0
    assert {row(w)["failure_reason"] for w in ("orphan", "blocked", "limit", "failed")} == {""}
    seed("plain", kind="supervisor", generation_id="g5")
    assert sweep(queue, worker_kind="supervisor", exclude_generation_id="g5") == 0
    assert sweep(queue, worker_kind="supervisor") == 1
    record = row("plain")
    assert (record["worker_status"], record["supervisor_task_status"]) == ("offline", "stopped")
    assert not queue.health()["instances"][0]["terminal"]


def test_revived_record_clears_the_superseded_marker(queue):
    seed("old")
    sweep(queue)
    queue.mark_worker_healthy(worker_id="old", instance_group="api")
    record = row("old")
    assert record["worker_status"] == "online"
    assert record["failure_reason"] == "" and record["terminal_state_acknowledged_at"] is None
