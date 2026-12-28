"""Boundary tests for the real Podman target adapter with Podman calls stubbed."""
import json
import subprocess

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import management_generation_launch as launch
from deployer.test_managed_generation_supervisor import host


@pytest.fixture
def target_runtime(host, tmp_path, monkeypatch):
    # `host` applies the same private runtime root/command seams used by the supervisor tests.
    root = host[0]
    volumes = {}
    for role in ("data", "packages"):
        path = tmp_path / f"target-{role}"
        path.mkdir()
        volumes[role] = {"name": f"lynewright-target-{role}", "path": str(path)}
    item = {
        "Id": "a" * 64,
        "Image": "sha256:" + "f" * 64,
        "Config": {
            "Image": "sha256:" + "f" * 64,
            "Entrypoint": ["/usr/local/bin/python"],
            "Cmd": launch._COMMANDS["api"],
            "Labels": {"lynewright.installation": "test", "lynewright.generation": "target-v3",
                       "lynewright.operation": "b" * 32, "lynewright.role": "api"},
            "Env": ["PATH=/usr/local/bin:/usr/bin", "LYNEWRIGHT_ENV=production"],
            "User": "0:0",
            "WorkingDir": "/lynewright/backend",
        },
        "HostConfig": {
            "NetworkMode": "none", "PortBindings": {}, "ReadonlyRootfs": True,
            "CapDrop": ["ALL"], "Memory": 1073741824, "NanoCpus": 2000000000,
            "PidsLimit": 256, "RestartPolicy": {"Name": "no"},
            "SecurityOpt": ["no-new-privileges:true"], "Privileged": False,
            "PublishAllPorts": False, "PidMode": "", "AutoRemove": False, "Init": False,
            "Tmpfs": {"/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777"},
            "LogConfig": {"Type": "none"}, "Binds": [], "Devices": [], "CapAdd": [],
        },
        "Mounts": [
            {"Name": volumes["data"]["name"], "Destination": "/data", "Type": "volume",
             "Source": volumes["data"]["path"], "RW": True},
            {"Name": volumes["packages"]["name"], "Destination": "/packages", "Type": "volume",
             "Source": volumes["packages"]["path"], "RW": True},
        ],
        "NetworkSettings": {"Networks": {}, "Ports": {}},
        "State": {"Running": False, "Pid": 0, "Paused": False, "Restarting": False},
    }
    calls = []
    monkeypatch.setattr(supervisor, "_json", lambda args: calls.append(args) or
                        ({"version": {"Version": "6.0.0"}} if args[0] == "info" else [item]))
    expected_env = dict(value.split("=", 1) for value in item["Config"]["Env"])
    return launch.PodmanTargetRuntime(), item, volumes, calls, expected_env


def test_create_uses_only_materialized_volumes_and_has_no_host_publishing(target_runtime, monkeypatch, tmp_path):
    runtime, _, volumes, _, _ = target_runtime
    captured = []
    monkeypatch.setattr(supervisor, "_run", lambda args: captured.append(args) or ("a" * 64).encode())
    cid = runtime.create(installation="test", generation="target-v3", operation_id="b" * 32,
        role="api", image_id="sha256:" + "f" * 64, volumes=volumes, env_path=tmp_path / "private.env")
    assert cid == "a" * 64
    args = captured[0]
    assert "--network=none" in args
    assert "--volume=" + volumes["data"]["name"] + ":/data:nocreate" in args
    assert "--volume=" + volumes["packages"]["name"] + ":/packages:nocreate" in args
    assert not any(arg.startswith(("--publish", "-p")) for arg in args)


def test_old_runtime_refuses_before_target_container_creation(target_runtime, monkeypatch, tmp_path):
    runtime, _, volumes, _, _ = target_runtime
    monkeypatch.setattr(supervisor, '_json', lambda args: {'version': {'Version': '5.4.2'}})
    monkeypatch.setattr(supervisor, '_run', lambda args: pytest.fail('No target create may run'))
    with pytest.raises(ValueError, match='nocreate'):
        runtime.create(installation='test', generation='target-v3', operation_id='b' * 32,
                       role='api', image_id='sha256:' + 'f' * 64, volumes=volumes,
                       env_path=tmp_path / 'private.env')


def test_target_inspection_accepts_only_known_podman_6_tmpfs_defaults(target_runtime):
    runtime, item, volumes, _, expected_env = target_runtime
    item['HostConfig']['Tmpfs']['/tmp'] += ',rprivate,tmpcopyup'
    assert runtime.inspect('a' * 64, installation='test', generation='target-v3', operation_id='b' * 32,
                           role='api', image_id='sha256:' + 'f' * 64, volumes=volumes,
                           expected_env=expected_env, running=False)['running'] is False
    item['HostConfig']['Tmpfs']['/tmp'] += ',exec'
    with pytest.raises(ValueError, match='sandbox'):
        runtime.inspect('a' * 64, installation='test', generation='target-v3', operation_id='b' * 32,
                        role='api', image_id='sha256:' + 'f' * 64, volumes=volumes,
                        expected_env=expected_env, running=False)


def test_target_inspection_accepts_native_named_volume_binds_and_unbound_exposed_ports(target_runtime):
    runtime, item, volumes, _, expected_env = target_runtime
    item["HostConfig"]["Binds"] = [
        volumes["data"]["name"] + ":/data:rprivate,nosuid,nodev,rbind",
        volumes["packages"]["name"] + ":/packages:rprivate,nosuid,nodev,rbind",
    ]
    item["NetworkSettings"]["Ports"] = {"8000/tcp": None}
    assert runtime.inspect("a" * 64, installation="test", generation="target-v3", operation_id="b" * 32,
                           role="api", image_id="sha256:" + "f" * 64, volumes=volumes,
                           expected_env=expected_env, running=False)["running"] is False


@pytest.mark.parametrize("defect", ["extra_mount", "extra_env", "network", "privileged", "role_command", "user",
                                     "host_port", "host_bind", "duplicate_bind", "unknown_bind_option", "published_port"])
def test_inspect_rejects_unexpected_mount_environment_or_sandbox_change(target_runtime, defect):
    runtime, item, volumes, _, expected_env = target_runtime
    valid = runtime.inspect("a" * 64, installation="test", generation="target-v3", operation_id="b" * 32,
        role="api", image_id="sha256:" + "f" * 64, volumes=volumes, expected_env=expected_env, running=False)
    assert valid["running"] is False
    if defect == "extra_mount":
        item["Mounts"].append({"Destination": "/host", "Type": "bind", "Source": "C:/host"})
    elif defect == "extra_env":
        item["Config"]["Env"].append("LYNEWRIGHT_SECRET_KEY=leaked")
    elif defect == "network":
        item["HostConfig"]["NetworkMode"] = "bridge"
    elif defect == "privileged":
        item["HostConfig"]["Privileged"] = True
    elif defect == "role_command":
        item["Config"]["Cmd"] = ["sh", "-c", "id"]
    elif defect == "user":
        item["Config"]["User"] = "1000:1000"
    elif defect == "host_port":
        item["HostConfig"]["PortBindings"] = {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8000"}]}
    elif defect == "host_bind":
        item["HostConfig"]["Binds"] = ["/host/data:/data:rprivate", volumes["packages"]["name"] + ":/packages:rprivate"]
    elif defect == "duplicate_bind":
        item["HostConfig"]["Binds"] = [volumes["data"]["name"] + ":/data:rprivate"] * 2
    elif defect == "unknown_bind_option":
        item["HostConfig"]["Binds"] = [volumes["data"]["name"] + ":/data:rprivate,Z",
                                        volumes["packages"]["name"] + ":/packages:rprivate"]
    else:
        item["HostConfig"]["PortBindings"] = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]}
        item["NetworkSettings"]["Ports"] = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8000"}]}
    with pytest.raises(ValueError, match="sandbox"):
        runtime.inspect("a" * 64, installation="test", generation="target-v3", operation_id="b" * 32,
            role="api", image_id="sha256:" + "f" * 64, volumes=volumes, expected_env=expected_env, running=False)


@pytest.mark.parametrize("mismatch", [False, True])
def test_readiness_exec_uses_bounded_probe_and_requires_matching_nonce(target_runtime, monkeypatch, mismatch):
    runtime, _, _, _, _ = target_runtime
    nonce, calls = "c" * 64, []

    def probe(args, payload, **kwargs):
        calls.append((args, kwargs))
        assert json.loads(payload) == {"role": "api", "key": "r" * 40, "nonce": nonce, "identity_only": True}
        value = {"role": "api", "nonce": "f" * 64 if mismatch else nonce, "database_identity_sha256": "d" * 64,
                 "stores_sha256": "e" * 64, "mcp_authenticated": False}
        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())

    monkeypatch.setattr(launch, "_bounded_probe", probe)
    if mismatch:
        with pytest.raises(ValueError, match="readiness"):
            runtime.readiness("a" * 64, "api", "r" * 40, nonce)
    else:
        ready = runtime.readiness("a" * 64, "api", "r" * 40, nonce)
        assert ready["identity_probe"] is True
    assert calls and calls[0][0][:3] == ["exec", "-i", "a" * 64]
    assert calls[0][1] == {"timeout": 5}


def test_readiness_retries_observation_without_restarting_container(target_runtime, monkeypatch):
    runtime, _, _, _, _ = target_runtime
    nonce, calls = "c" * 64, []
    def probe(args, payload, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return subprocess.CompletedProcess(args, 1, b"")
        value = {"role": "api", "nonce": nonce, "database_identity_sha256": "d" * 64,
                 "stores_sha256": "e" * 64, "mcp_authenticated": False}
        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())
    monkeypatch.setattr(launch, "_bounded_probe", probe)
    monkeypatch.setattr(launch.time, "sleep", lambda _: None)
    monkeypatch.setattr(supervisor, "_run", lambda _: pytest.fail("readiness must not start/create containers"))
    assert runtime.readiness("a" * 64, "api", "r" * 40, nonce)["identity_probe"]
    assert len(calls) == 2 and all(args[0] == "exec" for args in calls)


def test_readiness_failure_stops_at_signed_attempt_limit(target_runtime, monkeypatch):
    runtime, _, _, _, _ = target_runtime
    calls = []
    def probe(args, payload, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, b"")
    monkeypatch.setattr(launch, "_bounded_probe", probe)
    monkeypatch.setattr(launch.time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match="uncertain"):
        runtime.readiness("a" * 64, "api", "r" * 40, "c" * 64)
    assert len(calls) == launch.POLICY["readiness_attempts"]
