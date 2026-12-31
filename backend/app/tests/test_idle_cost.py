"""What runs all day while nothing happens must not get slower with every finished job."""
from __future__ import annotations

import asyncio
import sqlite3
import time

import httpx
import pytest
from fastapi import FastAPI

from app.database import get_db_path
from app.routers.integration_runner import router
from app.services import integration_host
from app.services import operator_automation as oa
from app.services.integration_runner import CLAIM_PROBE, IntegrationRunnerService
from app.services.integration_worker_invocations import IntegrationWorkerInvocationStore
from app.services.line_engine import ProductionLineEngine, ProductionLineStore
from app.services.line_runner import ContractStepRunStore
from app.services.platform_services import PlatformStore
from app.services.work_watch import waiting_claims

TENANT = "ten_default"
CLAIM = "/api/runner/v1/claim"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "idle.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_WORK_WATCH_INTERVAL_SECONDS", "0.02")
    store = PlatformStore()
    with store.connection() as db:
        ProductionLineStore.ensure_schema(db)
        ContractStepRunStore.ensure_schema(db)
        IntegrationRunnerService(store).ensure_schema(db)
        IntegrationWorkerInvocationStore(store).ensure_schema(db)
        db.commit()
    return store


def write(sql, *values):
    """A commit made by another process."""
    db = sqlite3.connect(get_db_path())
    with db:
        db.execute(sql, values)
    db.close()


# ------------------------------------------------------------------ starts whose run failed later


def _start(service, automation, number, run_id, reason="line_action", **run):
    with service._connection() as db, db:
        db.execute("INSERT INTO operator_automation_firings(id,tenant_id,automation_id,trigger_identity,status,reason,request_id) VALUES (?,?,?,?,?,?,?)",
                   (f"fir_{number}", TENANT, automation["id"], f"schedule:{number}", oa.FIRING_DISPATCHED, reason, run_id))
        if reason == "line_action":
            db.execute("INSERT INTO line_runs(tenant_id,id,line_id,status,created_at,updated_at) VALUES (?,?,'line',?,0,0)", (TENANT, run_id, run["status"]))
        else:
            db.execute("INSERT INTO contract_step_runs(tenant_id,run_key,contract,operation,payload_json,status,error,created_at,updated_at) VALUES (?,?,'c','o','{}',?,?,0,0)",
                       (TENANT, run_id, run["status"], run.get("error", "")))


def _noted(service):
    with service._connection() as db:
        return {str(row["trigger_identity"]): str(row["reason"]) for row in db.execute(
            "SELECT trigger_identity,reason FROM operator_automation_firings WHERE trigger_identity LIKE '%:error'")}


def test_only_starts_with_a_new_failure_are_read_in_full(store, monkeypatch):
    service = oa.OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={})
    automation = service.create(name="Daily", trigger_type="schedule", project_id="p",
                                trigger_config={"kind": "daily", "time": "06:00", "timezone": "UTC"}, objective_template="x")
    for number in range(40):
        _start(service, automation, number, f"run_{number}", status="done")
    _start(service, automation, 40, "run_40", status="failed")
    _start(service, automation, 41, "step_41", reason="contract_action", status="failed", error="no answer")
    _start(service, automation, 42, "step_42", reason="contract_action", status="succeeded")
    read = []
    whole = ProductionLineEngine.get_run
    monkeypatch.setattr(ProductionLineEngine, "get_run", lambda self, run_id: read.append(run_id) or whole(self, run_id))

    service._reconcile_action_firings()
    assert read == ["run_40"]
    noted = _noted(service)
    assert set(noted) == {"schedule:40:error", "schedule:41:error"} and noted["schedule:41:error"] == "contract_action_error: no answer"

    service._reconcile_action_firings()          # already noted: nothing is read or written again
    assert read == ["run_40"] and _noted(service) == noted

    write("UPDATE line_runs SET status='failed' WHERE id='run_7'")   # one that fails later is still found
    service._reconcile_action_firings()
    assert read == ["run_40", "run_7"] and "schedule:7:error" in _noted(service)


def test_a_missing_table_of_one_kind_does_not_hide_the_other(store):
    service = oa.OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={})
    automation = service.create(name="Daily", trigger_type="schedule", project_id="p",
                                trigger_config={"kind": "daily", "time": "06:00", "timezone": "UTC"}, objective_template="x")
    _start(service, automation, 1, "step_1", reason="contract_action", status="failed", error="no answer")
    write("DROP TABLE line_runs")
    service._reconcile_action_firings()
    assert set(_noted(service)) == {"schedule:1:error"}


# ------------------------------------------------------------------ the host worker looks for a step


def _step(tenant, key, status, *, available=0.0, lease=0.0, created=0.0):
    write("INSERT INTO contract_step_runs(tenant_id,run_key,contract,operation,payload_json,status,available_at,lease_expires_at,created_at,updated_at)"
          " VALUES (?,?,'c','o','{}',?,?,?,?,0)", tenant, key, status, available, lease, created)


def test_the_look_for_a_step_never_reads_finished_ones(store, monkeypatch):
    seen = []
    host = ContractStepRunStore(store)
    connection = PlatformStore.connection
    from contextlib import contextmanager

    @contextmanager
    def traced(self):
        with connection(self) as db:
            db.set_trace_callback(seen.append)
            yield db
    monkeypatch.setattr(PlatformStore, "connection", traced)
    assert host.claim_next_for_worker(worker_id="w") is None
    look = next(sql for sql in seen if "FROM contract_step_runs" in sql and "tenant_id,available_at" in sql)
    with connection(store) as db:
        plan = [str(row[3]) for row in db.execute("EXPLAIN QUERY PLAN " + look)]
    steps = [line for line in plan if "contract_step_runs" in line]
    assert any("contract_step_runs_queued" in line for line in steps) and any("contract_step_runs_leased" in line for line in steps)
    assert all("INDEX" in line for line in steps), plan


def test_the_oldest_open_step_of_any_tenant_comes_first(store):
    now = time.time()
    _step("a", "finished", "succeeded")
    _step("a", "later", "queued", available=now + 600)
    _step("a", "held", "running", available=1, lease=now + 600)
    _step("a", "no-lease", "running", available=1)
    _step("b", "second", "queued", available=20)
    _step("c", "lost", "running", available=10, lease=now - 5)
    host = ContractStepRunStore(store)
    assert [host.claim_next_for_worker(worker_id="w")["run_key"] for _ in range(2)] == ["lost", "second"]
    assert host.claim_next_for_worker(worker_id="w") is None


# ------------------------------------------------------------------ a runner waits for work


@pytest.fixture()
def runner(store, monkeypatch):
    monkeypatch.setattr(integration_host, "store", store)
    looks = []

    def claim(self, identity, *, wait_seconds=0):
        looks.append(wait_seconds)
        with self.store.connection() as db:
            if db.execute("SELECT 1 FROM integration_runner_tokens WHERE id=? AND revoked_at IS NOT NULL", (identity["runner_id"],)).fetchone():
                from app.services.platform_services import PlatformOperationError
                raise PlatformOperationError("Runner token is revoked.")
            row = db.execute("SELECT id FROM integration_worker_invocations WHERE integration_id=? AND status='queued'", (identity["integration_id"],)).fetchone()
        return {"id": row["id"]} if row else None
    monkeypatch.setattr(IntegrationRunnerService, "claim", claim)
    for number in (1, 2):
        write("INSERT INTO integration_runner_tokens(id,tenant_id,integration_id,token_hash,created_at) VALUES (?,?,?,?,'')",
              f"run_{number}", TENANT, f"tool_{number}", IntegrationRunnerService.token_digest(f"token-{number}"))
    application = FastAPI()
    application.include_router(router)
    return application, looks


def _queue(tool, key):
    write("INSERT INTO integration_worker_invocations(tenant_id,id,contribution_id,integration_id,execution_plane,operation,args_json)"
          " VALUES (?,?,'c',?,'container','run','[]')", TENANT, key, tool)


def _run(application, scenario):
    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://api.test") as client:
            return await scenario(client)
    return asyncio.run(main())


def _ask(client, wait, number=1):
    return client.post(CLAIM, headers={"Authorization": f"Bearer token-{number}"}, json={"wait_seconds": wait})


async def _waiting(count=1):
    for _ in range(400):
        if waiting_claims() == count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the claim does not wait")


def test_a_waiting_runner_looks_again_only_for_its_own_work(runner):
    application, looks = runner

    async def scenario(client):
        waiting = asyncio.create_task(_ask(client, 20))
        await _waiting()
        await asyncio.sleep(0.2)
        before = len(looks)
        for number in range(5):                      # other work and other writes do not concern it
            _queue("tool_2", f"other_{number}")
            write("UPDATE integration_runner_tokens SET last_seen_at=? WHERE id='run_2'", str(number))
            await asyncio.sleep(0.05)
        assert len(looks) == before <= 2 and not waiting.done()
        started = time.monotonic()
        _queue("tool_1", "mine")
        answer = await waiting
        assert time.monotonic() - started < 2
        return answer
    answer = _run(application, scenario)
    assert answer.status_code == 200 and answer.json() == {"invocation": {"id": "mine"}} and waiting_claims() == 0


def test_a_withdrawn_token_ends_the_wait_with_a_refusal(runner):
    application, _looks = runner

    async def scenario(client):
        waiting = asyncio.create_task(_ask(client, 20))
        await _waiting()
        write("UPDATE integration_runner_tokens SET revoked_at='now' WHERE id='run_1'")
        return await asyncio.wait_for(waiting, 5)
    assert _run(application, scenario).status_code == 409


def test_a_runner_whose_wait_is_refused_does_not_spin(runner, monkeypatch):
    application, looks = runner
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_MAX_WAITERS", "0")

    async def scenario(client):
        started = time.monotonic()
        answer = await _ask(client, 0.4)
        quick = time.monotonic()
        await _ask(client, 0)
        return answer, quick - started, time.monotonic() - quick
    answer, slow, quick = _run(application, scenario)
    assert answer.json() == {"invocation": None} and slow >= 0.35 and quick < 0.3 and looks == [0, 0]


def test_the_probe_seeks_queued_work_by_index(store):
    with store.connection() as db:
        plan = [str(row[3]) for row in db.execute("EXPLAIN QUERY PLAN " + CLAIM_PROBE.sql)]
    assert any("SEARCH i USING INDEX integration_worker_invocations_" in line for line in plan), plan
