"""A Podman command that times out or fails is "could not check", never an identity finding.

Under load a container inspect can time out. Reporting that as
container_identity_mismatch would make the API revoke the runner, end the next
lease and force-remove a healthy container. These tests drive the
worker's real podman() wrapper against a simulated Podman CLI and API.
"""
import json
from types import SimpleNamespace

import pytest

import deployer.worker as worker_module
from test_paused_runtime import recovery_worker


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1_000_000.0 + self.now

    def sleep(self, seconds):
        self.now += seconds


class Host:
    """Podman CLI stand-in: exit codes as the real CLI (exists: 0/1, errors: 125)."""

    def __init__(self, container):
        self.container = container
        self.hang = set()      # command words that never finish (host under load)
        self.fail = set()      # command words that exit 125
        self.commands = []

    def run(self, args):
        self.commands.append(args)
        key = " ".join(args[:2]) if args[0] == "container" else args[0]
        if key in self.hang:
            return None, b""
        if key in self.fail:
            return 125, b""
        if key == "container exists":
            return (0 if self.container else 1), b""
        if key == "container inspect":
            return (0, json.dumps([self.container]).encode()) if self.container else (125, b"")
        if key == "rm":
            self.container = None
            return 0, b""
        if key == "start":
            self.container["State"] = {"Status": "running"}
            return 0, b""
        return 0, b""


class FakeProcess:
    def __init__(self, host, argv, stdout):
        assert argv[0] == "podman"
        self.pid = 4242
        self.returncode, output = host.run(argv[1:])
        if output and hasattr(stdout, "write"):
            stdout.write(output)

    def poll(self):
        return self.returncode

    def wait(self):
        return self.returncode


class Api:
    """The API's observe/lease rules, reduced to what the worker sees."""

    def __init__(self, digest):
        self.digest = digest
        self.revoked = False
        self.state = "ready"
        self.observations = []

    def request(self, method, path, payload=None, **_kwargs):
        if method == "GET":
            if self.revoked:
                return {"active": False, "terminal": True, "reason": "runner_revoked"}
            return {"active": True, "terminal": False, "reason": "", "intent_hash": self.digest,
                    "image_id": "sha256:" + "c" * 64, "state": self.state}
        self.observations.append(payload)
        if payload.get("error_code"):
            if payload.get("recoverable") and payload["error_code"] != "runtime_start_failed":
                raise AssertionError("API rejects recoverable with any other code")
            self.state = "needs_attention"
            if not payload.get("recoverable"):
                self.revoked = True
        else:
            self.state = "ready"
        return {"recorded": True}


@pytest.fixture
def setup(monkeypatch):
    for name in ("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_SECONDS", "LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES",
                 "LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_CODE"):
        monkeypatch.delenv(name, raising=False)
    clock = Clock()
    monkeypatch.setattr(worker_module, "time", clock)
    monkeypatch.setattr(worker_module.os, "killpg", lambda *_: None, raising=False)

    def build(status="running", **kwargs):
        worker, intent, container, _commands, _observations = recovery_worker(status=status, **kwargs)
        host = Host(container)
        monkeypatch.setattr(worker_module.subprocess, "Popen",
                            lambda argv, stdout=None, **_: FakeProcess(host, argv, stdout))
        del worker.podman  # the real wrapper, against the simulated CLI
        api = Api(worker.db.execute("SELECT intent_hash FROM deployments").fetchone()[0])
        worker.api_request = api.request
        served = []
        worker.ensure_bridge = lambda item, *_: served.append(item.deployment_id)
        worker.bridges = {intent.deployment_id: SimpleNamespace(close=lambda: None)}
        return worker, intent, host, api, clock, served

    return build


def phase(worker):
    return worker.db.execute("SELECT phase FROM deployments").fetchone()[0]


def removed(host):
    return any(command[0] == "rm" for command in host.commands)


def test_timeout_sequence_a_timed_out_inspect_never_removes_a_healthy_container(setup):
    worker, intent, host, api, clock, _served = setup()
    host.hang = {"container inspect"}
    worker.monitor()                     # first lease, inspect hangs 30 s
    host.hang = set()
    clock.now += 10
    worker.monitor()                     # next lease
    worker.monitor()                     # and one more
    assert not api.revoked
    assert not removed(host) and host.container is not None
    assert all(not item.get("error_code") or item.get("recoverable") for item in api.observations)
    assert phase(worker) == "running"
    assert intent.deployment_id in worker.bridges
    assert api.observations[-1] == {"image_id": "sha256:" + "c" * 64}


def test_a_single_timeout_changes_nothing_and_is_logged_once(setup, capsys):
    worker, intent, host, api, _clock, _served = setup()
    host.hang = {"container exists"}
    worker.monitor()
    assert api.observations == []
    assert phase(worker) == "running"
    assert not removed(host)
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert len(lines) == 1 and "could not run" in lines[0]


def test_a_failing_inspect_is_not_read_as_a_missing_container(setup):
    worker, intent, host, api, _clock, _served = setup()
    host.fail = {"container exists"}     # exit 125: Podman error, not "no such container"
    worker.monitor()
    assert api.observations == [] and phase(worker) == "running"
    host.fail = {"container inspect"}
    worker.monitor()
    assert api.observations == [] and phase(worker) == "running"


def test_repeated_timeouts_report_recoverable_attention_once_and_never_revoke(setup, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES", "3")
    worker, intent, host, api, clock, _served = setup()
    host.hang = {"container inspect"}
    for _ in range(6):
        worker.monitor()
        clock.now += 3
    attention = [item for item in api.observations if item.get("error_code")]
    assert attention == [{"error_code": "runtime_start_failed", "recoverable": True}]
    assert not api.revoked and api.state == "needs_attention"
    assert phase(worker) == "running" and not removed(host)
    assert intent.deployment_id in worker.bridges


def test_attention_after_the_configured_minutes(setup, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES", "0")
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_SECONDS", "120")
    worker, _intent, host, api, clock, _served = setup()
    host.hang = {"container inspect"}
    worker.monitor()                       # first failure at t0, inspect took 30 s
    assert api.observations == []
    clock.now += 100                       # 130 s since the first failure began
    worker.monitor()
    assert api.observations == [{"error_code": "runtime_start_failed", "recoverable": True}]


def test_default_tolerates_ten_minutes_of_load(setup):
    worker, _intent, host, api, clock, _served = setup()
    host.hang = {"container inspect"}
    for _ in range(15):                     # 15 x (30 s timeout + 3 s pause) < 10 min, < 20 failures
        worker.monitor()
        clock.now += 3
    assert api.observations == []


def test_recovery_after_load_returns_to_running_by_itself(setup, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES", "2")
    worker, intent, host, api, clock, _served = setup()
    host.hang = {"container inspect"}
    worker.monitor(); worker.monitor()
    assert api.state == "needs_attention" and not api.revoked
    host.hang = set()
    worker.monitor()
    assert api.state == "ready" and api.observations[-1] == {"image_id": "sha256:" + "c" * 64}
    assert phase(worker) == "running" and not removed(host)
    assert worker._unchecked() == {}
    # A later bout of load starts counting from zero and may report again.
    worker._steady().clear()
    host.hang = {"container inspect"}
    worker.monitor(); worker.monitor()
    assert [item for item in api.observations if item.get("error_code")] == [
        {"error_code": "runtime_start_failed", "recoverable": True}] * 2


def test_relay_is_served_again_while_checks_fail_after_a_worker_restart(setup):
    worker, intent, host, _api, _clock, served = setup()
    worker.bridges = {}
    host.hang = {"container inspect"}
    worker.monitor()
    assert served == [intent.deployment_id]


@pytest.mark.parametrize("stuck", ["container exists", "container inspect", "rm"])
def test_a_timeout_during_terminal_removal_is_retried_not_reported(setup, stuck):
    worker, intent, host, api, _clock, _served = setup()
    api.revoked = True                     # the API really ended this deployment
    host.hang = {stuck}
    worker.monitor()
    assert api.observations == []
    assert phase(worker) == "running" and host.container is not None
    host.hang = set()
    worker.monitor()
    assert removed(host) and host.container is None
    assert phase(worker) == "stopped" and intent.deployment_id not in worker.bridges


@pytest.mark.parametrize("change", ["label", "image"])
def test_a_real_mismatch_keeps_todays_report(setup, change):
    worker, _intent, host, api, _clock, _served = setup(
        label_hash="0" * 64 if change == "label" else None,
        image_id="sha256:" + "0" * 64 if change == "image" else None)
    worker.monitor()
    expected = "container_identity_mismatch" if change == "label" else "container_image_mismatch"
    assert api.observations == [{"error_code": expected, "recoverable": False}]
    assert api.revoked and phase(worker) == "needs_attention"


def test_a_real_mismatch_during_terminal_removal_keeps_todays_report(setup):
    worker, _intent, host, api, _clock, _served = setup(label_hash="0" * 64)
    api.revoked = True
    worker.monitor()
    assert api.observations == [{"error_code": "container_identity_mismatch", "recoverable": False}]
    assert not removed(host)


def test_a_missing_container_is_still_container_missing(setup):
    worker, _intent, host, api, _clock, _served = setup()
    host.container = None                  # podman container exists -> exit 1
    worker.monitor()
    assert api.observations == [{"error_code": "container_missing", "recoverable": False}]
    assert phase(worker) == "needs_attention"


def test_a_stopped_container_check_failing_mid_recovery_is_not_a_mismatch(setup, monkeypatch):
    worker, _intent, host, api, clock, _served = setup(status="exited")
    calls = {"n": 0}
    real = host.run

    def second_inspect_hangs(args):
        if args[:2] == ["container", "inspect"]:
            calls["n"] += 1
            if calls["n"] == 2:
                host.commands.append(args)
                return None, b""
        return real(args)

    host.run = second_inspect_hangs
    worker.monitor()
    assert not api.revoked
    assert all(item.get("error_code") != "container_identity_mismatch" for item in api.observations)
    assert not removed(host)
