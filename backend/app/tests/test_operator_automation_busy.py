"""Scheduled line runs wait while another line run is working, so two lines never compete for the server."""
from __future__ import annotations

import json
import sqlite3

import pytest

from app.services import operator_automation as oa
from app.services.line_engine import ProductionLineStore
from app.services.platform_services import PlatformStore

TENANT = "tenant_a"
DEF = {"stages": [{"id": "render", "kind": "operation"}, {"id": "review", "kind": "gate:review"}]}


class _Lines:
    def __init__(self, *_a, **_k):
        pass

    def get_line(self, line_id):
        return {"enabled": True}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    path = tmp_path / "busy.sqlite"

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    store = PlatformStore(connect)
    with store.connection() as db:
        ProductionLineStore.ensure_schema(db)
        db.execute("INSERT INTO production_lines (tenant_id,id,project_id,name,definition_json,created_at,updated_at) "
                   "VALUES (?,?,?,?,?,0,0)", (TENANT, "line_a", "p", "A", json.dumps(DEF)))
        db.commit()
    clock = [1_000_000.0]
    monkeypatch.setattr("app.services.line_engine.ProductionLineStore", _Lines)
    svc = oa.OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={}, now=lambda: clock[0])
    monkeypatch.setattr("app.services.line_engine.ProductionLineStore", ProductionLineStore)
    dispatched: list[str] = []

    def fake_dispatch(self, automation, **_kw):
        dispatched.append(automation["name"])
        self._mark_firing(automation, _kw["trigger_identity"], oa.FIRING_DISPATCHED, reason="test")
        self._touch_last_triggered(automation)
        return {"status": oa.FIRING_DISPATCHED}

    monkeypatch.setattr(oa.OperatorAutomationService, "_dispatch_action", fake_dispatch)
    return svc, store, clock, dispatched


def _auto(svc, store, name, due):
    from unittest import mock
    with mock.patch("app.services.line_engine.ProductionLineStore", _Lines):
        a = svc.create(name=name, trigger_type="schedule",
                       trigger_config={"kind": "daily", "time": "06:00", "timezone": "UTC"},
                       action={"line_id": "line_b", "payload": {}}, project_id="p")
    with store.connection() as db:
        db.execute("UPDATE operator_automations SET next_due_at_epoch=? WHERE id=?", (due, a["id"]))
        db.commit()
    return a


def _run(store, status, stage, updated):
    with store.connection() as db:
        db.execute("INSERT INTO line_runs (tenant_id,id,line_id,project_id,status,current_stage,created_at,updated_at) "
                   "VALUES (?,?,?,?,?,?,?,?)", (TENANT, "run_1", "line_a", "p", status, stage, updated, updated))
        db.commit()


def _set_run(store, status):
    with store.connection() as db:
        db.execute("UPDATE line_runs SET status=? WHERE id='run_1'", (status,))
        db.commit()


def test_two_lines_due_together_start_one_at_a_time(env):
    svc, store, clock, dispatched = env
    _auto(svc, store, "first", clock[0] - 60)
    _auto(svc, store, "second", clock[0] - 30)
    out = svc.process_due()
    assert dispatched == ["first"] and out["waiting"] == [out["waiting"][0]] and len(out["waiting"]) == 1
    clock[0] += 60                                   # first's run has not appeared yet: grace keeps second waiting
    assert svc.process_due()["fired"] == [] and dispatched == ["first"]
    _run(store, "running", "render", clock[0])       # first's run is rendering
    clock[0] += oa.BUSY_START_GRACE_SECONDS
    assert svc.process_due()["fired"] == [] and dispatched == ["first"]
    _set_run(store, "done")                          # first finished: second starts
    clock[0] += 60
    svc.process_due()
    assert dispatched == ["first", "second"]


def test_a_run_waiting_for_human_review_does_not_block(env):
    svc, store, clock, dispatched = env
    _run(store, "waiting", "review", clock[0])
    _auto(svc, store, "next", clock[0] - 10)
    svc.process_due()
    assert dispatched == ["next"]


def test_waiting_at_a_working_stage_blocks_and_stale_runs_do_not(env):
    svc, store, clock, dispatched = env
    _run(store, "waiting", "render", clock[0])
    _auto(svc, store, "next", clock[0] - 10)
    assert "line_a" in (svc.busy_reason() or "")
    svc.process_due()
    assert dispatched == []
    clock[0] += oa.BUSY_STALE_SECONDS + 1          # the run stopped changing three hours ago: no longer blocks
    svc.process_due()
    assert dispatched == ["next"]


def test_gives_up_after_max_wait_and_moves_to_next_window(env):
    svc, store, clock, dispatched = env
    a = _auto(svc, store, "late", clock[0] - oa.BUSY_MAX_WAIT_SECONDS - 1)
    _run(store, "running", "render", clock[0])
    out = svc.process_due()
    assert dispatched == [] and a["id"] in out["failed"]
    firings = svc.list_firings(a["id"])
    assert firings[0]["status"] == oa.FIRING_SKIPPED_BUSY
    assert svc.get(a["id"])["next_due_at_epoch"] > clock[0]
