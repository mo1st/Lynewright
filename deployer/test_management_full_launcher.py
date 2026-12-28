import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import management_candidate_launcher as launcher
from deployer import management_full_payload
from deployer import management_generation_snapshot as snapshot_module
from deployer.management_journal import canonical
from deployer.test_management_full_payload import full_snapshot, installed
from deployer.test_management_release_verification import release

UID = os.getuid() if hasattr(os, 'getuid') else 1000  # real owner on POSIX, so ancestry checks see actual files


@pytest.fixture
def full_run(full_snapshot, release, monkeypatch):
    path, data, containers, snapshot, save = full_snapshot
    signer, builder, manifest, provenance, _ = release
    image = "sha256:" + "b" * 64
    artifact = canonical({"protocol": "lynewright.candidate-oci.v1", "image_id": image})
    digest = "sha256:" + hashlib.sha256(artifact).hexdigest()
    manifest["artifact_digest"] = digest
    provenance["artifact_digest"] = digest
    manifest["provenance_digest"] = "sha256:" + hashlib.sha256(canonical(provenance)).hexdigest()
    bundle = {"manifest": manifest, "provenance": provenance,
              "manifest_signature": signer.sign(canonical(manifest)).hex(),
              "provenance_signature": builder.sign(canonical(provenance)).hex(),
              "artifact_base64": base64.b64encode(artifact).decode()}
    raw = json.dumps(bundle, sort_keys=True).encode()
    bundle_id = hashlib.sha256(raw).hexdigest()
    for name in ("release-inbox", "release-staging", "candidates"):
        (path.parent / name).mkdir(mode=0o700)
    inbox = path.parent / "release-inbox" / (bundle_id + ".json")
    inbox.write_bytes(raw); inbox.chmod(0o600)
    data["release_public_key"] = signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    data["builder_public_key"] = builder.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    save()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: UID, raising=False)
    monkeypatch.setattr(snapshot_module, "_mounted_below", lambda _: None)
    monkeypatch.setattr(launcher, "_trusted_full_probe_sha", lambda: "d" * 64)
    monkeypatch.setattr(management_full_payload, "require_host_memory_capacity", lambda: 256 * 1024 * 1024)
    calls = []
    def command(args, **kwargs):
        calls.append(args)
        if args[0] == "info":
            value = {"host": {"security": {"rootless": True}, "cgroupVersion": "v2"}}
        elif args[0] == "image":
            value = [{"Id": image, "Config": {"Labels": {"org.opencontainers.image.version": "v2"}}}]
        elif args[0] == "create":
            return subprocess.CompletedProcess(args, 0, ("c" * 64).encode())
        elif args[:2] == ["container", "exists"]:
            return subprocess.CompletedProcess(args, 1, b"")
        elif args[:2] == ["container", "inspect"]:
            create = next(item for item in calls if item[0] == "create")
            run_id = next(item.split("=", 2)[-1] for item in create if item.startswith("--label=lynewright.candidate="))
            value = [{"Id": "c" * 64, "Image": image, "Config": {"User": "10001:10001", "Entrypoint": ["python"],
                     "Cmd": create[-4:], "Labels": {"lynewright.candidate": run_id, "lynewright.installation": "test"}},
                     "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False, "CapAdd": [],
                     "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"], "PortBindings": {}, "Memory": 1073741824,
                     "PidsLimit": 256, "NanoCpus": 2000000000, "Tmpfs": {
                         "/data": "rw,nosuid,nodev,noexec,size=268435456,mode=1777",
                         "/packages": "rw,nosuid,nodev,noexec,size=134217728,mode=1777",
                         "/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777"}}, "Mounts": []}]
        else:
            pytest.fail("unexpected Podman command")
        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())
    def probe(args, payload, *, timeout):
        calls.append(args)
        body = json.loads(payload)
        value = {"protocol": "lynewright.full-state-result.v1", "version": "v2", "api_module_sha256": "a" * 64,
                 "mcp_module_sha256": "b" * 64, "probe_sha256": "d" * 64, "api_ready": True,
                 "mcp_initialized": True, "mcp_protocol": "2025-06-18", "mcp_server_name": "Lynewright",
                 "schema_unchanged": True, "schema_before_sha256": "e" * 64, "schema_after_sha256": "e" * 64,
                 "database_identity_verified": True, "api_database_identity_sha256": "f" * 64,
                 "mcp_database_identity_sha256": "f" * 64,
                 "snapshot_payload_sha256": hashlib.sha256(payload).hexdigest(),
                 "snapshot_manifest_sha256": body["snapshot_manifest_sha256"]}
        return subprocess.CompletedProcess(args, 0, canonical(value))
    monkeypatch.setattr(launcher, "_command", command)
    monkeypatch.setattr(launcher, "_bounded_probe", probe)
    return path, snapshot, bundle_id, image, calls


def test_full_launcher_uses_only_snapshot_and_private_profile(full_run):
    path, snapshot, bundle_id, image, calls = full_run
    result = launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
    assert result["status"] == "private_validated" and result["cutover_authorized"] is False
    assert result["image_id"] == image and result["probe"]["mcp_initialized"] is True
    assert launcher.read_full_candidate(path, result["run_id"])["status"] == "private_validated"
    create = next(args for args in calls if args[0] == "create")
    assert "--network=none" in create and "--read-only" in create and "--memory=1073741824" in create
    assert "--tmpfs=/packages:rw,nosuid,nodev,noexec,size=134217728,mode=1777" in create
    assert not any("--volume" in value or "--publish" in value or str(path.parent) in value for value in create)
    assert next(args for args in calls if args[0] == "start")[-1] == "c" * 64
    with pytest.raises(ValueError, match="reserved"):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")


def test_full_launcher_rejects_forged_probe_result(full_run, monkeypatch):
    path, snapshot, bundle_id, _, _ = full_run
    monkeypatch.setattr(launcher, "_bounded_probe", lambda args, data, **kw: subprocess.CompletedProcess(args, 0, b'{"status":"ok"}'))
    with pytest.raises(ValueError, match="result"):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
    import sqlite3
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as db:
        assert db.execute("SELECT status FROM full_candidate_runs").fetchone()[0] == "uncertain"


def test_full_launcher_rejects_wrong_version_label(full_run, monkeypatch):
    path, snapshot, bundle_id, _, calls = full_run
    original = launcher._command
    def wrong(args, **kwargs):
        result = original(args, **kwargs)
        if args[0] == "image":
            value = json.loads(result.stdout)
            value[0]["Config"]["Labels"]["org.opencontainers.image.version"] = "wrong"
            result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(launcher, "_command", wrong)
    with pytest.raises(ValueError, match="image unavailable"):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
    assert not any(args[0] == "create" for args in calls)


def test_full_launcher_rejects_effective_limit_change(full_run, monkeypatch):
    path, snapshot, bundle_id, _, calls = full_run
    original = launcher._command
    def wrong(args, **kwargs):
        result = original(args, **kwargs)
        if args[:2] == ["container", "inspect"]:
            value = json.loads(result.stdout)
            value[0]["HostConfig"]["Memory"] = 0
            result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(launcher, "_command", wrong)
    with pytest.raises(ValueError, match="isolation"):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
    assert not any(args[0] == "start" for args in calls)


def test_full_launcher_concurrent_run_is_fenced(full_run):
    import concurrent.futures
    import threading
    path, snapshot, bundle_id, _, calls = full_run
    barrier = threading.Barrier(2)
    def execute():
        barrier.wait()
        try:
            return launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")["status"]
        except ValueError:
            return "blocked"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: execute(), range(2))) == ["blocked", "private_validated"]
    assert sum(args[0] == "create" for args in calls) == 1


def test_snapshot_change_after_create_refuses_start(full_run, monkeypatch):
    path, snapshot, bundle_id, _, calls = full_run
    original = launcher._command
    def changed(args, **kwargs):
        result = original(args, **kwargs)
        if args[0] == "create":
            (path.parent / "generation-snapshots" / snapshot["id"] / "lynewright-state" / "media" / "photo.dat").write_bytes(b"changed")
        return result
    monkeypatch.setattr(launcher, "_command", changed)
    with pytest.raises(ValueError):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
    assert not any(args[0] in {"start", "rm"} for args in calls)
    import sqlite3
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as db:
        run_id, status = db.execute("SELECT id,status FROM full_candidate_runs").fetchone()
    readback = launcher.read_full_candidate(path, run_id)
    assert status == "uncertain" and readback["binding"]["snapshot_id"] == snapshot["id"]


def test_probe_health_failure_is_durable_without_output(full_run, monkeypatch):
    path, snapshot, bundle_id, _, _ = full_run
    monkeypatch.setattr(launcher, "_bounded_probe", lambda args, data, **kw: subprocess.CompletedProcess(args, 4, b"private secret"))
    result = launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
    assert result["status"] == "failed" and "private secret" not in repr(result)
    assert launcher.read_full_candidate(path, result["run_id"])["status"] == "failed"


def test_probe_schema_change_is_refused(full_run, monkeypatch):
    path, snapshot, bundle_id, _, _ = full_run
    original = launcher._bounded_probe
    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        data = json.loads(result.stdout)
        data["schema_after_sha256"] = "f" * 64
        result.stdout = canonical(data)
        return result
    monkeypatch.setattr(launcher, "_bounded_probe", changed)
    with pytest.raises(ValueError, match="result"):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")


def test_probe_different_database_identity_is_refused(full_run, monkeypatch):
    path, snapshot, bundle_id, _, _ = full_run
    original = launcher._bounded_probe
    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        data = json.loads(result.stdout)
        data["mcp_database_identity_sha256"] = "a" * 64
        result.stdout = canonical(data)
        return result
    monkeypatch.setattr(launcher, "_bounded_probe", changed)
    with pytest.raises(ValueError, match="result"):
        launcher.run_full_candidate(path, snapshot["id"], bundle_id, "operator")
