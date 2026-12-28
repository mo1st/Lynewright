"""Run a sealed candidate snapshot in a bounded, offline rootless container.

Trusted local invocation only. This is not a release activation or MCP tool.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading

from deployer.management_candidate import MAX_SNAPSHOT, _private_directory
from deployer.management_candidate_seal import sealed_candidate_snapshot
from deployer.management_config import owned_file
from deployer.container_runtime import podman_path
from deployer.managed_container_policy import all_capabilities_dropped, entrypoint_matches, tmpfs_matches
from deployer.management_candidate import verify_candidate
from deployer.management_journal import canonical
from deployer.management_full_profile import FULL_POLICY, serialized_payload


PODMAN = podman_path()
# Fixed code runs entirely inside the isolated image and emits no application logs.
PROBE = '''import hashlib,os,subprocess,sys,time,urllib.request
data=sys.stdin.buffer.read(67108865)
if not data or len(data)>67108864 or hashlib.sha256(data).hexdigest()!=sys.argv[1]: sys.exit(2)
os.makedirs('/data',exist_ok=True)
with open('/data/lynewright.sqlite3','xb') as f: f.write(data)
p=subprocess.Popen([sys.executable,'-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8000'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
try:
 for _ in range(30):
  if p.poll() is not None: sys.exit(3)
  try:
   with urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=1) as r:
    if r.status==200 and r.read(1025)==b'{"status":"ok"}': sys.exit(0)
  except Exception: pass
  time.sleep(1)
 sys.exit(4)
finally:
 p.terminate()
 try: p.wait(timeout=3)
 except subprocess.TimeoutExpired: p.kill(); p.wait()
'''
_LOADED_LAUNCHER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
POLICY = {"protocol": "lynewright.candidate-run-policy.v1", "entrypoint": "python -I fixed API probe",
          "network": "none", "root": "read-only", "host_mounts": "none", "image_volumes": "ignore",
          "pull": "never", "public_ports": "none", "logs": "none",
          "user": "10001:10001", "caps": "drop-all", "no_new_privileges": True,
          "memory_bytes": 536870912, "cpu_millis": 1000, "pids": 128,
          "data_tmpfs_bytes": 134217728, "tmp_tmpfs_bytes": 16777216,
          "tmpfs_options": ["rw", "nosuid", "nodev", "noexec", "mode=1777"],
          "environment": {"LYNEWRIGHT_ENV": "development", "LYNEWRIGHT_DB_PATH": "/data/lynewright.sqlite3",
                          "LYNEWRIGHT_PACKAGES_DIR": "/data/packages", "LYNEWRIGHT_MANAGED_MEDIA_DIR": "/data/media",
                          "LYNEWRIGHT_RUNTIME_WORKER_ENABLED": "0", "LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED": "0",
                          "LYNEWRIGHT_TELEGRAM_ENABLED": "0", "LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS": "1"},
          "timeout_seconds": 60, "cleanup": "remove exact owned container id",
          "probe_sha256": hashlib.sha256(PROBE.encode()).hexdigest()}


def candidate_binding(config_path: Path, candidate_id: str) -> dict:
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _LOADED_LAUNCHER_SHA256:
        raise ValueError("Candidate launcher changed; restart required")
    evidence = verify_candidate(config_path, candidate_id)
    artifact = owned_file(config_path.parent / "candidates" / candidate_id / "artifact.bin", private=True, limit=1024 * 1024)
    if "sha256:" + hashlib.sha256(artifact).hexdigest() != evidence["artifact_digest"]:
        raise ValueError("Candidate artifact changed")
    try:
        descriptor = json.loads(artifact)
        if (not isinstance(descriptor, dict) or set(descriptor) != {"protocol", "image_id"}
                or descriptor["protocol"] != "lynewright.candidate-oci.v1"
                or not isinstance(descriptor["image_id"], str)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", descriptor["image_id"])
                or canonical(descriptor) != artifact):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise ValueError("Unsupported executable candidate artifact") from None
    return {"candidate_id": candidate_id, "bundle_id": evidence["bundle_id"], "image_id": descriptor["image_id"],
            "artifact_digest": evidence["artifact_digest"], "snapshot_sha256": evidence["snapshot_sha256"],
            "launch_sha256": evidence["launch_sha256"], "launcher_sha256": _LOADED_LAUNCHER_SHA256}


def _command(args: list[str], *, input_bytes: bytes | None = None, timeout: int = 10) -> subprocess.CompletedProcess:
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "XDG_RUNTIME_DIR": "/run/user/" + str(os.getuid())}
    return subprocess.run([PODMAN, *args], input=input_bytes, stdout=subprocess.PIPE if input_bytes is None else subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=timeout, check=False, env=environment)


def _bounded_probe(args: list[str], input_bytes: bytes, *, timeout: int = 90) -> subprocess.CompletedProcess:
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "XDG_RUNTIME_DIR": "/run/user/" + str(os.getuid())}
    proc = subprocess.Popen([PODMAN, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, bufsize=0)
    chunks, errors = [], []
    def read_output():
        total = 0
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    return
                total += len(chunk)
                if total > 8192:
                    errors.append("output limit")
                    proc.kill()
                    return
                chunks.append(chunk)
        except (OSError, ValueError):
            errors.append("output unavailable")
    def write_input():
        try:
            remaining = memoryview(input_bytes)
            while remaining:
                count = os.write(proc.stdin.fileno(), remaining[:65536])
                if count <= 0:
                    raise OSError("short write")
                remaining = remaining[count:]
            proc.stdin.close()
        except (OSError, ValueError):
            errors.append("input unavailable")
    reader = threading.Thread(target=read_output, daemon=True)
    writer = threading.Thread(target=write_input, daemon=True)
    reader.start(); writer.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        reader.join(timeout=1); writer.join(timeout=1)
        if proc.stdout and not reader.is_alive():
            proc.stdout.close()
        if proc.stdin and not proc.stdin.closed and not writer.is_alive():
            proc.stdin.close()
    if errors or reader.is_alive() or writer.is_alive():
        raise ValueError("Private probe transport unverified")
    return subprocess.CompletedProcess(args, code, b"".join(chunks))


def _inspect_isolated(name, container_id, image, installation, command, *, memory, cpus, pids, tmpfs):
    inspection = _command(["container", "inspect", "--format=json", container_id])
    try:
        observed = json.loads(inspection.stdout)[0]
        host = observed["HostConfig"]
        container = observed["Config"]
        labels = container["Labels"]
        actual_tmpfs = host.get("Tmpfs") or {}
        expected_tmpfs = {path: "rw,nosuid,nodev,noexec,mode=1777,size=" + str(size)
                          for path, size in tmpfs.items()}
        cpu_ok = host.get("NanoCpus") == cpus * 1000000000 or (host.get("CpuPeriod") == 100000 and host.get("CpuQuota") == cpus * 100000)
        if (inspection.returncode or observed.get("Id") != container_id
                or str(observed["Image"]).removeprefix("sha256:") != image.removeprefix("sha256:")
                or labels.get("lynewright.candidate") != name or labels.get("lynewright.installation") != installation
                or host.get("NetworkMode") != "none" or host.get("ReadonlyRootfs") is not True
                or host.get("Privileged") is not False
                or not all_capabilities_dropped(observed, lambda: json.loads(_command(["info", "--format=json"]).stdout))
                or not any("no-new-privileges" in item for item in (host.get("SecurityOpt") or []))
                or host.get("PortBindings") not in (None, {}) or host.get("Memory") != memory
                or host.get("PidsLimit") != pids or not cpu_ok or not tmpfs_matches(actual_tmpfs, expected_tmpfs)
                or observed.get("Mounts") != [] or container.get("User") != "10001:10001"
                or not entrypoint_matches(container.get("Entrypoint"), ["python"]) or container.get("Cmd") != command):
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError):
        raise ValueError("Candidate container isolation unverified") from None


def _cleanup_owned(name, container_id, image, installation):
    remaining = _command(["container", "exists", container_id])
    if remaining.returncode == 0:
        checked = _command(["container", "inspect", "--format=json", container_id])
        try:
            actual = json.loads(checked.stdout)[0]
            labels = actual["Config"]["Labels"]
            if (checked.returncode or actual.get("Id") != container_id or labels.get("lynewright.candidate") != name
                    or labels.get("lynewright.installation") != installation
                    or str(actual["Image"]).removeprefix("sha256:") != image.removeprefix("sha256:")):
                raise ValueError
        except (ValueError, TypeError, KeyError, IndexError):
            raise ValueError("Candidate cleanup ownership unverified") from None
        if _command(["rm", "--force", container_id]).returncode:
            raise ValueError("Candidate cleanup unverified")
    elif remaining.returncode != 1:
        raise ValueError("Candidate cleanup unverified")


def read_candidate_run(config_path: Path, candidate_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", candidate_id):
        raise ValueError("Invalid candidate identity")
    root = config_path.parent / "candidates"
    _private_directory(root)
    journal_path = root / "reservations.sqlite3"
    owned_file(journal_path, private=True, limit=1024 * 1024)
    with sqlite3.connect(journal_path.as_uri() + "?mode=ro", uri=True) as journal:
        row = journal.execute("SELECT status,image_id,snapshot_sha256,artifact_digest,launch_sha256,container_id FROM candidate_runs WHERE candidate_id=?", (candidate_id,)).fetchone()
    if row is None:
        raise ValueError("Candidate run unavailable")
    return {"candidate_id": candidate_id, "status": "uncertain" if row[0] == "executing" else row[0],
            "image_id": row[1], "snapshot_sha256": row[2], "artifact_digest": row[3], "launch_sha256": row[4], "container_id": row[5]}


def run_candidate(config_path: Path, candidate_id: str, *, expected: dict | None = None, before_create=None) -> dict:
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("Candidate execution requires non-root Linux")
    with sealed_candidate_snapshot(config_path, candidate_id) as (fd, evidence):
        if expected is not None and (evidence["snapshot_sha256"] != expected["snapshot_sha256"]
                or evidence["artifact_digest"] != expected["artifact_digest"]
                or evidence["launch_sha256"] != expected["launch_sha256"]
                or evidence["bundle_id"] != expected["bundle_id"]):
            raise ValueError("Candidate binding changed")
        root = config_path.parent / "candidates"
        _private_directory(root)
        artifact = owned_file(root / candidate_id / "artifact.bin", private=True, limit=1024 * 1024)
        if "sha256:" + hashlib.sha256(artifact).hexdigest() != evidence["artifact_digest"]:
            raise ValueError("Candidate artifact changed")
        try:
            descriptor = json.loads(artifact)
            if (not isinstance(descriptor, dict) or set(descriptor) != {"protocol", "image_id"}
                    or descriptor["protocol"] != "lynewright.candidate-oci.v1"
                    or not isinstance(descriptor["image_id"], str)
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", descriptor["image_id"])):
                raise ValueError
            from deployer.management_journal import canonical
            if canonical(descriptor) != artifact:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise ValueError("Unsupported executable candidate artifact") from None
        image = descriptor["image_id"]
        if expected is not None and (image != expected["image_id"] or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != expected["launcher_sha256"]):
            raise ValueError("Candidate binding changed")
        info = _command(["info", "--format=json"])
        try:
            facts = json.loads(info.stdout)
            if info.returncode or facts["host"]["security"]["rootless"] is not True or facts["host"]["cgroupVersion"] != "v2":
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise ValueError("Rootless Podman with cgroup v2 required") from None
        inspected = _command(["image", "inspect", "--format={{.Id}}", image])
        if inspected.returncode or inspected.stdout.decode("ascii", "replace").strip() != image:
            raise ValueError("Pinned candidate image unavailable")
        data = bytearray()
        while len(data) <= MAX_SNAPSHOT:
            chunk = os.read(fd, min(1024 * 1024, MAX_SNAPSHOT + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if not data or len(data) > MAX_SNAPSHOT or hashlib.sha256(data).hexdigest() != evidence["snapshot_sha256"]:
            raise ValueError("Sealed snapshot changed")
        journal_path = root / "reservations.sqlite3"
        owned_file(journal_path, private=True, limit=1024 * 1024)
        with sqlite3.connect(journal_path, timeout=5, isolation_level=None) as journal:
            journal.execute("CREATE TABLE IF NOT EXISTS candidate_runs (candidate_id TEXT PRIMARY KEY, status TEXT NOT NULL, image_id TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL, artifact_digest TEXT NOT NULL, launch_sha256 TEXT NOT NULL, container_id TEXT)")
            journal.execute("BEGIN IMMEDIATE")
            try:
                journal.execute("INSERT INTO candidate_runs VALUES(?,'executing',?,?,?,?,NULL)", (candidate_id, image, evidence["snapshot_sha256"], evidence["artifact_digest"], evidence["launch_sha256"]))
            except sqlite3.IntegrityError:
                raise ValueError("Candidate run already reserved") from None
            journal.commit()
            name = "lynewright-candidate-" + candidate_id
            args = ["create", "--rm", "--interactive", "--name=" + name, "--pull=never", "--network=none", "--read-only",
                    "--image-volume=ignore", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=10001:10001",
                    "--memory=536870912", "--cpus=1", "--pids-limit=128", "--log-driver=none",
                    "--tmpfs=/data:rw,nosuid,nodev,noexec,size=134217728,mode=1777", "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16777216,mode=1777",
                    "--label=lynewright.candidate=" + candidate_id, "--label=lynewright.installation=" + evidence["installation_id"],
                    "--env=LYNEWRIGHT_ENV=development", "--env=LYNEWRIGHT_DB_PATH=/data/lynewright.sqlite3",
                    "--env=LYNEWRIGHT_PACKAGES_DIR=/data/packages", "--env=LYNEWRIGHT_MANAGED_MEDIA_DIR=/data/media",
                    "--env=LYNEWRIGHT_RUNTIME_WORKER_ENABLED=0", "--env=LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED=0",
                    "--env=LYNEWRIGHT_TELEGRAM_ENABLED=0", "--env=LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS=1",
                    "--entrypoint=python", image, "-I", "-c", PROBE, evidence["snapshot_sha256"]]
            try:
                if before_create is not None:
                    before_create()
                created = _command(args)
                if created.returncode:
                    raise ValueError("Candidate container creation unverified")
                container_id = created.stdout.decode("ascii", "strict").strip()
                if not re.fullmatch(r"[a-f0-9]{64}", container_id):
                    raise ValueError("Candidate container identity unverified")
                journal.execute("UPDATE candidate_runs SET container_id=? WHERE candidate_id=? AND status='executing'", (container_id, candidate_id))
                _inspect_isolated(candidate_id, container_id, image, evidence["installation_id"],
                                  ["-I", "-c", PROBE, evidence["snapshot_sha256"]],
                                  memory=536870912, cpus=1, pids=128, tmpfs={"/data": 134217728, "/tmp": 16777216})
                if before_create is not None:
                    before_create()
                result = _command(["start", "--attach", "--interactive", container_id], input_bytes=bytes(data), timeout=60)
                _cleanup_owned(candidate_id, container_id, image, evidence["installation_id"])
                status = "verified_health" if result.returncode == 0 else "failed"
                journal.execute("UPDATE candidate_runs SET status=? WHERE candidate_id=? AND status='executing'", (status, candidate_id))
            except BaseException:
                journal.execute("UPDATE candidate_runs SET status='uncertain' WHERE candidate_id=? AND status='executing'", (candidate_id,))
                raise
        return {"candidate_id": candidate_id, "status": status, "image_id": image,
                "snapshot_sha256": evidence["snapshot_sha256"], "artifact_digest": evidence["artifact_digest"],
                "launch_sha256": evidence["launch_sha256"], "container_name": name, "container_id": container_id}


def _full_result(raw: bytes, *, version: str, payload_sha: str, manifest_sha: str, probe_sha: str) -> dict:
    if len(raw) > FULL_POLICY["output_bytes"]:
        raise ValueError("Private validation result unavailable")
    try:
        result = json.loads(raw)
        fields = {"protocol", "version", "api_module_sha256", "mcp_module_sha256", "probe_sha256", "api_ready",
                  "mcp_initialized", "mcp_protocol", "mcp_server_name", "snapshot_payload_sha256", "snapshot_manifest_sha256",
                  "schema_unchanged", "schema_before_sha256", "schema_after_sha256", "database_identity_verified",
                  "api_database_identity_sha256", "mcp_database_identity_sha256"}
        if (not isinstance(result, dict) or set(result) != fields or result["protocol"] != "lynewright.full-state-result.v1"
                or result["version"] != version or result["probe_sha256"] != probe_sha or result["api_ready"] is not True
                or result["mcp_initialized"] is not True or result["mcp_protocol"] != "2025-06-18"
                or result["mcp_server_name"] != "Lynewright" or result["snapshot_payload_sha256"] != payload_sha
                or result["snapshot_manifest_sha256"] != manifest_sha
                or result["schema_unchanged"] is not True or result["schema_before_sha256"] != result["schema_after_sha256"]
                or result["database_identity_verified"] is not True
                or result["api_database_identity_sha256"] != result["mcp_database_identity_sha256"]
                or any(not isinstance(result[k], str) or not re.fullmatch(r"[a-f0-9]{64}", result[k])
                       for k in ("api_module_sha256", "mcp_module_sha256", "probe_sha256", "schema_before_sha256", "schema_after_sha256",
                                 "api_database_identity_sha256", "mcp_database_identity_sha256"))):
            raise ValueError
        return result
    except (ValueError, TypeError, KeyError):
        raise ValueError("Private validation result unverified") from None


def _trusted_full_probe_sha() -> str:
    path = Path(__file__).resolve().parent.parent / "backend" / "private_release_probe.py"
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("Trusted full-state probe unavailable")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def full_candidate_run_id(installation_id: str, snapshot_id: str, bundle_id: str) -> str:
    return hashlib.sha256(canonical({"installation_id": installation_id, "snapshot_id": snapshot_id,
                                     "bundle_id": bundle_id, "policy": FULL_POLICY,
                                     "probe_sha256": _trusted_full_probe_sha()})).hexdigest()[:32]


@serialized_payload
def run_full_candidate(config_path: Path, snapshot_id: str, bundle_id: str, actor: str, *,
                       expected: dict | None = None, operation_id: str | None = None, before_effect=None) -> dict:
    """Run the approved full-state profile without changing production state."""
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("Candidate execution requires non-root Linux")
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _LOADED_LAUNCHER_SHA256:
        raise ValueError("Candidate launcher changed; restart required")
    from deployer.management_config import load_config
    from deployer.management_full_payload import build_full_payload, recheck_full_binding
    from deployer import management_full_payload
    from deployer.management_release_staging import stage_bundle
    config = load_config(config_path)
    staged = stage_bundle(config_path, config, bundle_id)
    raw_bundle = owned_file(config_path.parent / "release-staging" / (bundle_id + ".json"), private=True, limit=2 * 1024 * 1024)
    if hashlib.sha256(raw_bundle).hexdigest() != bundle_id:
        raise ValueError("Staged bundle changed")
    bundle = json.loads(raw_bundle)
    import base64
    artifact = base64.b64decode(bundle["artifact_base64"], validate=True)
    descriptor = json.loads(artifact)
    if (not isinstance(descriptor, dict) or set(descriptor) != {"protocol", "image_id"}
            or descriptor.get("protocol") != "lynewright.candidate-oci.v1"
            or not isinstance(descriptor.get("image_id"), str)
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", descriptor["image_id"])
            or canonical(descriptor) != artifact or "sha256:" + hashlib.sha256(artifact).hexdigest() != staged["artifact_digest"]):
        raise ValueError("Unsupported executable candidate artifact")
    image, version = descriptor["image_id"], bundle["manifest"]["target_version"]
    probe_sha = _trusted_full_probe_sha()
    payload, binding = build_full_payload(config_path, snapshot_id, actor)
    if hashlib.sha256(Path(management_full_payload.__file__).read_bytes()).hexdigest() != management_full_payload._LOADED_PAYLOAD_BUILDER_SHA256:
        raise ValueError("Full-state payload builder changed; restart required")
    info = _command(["info", "--format=json"])
    try:
        facts = json.loads(info.stdout)
        if info.returncode or facts["host"]["security"]["rootless"] is not True or facts["host"]["cgroupVersion"] != "v2":
            raise ValueError
        inspected = _command(["image", "inspect", "--format=json", image])
        image_info = json.loads(inspected.stdout)[0]
        if (inspected.returncode or str(image_info["Id"]).removeprefix("sha256:") != image.removeprefix("sha256:")
                or image_info["Config"]["Labels"]["org.opencontainers.image.version"] != version):
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError):
        raise ValueError("Pinned candidate image unavailable") from None
    run_id = full_candidate_run_id(config.installation_id, snapshot_id, bundle_id)
    policy = {**FULL_POLICY, "artifact_digest": staged["artifact_digest"], "target_version": version,
              "image_id": image, "bundle_id": bundle_id}
    reservation = {**binding, "run_id": run_id, "bundle_id": bundle_id, "image_id": image,
                   "artifact_digest": staged["artifact_digest"], "actor": actor,
                   "target_version": version, "probe_sha256": probe_sha, "launcher_sha256": _LOADED_LAUNCHER_SHA256,
                   "payload_builder_sha256": management_full_payload._LOADED_PAYLOAD_BUILDER_SHA256,
                   "policy_sha256": hashlib.sha256(canonical(policy)).hexdigest(), "full_state_policy": policy,
                   "operation_id": operation_id}
    if expected is not None and any(reservation.get(key) != value for key, value in expected.items()):
        raise ValueError("Full-state candidate binding changed")
    root = config_path.parent / "candidates"
    _private_directory(root)
    journal_path = root / "reservations.sqlite3"
    fd = os.open(journal_path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    owned_file(journal_path, private=True, limit=1024 * 1024)
    with sqlite3.connect(journal_path, timeout=5, isolation_level=None) as journal:
        journal.execute("CREATE TABLE IF NOT EXISTS full_candidate_runs (id TEXT PRIMARY KEY, status TEXT NOT NULL, container_id TEXT, binding BLOB NOT NULL, evidence BLOB)")
        journal.execute("BEGIN IMMEDIATE")
        if journal.execute("SELECT count(*) FROM full_candidate_runs").fetchone()[0] >= 32:
            raise ValueError("Full candidate reservation limit reached")
        try:
            journal.execute("INSERT INTO full_candidate_runs(id,status,binding) VALUES(?,'executing',?)", (run_id, canonical(reservation)))
        except sqlite3.IntegrityError:
            raise ValueError("Full candidate run already reserved") from None
        journal.commit()
        name = "lynewright-full-" + run_id
        command = ["-I", FULL_POLICY["entrypoint"], binding["payload_sha256"], version]
        tmpfs = [f"--tmpfs={path}:rw,nosuid,nodev,noexec,size={size},mode=1777" for path, size in FULL_POLICY["tmpfs"].items()]
        args = ["create", "--rm", "--interactive", "--name=" + name, "--pull=never", "--network=none", "--read-only",
                "--image-volume=ignore", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=" + FULL_POLICY["user"],
                "--memory=" + str(FULL_POLICY["memory_bytes"]), "--cpus=" + str(FULL_POLICY["cpu_millis"] // 1000),
                "--pids-limit=" + str(FULL_POLICY["pids"]), "--log-driver=none", *tmpfs,
                "--label=lynewright.candidate=" + run_id, "--label=lynewright.installation=" + config.installation_id,
                "--entrypoint=python", image, *command]
        try:
            recheck_full_binding(config_path, actor, binding)
            if load_config(config_path) != config or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _LOADED_LAUNCHER_SHA256:
                raise ValueError("Full candidate binding changed")
            if before_effect is not None:
                before_effect()
            created = _command(args)
            container_id = created.stdout.decode("ascii", "strict").strip()
            if created.returncode or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                raise ValueError("Candidate container creation unverified")
            journal.execute("UPDATE full_candidate_runs SET container_id=? WHERE id=? AND status='executing'", (container_id, run_id))
            _inspect_isolated(run_id, container_id, image, config.installation_id, command,
                              memory=FULL_POLICY["memory_bytes"], cpus=FULL_POLICY["cpu_millis"] // 1000,
                              pids=FULL_POLICY["pids"], tmpfs=FULL_POLICY["tmpfs"])
            recheck_full_binding(config_path, actor, binding)
            if (load_config(config_path) != config or _trusted_full_probe_sha() != probe_sha
                    or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _LOADED_LAUNCHER_SHA256):
                raise ValueError("Full candidate binding changed")
            if before_effect is not None:
                before_effect()
            result = _bounded_probe(["start", "--attach", "--interactive", container_id], payload, timeout=90)
            _cleanup_owned(run_id, container_id, image, config.installation_id)
            if result.returncode:
                journal.execute("UPDATE full_candidate_runs SET status='failed' WHERE id=? AND status='executing'", (run_id,))
                return {**reservation, "container_id": container_id, "status": "failed", "cutover_authorized": False}
            probe = _full_result(result.stdout, version=version, payload_sha=binding["payload_sha256"],
                                 manifest_sha=binding["snapshot_manifest_sha256"], probe_sha=probe_sha)
            output = {**reservation, "artifact_digest": staged["artifact_digest"], "container_id": container_id,
                      "probe": probe, "status": "private_validated", "cutover_authorized": False}
            journal.execute("UPDATE full_candidate_runs SET status='private_validated',evidence=? WHERE id=? AND status='executing'", (canonical(output), run_id))
            return output
        except BaseException:
            journal.execute("UPDATE full_candidate_runs SET status='uncertain' WHERE id=? AND status='executing'", (run_id,))
            raise


def read_full_candidate(config_path: Path, run_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("Invalid run identity")
    root = config_path.parent / "candidates"
    _private_directory(root)
    path = root / "reservations.sqlite3"
    owned_file(path, private=True, limit=1024 * 1024)
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as journal:
        row = journal.execute("SELECT status,container_id,binding,evidence FROM full_candidate_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise ValueError("Full candidate run unavailable")
    return {"run_id": run_id, "status": "uncertain" if row[0] == "executing" else row[0],
            "container_id": row[1], "binding": json.loads(row[2]), "evidence": json.loads(row[3]) if row[3] else None}
