import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest
from execution_contracts import NodeMcpBuildIntent, canonical_json
from execution_contracts.mcp_service import TRANSPORT_RECIPE_SHA256
from execution_contracts.network_recipe import BROKER_RECIPE_SHA256
from execution_contracts.node_recipe import RECIPE_SHA256
from execution_contracts.source_runtime import SourceRuntimeIntent

from deployer.source_control import SourceCommandError
from deployer.source_runtime_worker import RecoveryError, SourceRuntimeWorker


def runtime(*, brokered=False):
    build = NodeMcpBuildIntent.model_validate({
        "build_id": "bld_" + "1" * 32, "tenant_id": "ten_default", "project_id": "project-a",
        "integration_id": "lynewright.fixture", "worker_id": "dw_" + "2" * 32,
        "source": {"repository_url": "https://github.com/acme/fixture", "commit": "3" * 40,
                    "media_id": "med_" + "4" * 24, "archive_sha256": "a" * 64, "archive_bytes": 1024},
        "lockfile_sha256": "b" * 64, "lockfile_version": 3,
        "dependencies": {"media_id": "med_" + "5" * 24, "bundle_sha256": "c" * 64,
                         "bundle_bytes": 2048, "lockfile_sha256": "b" * 64, "manifest_sha256": "d" * 64,
                         "package_count": 1, "target_platform": "linux/amd64"},
        "target_platform": "linux/amd64", "recipe_version": 1, "recipe_sha256": RECIPE_SHA256,
        "node_version": "24.0.0", "npm_version": "11.0.0", "entrypoint": "server.js",
        "runtime_argv": ["node", "server.js"], "builder_image": "localhost/fixture@sha256:" + "e" * 64,
        "runtime_image": "localhost/fixture@sha256:" + "e" * 64,
    })
    values = {"runtime_id": "srt_" + "6" * 32, "build_intent": build,
              "build_intent_sha256": hashlib.sha256(canonical_json(build).encode()).hexdigest(),
              "image_id": "sha256:" + "f" * 64, "transport_recipe_sha256": TRANSPORT_RECIPE_SHA256}
    if brokered:
        values.update(egress_profile="brokered_http", broker_recipe_sha256=BROKER_RECIPE_SHA256,
                      network={"allowed_hosts": ["example.com"]},
                      companions=[{"name": "search", "image": "docker.io/acme/search@sha256:" + "1" * 64,
                                   "port": 8081}])
    return SourceRuntimeIntent.model_validate(values)


def worker_for(intent, *, state="exited", labels=None, image=None, lease=None, broker=None, start_fails=False):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE runtimes(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,lease_id TEXT NOT NULL,phase TEXT NOT NULL,recovery_attempts INTEGER NOT NULL DEFAULT 0,recovery_next REAL NOT NULL DEFAULT 0,recovery_held INTEGER NOT NULL DEFAULT 0,recovery_error TEXT NOT NULL DEFAULT '')")
    encoded = canonical_json(intent)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    db.execute("INSERT INTO runtimes(id,intent_json,intent_hash,lease_id,phase,recovery_held) VALUES(?,?,?,?, 'running',1)",
               (intent.runtime_id, encoded, digest, "a" * 48))
    db.commit()
    container = {"Id": "1" * 64, "Config": {"Labels": {"lynewright.source.runtime": intent.runtime_id,
                                         "lynewright.source.intent": digest}},
                 "Image": image or intent.image_id, "State": {"Status": state, "Running": state == "running"}}
    if labels:
        container["Config"]["Labels"].update(labels)
    commands = []
    observations = []
    worker = SourceRuntimeWorker.__new__(SourceRuntimeWorker)
    worker.db = db
    worker.active_envelopes = {}
    worker.next_lease_check = {}
    worker.last_authorized = 0
    worker.stopping = False
    worker.recovery_max_attempts = 3
    worker.worker_id = intent.build_intent.worker_id
    worker.target = intent.build_intent.target_platform
    worker.total_memory = 1073741824
    worker.broker_enabled = intent.egress_profile == "brokered_http"
    worker.name = SourceRuntimeWorker.name
    worker.check_runtime_lease = lambda *_args, **_kwargs: None
    def request(path, payload=None):
        observations.append((path, payload))
        if path.endswith("/recovery-lease"):
            return lease or {"active": True, "terminal": False, "intent_hash": digest, "image_id": intent.image_id}
        return {"recorded": True}
    worker.request = request

    def podman(args, **_kwargs):
        commands.append(args)
        if args[:2] == ["container", "exists"]:
            if container.get("missing"):
                raise SourceCommandError("missing", 1)
            return b""
        if args[:2] == ["inspect", "--format=json"]:
            if container.get("missing"):
                raise SourceCommandError("missing", 1)
            return json.dumps([container])
        if args[0] == "start":
            if start_fails:
                raise RuntimeError("private fake podman error")
            container["State"] = {"Status": "running", "Running": True}
        return b""

    worker.podman = podman
    worker.companions = broker or SimpleNamespace(healthy=lambda *_: True, recover=lambda *_: None,
        start_broker=lambda *_: None, source_proxy=lambda *_: None, stop=lambda *_: None)
    envelope = {"intent": json.loads(encoded), "intent_hash": digest, "lease_id": "a" * 48, "action": "observe"}
    return worker, intent, envelope, container, commands, observations


def test_reboot_restarts_matching_container_and_reconciles_running_journal():
    intent = runtime()
    worker, intent, envelope, container, commands, observations = worker_for(intent)
    row = worker.db.execute("SELECT * FROM runtimes").fetchone()
    worker.recover_existing(row, envelope)
    assert observations[0][0].endswith("/recovery-lease")
    assert ["start", "1" * 64] in commands
    assert not any(command[0] in {"create", "run"} for command in commands)
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] == "running"
    assert observations[-1][1]["state"] == "running"


def test_runtime_lease_checks_use_recovery_endpoint():
    intent = runtime()
    worker, intent, envelope, _container, _commands, _observations = worker_for(intent)
    worker.active_envelopes[intent.runtime_id] = envelope
    paths = []
    worker.request = lambda path, _payload=None: paths.append(path) or {
        "active": True, "intent_hash": envelope["intent_hash"], "image_id": intent.image_id}
    worker.check_runtime_lease = SourceRuntimeWorker.check_runtime_lease.__get__(worker)
    worker.check_runtime_lease(intent, force=True)
    assert paths == [f"/api/deployer/v1/source-runtimes/{intent.runtime_id}/recovery-lease"]


@pytest.mark.parametrize("mismatch", ["label", "image"])
def test_identity_mismatch_never_starts(mismatch):
    intent = runtime()
    worker, intent, envelope, _container, commands, observations = worker_for(
        intent, labels={"lynewright.source.intent": "0" * 64} if mismatch == "label" else None,
        image="sha256:" + "0" * 64 if mismatch == "image" else None)
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert not any(command[0] == "start" for command in commands)
    assert observations[-1][1]["error_code"] == "container_identity_mismatch"


@pytest.mark.parametrize("reason", ["stopped", "worker_revoked"])
def test_terminal_lease_removes_owned_container_without_start(reason):
    intent = runtime()
    worker, intent, envelope, _container, commands, _observations = worker_for(
        intent, lease={"active": False, "terminal": True, "reason": reason})
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert [command[0] for command in commands if command[0] in {"start", "rm"}] == ["rm"]
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] == "stopped"


def test_missing_container_is_attention_and_never_recreated():
    intent = runtime()
    worker, intent, envelope, container, commands, observations = worker_for(intent)
    container["missing"] = True
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert not any(command[0] in {"start", "create", "run"} for command in commands)
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] == "needs_attention"
    assert observations[-1][1]["error_code"] == "container_missing"


def test_unhealthy_companion_blocks_runtime_start():
    intent = runtime(brokered=True)
    broker = SimpleNamespace(healthy=lambda *_: False, recover=lambda *_: None,
        start_broker=lambda *_: None, source_proxy=lambda *_: None, stop=lambda *_: None)
    worker, intent, envelope, _container, commands, observations = worker_for(intent, broker=broker)
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert not any(command[0] == "start" for command in commands)
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] == "needs_attention"
    assert observations[-1][1]["error_code"] == "broker_companion_unhealthy"


def test_existing_companion_recovers_before_brokered_runtime():
    intent = runtime(brokered=True)
    companion = {"healthy": False}
    order = []
    broker = SimpleNamespace(
        healthy=lambda *_: companion["healthy"],
        recover=lambda *_: (order.append("companion"), companion.update(healthy=True)),
        start_broker=lambda *_: order.append("broker"),
        source_proxy=lambda *_: order.append("proxy"), stop=lambda *_: None)
    worker, intent, envelope, _container, commands, observations = worker_for(intent, broker=broker)
    podman = worker.podman
    def ordered_podman(args, **kwargs):
        if args[0] == "start": order.append("runtime")
        return podman(args, **kwargs)
    worker.podman = ordered_podman
    worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
    assert order.index("companion") < order.index("runtime")
    assert order.index("broker") < order.index("runtime")
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] == "running"
    assert observations[-1][1]["state"] == "running"


def test_runtime_restart_attempts_are_bounded(monkeypatch):
    intent = runtime()
    worker, intent, envelope, _container, commands, observations = worker_for(intent, start_fails=True)
    now = [100]
    monkeypatch.setattr("deployer.source_runtime_worker.time.time", lambda: now[0])
    for _ in range(4):
        worker.recover_existing(worker.db.execute("SELECT * FROM runtimes").fetchone(), envelope)
        now[0] += 10
    assert sum(command[0] == "start" for command in commands) == 3
    assert worker.db.execute("SELECT recovery_attempts FROM runtimes").fetchone()[0] == 3
    reported = [payload for path, payload in observations if path.endswith("/observe")]
    assert reported[-1]["error_code"] == "recovery_attempts_exhausted"


def test_fresh_start_creates_hardened_container_once():
    # Regression: apply() lost its local `build` binding and every fresh start crashed.
    intent = runtime()
    worker, intent, envelope, container, commands, observations = worker_for(intent)
    worker.db.execute("DELETE FROM runtimes"); worker.db.commit()
    container["missing"] = True
    base = worker.podman

    def podman(args, **kwargs):
        if args[:2] == ["image", "inspect"]:
            commands.append(args)
            return json.dumps([{"Id": intent.image_id,
                                "Labels": {"lynewright.source.intent": intent.build_intent_sha256}}])
        if args[0] == "create":
            commands.append(args)
            container.pop("missing", None)
            return b""
        return base(args, **kwargs)

    worker.podman = podman
    worker.apply(dict(envelope, action="start"))
    created = [command for command in commands if command[0] == "create"]
    assert len(created) == 1
    assert "--image-volume=ignore" in created[0] and "--network=none" in created[0] and "--read-only" in created[0]
    assert ["start", "lw-source-" + intent.runtime_id] in commands
    assert worker.db.execute("SELECT phase FROM runtimes").fetchone()[0] != "needs_attention"
