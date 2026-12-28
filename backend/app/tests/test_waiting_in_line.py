"""A full executor or a runner that is away makes a step wait in line, for real, and says why."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import line_runner
from app.services.integration_operations import refused_before_start
from app.services.integration_worker_invocations import (
    DatabaseContainerInvocationBridge, IntegrationWorkerInvocationStore,
)
from app.services.line_runner import ContractStepRunStore
from app.services.platform_services import PlatformOperationError, PlatformStore
from app.services.run_failure_channel import explain_failure, is_technical_failure
from app.tests.test_integration_runner import _context, _register, _store as _runner_store

FULL = "Executor service returned HTTP 429 (admission_rejected): Executor aggregate memory admission budget is full."


def _refusal(text: str = FULL) -> PlatformOperationError:
    error = PlatformOperationError(text)
    error.retry_text = "Executor service returned HTTP 429."
    error.nothing_started = True
    return error


def test_only_a_clear_refusal_counts_as_not_started() -> None:
    assert refused_before_start(_refusal())
    assert refused_before_start(PlatformOperationError(FULL))
    marked = PlatformOperationError("x")
    marked.retry_text = "Executor service returned HTTP 429."
    assert refused_before_start(marked)
    assert not refused_before_start(PlatformOperationError(
        "AI provider rate-limited the request (HTTP 429) at https://ai.example: slow down"))
    assert not refused_before_start(PlatformOperationError("Executor service returned HTTP 503 (http_error): down"))


# ------------------------------------------------------------- a runner that is away

def _bridge(tmp_path: Path, integration_id: str):
    store, opened = _runner_store(tmp_path)
    _register(store, integration_id)
    contribution = SimpleNamespace(id=f"{integration_id}:provider", integration_id=integration_id, metadata={})
    bridge = DatabaseContainerInvocationBridge(store)

    def call(timeout: float = 1.0) -> PlatformOperationError:
        with pytest.raises(PlatformOperationError) as caught:
            bridge.invoke(contribution, ("run", {"value": "x"}), {},
                          invocation_context=_context(integration_id), timeout_seconds=timeout)
        return caught.value

    return store, opened, call


def _enroll(store: PlatformStore, integration_id: str, *, seen: str | None) -> None:
    from app.services.integration_runner import IntegrationRunnerService

    runners = IntegrationRunnerService(store, tenant_id="ten_default")
    with store.connection() as db, db:
        runners.ensure_schema(db)
        db.execute(
            """INSERT INTO integration_runner_tokens (id,token_hash,tenant_id,integration_id,created_at,last_seen_at)
               VALUES ('r1','h1','ten_default',?,'2026-01-01T00:00:00+00:00',?)""", (integration_id, seen))


def test_a_runner_that_was_there_before_is_waited_for(tmp_path: Path) -> None:
    integration_id = "lynewright.integration.runner-away"
    store, opened, call = _bridge(tmp_path, integration_id)
    # Never set up: nobody will come, so the step fails at once as before.
    assert not refused_before_start(call())
    _enroll(store, integration_id, seen="2026-01-01T00:00:00+00:00")
    away = call()
    assert refused_before_start(away) and str(away) == "Container runner not connected."
    with store.connection() as db, db:
        db.execute("UPDATE integration_runner_tokens SET revoked_at='2026-01-02T00:00:00+00:00'")
    assert not refused_before_start(call())  # its login was ended and nobody has a new one: waiting cannot help
    with store.connection() as db, db:
        db.execute("""INSERT INTO integration_runner_tokens (id,token_hash,tenant_id,integration_id,created_at)
                      VALUES ('r2','h2','ten_default',?,'2026-01-02T00:00:00+00:00')""", (integration_id,))
    assert refused_before_start(call())  # a deployment put a new one in its place, which signs in soon
    for db in opened:
        db.close()


def test_a_request_no_runner_took_is_taken_back_so_it_can_be_sent_again(tmp_path: Path, monkeypatch) -> None:
    from app.services import integration_runner

    integration_id = "lynewright.integration.runner-leaves"
    store, opened, call = _bridge(tmp_path, integration_id)
    answers = iter(["connected", "stale", "connected", "stale"])
    monkeypatch.setattr(integration_runner.IntegrationRunnerService, "status",
                        lambda self, _id: {"status": next(answers)})
    assert refused_before_start(call())
    queue = IntegrationWorkerInvocationStore(store, tenant_id="ten_default")
    assert queue.claim_for_runner(integration_id=integration_id, runner_id="late") is None

    # A request the runner already took may have run: it is never treated as not started.
    real_wait = IntegrationWorkerInvocationStore.wait

    def taken(self, request_id: str, **kwargs: Any):
        assert self.claim_for_runner(integration_id=integration_id, runner_id="r1") is not None
        return real_wait(self, request_id, **kwargs)

    monkeypatch.setattr(IntegrationWorkerInvocationStore, "wait", taken)
    assert not refused_before_start(call())
    for db in opened:
        db.close()


def test_a_step_waits_for_its_runner_and_then_reports_it_plainly(monkeypatch) -> None:
    monkeypatch.setattr(line_runner, "busy_wait", lambda: (5.0, 600.0))
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    queue = ContractStepRunStore(PlatformStore(lambda: db), tenant_id="t")
    queue.schedule(contract="c", operation="o", payload={}, run_key="r", project_id="p", actor=None,
                   notify_failure=False, metadata={"phase": "start"})

    def refuse() -> tuple[dict[str, Any] | None, bool]:
        with queue._connection() as conn, conn:
            conn.execute("UPDATE contract_step_runs SET available_at=0")
        error = PlatformOperationError("Container runner not connected.")
        error.nothing_started = True
        return queue.fail_or_retry(queue.claim_next(worker_id="w"), worker_id="w", error=error)

    for _ in range(6):
        step, failed = refuse()
        assert not failed and step["retry_count"] == 0
    assert step["busy_since"] <= time.time()
    with queue._connection() as conn, conn:
        conn.execute("UPDATE contract_step_runs SET busy_since=busy_since-601")
    outcomes = [refuse() for _ in range(4)]
    assert [failed for _, failed in outcomes] == [False, False, False, True]
    error = outcomes[-1][0]["error"]
    assert error == "Waited in line for 10 min: Container runner not connected."
    assert is_technical_failure(error)  # so it never starts a content re-run
    assert explain_failure(error)[0] == ("The integration's container is not connected right now. "
                                         "Lynewright kept asking for 10 min and then stopped.")
