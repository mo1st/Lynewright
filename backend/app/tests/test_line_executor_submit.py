"""A line stage submitting to the recoverable executor reaches POST /v1/jobs.

Wiring a full line run needs a live engine, runner worker and installed
integration. Instead this drives the real line-runner dispatch closure
(``_tenant_invoke``: line-derived key) -> operation-dispatch-shaped invoke that builds a
real ``CapabilityInvocationContext`` -> ``IntegrationServiceContractRegistry``
-> ``ContributionRegistry`` (which consumes ``invocation_context`` and calls the
handler without it: the formerly broken hop) -> ``RecoverableExecutor``. Only
the operation lookup and the executor HTTP layer are faked.
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from app.integrations.recoverable_executor.provider import RecoverableExecutor
from app.services.capability_context import CapabilityInvocationContext
from app.services.integration_contributions import ContributionRegistry
from app.services.integration_registry import IntegrationRegistry
from app.services.integration_service_contracts import IntegrationServiceContractRegistry
from app.services.line_runner import _tenant_invoke
from app.services.platform_services import PlatformStore
from app.tests.executor_submit_support import INTENT, FakeHTTP, fake_sdk

CONTRACT = "lynewright.execution.executor"
INTEGRATION = "lynewright.integration.executor"
PROJECT = "prj_x"


@pytest.fixture()
def wired(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    integrations = IntegrationRegistry(PlatformStore(lambda: connection))
    integrations.register({
        "schema_version": "1.0", "id": INTEGRATION, "name": "executor", "version": "0.1.0",
        "type": "native", "lynewright_version": "^0.1.0", "sdk_version": "^1.0.0", "backend": "dist/backend.mjs",
    })
    integrations.enable(INTEGRATION)
    contributions = ContributionRegistry(integrations)
    contributions.register(
        integration_id=INTEGRATION, local_id="service.executor", kind="service",
        handler=RecoverableExecutor().invoke,
        metadata={"contract": CONTRACT, "version": "1.0.0", "invocation": "sdk_scoped"},
    )
    http = FakeHTTP()
    seen: list[CapabilityInvocationContext] = []

    class Factory:
        def create(self, *, invocation_context, **_):
            seen.append(invocation_context)
            return fake_sdk(invocation_context, http)

    registry = IntegrationServiceContractRegistry(contributions, sdk_factory=Factory())
    schema = RecoverableExecutor.operation_schemas["submit"]

    class FakeOperations:
        def resolve_operation(self, actor, *, project_id, operation_id, contract, operation):
            descriptor = {
                "read_only": False, "revision": "r1",
                "input_schema": {"type": "object", "properties": {
                    "project_id": {"type": "string"}, "idempotency_key": {"type": "string"},
                    "intent": schema["properties"]["intent"]}},
            }
            return {"descriptor": descriptor, "entry": {}, "operation_id": "op-submit"}

        def invoke(self, actor, *, project_id, operation_id, arguments, invocation_key):
            arguments = dict(arguments)
            context = CapabilityInvocationContext.from_actor(
                None, tenant_id="ten_x", actor_type="automation", actor_id="act",
                entry_point="production-line.operation.invoke", project_id=project_id,
                integration_id=INTEGRATION, idempotency_key=arguments.get("idempotency_key"),
            )
            result = registry.invoke(
                CONTRACT, "submit", {"intent": arguments["intent"]}, project_id=project_id,
                actor=SimpleNamespace(client_id="c"), invocation_context=context,
            )
            return {"execution_id": "e1", "status": "succeeded", "result": result}

    monkeypatch.setattr("app.services.integration_operations.build_tenant_operation_catalog", lambda _t: FakeOperations())
    yield http, seen
    connection.close()


def _submit(run_id: str, stage="stage_a", phase="start", **payload):
    run = {"tenant_id": "ten_x", "run_key": "rk-" + run_id, "metadata": {
        "line_run_id": run_id, "stage_id": stage, "phase": phase, "operation_catalog_id": "op-submit"}}
    return _tenant_invoke(run)(CONTRACT, "submit", {"intent": dict(INTENT), **payload}, PROJECT, object())


def test_caller_args_template_key_reaches_executor_job(wired):
    http, _ = wired
    assert _submit("run_1", idempotency_key="caller-key-0001")["job_id"] == "job-1"
    assert [body["idempotency_key"] for body in http.posts] == ["caller-key-0001"]


def test_omitted_key_is_line_derived_and_valid(wired):
    http, seen = wired
    _submit("run_1")
    key = http.posts[0]["idempotency_key"]
    assert key.startswith("line-") and 8 <= len(key) <= 128
    assert seen[0].idempotency_key == key


def test_same_stage_and_phase_retry_reuses_key_and_other_run_differs(wired):
    http, _ = wired
    _submit("run_1")
    _submit("run_1")
    _submit("run_2")
    first, retry, other = (body["idempotency_key"] for body in http.posts)
    assert first == retry
    assert other != first
