"""Worker claims may wait on the server; workers that do not ask keep the old answer."""
import asyncio
import base64
import json
import sqlite3
import threading
import time

import anyio.to_thread
import httpx
import pytest
from fastapi import FastAPI

from app.database import get_db_path
from app.middleware.request_logging import RequestLoggingMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.routers.integration_deployments import router
from app.services import work_watch
from app.services.integration_deployments import IntegrationDeployments
from app.services.source_builds import CLAIM_PROBE, SourceBuilds
from app.services.source_runtimes import SourceRuntimes

BUILD_CLAIM = "/api/deployer/v1/source-builds/claim"
CLAIMS = ("/api/deployer/v1/claim", BUILD_CLAIM, "/api/deployer/v1/source-runtimes/claim", "/api/deployer/v1/source-mcp/claim")
LONG = 20  # A wait no passing test ever sits through.


@pytest.fixture
def api(tmp_path, monkeypatch):
    for key in ("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED"):
        monkeypatch.setenv(key, "1")
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "confirm")
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "claims.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_WORK_WATCH_INTERVAL_SECONDS", "0.02")
    application = FastAPI()
    application.include_router(router)
    # The same request-wrapping layers the real application adds around every route.
    application.add_middleware(RequestLoggingMiddleware)
    application.add_middleware(SecurityHeadersMiddleware)
    deployments = IntegrationDeployments()
    workers = [deployments.enroll(name=f"Worker {index}", base_image="localhost/fixture@sha256:" + "a" * 64) for index in range(6)]
    with deployments.store.connection() as db:
        SourceRuntimes.schema(db)
    return application, workers


def headers(worker):
    return {"Authorization": "Bearer " + worker["token"]}


def other_process():
    """A separate connection, as the second server process would hold."""
    return sqlite3.connect(get_db_path())


def request_release(worker, build_id="bld_" + "1" * 32):
    with other_process() as db:
        db.execute("INSERT INTO integration_source_builds(id,tenant_id,project_id,client_id,draft_id,worker_id,intent_json,intent_hash,state,created_by,created_at,expires_at)"
                   " VALUES(?,?,?,?,?,?,?,?, 'release_requested','fixture',?,?)",
                   (build_id, "ten_default", "project-a", "client-a", "drf_" + "4" * 24, worker["worker_id"], '{"build":"fixture"}', "b" * 64, time.time(), time.time() + 600))


def add_runtime(worker, state="running", runtime_id="srt_" + "6" * 32):
    with other_process() as db:
        db.execute("INSERT INTO source_runtimes(id,tenant_id,project_id,client_id,worker_id,build_id,intent_json,intent_hash,state,created_at,expires_at,lease_id,observed_at)"
                   " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (runtime_id, "ten_default", "project-a", "client-a", worker["worker_id"], "bld_" + "1" * 32, '{"runtime":"fixture"}', "c" * 64, state,
                    time.time(), time.time() + 600, "a" * 48, time.time()))
    return runtime_id


def run(application, scenario):
    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://api.test") as client:
            return await scenario(client)
    return asyncio.run(main())


async def until(predicate, limit=5.0):
    deadline = time.monotonic() + limit
    while not predicate():
        assert time.monotonic() < deadline, "condition was not reached"
        await asyncio.sleep(0.005)


def test_a_claim_without_a_wait_answers_at_once_as_before(api):
    application, workers = api

    async def scenario(client):
        started = time.monotonic()
        answers = []
        for path in CLAIMS:
            for body in ({}, None):  # Released workers send an empty object; some clients send nothing.
                response = await client.post(path, headers=headers(workers[0]), **({"json": body} if body is not None else {}))
                assert response.status_code == 200
                answers.append(response.json())
        assert time.monotonic() - started < 2
        return answers

    answers = run(application, scenario)
    assert answers[0] == answers[1] == {"deployment": None}
    assert answers[2] == answers[3] == {"build": None}
    assert answers[4] == answers[5] == {"runtimes": []}
    assert answers[6] == answers[7] == {"request": None}
    assert work_watch.waiting_claims() == 0


def test_a_waiting_claim_answers_at_once_when_work_exists(api):
    application, workers = api
    request_release(workers[0])

    async def scenario(client):
        started = time.monotonic()
        response = await client.post(BUILD_CLAIM, headers=headers(workers[0]), json={"wait_seconds": LONG})
        return response.json(), time.monotonic() - started

    answer, elapsed = run(application, scenario)
    assert answer["build"]["action"] == "release" and elapsed < 2


def test_a_waiting_claim_answers_empty_when_the_wait_runs_out(api):
    application, workers = api

    async def scenario(client):
        started = time.monotonic()
        response = await client.post(BUILD_CLAIM, headers=headers(workers[0]), json={"wait_seconds": 0.15})
        return response.json(), time.monotonic() - started

    answer, elapsed = run(application, scenario)
    assert answer == {"build": None} and 0.14 <= elapsed < 2
    assert work_watch.waiting_claims() == 0


def test_the_wait_is_bounded_by_the_configured_ceiling_and_zero_turns_it_off(api, monkeypatch):
    application, workers = api

    async def scenario(client):
        started = time.monotonic()
        response = await client.post(BUILD_CLAIM, headers=headers(workers[0]), json={"wait_seconds": LONG})
        return response.json(), time.monotonic() - started

    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_MAX_SECONDS", "0.1")
    answer, elapsed = run(application, scenario)
    assert answer == {"build": None} and 0.09 <= elapsed < 2
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_MAX_SECONDS", "0")
    answer, elapsed = run(application, scenario)
    assert answer == {"build": None} and elapsed < 2


def test_work_committed_by_another_connection_wakes_only_its_own_worker(api):
    application, workers = api

    async def scenario(client):
        mine = asyncio.create_task(client.post(BUILD_CLAIM, headers=headers(workers[0]), json={"wait_seconds": LONG}))
        other = asyncio.create_task(client.post(BUILD_CLAIM, headers=headers(workers[1]), json={"wait_seconds": LONG}))
        await until(lambda: work_watch.waiting_claims() == 2)
        started = time.monotonic()
        await asyncio.to_thread(request_release, workers[0])
        response = await asyncio.wait_for(mine, 5)
        elapsed = time.monotonic() - started
        still_waiting = not other.done()
        other.cancel()
        return response.json(), elapsed, still_waiting

    answer, elapsed, still_waiting = run(application, scenario)
    assert answer["build"]["action"] == "release" and answer["build"]["intent"] == {"build": "fixture"}
    assert elapsed < 2 and still_waiting


def test_a_queued_relay_request_reaches_a_waiting_worker(api):
    application, workers = api
    runtime_id = add_runtime(workers[0])

    def enqueue():
        with other_process() as db:
            db.execute("INSERT INTO source_mcp_requests(id,runtime_id,worker_id,state,payload_json,headers_json,created_at,expires_at) VALUES(?,?,?,'queued',?,?,?,?)",
                       ("smr_" + "7" * 32, runtime_id, workers[0]["worker_id"], '{"jsonrpc":"2.0","method":"ping"}', "{}", time.time(), time.time() + 20))

    async def scenario(client):
        waiting = asyncio.create_task(client.post("/api/deployer/v1/source-mcp/claim", headers=headers(workers[0]), json={"wait_seconds": LONG}))
        await until(lambda: work_watch.waiting_claims() == 1)
        started = time.monotonic()
        await asyncio.to_thread(enqueue)
        response = await asyncio.wait_for(waiting, 5)
        return response.json(), time.monotonic() - started

    answer, elapsed = run(application, scenario)
    assert answer["request"]["id"] == "smr_" + "7" * 32 and answer["request"]["payload"]["method"] == "ping"
    assert elapsed < 2


def test_waiting_claims_hold_no_pool_thread(api):
    application, workers = api

    async def scenario(client):
        limiter = anyio.to_thread.current_default_thread_limiter()
        previous, limiter.total_tokens = limiter.total_tokens, 1
        try:
            waiting = [asyncio.create_task(client.post(path, headers=headers(worker), json={"wait_seconds": LONG}))
                       for worker in workers for path in CLAIMS]
            await until(lambda: work_watch.waiting_claims() == len(waiting))
            # With one pool thread and 24 parked claims an ordinary blocking endpoint still answers.
            response = await asyncio.wait_for(client.get("/api/deployer/v1/readiness", headers=headers(workers[0])), 5)
            parked = sum(not task.done() for task in waiting)
            assert limiter.borrowed_tokens == 0
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            return response.status_code, parked, len(waiting)
        finally:
            limiter.total_tokens = previous

    status, parked, total = run(application, scenario)
    assert status == 200 and parked == total == 24
    assert work_watch.waiting_claims() == 0


def test_claims_beyond_the_waiter_bound_answer_at_once(api, monkeypatch):
    application, workers = api
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_MAX_WAITERS", "1")

    async def scenario(client):
        first = asyncio.create_task(client.post(BUILD_CLAIM, headers=headers(workers[0]), json={"wait_seconds": LONG}))
        await until(lambda: work_watch.waiting_claims() == 1)
        started = time.monotonic()
        second = await client.post(BUILD_CLAIM, headers=headers(workers[1]), json={"wait_seconds": LONG})
        elapsed = time.monotonic() - started
        parked = not first.done()
        first.cancel()
        return second.json(), elapsed, parked

    answer, elapsed, parked = run(application, scenario)
    assert answer == {"build": None} and elapsed < 2 and parked


def test_the_runtime_list_waits_only_for_a_start_or_stop(api):
    application, workers = api
    add_runtime(workers[0], "running")

    async def scenario(client):
        started = time.monotonic()
        quiet = await client.post("/api/deployer/v1/source-runtimes/claim", headers=headers(workers[0]), json={"wait_seconds": 0.15})
        waited = time.monotonic() - started
        waiting = asyncio.create_task(client.post("/api/deployer/v1/source-runtimes/claim", headers=headers(workers[0]), json={"wait_seconds": LONG}))
        await until(lambda: work_watch.waiting_claims() == 1)

        def stop():
            with other_process() as db:
                db.execute("UPDATE source_runtimes SET state='stop_requested' WHERE worker_id=?", (workers[0]["worker_id"],))
        await asyncio.to_thread(stop)
        return quiet.json(), waited, (await asyncio.wait_for(waiting, 5)).json()

    quiet, waited, stopped = run(application, scenario)
    assert [item["action"] for item in quiet["runtimes"]] == ["observe"] and waited >= 0.14
    assert [item["action"] for item in stopped["runtimes"]] == ["stop"]


@pytest.mark.parametrize("path", CLAIMS)
def test_a_worker_revoked_while_it_waits_is_refused_at_once(api, path, monkeypatch):
    application, workers = api
    looks = []
    in_pool = work_watch.run_in_threadpool

    async def look(call):
        result = await in_pool(call)
        looks.append(call)
        return result

    monkeypatch.setattr(work_watch, "run_in_threadpool", look)

    async def scenario(client):
        waiting = asyncio.create_task(client.post(path, headers=headers(workers[0]), json={"wait_seconds": LONG}))
        bystander = asyncio.create_task(client.post(path, headers=headers(workers[1]), json={"wait_seconds": LONG}))
        # A claim counts as waiting just before its first look; a revocation in between is refused with 404.
        await until(lambda: work_watch.waiting_claims() == 2 and len(looks) == 2)
        started = time.monotonic()
        await asyncio.to_thread(IntegrationDeployments().revoke_worker, workers[0]["worker_id"])
        response = await asyncio.wait_for(waiting, 5)
        elapsed = time.monotonic() - started
        untouched = not bystander.done()
        bystander.cancel()
        return response.status_code, elapsed, untouched

    status, elapsed, untouched = run(application, scenario)
    assert status == 401 and elapsed < 2 and untouched


def test_work_is_not_handed_to_a_waiter_whose_access_ended(api):
    """Even if work and revocation land together, the repeated check comes first."""
    application, workers = api

    def revoke_and_queue():
        with other_process() as db:
            db.execute("UPDATE deployment_workers SET enabled=0 WHERE id=?", (workers[0]["worker_id"],))
        request_release(workers[0])

    async def scenario(client):
        waiting = asyncio.create_task(client.post(BUILD_CLAIM, headers=headers(workers[0]), json={"wait_seconds": LONG}))
        await until(lambda: work_watch.waiting_claims() == 1)
        await asyncio.to_thread(revoke_and_queue)
        return (await asyncio.wait_for(waiting, 5)).status_code

    # Refused either way: 401 from the repeated check after waiting, or 404 when the
    # revocation lands before the claim's first look.
    assert run(application, scenario) in {401, 404}
    with other_process() as db:
        assert db.execute("SELECT state FROM integration_source_builds").fetchone()[0] == "release_requested"


def test_a_caller_that_hung_up_is_not_handed_work(api):
    _application, workers = api
    identity = IntegrationDeployments().authenticate(workers[0]["token"])
    builds = SourceBuilds(tenant_id=identity["tenant_id"])
    claims = []

    async def gone():
        return True

    async def scenario():
        waiting = asyncio.create_task(work_watch.claim_with_wait(
            builds.store, probe=CLAIM_PROBE, key=identity["id"], wait_seconds=LONG,
            claim=lambda: claims.append(1) or builds.claim(identity), disconnected=gone))
        await until(lambda: work_watch.waiting_claims() == 1 and claims)
        await asyncio.to_thread(request_release, workers[0])
        return await asyncio.wait_for(waiting, 5)

    assert asyncio.run(scenario()) is None
    assert claims == [1]
    with other_process() as db:
        assert db.execute("SELECT state FROM integration_source_builds").fetchone()[0] == "release_requested"


def test_idle_claims_do_not_write(api):
    application, workers = api
    add_runtime(workers[0], "running")

    async def scenario(client):
        async def every_claim():
            for path in CLAIMS:
                assert (await client.post(path, headers=headers(workers[0]), json={})).status_code == 200
        await every_claim()  # The first look may record that the worker was seen.
        watching = other_process()
        try:
            before = watching.execute("PRAGMA data_version").fetchone()[0]
            for _ in range(3):
                await every_claim()
            return before, watching.execute("PRAGMA data_version").fetchone()[0]
        finally:
            watching.close()

    before, after = run(application, scenario)
    assert before == after


def test_worker_liveness_is_still_refreshed_once_it_has_aged(api, monkeypatch):
    application, workers = api
    monkeypatch.setenv("LYNEWRIGHT_WORKER_LAST_SEEN_REFRESH_SECONDS", "30")

    def seen():
        with other_process() as db:
            return db.execute("SELECT last_seen FROM deployment_workers WHERE id=?", (workers[0]["worker_id"],)).fetchone()[0]

    async def scenario(client):
        await client.post(CLAIMS[0], headers=headers(workers[0]), json={})
        first = seen()
        await client.post(CLAIMS[0], headers=headers(workers[0]), json={})
        unchanged = seen()
        with other_process() as db:
            db.execute("UPDATE deployment_workers SET last_seen=last_seen-31 WHERE id=?", (workers[0]["worker_id"],))
        await client.post(CLAIMS[0], headers=headers(workers[0]), json={})
        return first, unchanged, seen()

    first, unchanged, refreshed = run(application, scenario)
    assert first is not None and unchanged == first and refreshed >= first


def test_a_relay_result_wakes_the_waiting_caller(api, monkeypatch):
    _application, workers = api
    monkeypatch.setenv("LYNEWRIGHT_RELAY_RESULT_FALLBACK_POLL_SECONDS", "10")  # Only a wake-up can make this fast.
    runtime_id = add_runtime(workers[0])
    identity = IntegrationDeployments().authenticate(workers[0]["token"])
    runtimes = SourceRuntimes(tenant_id=identity["tenant_id"])
    monkeypatch.setattr(runtimes, "require_connection", lambda *_args, **_kwargs: {"worker_id": identity["id"]})
    body = base64.b64encode(b'{"ok":true}').decode()
    seen = {}

    def relay_worker():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            request = runtimes.claim_request(identity)
            if request:
                seen.update(request)
                time.sleep(0.05)  # The caller is parked by now; only the result commit can wake it.
                runtimes.complete_request(identity, request["id"], lease_id=request["lease_id"],
                                          response={"status_code": 200, "headers": {"content-type": "application/json"}, "body_base64": body})
                return
            time.sleep(0.01)

    thread = threading.Thread(target=relay_worker)
    thread.start()
    started = time.monotonic()
    response = runtimes.forward(runtime_id, project_id="project-a", integration_id="lynewright.fixture",
                                payload={"jsonrpc": "2.0", "method": "ping"}, headers={"accept": "application/json"})
    elapsed = time.monotonic() - started
    thread.join(5)
    assert response["status_code"] == 200 and json.loads(response["body"]) == {"ok": True}
    assert seen["payload"]["method"] == "ping" and elapsed < 3
    with other_process() as db:
        assert db.execute("SELECT COUNT(*) FROM source_mcp_requests").fetchone()[0] == 0


def test_a_change_listener_reports_commits_and_times_out_quietly(api):
    _application, workers = api
    store = IntegrationDeployments().store
    with work_watch.change_listener(store) as changes:
        mark = changes.mark()
        while changes.wait(mark, 0.1):  # Settle the look every newcomer is given.
            mark = changes.mark()
        started = time.monotonic()
        assert changes.wait(mark, 0.05) is False and time.monotonic() - started >= 0.04
        threading.Timer(0.02, add_runtime, args=(workers[0],), kwargs={"state": "stopped"}).start()
        assert changes.wait(mark, 5) is True
    assert time.monotonic() - started < 3


# -- the released worker helper against this API and against older ones -------------

def worker_post(client, worker):
    """What the workers' HTTP client does: JSON in, JSON out, an error for a refusal."""
    import urllib.error

    def post(path, payload, timeout):
        response = client.post(path, json=payload, headers=headers(worker))
        if response.status_code >= 400:
            raise urllib.error.HTTPError(path, response.status_code, "refused", {}, None)
        return response.json()
    return post


def older_api(*, strict):
    """The claim endpoint as released before waits existed: no body is read
    (or, for the strict variant, unknown fields are refused)."""
    from fastapi import Depends
    from fastapi.testclient import TestClient
    from pydantic import BaseModel, ConfigDict
    from app.routers.integration_deployments import _sources, _worker

    class Nothing(BaseModel):
        model_config = ConfigDict(extra="forbid")

    application = FastAPI()
    if strict:
        @application.post(BUILD_CLAIM)
        def claim(payload: Nothing, worker=Depends(_worker)):
            service, identity = _sources(worker)
            return {"build": service.claim(identity)}
    else:
        @application.post(BUILD_CLAIM)
        def claim(worker=Depends(_worker)):
            service, identity = _sources(worker)
            return {"build": service.claim(identity)}
    return TestClient(application)


def test_the_worker_helper_is_held_by_this_api_and_handed_work_while_waiting(api, monkeypatch):
    from fastapi.testclient import TestClient
    from deployer import pacing
    application, workers = api
    monkeypatch.setenv("LYNEWRIGHT_WORKER_POLL_SECONDS", "0.1")
    with TestClient(application) as client:
        claim = pacing.WaitingClaim(worker_post(client, workers[0]), BUILD_CLAIM, poll=pacing.poll_seconds, base_timeout=30)
        monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", "0.15")
        assert claim.ask() == {"build": None}
        assert claim.elapsed >= 0.14 and claim.rest() == 0  # Held for the wait: no extra pause.
        monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", str(LONG))
        threading.Timer(0.05, request_release, args=(workers[0],)).start()
        answer = claim.ask()
        assert answer["build"]["action"] == "release" and claim.elapsed < 3


@pytest.mark.parametrize("strict", [False, True])
def test_the_worker_helper_keeps_the_short_poll_against_an_older_api(api, monkeypatch, strict):
    from deployer import pacing
    _application, workers = api
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", str(LONG))
    monkeypatch.setenv("LYNEWRIGHT_WORKER_POLL_SECONDS", "3")
    with older_api(strict=strict) as client:
        claim = pacing.WaitingClaim(worker_post(client, workers[0]), BUILD_CLAIM, poll=pacing.poll_seconds, base_timeout=30)
        assert claim.ask() == {"build": None}
        assert claim.elapsed < 2 and claim.rest() > 1  # Answered at once: pause as the old loop did.
        assert (claim.plain_until > 0) is strict
        request_release(workers[0])
        assert claim.ask()["build"]["action"] == "release"  # Work is still found on the next look.
