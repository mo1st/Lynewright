import base64
from contextlib import contextmanager
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from deployer import management_candidate_launcher as launcher
from deployer.management_candidate import prepare_candidate
from deployer.management_config import load_config
from deployer.management_journal import canonical
from deployer.test_management_release_staging import staging, release

UID = os.getuid() if hasattr(os, 'getuid') else 1000  # real owner on POSIX, so ancestry checks see actual files


@pytest.fixture
def candidate(staging, release, monkeypatch):
    path, data, bundle, put = staging
    signer, builder, _, _, _ = release
    image = "sha256:" + "a" * 64
    artifact = canonical({"protocol": "lynewright.candidate-oci.v1", "image_id": image})
    digest = "sha256:" + hashlib.sha256(artifact).hexdigest()
    bundle["artifact_base64"] = base64.b64encode(artifact).decode()
    bundle["provenance"]["artifact_digest"] = digest
    bundle["manifest"]["artifact_digest"] = digest
    bundle["manifest"]["provenance_digest"] = "sha256:" + hashlib.sha256(canonical(bundle["provenance"])).hexdigest()
    bundle["provenance_signature"] = builder.sign(canonical(bundle["provenance"])).hex()
    bundle["manifest_signature"] = signer.sign(canonical(bundle["manifest"])).hex()
    bundle_id = put(bundle)
    (path.parent / "candidates").mkdir(mode=0o700)
    database = path.parent / "live.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE records (value TEXT)")
        db.execute("INSERT INTO records VALUES ('private')")
    data["database_path"] = str(database)
    path.write_text(json.dumps(data))
    record = prepare_candidate(path, load_config(path), bundle_id, mutable_stores=("sqlite",))
    @contextmanager
    def fake_seal(config_path, candidate_id):
        fd = os.open(config_path.parent / "candidates" / candidate_id / "state.sqlite3", os.O_RDONLY)
        try:
            yield fd, record
        finally:
            os.close(fd)
    monkeypatch.setattr(launcher, "sealed_candidate_snapshot", fake_seal)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: UID, raising=False)
    return path, record, image


def fake_command(calls, image, run_result=0):
    def call(args, *, input_bytes=None, timeout=10):
        calls.append((args, input_bytes, timeout))
        if args[0] == "info":
            return subprocess.CompletedProcess(args, 0, json.dumps({"host": {"security": {"rootless": True}, "cgroupVersion": "v2"}}).encode())
        if args[0] == "image":
            return subprocess.CompletedProcess(args, 0, image.encode())
        if args[0] == "container":
            if args[1] == "exists":
                return subprocess.CompletedProcess(args, 1, b"")
            creation = next(call[0] for call in calls if call[0][0] == "create")
            candidate_id = next(arg.split("=", 2)[-1] for arg in creation if arg.startswith("--label=lynewright.candidate="))
            value = [{"Id": "c" * 64, "Image": image, "Config": {"User": "10001:10001", "Entrypoint": ["python"],
                       "Cmd": ["-I", "-c", launcher.PROBE, ""],
                       "Labels": {"lynewright.candidate": candidate_id,
                       "lynewright.installation": "test"}}, "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True,
                       "Privileged": False, "CapAdd": [], "CapDrop": ["ALL"],
                       "SecurityOpt": ["no-new-privileges"], "PortBindings": {}, "Memory": 536870912,
                       "PidsLimit": 128, "NanoCpus": 1000000000,
                       "Tmpfs": {"/data": "rw,nosuid,nodev,noexec,size=134217728,mode=1777",
                                 "/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777"}}, "Mounts": []}]
            value[0]["Config"]["Cmd"][-1] = creation[-1]
            return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())
        if args[0] == "create":
            return subprocess.CompletedProcess(args, 0, ("c" * 64).encode())
        return subprocess.CompletedProcess(args, run_result)
    return call


def test_private_run_uses_fixed_bounded_offline_container(candidate, monkeypatch):
    path, record, image = candidate
    calls = []
    monkeypatch.setattr(launcher, "_command", fake_command(calls, image))
    result = launcher.run_candidate(path, record["candidate_id"])
    assert result["status"] == "verified_health" and result["image_id"] == image
    assert launcher.read_candidate_run(path, record["candidate_id"])["status"] == "verified_health"
    assert launcher.read_candidate_run(path, record["candidate_id"])["container_id"] == "c" * 64
    args, _, _ = next(call for call in calls if call[0][0] == "create")
    _, snapshot, timeout = next(call for call in calls if call[0][0] == "start")
    assert timeout == 60 and hashlib.sha256(snapshot).hexdigest() == record["snapshot_sha256"]
    for flag in ("--pull=never", "--network=none", "--read-only", "--image-volume=ignore", "--cap-drop=ALL", "--security-opt=no-new-privileges"):
        assert flag in args
    assert not any("--volume" in arg or "--publish" in arg or str(path.parent) in arg for arg in args)
    assert args[-5:] == [image, "-I", "-c", launcher.PROBE, record["snapshot_sha256"]]
    assert "-m','uvicorn','app.main:app'" in launcher.PROBE
    with pytest.raises(ValueError, match="reserved"):
        launcher.run_candidate(path, record["candidate_id"])


def test_rootless_and_image_identity_are_required(candidate, monkeypatch):
    path, record, image = candidate
    def rootful(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, b'{"host":{"security":{"rootless":false},"cgroupVersion":"v2"}}')
    monkeypatch.setattr(launcher, "_command", rootful)
    with pytest.raises(ValueError, match="Rootless"):
        launcher.run_candidate(path, record["candidate_id"])
    calls = []
    monkeypatch.setattr(launcher, "_command", fake_command(calls, "sha256:" + "b" * 64))
    with pytest.raises(ValueError, match="image"):
        launcher.run_candidate(path, record["candidate_id"])
    assert all(call[0][0] != "create" for call in calls)


def test_failed_and_interrupted_runs_remain_reserved(candidate, monkeypatch):
    path, record, image = candidate
    calls = []
    monkeypatch.setattr(launcher, "_command", fake_command(calls, image, run_result=4))
    assert launcher.run_candidate(path, record["candidate_id"])["status"] == "failed"
    with pytest.raises(ValueError, match="reserved"):
        launcher.run_candidate(path, record["candidate_id"])
    assert launcher.read_candidate_run(path, record["candidate_id"])["status"] == "failed"
    assert sum(args[0] == "create" for args, _, _ in calls) == 1


def test_duplicate_concurrent_run_is_fenced(candidate, monkeypatch):
    path, record, image = candidate
    calls = []
    monkeypatch.setattr(launcher, "_command", fake_command(calls, image))
    barrier = threading.Barrier(2)
    def execute():
        barrier.wait()
        try:
            return launcher.run_candidate(path, record["candidate_id"])["status"]
        except ValueError:
            return "blocked"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: execute(), range(2))) == ["blocked", "verified_health"]
    assert sum(args[0] == "create" for args, _, _ in calls) == 1


def test_foreign_or_unsafe_inspection_never_starts_or_deletes(candidate, monkeypatch):
    path, record, image = candidate
    calls = []
    normal = fake_command(calls, image)
    def unsafe(args, **kwargs):
        result = normal(args, **kwargs)
        if args[0] == "container":
            data = json.loads(result.stdout)
            data[0]["Mounts"] = [{"Source": "/live/data"}]
            result.stdout = json.dumps(data).encode()
        return result
    monkeypatch.setattr(launcher, "_command", unsafe)
    with pytest.raises(ValueError, match="isolation"):
        launcher.run_candidate(path, record["candidate_id"])
    assert not any(args[0] in {"start", "rm"} for args, _, _ in calls)
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as db:
        assert db.execute("SELECT status FROM candidate_runs").fetchone()[0] == "uncertain"
    assert launcher.read_candidate_run(path, record["candidate_id"])["status"] == "uncertain"


def test_timeout_preserves_uncertain_fence(candidate, monkeypatch):
    path, record, image = candidate
    calls = []
    normal = fake_command(calls, image)
    def timeout(args, **kwargs):
        if args[0] == "start":
            raise subprocess.TimeoutExpired(args, 60)
        return normal(args, **kwargs)
    monkeypatch.setattr(launcher, "_command", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        launcher.run_candidate(path, record["candidate_id"])
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as db:
        assert db.execute("SELECT status FROM candidate_runs").fetchone()[0] == "uncertain"
    with pytest.raises(ValueError, match="reserved"):
        launcher.run_candidate(path, record["candidate_id"])


def test_artifact_tampering_refuses_before_podman(candidate, monkeypatch):
    path, record, _ = candidate
    (path.parent / "candidates" / record["candidate_id"] / "artifact.bin").write_bytes(b"tampered")
    calls = []
    monkeypatch.setattr(launcher, "_command", lambda *a, **kw: calls.append(a))
    with pytest.raises(ValueError, match="artifact changed"):
        launcher.run_candidate(path, record["candidate_id"])
    assert calls == []


def test_opaque_v1_artifact_is_not_executable(candidate, monkeypatch):
    path, record, _ = candidate
    opaque = b"opaque old artifact"
    (path.parent / "candidates" / record["candidate_id"] / "artifact.bin").write_bytes(opaque)
    record["artifact_digest"] = "sha256:" + hashlib.sha256(opaque).hexdigest()
    calls = []
    monkeypatch.setattr(launcher, "_command", lambda *a, **kw: calls.append(a))
    with pytest.raises(ValueError, match="Unsupported executable"):
        launcher.run_candidate(path, record["candidate_id"])
    assert calls == []


@pytest.mark.parametrize("owned", [True, False])
def test_cleanup_requires_exact_owned_container(candidate, monkeypatch, owned):
    path, record, image = candidate
    calls = []
    normal = fake_command(calls, image)
    inspected = 0
    def command(args, **kwargs):
        nonlocal inspected
        if args[:2] == ["container", "exists"]:
            calls.append((args, None, 10))
            return subprocess.CompletedProcess(args, 0, b"")
        result = normal(args, **kwargs)
        if args[:2] == ["container", "inspect"]:
            inspected += 1
            if inspected == 2 and not owned:
                value = json.loads(result.stdout)
                value[0]["Config"]["Labels"]["lynewright.installation"] = "foreign"
                result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(launcher, "_command", command)
    if owned:
        assert launcher.run_candidate(path, record["candidate_id"])["status"] == "verified_health"
        assert any(args[:2] == ["rm", "--force"] for args, _, _ in calls)
    else:
        with pytest.raises(ValueError, match="cleanup ownership"):
            launcher.run_candidate(path, record["candidate_id"])
        assert not any(args[0] == "rm" for args, _, _ in calls)
        assert launcher.read_candidate_run(path, record["candidate_id"])["status"] == "uncertain"


def test_podman_environment_does_not_inherit_remote_connection(monkeypatch):
    monkeypatch.setenv("CONTAINER_HOST", "ssh://untrusted")
    monkeypatch.setattr(os, "getuid", lambda: UID, raising=False)
    captured = {}
    def run(argv, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, b"")
    monkeypatch.setattr(subprocess, "run", run)
    launcher._command(["info", "--format=json"])
    assert "CONTAINER_HOST" not in captured["env"]
    assert captured["env"]["XDG_RUNTIME_DIR"] == f"/run/user/{UID}"


@pytest.mark.parametrize("setting", ["Memory", "PidsLimit", "NanoCpus", "Tmpfs"])
def test_effective_resource_limits_must_match(candidate, monkeypatch, setting):
    path, record, image = candidate
    calls = []
    normal = fake_command(calls, image)
    def wrong(args, **kwargs):
        result = normal(args, **kwargs)
        if args[:2] == ["container", "inspect"]:
            data = json.loads(result.stdout)
            data[0]["HostConfig"][setting] = {} if setting == "Tmpfs" else 0
            result.stdout = json.dumps(data).encode()
        return result
    monkeypatch.setattr(launcher, "_command", wrong)
    with pytest.raises(ValueError, match="isolation"):
        launcher.run_candidate(path, record["candidate_id"])
    assert not any(args[0] in {"start", "rm"} for args, _, _ in calls)


def test_name_reassignment_never_targets_foreign_container(candidate, monkeypatch):
    path, record, image = candidate
    calls = []
    normal = fake_command(calls, image)
    def changed_name(args, **kwargs):
        if args[0] in {"start", "rm"} or args[:2] in (["container", "inspect"], ["container", "exists"]):
            assert args[-1] == "c" * 64
        return normal(args, **kwargs)
    monkeypatch.setattr(launcher, "_command", changed_name)
    assert launcher.run_candidate(path, record["candidate_id"])["status"] == "verified_health"
    assert launcher.read_candidate_run(path, record["candidate_id"])["container_id"] == "c" * 64
