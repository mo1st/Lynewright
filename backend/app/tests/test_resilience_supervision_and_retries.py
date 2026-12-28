"""Background loops restart and report liveness; retries really dispatch again; interrupted scheduled starts recover."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time

import pytest

from app.services import operator_automation as oa
from app.services.line_engine import ProductionLineStore
from app.services.line_runner import _invocation_key
from app.services.platform_services import PlatformStore
from app.services.run_failure_channel import is_unsettled_attempt
from app.workers import loop_supervision
from app.workers.work_signal import IdlePacer, signal_work, wait_for_work

TENANT = "tenant_a"


# ------------------------------------------------------------- retry identity

def test_an_automatic_retry_gets_its_own_dispatch_only_when_sending_twice_is_safe() -> None:
    first = {"run_key": "rk", "retry_count": 0}
    retried = {"run_key": "rk", "retry_count": 2}
    assert _invocation_key(first, {"read_only": True}, {}) == "rk"
    assert _invocation_key(retried, {"read_only": True}, {}) == "rk:auto:2"
    assert _invocation_key(retried, {}, {"idempotency_key": "line-abc"}) == "rk:auto:2"
    # Neither read-only nor deduplicated by the receiver: never sent a second time automatically.
    assert _invocation_key(retried, {}, {}) == "rk"


def test_a_manual_retry_keeps_its_identity_and_combines_with_automatic_ones() -> None:
    run = {"run_key": "rk", "manual_retry_count": 1, "retry_count": 1}
    assert _invocation_key({"run_key": "rk", "manual_retry_count": 1}, {}, {}) == "rk:retry:1"
    assert _invocation_key(run, {"read_only": True}, {}) == "rk:retry:1:auto:1"


@pytest.mark.parametrize("error,unsettled", [
    ("Integration execution did not succeed: running", True),
    ("Runner lost contact with the job", True),
    ("Integration execution did not succeed: failed", False),
    ("HTTP 503 Service Unavailable", False),
])
def test_an_attempt_with_no_recorded_outcome_is_recognised(error: str, unsettled: bool) -> None:
    assert is_unsettled_attempt(error) is unsettled


# ------------------------------------------------------------- idle pacing

def test_idle_pacing_lengthens_to_the_ceiling_and_resets_on_work() -> None:
    pacer = IdlePacer(1.0, 5.0, 2.0)
    assert [pacer.idle() for _ in range(5)] == [1.0, 2.0, 4.0, 5.0, 5.0]
    assert pacer.busy() == 1.0
    assert pacer.idle() == 1.0


def test_waiting_for_work_returns_early_when_signalled_and_on_stop() -> None:
    wait_for_work(None, 0.0)                    # drop a signal left by code that ran earlier
    timer = threading.Timer(0.05, signal_work)
    timer.start()
    began = time.monotonic()
    assert wait_for_work(None, 5.0) is True
    assert time.monotonic() - began < 2.0
    timer.join()
    stop = threading.Event()
    stop.set()
    began = time.monotonic()
    assert wait_for_work(stop, 5.0, slice_seconds=0.05) is False
    assert time.monotonic() - began < 2.0


# ------------------------------------------------------------- loop supervision

def test_a_failing_loop_is_restarted_until_asked_to_stop(monkeypatch) -> None:
    monkeypatch.setattr(loop_supervision, "log_loop_failure", lambda **_k: None)
    monkeypatch.setattr(loop_supervision, "clear_loop_failures", lambda **_k: None)
    name = "test_loop_restart"
    calls: list[int] = []
    stopped = [False]

    async def body() -> None:
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("boom")
        stopped[0] = True

    async def scenario() -> None:
        real_sleep = asyncio.sleep
        monkeypatch.setattr(loop_supervision.asyncio, "sleep", lambda _d: real_sleep(0))
        await loop_supervision.keep_running(name, body, stop=lambda: stopped[0])

    asyncio.run(scenario())
    assert len(calls) == 3
    assert loop_supervision.loop_liveness()["loops"][name]["restarts"] == 2
    loop_supervision.forget_loop(name)


def test_liveness_flags_a_loop_that_stopped_passing(monkeypatch) -> None:
    name = "test_loop_liveness"
    loop_supervision.record_loop_beat(name, interval_seconds=1.0)
    assert loop_supervision.loop_liveness()["loops"][name]["alive"] is True
    real = time.monotonic
    monkeypatch.setattr(loop_supervision.time, "monotonic", lambda: real() + 10_000)
    report = loop_supervision.loop_liveness()
    assert report["loops"][name]["alive"] is False and report["alive"] is False
    loop_supervision.forget_loop(name)


# ------------------------------------------------------------- scheduler recovery

class _Lines:
    def __init__(self, *_a, **_k):
        pass

    def get_line(self, line_id):
        return {"enabled": True}


@pytest.fixture()
def scheduler(tmp_path, monkeypatch):
    path = tmp_path / "recover.sqlite"

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    with store.connection() as db:
        ProductionLineStore.ensure_schema(db)
        db.commit()
    clock = [1_000_000.0]
    monkeypatch.setattr("app.services.line_engine.ProductionLineStore", _Lines)
    svc = oa.OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={}, now=lambda: clock[0])
    automation = svc.create(name="daily", trigger_type="schedule",
                            trigger_config={"kind": "daily", "time": "06:00", "timezone": "UTC"},
                            action={"line_id": "line_b", "payload": {}}, project_id="p")
    monkeypatch.setattr("app.services.line_engine.ProductionLineStore", ProductionLineStore)
    with store.connection() as db:
        db.execute("UPDATE operator_automations SET next_due_at_epoch=? WHERE id=?", (clock[0] - 5, automation["id"]))
        db.commit()
    dispatched: list[str] = []

    def fake_dispatch(self, automation, **kw):
        dispatched.append(kw["trigger_identity"])
        self._mark_firing(automation, kw["trigger_identity"], oa.FIRING_DISPATCHED, reason="test")
        return {"status": oa.FIRING_DISPATCHED}

    monkeypatch.setattr(oa.OperatorAutomationService, "_dispatch_action", fake_dispatch)
    monkeypatch.setattr(oa.OperatorAutomationService, "busy_reason", lambda self, _now: None)
    return svc, store, clock, dispatched, automation


def _firing(store, automation):
    with store.connection() as db:
        return [dict(row) for row in db.execute(
            "SELECT trigger_identity,status,request_id FROM operator_automation_firings WHERE automation_id=?",
            (automation["id"],))]


def _age_reservation(store, automation, seconds):
    with store.connection() as db:
        db.execute("UPDATE operator_automation_firings SET triggered_at=datetime('now', ?) WHERE automation_id=?",
                   (f"-{int(seconds)} seconds", automation["id"]))
        db.commit()


def test_a_start_interrupted_after_its_reservation_is_dispatched_again(scheduler) -> None:
    svc, store, clock, dispatched, automation = scheduler
    identity = f"schedule:{int(clock[0] - 5)}"
    assert svc._reserve_firing(automation, identity) is True      # the process stopped right here

    svc.process_due(now=clock[0])
    assert dispatched == [] and _firing(store, automation)[0]["status"] == "reserved"   # still within the grace

    _age_reservation(store, automation, 600)
    svc.process_due(now=clock[0])
    assert dispatched == [identity]
    assert _firing(store, automation)[0]["status"] == oa.FIRING_DISPATCHED

    svc.process_due(now=clock[0])
    assert dispatched == [identity]                                # and only once


def test_a_start_that_did_happen_is_recorded_not_repeated(scheduler) -> None:
    svc, store, clock, dispatched, automation = scheduler
    identity = f"schedule:{int(clock[0] - 5)}"
    svc._reserve_firing(automation, identity)
    _age_reservation(store, automation, 600)
    with store.connection() as db:
        db.execute(
            "INSERT INTO line_run_events(tenant_id,run_id,line_id,event_type,stage_id,detail_json,actor_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (TENANT, "run_started", "line_b", "run.started", "",
             json.dumps({"origin": {"automation_id": automation["id"]}}), "", time.time()))
        db.commit()

    svc.process_due(now=clock[0])
    assert dispatched == []
    firing = _firing(store, automation)[0]
    assert firing["status"] == oa.FIRING_DISPATCHED and firing["request_id"] == "run_started"
