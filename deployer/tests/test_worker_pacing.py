"""Workers wait on the API for work, fall back to short polls, and stop re-sending what did not change."""
import hashlib
import io
import json
import time
import urllib.error
from types import SimpleNamespace

import pytest
from execution_contracts import canonical_json

from deployer import pacing
import deployer.source_runtime_worker as runtime_module
import deployer.source_worker as source_module
import deployer.worker as worker_module
from deployer.container_runtime import batch_flags, probe_batch_flags
from deployer.source_control import SourceControl
from deployer.source_worker import SourceWorker

from test_paused_runtime import recovery_worker, replacement_admission_worker
from test_source_runtime_recovery import runtime, worker_for

TUNABLES = [name for name in (
    "LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", "LYNEWRIGHT_WORKER_CLAIM_TIMEOUT_MARGIN_SECONDS",
    "LYNEWRIGHT_WORKER_CLAIM_REPROBE_SECONDS", "LYNEWRIGHT_WORKER_POLL_SECONDS", "LYNEWRIGHT_SOURCE_RELAY_POLL_SECONDS",
    "LYNEWRIGHT_WORKER_STEADY_CHECK_SECONDS", "LYNEWRIGHT_SOURCE_RUNTIME_SYNC_SECONDS",
    "LYNEWRIGHT_SOURCE_CAPABILITIES_REFRESH_SECONDS", "LYNEWRIGHT_SOURCE_RUNTIME_CAPABILITIES_REFRESH_SECONDS",
    "LYNEWRIGHT_CONTAINER_CPU_SHARES", "LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES")]


class Clock:
    """Stands in for the time module in the worker modules: no test really sleeps."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return time.time()

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    for name in TUNABLES:
        monkeypatch.delenv(name, raising=False)
    value = Clock()
    for module in (pacing, runtime_module, source_module, worker_module):
        monkeypatch.setattr(module, "time", value)
    return value


def refused(code):
    return urllib.error.HTTPError("https://api.test/claim", code, "refused", {}, io.BytesIO(b"{}"))


# -- the claim itself ---------------------------------------------------------------

def test_a_held_claim_sends_the_wait_with_a_longer_timeout_and_owes_no_pause(clock):
    calls = []

    def new_api(path, payload, timeout):
        calls.append((path, payload, timeout))
        clock.now += payload["wait_seconds"]  # The API held the claim until the wait ran out.
        return {"build": None}

    claim = pacing.WaitingClaim(new_api, "/claim", poll=pacing.poll_seconds, base_timeout=30)
    assert claim.ask() == {"build": None}
    assert calls == [("/claim", {"wait_seconds": 15}, 30)]
    assert calls[0][2] >= calls[0][1]["wait_seconds"] + 15 and claim.rest() == 0


def test_the_timeout_always_exceeds_the_wait(clock, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", "60")
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_TIMEOUT_MARGIN_SECONDS", "5")
    calls = []
    pacing.WaitingClaim(lambda *call: calls.append(call) or {}, "/claim", poll=pacing.poll_seconds, base_timeout=30).ask()
    assert calls == [("/claim", {"wait_seconds": 60}, 65)]


def test_an_api_that_ignores_the_wait_is_polled_at_the_old_pace(clock):
    calls = []

    def old_api(path, payload, timeout):
        calls.append(payload)
        clock.now += 0.05  # Answers at once: it never heard of the field.
        return {"build": None}

    claim = pacing.WaitingClaim(old_api, "/claim", poll=pacing.poll_seconds, base_timeout=30)
    claim.ask()
    assert claim.rest() == pytest.approx(2.95)
    relay = pacing.WaitingClaim(old_api, "/claim", poll=pacing.relay_poll_seconds, base_timeout=30)
    relay.ask()
    assert relay.rest() == pytest.approx(0.95)


@pytest.mark.parametrize("code", [400, 422])
def test_an_api_that_rejects_the_wait_is_asked_plainly_and_offered_it_again_later(clock, code):
    calls = []

    def strict_api(path, payload, timeout):
        calls.append(payload)
        if payload:
            raise refused(code)
        return {"build": None}

    claim = pacing.WaitingClaim(strict_api, "/claim", poll=pacing.poll_seconds, base_timeout=30)
    assert claim.ask() == {"build": None}
    assert calls == [{"wait_seconds": 15}, {}] and claim.rest() == 3
    claim.ask()
    assert calls[2:] == [{}]  # No refused request on every look.
    clock.now += 301
    claim.ask()
    assert calls[3:] == [{"wait_seconds": 15}, {}]


@pytest.mark.parametrize("code", [401, 403, 404, 409, 500])
def test_other_refusals_are_not_swallowed(clock, code):
    def api(path, payload, timeout):
        raise refused(code)

    claim = pacing.WaitingClaim(api, "/claim", poll=pacing.poll_seconds, base_timeout=30)
    with pytest.raises(urllib.error.HTTPError):
        claim.ask()
    assert claim.plain_until == 0


def test_the_wait_is_capped_by_the_callers_next_duty_and_can_be_turned_off(clock, monkeypatch):
    calls = []
    claim = pacing.WaitingClaim(lambda *call: calls.append(call[1]) or {}, "/claim", poll=pacing.poll_seconds, base_timeout=30)
    claim.ask(limit=4.5)
    claim.ask(limit=0)
    claim.ask(limit=-3)
    claim.ask(limit=None)
    monkeypatch.setenv("LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", "0")
    claim.ask()
    assert calls == [{"wait_seconds": 4.5}, {}, {}, {"wait_seconds": 15}, {}]


def test_unreadable_settings_fall_back_to_their_defaults(clock, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_WORKER_POLL_SECONDS", "soon")
    monkeypatch.setenv("LYNEWRIGHT_WORKER_STEADY_CHECK_SECONDS", " 20 ")
    assert pacing.poll_seconds() == 3 and pacing.steady_check_seconds() == 20


# -- deployment worker --------------------------------------------------------------

def counted(worker):
    calls = []
    inner = worker.api_request

    def api_request(method, path, payload=None, **_kwargs):
        calls.append((method, path.rsplit("/", 1)[-1]))
        return inner(method, path, payload)
    worker.api_request = api_request
    return calls


def test_a_running_deployment_is_reverified_once_per_steady_interval(clock):
    worker, intent, container, commands, _observations = recovery_worker(status="running")
    calls = counted(worker)
    assert worker.monitor_due_in() == 0
    worker.monitor()
    assert calls == [("GET", "lease"), ("POST", "observe")]
    assert worker.monitor_due_in() == 15
    for _ in range(4):
        clock.now += 3
        worker.monitor()
    assert len(calls) == 2 and len([c for c in commands if c[:2] == ["container", "inspect"]]) == 1
    clock.now += 3
    assert worker.monitor_due_in() == 0
    worker.monitor()
    assert calls[2:] == [("GET", "lease"), ("POST", "observe")]


def test_a_changed_deployment_is_looked_at_on_the_next_pass(clock):
    worker, intent, container, _commands, _observations = recovery_worker(status="running")
    calls = counted(worker)
    worker.monitor()
    worker.checkpoint(intent.deployment_id, "needs_attention")
    assert worker.monitor_due_in() == 0
    worker.monitor()
    assert len(calls) == 4


def test_a_lost_container_is_still_found_at_the_next_verification(clock):
    worker, intent, container, _commands, observations = recovery_worker(status="running")
    worker.monitor()
    container["State"]["Status"] = "paused"
    clock.now += 15
    worker.monitor()
    assert observations[-1] == {"error_code": "runtime_paused", "recoverable": False}


def test_an_unchanged_finding_is_not_reported_on_every_pass(clock):
    worker, intent, _container, _commands, observations = recovery_worker(missing=True)
    worker.monitor()   # running -> needs_attention: a change, reported.
    worker.monitor()   # the same finding again: from now on it is steady.
    assert [item["error_code"] for item in observations] == ["container_missing", "container_missing"]
    assert worker.monitor_due_in() == 15
    clock.now += 14
    worker.monitor()
    assert len(observations) == 2
    clock.now += 1
    worker.monitor()
    assert len(observations) == 3


def test_a_pending_restart_is_never_delayed_by_the_steady_interval(clock):
    worker, intent, container, commands, _observations = recovery_worker(start_fails=True)
    worker.monitor()
    assert worker.db.execute("SELECT recovery_attempts FROM deployments").fetchone()[0] == 1
    assert worker.monitor_due_in() == 0


def test_the_deployment_loop_waits_on_the_api_only_until_the_next_verification(clock):
    worker, intent, _container, _commands, _observations = recovery_worker(status="running")
    worker.bridges = {}
    claims = []

    def api_request(method, path, payload=None, *, timeout=40):
        if path == "/api/deployer/v1/claim":
            claims.append((payload, timeout))
            clock.now += payload.get("wait_seconds", 0)
            if len(claims) == 3:
                worker.stopping = True
            return {"deployment": None}
        if method == "GET":
            return {"active": True, "terminal": False, "reason": "", "intent_hash": worker.db.execute("SELECT intent_hash FROM deployments").fetchone()[0],
                    "image_id": "sha256:" + "c" * 64}
        return {"recorded": True}
    worker.api_request = api_request
    worker.run()
    assert claims == [({"wait_seconds": 15}, 40), ({"wait_seconds": 15}, 40), ({"wait_seconds": 15}, 40)]
    worker.db.execute("DELETE FROM deployments")
    worker.stopping = False
    del claims[:2]
    worker.run()  # Nothing deployed: the full configured wait.
    assert claims[-1] == ({"wait_seconds": 15}, 40)


def test_the_deployment_loop_keeps_the_old_pace_against_an_api_that_answers_at_once(clock):
    worker, intent, _container, _commands, _observations = recovery_worker(status="running")
    worker.db.execute("DELETE FROM deployments")
    stamps = []

    def api_request(method, path, payload=None, *, timeout=40):
        stamps.append(clock.now)
        if len(stamps) == 4:
            worker.stopping = True
        return {"deployment": None}
    worker.api_request = api_request
    worker.run()
    assert [round(b - a, 3) for a, b in zip(stamps, stamps[1:])] == [3, 3, 3]


def test_a_control_error_makes_the_deployment_loop_verify_everything_again(clock):
    worker, intent, _container, _commands, _observations = recovery_worker(status="running")
    digest = worker.db.execute("SELECT intent_hash FROM deployments").fetchone()[0]
    calls = []

    def api_request(method, path, payload=None, *, timeout=40):
        calls.append(path.rsplit("/", 1)[-1])
        if path == "/api/deployer/v1/claim":
            if calls.count("claim") == 1:
                raise refused(401)  # e.g. a claim refused while it was waiting.
            worker.stopping = True
            return {"deployment": None}
        if method == "GET":
            return {"active": True, "terminal": False, "reason": "", "intent_hash": digest, "image_id": "sha256:" + "c" * 64}
        return {"recorded": True}
    worker.api_request = api_request
    worker.run()
    # The second pass comes 3 s later, far inside the steady interval, and still re-checks the lease.
    assert calls == ["lease", "observe", "claim", "lease", "observe", "claim"]


# -- source builder -----------------------------------------------------------------

def builder(report):
    worker = SourceWorker.__new__(SourceWorker)
    worker.stopping = False
    worker.posts = []
    worker.capabilities = lambda: SimpleNamespace(model_dump=lambda mode: dict(report, observed_at=int(time.time())))
    worker.reconcile = lambda: None
    return worker


def test_build_capabilities_are_posted_on_change_or_when_the_refresh_is_due(clock):
    report = {"worker_id": "dw_" + "b" * 32, "active_builds": 0, "retained_builds": 1}
    worker = builder(report)
    worker.request = lambda path, payload=None, **_kwargs: worker.posts.append(payload) or {"recorded": True}
    assert worker.report_capabilities() == 30
    clock.now += 12
    assert worker.report_capabilities() == 18 and len(worker.posts) == 1
    report["active_builds"] = 1
    assert worker.report_capabilities() == 30 and len(worker.posts) == 2
    clock.now += 30
    worker.report_capabilities()
    assert len(worker.posts) == 3 and worker.posts[-1]["active_builds"] == 1


def test_a_failed_capability_post_is_offered_again_on_the_next_pass(clock):
    worker = builder({"worker_id": "dw_" + "b" * 32})
    attempts = []

    def request(path, payload=None, **_kwargs):
        attempts.append(path)
        if len(attempts) == 1:
            raise refused(500)
        return {"recorded": True}
    worker.request = request
    with pytest.raises(urllib.error.HTTPError):
        worker.report_capabilities()
    worker.report_capabilities()
    assert len(attempts) == 2


def test_the_builder_loop_claims_with_a_wait_and_stops_resending_capabilities(clock):
    worker = builder({"worker_id": "dw_" + "b" * 32, "active_builds": 0})
    calls = []

    def request(path, payload=None, *, timeout=30):
        calls.append((path.rsplit("/", 1)[-1], dict(payload or {}).get("wait_seconds"), timeout))
        if path.endswith("/claim"):
            clock.now += payload["wait_seconds"]
            if sum(call[0] == "claim" for call in calls) == 4:
                worker.stopping = True
            return {"build": None}
        return {"recorded": True}
    worker.request = request
    worker.run()
    claims = [call for call in calls if call[0] == "claim"]
    assert claims == [("claim", 15, 30)] * 4
    assert [call[0] for call in calls].count("source-capabilities") == 2  # At 0 s and 30 s of the 60 s run.


# -- private runtime worker ---------------------------------------------------------

def test_a_verified_running_runtime_is_left_alone_until_the_steady_interval(clock):
    worker, intent, envelope, _container, _commands, observations = worker_for(runtime(), state="running")
    row = worker.db.execute("SELECT * FROM runtimes").fetchone()
    assert worker.steady(envelope) is False
    worker.recover_existing(row, envelope)
    assert [path.rsplit("/", 1)[-1] for path, _payload in observations] == ["recovery-lease", "observe"]
    assert worker.steady(envelope) is True
    clock.now += 14.9
    assert worker.steady(envelope) is True
    clock.now += 0.1
    assert worker.steady(envelope) is False


@pytest.mark.parametrize("change", ["stop", "start", "lease", "intent", "journal"])
def test_any_change_to_a_runtime_is_handled_at_once(clock, change):
    worker, intent, envelope, _container, _commands, _observations = worker_for(runtime(), state="running")
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert worker.steady(envelope) is True
    if change in {"stop", "start"}:
        envelope = dict(envelope, action=change)
    elif change == "lease":
        envelope = dict(envelope, lease_id="b" * 48)
    elif change == "intent":
        envelope = dict(envelope, intent_hash="0" * 64)
    else:
        worker.db.execute("UPDATE runtimes SET phase='needs_attention'")
    assert worker.steady(envelope) is False


def test_a_runtime_that_needs_attention_is_never_steady(clock):
    worker, intent, envelope, container, _commands, _observations = worker_for(runtime(), state="paused")
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] == "needs_attention"
    assert worker.steady(envelope) is False


def test_runtime_capabilities_ignore_free_disk_drift_but_not_capacity(clock):
    worker, intent, _envelope, _container, _commands, observations = worker_for(runtime(), state="running")
    report = {"worker_id": worker.worker_id, "retained_runtimes": 1, "max_companion_image_bytes": 10}
    worker.capabilities = lambda: SimpleNamespace(model_dump=lambda mode: dict(report, observed_at=int(time.time())))
    worker.report_capabilities()
    report["max_companion_image_bytes"] = 9
    clock.now += 10
    worker.report_capabilities()
    assert len(observations) == 1
    report["retained_runtimes"] = 2
    worker.report_capabilities()
    assert len(observations) == 2
    clock.now += 15
    worker.report_capabilities()
    assert len(observations) == 3 and observations[-1][1]["max_companion_image_bytes"] == 9


def run_runtime_loop(clock, worker, envelope, *, api_holds, until):
    calls = []
    lease = {"active": True, "terminal": False, "intent_hash": envelope["intent_hash"], "image_id": envelope["intent"]["image_id"]}

    def request(path, payload=None, *, timeout=30):
        name = path.rsplit("/", 1)[-1] if not path.endswith("source-mcp/claim") else "relay"
        calls.append((clock.now - 1000.0, name, dict(payload or {}).get("wait_seconds"), timeout))
        if clock.now - 1000.0 >= until:
            worker.stopping = True
        if name == "relay":
            clock.now += payload.get("wait_seconds", 0) if api_holds else 0.05
            return {"request": None}
        if name == "claim":
            return {"runtimes": [envelope]}
        return lease if name == "recovery-lease" else {"recorded": True}
    worker.request = request
    worker.run()
    return calls


def test_the_runtime_loop_against_an_api_that_holds_claims(clock):
    worker, intent, envelope, _container, _commands, _observations = worker_for(runtime(), state="running")
    calls = run_runtime_loop(clock, worker, envelope, api_holds=True, until=60)
    names = [call[1] for call in calls]
    relays = [call for call in calls if call[1] == "relay"]
    # One held relay claim per sync instead of one per second; never past the next sync.
    assert 6 <= len(relays) <= 8 and all(0 < call[2] <= 10 and call[3] >= call[2] + 15 for call in relays)
    assert 6 <= names.count("claim") <= 8
    # The runtime is verified and observed about every other sync, well inside the 45 s the API allows.
    checks = [call[0] for call in calls if call[1] == "recovery-lease"]
    assert names.count("observe") == len(checks) and 3 <= len(checks) <= 4
    assert all(later - earlier <= 25 for earlier, later in zip(checks, checks[1:]))
    assert 3 <= names.count("source-runtime-capabilities") <= 4


def test_the_runtime_loop_against_an_api_that_answers_at_once(clock):
    worker, intent, envelope, _container, _commands, _observations = worker_for(runtime(), state="running")
    calls = run_runtime_loop(clock, worker, envelope, api_holds=False, until=30)
    relays = [call[0] for call in calls if call[1] == "relay"]
    gaps = [later - earlier for earlier, later in zip(relays, relays[1:])]
    assert 27 <= len(relays) <= 32 and all(0.99 <= gap <= 1.01 for gap in gaps)  # The 1 s poll it always used.
    assert [call[1] for call in calls].count("claim") in {3, 4}


def test_a_relayed_request_is_followed_by_the_next_claim_without_a_pause(clock):
    worker, intent, envelope, _container, _commands, _observations = worker_for(runtime(), state="running")
    worker.capabilities = lambda: SimpleNamespace(model_dump=lambda mode: {"worker_id": worker.worker_id})
    relayed, stamps = [], []
    worker.relay = lambda request: relayed.append(request["id"])

    def request(path, payload=None, *, timeout=30):
        if path.endswith("source-mcp/claim"):
            stamps.append(clock.now)
            if len(stamps) == 3:
                worker.stopping = True
                return {"request": None}
            return {"request": {"id": "smr_%d" % len(stamps), "lease_id": "l"}}
        if path.endswith("/claim"):
            return {"runtimes": []}
        return {"recorded": True}
    worker.request = request
    worker.run()
    assert relayed == ["smr_1", "smr_2"] and stamps[0] == stamps[1] == stamps[2]


def test_a_control_error_makes_the_runtime_loop_verify_everything_again(clock):
    worker, intent, envelope, _container, _commands, _observations = worker_for(runtime(), state="running")
    lease = {"active": True, "terminal": False, "intent_hash": envelope["intent_hash"], "image_id": envelope["intent"]["image_id"]}
    calls = []

    def request(path, payload=None, *, timeout=30):
        name = path.rsplit("/", 1)[-1] if not path.endswith("source-mcp/claim") else "relay"
        calls.append(name)
        if name == "relay":
            if calls.count("relay") == 1:
                raise refused(502)
            clock.now += (payload or {}).get("wait_seconds", 0)
            worker.stopping = calls.count("claim") == 2
            return {"request": None}
        if name == "claim":
            return {"runtimes": [envelope]}
        return lease if name == "recovery-lease" else {"recorded": True}
    worker.request = request
    worker.run()
    # The next sync is 10 s after the first, inside the steady interval, and still re-checks the lease.
    assert calls.count("claim") == 2 and calls.count("recovery-lease") == 2 and calls.count("observe") == 2


def test_a_revoked_runtime_worker_still_stops_what_it_owns(clock):
    worker, intent, envelope, _container, _commands, _observations = worker_for(runtime(), state="running")
    stopped = []
    worker.shutdown_owned = lambda: stopped.append(True)

    def request(path, payload=None, *, timeout=30):
        raise refused(401)
    worker.request = request
    with pytest.raises(RuntimeError, match="revoked"):
        worker.run()
    assert stopped == [True]


# -- container priority flags -------------------------------------------------------

def test_new_containers_get_a_low_cpu_weight_and_no_extra_swap_by_default():
    assert batch_flags(268435456, {}) == ["--cpu-shares=512", "--memory-swap=268435456"]
    assert batch_flags(None, {}) == ["--cpu-shares=512"]  # No memory limit, nothing to bound swap against.


def test_each_priority_flag_is_configurable_and_skippable():
    assert batch_flags(1000, {"LYNEWRIGHT_CONTAINER_CPU_SHARES": "256", "LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES": "24"}) == ["--cpu-shares=256", "--memory-swap=1024"]
    assert batch_flags(1000, {"LYNEWRIGHT_CONTAINER_CPU_SHARES": "off"}) == ["--memory-swap=1000"]
    assert batch_flags(1000, {"LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES": "off"}) == ["--cpu-shares=512"]
    assert batch_flags(1000, {"LYNEWRIGHT_CONTAINER_CPU_SHARES": "", "LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES": "none"}) == []
    assert batch_flags(1000, {"LYNEWRIGHT_CONTAINER_CPU_SHARES": "1", "LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES": "-5"}) == []
    assert batch_flags(1000, {"LYNEWRIGHT_CONTAINER_CPU_SHARES": "many"}) == ["--memory-swap=1000"]


def test_flags_are_used_only_after_this_host_started_a_container_with_them(monkeypatch, capsys):
    for name in TUNABLES:
        monkeypatch.delenv(name, raising=False)
    runs = []
    assert probe_batch_flags(lambda flags, memory: runs.append((flags, memory))) is True
    assert runs == [(["--cpu-shares=512", "--memory-swap=134217728"], 134217728)]

    def unsupported(flags, memory):
        raise RuntimeError("cgroup controller not delegated")
    assert probe_batch_flags(unsupported) is False
    assert "start without them" in capsys.readouterr().out
    monkeypatch.setenv("LYNEWRIGHT_CONTAINER_CPU_SHARES", "off")
    monkeypatch.setenv("LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES", "off")
    assert probe_batch_flags(lambda flags, memory: runs.append("never")) is False and "never" not in runs


def test_the_source_workers_probe_with_their_preloaded_image_and_gate_the_flags(monkeypatch):
    for name in TUNABLES:
        monkeypatch.delenv(name, raising=False)
    control = SourceControl.__new__(SourceControl)
    assert control.batch_flags(1000) == []
    commands = []
    control.command = lambda arguments, **_kwargs: commands.append(arguments) or b""
    control.verify_batch_flags("localhost/builder@sha256:" + "a" * 64)
    assert commands[0][:2] == ["podman", "run"] and "--pull=never" in commands[0] and "--network=none" in commands[0]
    assert "--cpu-shares=512" in commands[0] and "--memory-swap=134217728" in commands[0] and "--memory=134217728" in commands[0]
    assert control.batch_flags(1000) == ["--cpu-shares=512", "--memory-swap=1000"]

    def failing(arguments, **_kwargs):
        raise RuntimeError("unsupported")
    control.command = failing
    control.verify_batch_flags("localhost/builder@sha256:" + "a" * 64)
    assert control.batch_flags(1000) == []


def deployed_create(tmp_path, monkeypatch, usable):
    monkeypatch.setattr("deployer.worker.shutil.disk_usage", lambda _path: SimpleNamespace(free=10**12))
    worker, replacement, commands, _observations = replacement_admission_worker(tmp_path)
    if usable is not None:
        worker.batch_flags_usable = usable
    digest = hashlib.sha256(canonical_json(replacement).encode()).hexdigest()
    worker.deploy({"intent": replacement.model_dump(mode="json"), "intent_hash": digest,
                   "dispatch_until": time.time() + 300, "runner_token": "test-token"})
    return next(command for command in commands if command[0] == "create"), commands, replacement


def test_a_new_deployment_container_carries_the_priority_flags(tmp_path, monkeypatch):
    for name in TUNABLES:
        monkeypatch.delenv(name, raising=False)
    create, commands, replacement = deployed_create(tmp_path, monkeypatch, True)
    assert "--cpu-shares=512" in create and f"--memory-swap={replacement.memory_bytes}" in create
    assert f"--memory={replacement.memory_bytes}" in create and "--network=none" in create and "--cap-drop=all" in create
    # Only creation changes: nothing is updated or restarted on an existing container.
    assert not any(command[0] in {"update", "restart"} for command in commands)


@pytest.mark.parametrize("usable", [False, None])
def test_an_unproven_host_creates_the_deployment_container_exactly_as_before(tmp_path, monkeypatch, usable):
    create, _commands, _replacement = deployed_create(tmp_path, monkeypatch, usable)
    assert not any(argument.startswith(("--cpu-shares", "--memory-swap")) for argument in create)


def test_the_deployment_worker_probes_with_an_approved_preloaded_image(monkeypatch):
    for name in TUNABLES:
        monkeypatch.delenv(name, raising=False)
    worker = worker_module.Worker.__new__(worker_module.Worker)
    worker.allowed = {"registry.example/b@sha256:" + "b" * 64, "registry.example/a@sha256:" + "a" * 64}
    worker.image = lambda reference, **_kwargs: "sha256:" + "c" * 64 if "/b@" in reference else None
    commands = []
    worker.podman = lambda args, **kwargs: commands.append(args) or ""
    worker.verify_batch_flags()
    assert worker.batch_flags_usable is True and "registry.example/b@sha256:" + "b" * 64 in commands[0]
    assert commands[0][0] == "run" and "--pull=never" in commands[0] and "--network=none" in commands[0]
    worker.image = lambda reference, **_kwargs: None  # Nothing preloaded to try with: keep the old arguments.
    worker.verify_batch_flags()
    assert worker.batch_flags_usable is False and len(commands) == 1
