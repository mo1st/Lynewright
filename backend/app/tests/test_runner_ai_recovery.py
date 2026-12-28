"""A runner AI call orphaned by an API restart must not block every retry."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import run_failure_channel as rfc
from app.services.platform_services import PlatformConflictError, PlatformOperationError, PlatformStore
from app.services.runner_sdk_proxy import ORPHANED_CALL_SECONDS, proxy_sdk


def _setup(monkeypatch):
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    service = SimpleNamespace(store=PlatformStore(lambda: connection), tenant_id="tenant-test")
    calls: list[dict] = []
    sdk = SimpleNamespace(project_id="project", _allow=lambda *_a, **_k: None,
                          ai=SimpleNamespace(generate_json=lambda **kw: calls.append(kw) or {"document": {"ok": True}}))
    monkeypatch.setattr("app.services.runner_sdk_proxy.scoped_sdk", lambda *_a, **_k: sdk)
    params = {"instructions": "Diacritize", "context": {}, "schema": {"type": "object"}, "max_output": 256}
    encoded = json.dumps({"method": "ai.generate_json", "params": params}, sort_keys=True,
                         separators=(",", ":"), ensure_ascii=False)
    args = dict(request_id="iw_test", call_key=hashlib.sha256(encoded.encode()).hexdigest(),
                method="ai.generate_json", params=params)
    return connection, service, calls, args


def test_recent_running_call_is_still_refused(monkeypatch):
    connection, service, calls, args = _setup(monkeypatch)
    try:
        proxy_sdk(service, {}, **args)
        connection.execute("UPDATE runner_sdk_calls SET state='running', result_secret=NULL, created_at=?", (time.time(),))
        connection.commit()
        with pytest.raises(PlatformConflictError):
            proxy_sdk(service, {}, **args)
        assert len(calls) == 1
    finally:
        connection.close()


def test_orphaned_running_call_is_run_again_and_then_cached(monkeypatch):
    connection, service, calls, args = _setup(monkeypatch)
    try:
        proxy_sdk(service, {}, **args)
        connection.execute("UPDATE runner_sdk_calls SET state='running', result_secret=NULL, created_at=?",
                           (time.time() - ORPHANED_CALL_SECONDS - 5,))
        connection.commit()
        assert proxy_sdk(service, {}, **args) == {"document": {"ok": True}}
        assert len(calls) == 2
        assert connection.execute("SELECT state FROM runner_sdk_calls").fetchone()["state"] == "succeeded"
        assert proxy_sdk(service, {}, **args) == {"document": {"ok": True}} and len(calls) == 2
    finally:
        connection.close()


def test_runner_waits_longer_for_ai_but_less_than_the_lease():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "runner"))
    try:
        import runner as runner_module
    finally:
        sys.path.pop(0)
    from app.services.integration_worker_invocations import DEFAULT_LEASE_SECONDS

    assert 120 < runner_module.AI_SDK_TIMEOUT_SECONDS < DEFAULT_LEASE_SECONDS
    seen = {}
    client = runner_module.RunnerClient("http://api:8000", "token")
    client.request = lambda method, path, *, body=None, headers=None, timeout=None: seen.update(timeout=timeout) or {}
    client.sdk("iw_1", "ai.generate_json", {"instructions": "x"})
    assert seen["timeout"] == runner_module.AI_SDK_TIMEOUT_SECONDS
    client.sdk("iw_1", "http.get", {"url": "https://example.test"})
    assert seen["timeout"] is None


def test_runner_socket_error_reports_http_status_without_response_body(monkeypatch):
    import http.client
    import socket

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "runner"))
    try:
        import runner as runner_module
    finally:
        sys.path.pop(0)

    class FakeSocket:
        def settimeout(self, _timeout): pass
        def connect(self, _path): pass

    class FakeResponse:
        status = 413
        def read(self, _limit): return b"private response body"

    class FakeConnection:
        def __init__(self, *_args, **_kwargs): pass
        def request(self, *_args, **_kwargs): pass
        def getresponse(self): return FakeResponse()
        def close(self): pass

    monkeypatch.setattr(socket, "socket", lambda *_args, **_kwargs: FakeSocket())
    monkeypatch.setattr(http.client, "HTTPConnection", FakeConnection)
    client = runner_module.RunnerClient("http+unix:///run/runner.sock", "token")

    with pytest.raises(runner_module.RunnerConfigurationError, match=r"HTTP 413") as error:
        client.request("POST", "/api/runner/v1/invocations/test/sdk", body={})
    assert "private response body" not in str(error.value)


def test_container_failure_carries_its_safe_cause():
    from app.services.integration_worker_invocations import DatabaseContainerInvocationBridge

    class Queue:
        def __init__(self, *_a, **_k):
            pass

        def enqueue(self, **_k):
            return {"id": "iw_1"}

        def wait(self, *_a, **_k):
            raise PlatformOperationError("Worker integration invocation failed.")

        def get(self, _id):
            return {"status": "failed", "error": "Runner operation failed (RunnerConfigurationError)."}

    import app.services.integration_worker_invocations as module
    import app.services.integration_runner as runner_service

    original_queue, original_runner = module.IntegrationWorkerInvocationStore, runner_service.IntegrationRunnerService
    module.IntegrationWorkerInvocationStore = Queue
    runner_service.IntegrationRunnerService = lambda *_a, **_k: SimpleNamespace(status=lambda _i: {"status": "connected"})
    try:
        bridge = DatabaseContainerInvocationBridge(store=None)
        contribution = SimpleNamespace(integration_id="i", id="c", metadata={})
        with pytest.raises(PlatformOperationError) as failure:
            bridge.invoke(contribution, ("generate_json",), {}, invocation_context=None)
        assert "Cause: Runner operation failed (RunnerConfigurationError)." in str(failure.value)
    finally:
        module.IntegrationWorkerInvocationStore, runner_service.IntegrationRunnerService = original_queue, original_runner


@pytest.mark.parametrize("error, cause, suggestion", [
    ("Integration execution did not succeed: running", "took too long", "Retry usually fixes a timeout"),
    ("Container integration operation failed. Cause: Runner operation failed (RunnerConfigurationError).",
     "lost contact", "if it fails again, Restart run"),
    ("AI provider error 429: too many requests", "rate-limited (429)", "Wait a few minutes"),
    ("AI provider returned 401", "rejected Lynewright's credentials", "Update the key"),
    ("Upstream 503 service unavailable", "temporary error (5xx)", "usually fixes"),
    ("Template reference has no value: stages.voice.output.artifacts.0.artifact_id",
     "earlier stage did not produce", "Fix the line"),
    ("Container runner not connected.", "not connected", "Wait a minute"),
    ("Something odd happened", "does not recognise", "open the run in the dashboard"),
])
def test_common_errors_map_to_plain_causes_and_choices(error, cause, suggestion):
    found_cause, found_suggestion = rfc.explain_failure(error)
    assert cause in found_cause and suggestion in found_suggestion


def test_failure_message_shows_cause_suggestion_and_hides_secrets():
    text = rfc.failure_text(line_name="Main line", stage_id="accent", stage_kind="operation",
                            operation="lynewright.tools.workspace.generate_json",
                            error="AI provider 429 for Bearer sk-live-SECRET", run_id="895e8ec1541f48cc",
                            dashboard_url="")
    lines = text.splitlines()
    assert lines[:3] == ["❌ Run stopped: Main line", "Stopped at: accent", ""]
    assert lines[3].startswith("What happened: The AI or remote service is rate-limited")
    assert lines[4].startswith("What to do: Wait a few minutes")
    assert "SECRET" not in text and "[redacted]" in text


def test_picture_search_timeout_has_its_own_hint():
    cause, suggestion = rfc.explain_failure(
        "Integration contribution:lynewright.integration.asset-search:lynewright.media.asset_search.provider "
        "exceeded its 30-second execution budget.")
    assert cause == "Picture search took too long." and suggestion.startswith("Retry this step")
