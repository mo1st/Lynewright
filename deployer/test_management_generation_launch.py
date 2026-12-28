import hashlib
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import management_generation_launch as launch
from deployer import management_journal as journal_module
from deployer.management_journal import canonical, expected_decision
from deployer.test_management_generation_materialize import approved_materializer


def _launch_intent(state, materialized, *, expires=None):
    parent = materialized["intent"]
    intent = {"id": "c" * 32, "actor": state["client"].id, "action": "generation_launch",
        "services": parent["services"], "release_digest": parent["release_digest"],
        "rollback_digest": parent["rollback_digest"], "expected_version": parent["expected_version"],
        "installation_id": parent["installation_id"], "audience": parent["audience"],
        "nonce": "9" * 64, "expires_at": expires or parent["expires_at"],
        "materialization_id": materialized["id"], "materialization_digest": materialized["digest"],
        "manifest_sha256": json.loads(materialized["evidence"])["manifest_sha256"],
        "target_plan_sha256": parent["target_plan_sha256"], "release_identity_sha256": parent["release_identity_sha256"],
        "target_generation": parent["target_generation"], "source_generation": parent["source_generation"],
        "image_id": parent["image_id"], "fence_id": parent["fence_id"], "fence_digest": parent["fence_digest"],
        "source_generation_sha256": parent["source_generation_sha256"], "launch_policy": launch.POLICY,
        "policy_sha256": hashlib.sha256(canonical(launch.POLICY)).hexdigest(),
        "launcher_sha256": launch._SOURCE, "config_sha256": parent["config_sha256"],
        "trust_sha256": parent["trust_sha256"], "approver_public_key": parent["approver_public_key"]}
    if parent.get("storage_identity_protocol"):
        intent["storage_identity_protocol"] = parent["storage_identity_protocol"]
    return intent


def _approved_launch(state, materialized):
    state["client"].generation_launch = True
    intent = _launch_intent(state, materialized)
    record = state["journal"].create(state["client"].id, intent)
    decision = expected_decision(intent, record["digest"], "approve")
    record = state["journal"].decide(state["client"].id, record["id"], decision,
                                    state["key"].sign(canonical(decision)))
    return record


def test_launch_journal_binds_materialized_parent_and_refuses_duplicate_claim(approved_materializer):
    state = approved_materializer
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    first = _approved_launch(state, materialized)
    claimed = state["journal"].claim_generation_launch(state["client"].id, first["id"], {"volumes": {}})
    assert claimed["status"] == "executing"

    second_intent = _launch_intent(state, materialized)
    second_intent["id"] = "e" * 32
    second_intent["nonce"] = "8" * 64
    second = state["journal"].create(state["client"].id, second_intent)
    decision = expected_decision(second_intent, second["digest"], "approve")
    state["journal"].decide(state["client"].id, second["id"], decision, state["key"].sign(canonical(decision)))
    with pytest.raises(ValueError, match="already claimed"):
        state["journal"].claim_generation_launch(state["client"].id, second["id"], {"volumes": {}})


def test_launch_journal_persists_partial_id_and_reconciles_only_observed_outcome(approved_materializer):
    state = approved_materializer
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    state["journal"].claim_generation_launch(state["client"].id, record["id"], {"volumes": {}})
    members = {"api": "1" * 64, "mcp": "2" * 64}
    state["journal"].update_generation_launch(record["id"], "creating_api", {"members": {}})
    state["journal"].update_generation_launch(record["id"], "created_api", {"members": {"api": members["api"]}})
    state["journal"].mark_uncertain(state["client"].id, record["id"])
    uncertain = state["journal"].get(state["client"].id, record["id"])
    assert uncertain["status"] == "uncertain"
    assert json.loads(uncertain["evidence"])["resources"]["members"] == {"api": members["api"]}

    # Missing MCP identity cannot be turned into success or retried.
    with pytest.raises(ValueError, match="evidence changed"):
        state["journal"].finish_generation_launch(state["client"].id, record["id"], {}, reconcile=True)
    with pytest.raises(ValueError, match="not approved"):
        state["journal"].claim_generation_launch(state["client"].id, record["id"], {"members": members})


def test_reconciliation_accepts_only_saved_complete_running_identity(approved_materializer):
    state = approved_materializer
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    state["journal"].claim_generation_launch(state["client"].id, record["id"], {"volumes": {}})
    members = {"api": "1" * 64, "mcp": "2" * 64}
    resources = {"members": members}
    for phase, persisted in (("creating_api", {"members": {}}), ("created_api", {"members": {"api": members["api"]}}),
        ("starting_api", {"members": {"api": members["api"]}}), ("healthy_api", {"members": {"api": members["api"]}}),
        ("creating_mcp", {"members": {"api": members["api"]}}), ("created_mcp", resources),
        ("starting_mcp", resources), ("healthy_mcp", resources)):
        state["journal"].update_generation_launch(record["id"], phase, persisted)
    state["journal"].mark_uncertain(state["client"].id, record["id"])
    resources = state["journal"].get_generation_launch(record["id"])["resources"]
    evidence = {"operation_id": record["id"], "materialization_id": materialized["id"],
        "target_generation": "target-v3", "resources": resources,
        "readiness": {role: {"identity_probe": True} for role in ("api", "mcp")},
        "mcp_authenticated": False, "semantic_compatibility": False,
        "cutover_authorized": False, "source_resume_authorized": False}
    resolved = state["journal"].finish_generation_launch(state["client"].id, record["id"], evidence, reconcile=True)
    assert resolved["status"] == "verified"


def test_launch_approval_expiry_and_policy_tampering_fail_closed(approved_materializer, monkeypatch):
    state = approved_materializer
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    monkeypatch.setattr(journal_module.time, "time", lambda: record["intent"]["expires_at"] + 1)
    with pytest.raises(ValueError, match="authorization changed"):
        state["journal"].claim_generation_launch(state["client"].id, record["id"], {"volumes": {}})

    intent = _launch_intent(state, materialized)
    intent["launch_policy"] = dict(launch.POLICY, network="bridge")
    intent["policy_sha256"] = hashlib.sha256(canonical(intent["launch_policy"])).hexdigest()
    with pytest.raises(ValueError, match="Unsupported target launch policy"):
        journal_module.validate_intent(intent, frozenset(intent["services"]), intent["installation_id"], intent["audience"])


def test_target_image_environment_is_allowlisted_and_proxy_refused(monkeypatch):
    image_id = "sha256:" + "a" * 64
    image = {"Id": image_id, "Config": {"Labels": {"org.opencontainers.image.version": "v4"},
        "Env": ["PATH=/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8",
                "PYTHONUNBUFFERED=1", "PYTHONDONTWRITEBYTECODE=1"]}}
    monkeypatch.setattr(supervisor, "_json", lambda args: [image])
    env = launch._environment(image_id, "v4", {"LYNEWRIGHT_SECRET_KEY": "secret"})
    assert env["LYNEWRIGHT_SECRET_KEY"] == "secret"
    image["Config"]["Env"].append("HTTPS_PROXY=http://attacker.invalid")
    with pytest.raises(ValueError, match="allowlist"):
        launch._environment(image_id, "v4")


def test_podman_create_uses_only_networkless_fixed_target_contract(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_json", lambda args: {"version": {"Version": "6.0.0"}})
    captured = {}
    # Make the fixed command report an immutable container ID.
    monkeypatch.setattr(supervisor, "_run", lambda args: (captured.update(args=args) or SimpleNamespace(stdout=("a" * 64).encode())).stdout)
    volume_data, volume_packages = tmp_path / "data", tmp_path / "packages"
    volume_data.mkdir(); volume_packages.mkdir()
    runtime = launch.PodmanTargetRuntime()
    cid = runtime.create(installation="install-a", generation="target-v3", operation_id="b" * 32,
        role="api", image_id="sha256:" + "c" * 64,
        volumes={"data": {"name": "lynewright-data", "path": str(volume_data)},
                 "packages": {"name": "lynewright-packages", "path": str(volume_packages)}}, env_path=tmp_path / "private.env")
    assert cid == "a" * 64
    args = captured["args"]
    assert "--network=none" in args and "--read-only" in args and "--cap-drop=ALL" in args
    assert not any(arg.startswith("--publish") or arg.startswith("--network=") and arg != "--network=none"
                   or arg.startswith("--volume=/") or arg.startswith("--env-file=") and "private.env" not in arg
                   for arg in args)
    assert args[-7:] == ["sha256:" + "c" * 64, "/usr/local/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]


def _inspection(tmp_path):
    image = "sha256:" + "c" * 64
    operation = "b" * 32
    volumes = {"data": {"name": "lynewright-data", "path": str(tmp_path / "data")},
               "packages": {"name": "lynewright-packages", "path": str(tmp_path / "packages")}}
    for value in volumes.values():
        Path(value["path"]).mkdir()
    labels = {"lynewright.installation": "install-a", "lynewright.generation": "target-v3",
              "lynewright.operation": operation, "lynewright.role": "api"}
    expected_env = {"PATH": "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
    net = {key: "" for key in ("NetworkID", "EndpointID", "Gateway", "IPAddress", "IPv6Gateway", "GlobalIPv6Address")}
    item = {"Id": "a" * 64, "Image": image, "Config": {"Image": image, "Entrypoint": ["/usr/local/bin/python"],
        "Cmd": launch._COMMANDS["api"], "Labels": labels | {"org.opencontainers.image.version": "v4"},
        "User": "0:0", "WorkingDir": "/lynewright/backend", "Env": [k + "=" + v for k, v in expected_env.items()]},
        "HostConfig": {"NetworkMode": "none", "PortBindings": None, "PublishAllPorts": False, "Privileged": False,
        "PidMode": "private", "ReadonlyRootfs": True, "AutoRemove": False, "Init": False, "Binds": None,
        "CapDrop": ["ALL"], "CapAdd": None, "Devices": None, "Memory": 1073741824, "CpuPeriod": 100000,
        "CpuQuota": 200000, "PidsLimit": 256, "RestartPolicy": {"Name": "no"}, "SecurityOpt": ["no-new-privileges"],
        "Tmpfs": {"/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777"}, "LogConfig": {"Type": "none"}},
        "Mounts": [{"Name": volumes[role]["name"], "Destination": dest, "Source": volumes[role]["path"], "RW": True, "Type": "volume"}
                   for role, dest in (("data", "/data"), ("packages", "/packages"))],
        "NetworkSettings": {"Networks": {"none": net}, "Ports": {}},
        "State": {"Running": True, "Paused": False, "Restarting": False, "Pid": 42}}
    return item, volumes, expected_env, image, operation


def test_container_inspection_checks_full_private_contract_and_rejects_network_or_extra_mount(tmp_path, monkeypatch):
    item, volumes, env, image, operation = _inspection(tmp_path)
    monkeypatch.setattr(supervisor, "_json", lambda args: [item])
    runtime = launch.PodmanTargetRuntime()
    kwargs = {"installation": "install-a", "generation": "target-v3", "operation_id": operation,
        "role": "api", "image_id": image, "volumes": volumes, "expected_env": env, "running": True}
    assert runtime.inspect("a" * 64, **kwargs)["running"] is True
    item["NetworkSettings"]["Networks"]["outside"] = {}
    with pytest.raises(ValueError, match="sandbox"):
        runtime.inspect("a" * 64, **kwargs)
    item["NetworkSettings"]["Networks"].pop("outside")
    item["Mounts"].append({"Name": "other", "Destination": "/host", "Source": str(tmp_path), "RW": True, "Type": "volume"})
    with pytest.raises(ValueError, match="sandbox"):
        runtime.inspect("a" * 64, **kwargs)


@pytest.mark.parametrize("field,value", [
    (None, None), ("NetworkID", "foreign"), ("EndpointID", "endpoint"),
    ("Gateway", "10.0.0.1"), ("IPAddress", "10.0.0.2"),
    ("IPv6Gateway", "fe80::1"), ("GlobalIPv6Address", "fe80::2"),
    ("MacAddress", "02:00:00:00:00:01"), ("IPPrefixLen", 24), ("GlobalIPv6PrefixLen", 64),
    ("NetworkMode", "bridge"), ("extra_network", {}), ("renamed_network", {}),
    ("Ports", {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]}),
])
def test_native_none_network_sentinel_requires_no_connectivity(tmp_path, monkeypatch, field, value):
    item, volumes, env, image, operation = _inspection(tmp_path)
    network = item["NetworkSettings"]["Networks"]["none"]
    network.update(NetworkID="none", MacAddress="", IPPrefixLen=0, GlobalIPv6PrefixLen=0)
    if field == "NetworkMode":
        item["HostConfig"][field] = value
    elif field == "Ports":
        item["NetworkSettings"][field] = value
    elif field == "extra_network":
        item["NetworkSettings"]["Networks"]["foreign"] = value
    elif field == "renamed_network":
        item["NetworkSettings"]["Networks"] = {"foreign": network}
    elif field is not None:
        network[field] = value
    monkeypatch.setattr(supervisor, "_json", lambda args: [item])
    kwargs = {"installation": "install-a", "generation": "target-v3", "operation_id": operation,
              "role": "api", "image_id": image, "volumes": volumes, "expected_env": env, "running": True}
    runtime = launch.PodmanTargetRuntime()
    if field is None:
        assert runtime.inspect("a" * 64, **kwargs)["running"] is True
    else:
        with pytest.raises(ValueError, match="sandbox"):
            runtime.inspect("a" * 64, **kwargs)


def test_target_store_consumer_check_rejects_child_bind_mount(tmp_path, monkeypatch):
    volumes = {"data": {"name": "lynewright-data", "path": str(tmp_path / "data")},
               "packages": {"name": "lynewright-packages", "path": str(tmp_path / "packages")}}
    child = Path(volumes["data"]["path"]) / "media"
    child.mkdir(parents=True)
    for item in (Path(volumes["packages"]["path"]),):
        item.mkdir()
    container = {"Id": "a" * 64, "Mounts": [{"Type": "bind", "Source": str(child), "Name": None}],
        "HostConfig": {"NetworkMode": "bridge"}, "NetworkSettings": {"Networks": {}}}
    monkeypatch.setattr(launch, "_command", lambda args: SimpleNamespace(returncode=0, stdout=("a" * 64).encode()))
    monkeypatch.setattr(supervisor, "_json", lambda args: [container])
    with pytest.raises(ValueError, match="unregistered container consumer"):
        launch.PodmanTargetRuntime().assert_no_consumers(volumes)


def test_readiness_uses_bounded_fixed_probe_and_returns_redacted_identity(monkeypatch):
    captured = {}
    body = {"role": "api", "database_identity_sha256": "a" * 64, "stores_sha256": "b" * 64,
            "nonce": "d" * 64, "mcp_authenticated": False}
    monkeypatch.setattr(launch, "_bounded_probe", lambda args, raw, **kwargs: (
        captured.update(args=args, raw=raw) or SimpleNamespace(returncode=0, stdout=json.dumps(body).encode())))
    result = launch.PodmanTargetRuntime().readiness("c" * 64, "api", "readiness-secret", "d" * 64)
    assert result == {"role": "api", "database_identity_sha256": "a" * 64,
                      "stores_sha256": "b" * 64, "identity_probe": True}
    assert captured["args"][:4] == ["exec", "-i", "c" * 64, "python"]
    assert b"readiness-secret" in captured["raw"]


def test_readiness_retries_only_the_bounded_health_observation(monkeypatch):
    import subprocess
    calls = []
    body = {"role": "api", "database_identity_sha256": "a" * 64, "stores_sha256": "b" * 64,
            "nonce": "e" * 64, "mcp_authenticated": False}
    def probe(args, raw, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, b"") if len(calls) == 1 else subprocess.CompletedProcess(
            args, 0, json.dumps(body).encode())
    monkeypatch.setattr(launch, "_bounded_probe", probe)
    monkeypatch.setattr(launch.time, "sleep", lambda seconds: None)
    ready = launch.PodmanTargetRuntime().readiness("c" * 64, "api", "readiness-secret", "e" * 64)
    assert ready["identity_probe"] is True and len(calls) == 2


class _SuccessfulRuntime:
    def __init__(self, *, fail_readiness=False):
        self.fail_readiness = fail_readiness
        self.created = []
        self.started = []
        self.volumes = None
        self.readiness_protocols = []

    def assert_no_consumers(self, volumes, allowed_ids=frozenset()):
        self.volumes = volumes

    def create(self, *, role, **kwargs):
        self.created.append(role)
        return ("a" if role == "api" else "b") * 64

    def inspect(self, container_id, **kwargs):
        return {"container_id": container_id, "running": kwargs["running"]}

    def start(self, container_id):
        self.started.append(container_id)

    def readiness(self, container_id, role, key, nonce, protocol="device-inode.v1"):
        self.readiness_protocols.append(protocol)
        if self.fail_readiness and role == "api":
            raise ValueError("health not ready")
        if role == "api":
            (Path(self.volumes["data"]["path"]) / "startup-marker").write_text("app startup changed target clone")
        return {"role": role, **launch._store_identities(self.volumes, protocol), "identity_probe": True}


def _test_launcher(state, materialized, runtime, monkeypatch):
    state["client"].generation_launch = True
    raw = (state["tmp"] / "target-state-materializations" / materialized["id"] / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    parent = materialized["intent"]
    bound = {"services": parent["services"], "materialization": materialized, "parent": parent,
        "manifest": manifest, "config_sha256": parent["config_sha256"], "trust_sha256": parent["trust_sha256"],
        "plan_sha256": parent["target_plan_sha256"], "fence_id": parent["fence_id"],
        "fence_digest": parent["fence_digest"],
        "storage_identity_protocol": parent.get("storage_identity_protocol", "device-inode.v1")}
    manager = launch.TargetGenerationLauncher(state["identity"], state["manager"], lambda _: state["journal"], runtime)
    def binding(config, client, materialization_id, verify_content=True, closed_ingress_may_run=False):
        manager._authorized(config, client)
        return bound
    manager._binding = binding
    private = {"LYNEWRIGHT_MANAGED_READINESS_KEY": "readiness-secret"}
    monkeypatch.setattr(supervisor, "_identity", lambda installation, generation: ({"image_id": parent["image_id"]}, state["tmp"]))
    monkeypatch.setattr(supervisor, "_configuration", lambda root, installation: (state["tmp"] / "private.env",
        parent["config_sha256"], private))
    monkeypatch.setattr(launch, "_environment", lambda image_id, version, private=None, protocol=None: {"LYNEWRIGHT_ENV": "production"})
    return manager


@pytest.mark.parametrize("approved_materializer", ["device-inode.v1", "lynewright.ext4-storage-object.v2"],
                         indirect=True, ids=["v1", "v2"])
def test_approved_launch_starts_exact_target_once_and_allows_clone_startup_writes(approved_materializer, monkeypatch):
    state = approved_materializer
    source_before = (state["artifact_root"] / "state.sqlite3").read_bytes()
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    runtime = _SuccessfulRuntime()
    manager = _test_launcher(state, materialized, runtime, monkeypatch)
    result = manager.apply("valid-token", record["id"])
    assert result["status"] == "verified" and result["evidence"]
    evidence = json.loads(result["evidence"])
    assert evidence["target_clone_may_be_modified"] is True
    assert evidence["semantic_compatibility"] is False and evidence["cutover_authorized"] is False
    assert runtime.created == ["api", "mcp"] and runtime.started == ["a" * 64, "b" * 64]
    assert runtime.readiness_protocols == [materialized["intent"].get("storage_identity_protocol", "device-inode.v1")] * 2
    assert (Path(runtime.volumes["data"]["path"]) / "startup-marker").exists()
    assert (state["artifact_root"] / "state.sqlite3").read_bytes() == source_before
    assert state["journal"].get(state["client"].id, state["fence_id"])["status"] == "fenced"
    fresh = manager.verify(state["config"], state["client"], record["id"])
    assert fresh["volume_identity_verified"] is True and fresh["target_content_unchanged"] is False
    with pytest.raises(ValueError):
        manager.apply("valid-token", record["id"])
    assert runtime.created == ["api", "mcp"] and runtime.started == ["a" * 64, "b" * 64]


def test_health_failure_persists_created_id_and_never_replays(approved_materializer, monkeypatch):
    state = approved_materializer
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    runtime = _SuccessfulRuntime(fail_readiness=True)
    manager = _test_launcher(state, materialized, runtime, monkeypatch)
    with pytest.raises(ValueError, match="health not ready"):
        manager.apply("valid-token", record["id"])
    result = state["journal"].get(state["client"].id, record["id"])
    assert result["status"] == "uncertain"
    claim = state["journal"].get_generation_launch(record["id"])
    assert claim["phase"] == "uncertain" and claim["resources"]["members"] == {"api": "a" * 64}
    with pytest.raises(ValueError):
        manager.apply("valid-token", record["id"])
    assert runtime.created == ["api"] and runtime.started == ["a" * 64]


def test_grant_revoked_during_readiness_cannot_commit_success(approved_materializer, monkeypatch):
    state = approved_materializer
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    runtime = _SuccessfulRuntime()
    original_readiness = runtime.readiness
    def revoke_at_mcp(container_id, role, key, nonce, protocol="device-inode.v1"):
        value = original_readiness(container_id, role, key, nonce, protocol)
        if role == "mcp":
            state["client"].generation_launch = False
        return value
    runtime.readiness = revoke_at_mcp
    manager = _test_launcher(state, materialized, runtime, monkeypatch)
    with pytest.raises(ValueError, match="unavailable"):
        manager.apply("valid-token", record["id"])
    assert state["journal"].get(state["client"].id, record["id"])["status"] == "uncertain"
    assert runtime.created == ["api", "mcp"] and runtime.started == ["a" * 64, "b" * 64]

