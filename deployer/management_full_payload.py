"""Build a verified full-state input for the fixed private core probe."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
import time
from contextlib import contextmanager

from deployer.management_config import load_config, owned_file
from deployer.management_generation import GenerationHost, GenerationManager, _json, runtime_digest
from deployer.management_generation_snapshot import POLICY, SnapshotManager, _read_file, _storage_protocol, snapshot_contract, verify_artifact
from deployer.management_journal import canonical
from deployer.management_full_profile import (
    FULL_STATE_HOST_MEMORY_RESERVE_BYTES, MAX_FULL_STATE_DATA_BYTES, MAX_FULL_STATE_PAYLOAD_BYTES,
)
_LOADED_PAYLOAD_BUILDER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_admission = threading.local()
_LOCK_PATH = Path('/run/lynewright-full-state/admission.lock')


def _open_admission():
    for parent in (_LOCK_PATH.parent, _LOCK_PATH.parent.parent):
        info = parent.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or parent.resolve() != parent:
            raise ValueError('Full-state admission lock unavailable')
    fd = os.open(_LOCK_PATH, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o666:
        os.close(fd)
        raise ValueError('Full-state admission lock unavailable')
    return fd


def _lock_admission(fd):
    if os.name == 'nt':
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def payload_admission():
    """Serialize host-wide payload allocations; never queue untrusted requests."""
    if getattr(_admission, 'held', False):
        raise ValueError('Full-state payload admission already held')
    fd = None
    try:
        try:
            fd = _open_admission()
            _lock_admission(fd)
        except (OSError, ImportError):
            raise ValueError('Full-state admission lock unavailable or busy') from None
        _admission.held = True
        require_host_memory_capacity()
        yield
    finally:
        _admission.held = False
        if fd is not None:
            os.close(fd)


def require_host_memory_capacity() -> int:
    """Require bounded payload headroom inside the service cgroup and host."""
    try:
        cgroup = Path("/sys/fs/cgroup")
        if not cgroup.is_dir():
            raise ValueError
        mounts = [line for line in Path('/proc/self/mountinfo').read_text().splitlines()
                  if ' - cgroup2 ' in line and line.split()[4] == str(cgroup)]
        if (len(mounts) != 1 or mounts[0].split()[3] != '/' or Path('/proc/1/comm').read_text().strip() != 'systemd'
                or any(not Path('/proc/self/ns/' + name).samefile('/proc/1/ns/' + name) for name in ('cgroup', 'mnt', 'pid'))):
            raise ValueError
        lines = [line for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::/")]
        if len(lines) != 1:
            raise ValueError
        relative = lines[0][3:]
        if str(PurePosixPath(relative)) != relative:
            raise ValueError
        parts = PurePosixPath(relative).parts[1:]
        if any(part in {".", ".."} for part in parts):
            raise ValueError
        leaf = cgroup.joinpath(*parts)
        limits = []
        for directory in [leaf, *leaf.parents]:
            try:
                maximum = (directory / "memory.max").read_text().strip()
            except FileNotFoundError:
                if directory == cgroup:
                    break
                raise
            current_text = (directory / "memory.current").read_text().strip()
            if not current_text.isascii() or not current_text.isdecimal() or (maximum != 'max' and (not maximum.isascii() or not maximum.isdecimal())):
                raise ValueError
            current = int(current_text)
            if maximum != "max":
                limits.append(int(maximum) - current)
            if directory == cgroup:
                break
        available = [line.split() for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:")]
        if (len(available) != 1 or len(available[0]) != 3 or available[0][2] != 'kB'
                or not available[0][1].isascii() or not available[0][1].isdecimal()):
            raise ValueError
        host_available = int(available[0][1]) * 1024
        remaining = min([host_available, *limits])
        if remaining < FULL_STATE_HOST_MEMORY_RESERVE_BYTES:
            raise ValueError
        return remaining
    except (OSError, StopIteration, ValueError, IndexError, TypeError):
        raise ValueError("Full-state payload memory capacity unsupported") from None


def _member_layout(config, host, snapshot_contract_value):
    observation = host.observe(config, include_paths=True)
    if any(item["running"] for item in observation["members"].values()) or snapshot_contract(config, observation) != snapshot_contract_value:
        raise ValueError("Generation fence unavailable")
    members = {m.role: m for m in config.generation.members if m.role in {"api", "mcp"}}
    values = _json(["container", "inspect", "--format=json", *sorted(m.container_id for m in members.values())])
    if not isinstance(values, list) or len(values) != 2 or {v["Id"] for v in values} != {m.container_id for m in members.values()}:
        raise ValueError("Generation layout unavailable")
    layouts = {}
    for role, member in members.items():
        item = next(value for value in values if value["Id"] == member.container_id)
        state = item["State"]
        if (runtime_digest(item) != member.runtime_sha256 or str(item["Image"]).removeprefix("sha256:") != member.image_id.removeprefix("sha256:")
                or state.get("Running") is not False or state.get("Pid") != 0
                or state.get("Paused") is not False or state.get("Restarting") is not False):
            raise ValueError("Generation layout changed")
        mounts = {}
        for mount in item["Mounts"]:
            dest = mount["Destination"]
            if mount["Type"] != "volume" or dest not in {"/data", "/packages"} or dest in mounts or mount["Name"] not in config.generation.volumes:
                raise ValueError("Unsupported generation layout")
            mounts[dest] = mount["Name"]
        env = {}
        keys = {"LYNEWRIGHT_DB_PATH", "LYNEWRIGHT_MANAGED_MEDIA_DIR", "LYNEWRIGHT_PACKAGES_DIR"}
        for raw in item["Config"].get("Env") or []:
            if not isinstance(raw, str) or "=" not in raw:
                raise ValueError("Generation environment unavailable")
            key, value = raw.split("=", 1)
            if key in keys:
                if key in env:
                    raise ValueError("Ambiguous generation environment")
                env[key] = value
        if set(env) != keys or set(mounts) != {"/data", "/packages"}:
            raise ValueError("Unsupported generation layout")
        layouts[role] = {"mounts": mounts, "environment": env, "image_id": member.image_id}
    if layouts["api"] != layouts["mcp"]:
        raise ValueError("API and MCP layouts differ")
    after = host.observe(config, include_paths=True)
    if any(item["running"] for item in after["members"].values()) or snapshot_contract(config, after) != snapshot_contract_value:
        raise ValueError("Generation resumed")
    return layouts["api"]


def _absolute(root: str, name: str, relative: str = ".") -> str:
    if "\\" in relative or any(ord(c) < 32 for c in relative):
        raise ValueError("Unsupported state filename")
    rel = PurePosixPath(relative)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Unsupported state filename")
    result = PurePosixPath(root) / name / rel
    if not result.is_absolute() or result.parts[1] not in {"data", "packages"}:
        raise ValueError("Unsupported state path")
    return str(result)


def _state_layout(config, layout):
    mounts = layout['mounts']
    stores = config.snapshot_stores
    dbs = [s for s in stores if s.kind == 'sqlite']
    media = [s for s in stores if s.kind == 'files' and s.name == 'media']
    packages = [s for s in stores if s.kind == 'files' and s.name == 'packages']
    if (len(stores) != 3 or len(dbs) != 1 or len(media) != 1 or len(packages) != 1
            or dbs[0].volume != mounts['/data'] or media[0].volume != mounts['/data']
            or packages[0].volume != mounts['/packages'] or mounts['/data'] == mounts['/packages']):
        raise ValueError('Unsupported registered store layout')
    database = _absolute('/data', dbs[0].name)
    paths = {'database': database, 'media': '/data/media', 'packages': '/packages/packages'}
    if layout['environment'] != {'LYNEWRIGHT_DB_PATH': paths['database'], 'LYNEWRIGHT_MANAGED_MEDIA_DIR': paths['media'],
                                  'LYNEWRIGHT_PACKAGES_DIR': paths['packages']}:
        raise ValueError('State paths differ from registered layout')
    return database, paths, media[0], packages[0]


def build_full_payload(config_path: Path, snapshot_id: str, actor: str) -> tuple[bytes, dict]:
    """Trusted-local preparation; no launch, approval, or cutover is implied."""
    if not getattr(_admission, 'held', False):
        raise ValueError('Full-state payload admission required')
    if not re.fullmatch(r"[a-f0-9]{32}", snapshot_id):
        raise ValueError("Invalid snapshot identity")
    require_host_memory_capacity()
    from deployer.management_service import ManagementIdentity, RestartManager
    identity = ManagementIdentity(config_path)
    config = load_config(config_path)
    client = next((c for c in config.clients if c.id == actor and c.enabled and c.expires_at > time.time()), None)
    if client is None:
        raise ValueError("Snapshot unavailable")
    host = GenerationHost()
    journal_factory = RestartManager(identity, host).journal
    fence = GenerationManager(identity, host, journal_factory)
    manager = SnapshotManager(identity, fence, host, journal_factory)
    snapshot_path = config_path.parent / "generation-snapshots" / snapshot_id / "state.sqlite3"
    owned_file(snapshot_path, private=True, limit=MAX_FULL_STATE_DATA_BYTES)
    snapshot = manager.verify(config, client, snapshot_id)
    intent = snapshot["intent"]
    evidence = json.loads(snapshot["evidence"])
    contract = intent["snapshot_contract"]
    def recheck():
        current = load_config(config_path)
        if current != config or client.expires_at <= time.time():
            raise ValueError("Snapshot authorization changed")
        journal = journal_factory(current)
        if manager.get(current, client, snapshot_id)["status"] != "captured":
            raise ValueError("Snapshot unavailable")
        with journal._db() as db:
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
        if sorted(row["service"] for row in claims) != intent["services"]:
            raise ValueError("Fence claims unavailable")
    recheck()
    layout = _member_layout(config, host, contract)
    mounts = layout["mounts"]
    database, paths, media, packages = _state_layout(config, layout)
    root = config_path.parent / "generation-snapshots" / snapshot_id
    raw = owned_file(root / "manifest.json", private=True, limit=2 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != evidence["manifest_sha256"]:
        raise ValueError("Snapshot manifest changed")
    manifest = json.loads(raw)
    db_body = owned_file(root / "state.sqlite3", private=True, limit=MAX_FULL_STATE_DATA_BYTES)
    if hashlib.sha256(db_body).hexdigest() != manifest["database_sha256"]:
        raise ValueError("Snapshot database changed")
    encoded = base64.b64encode(db_body)
    db_size = len(db_body)
    del db_body
    files = [{"path": database, "sha256": manifest["database_sha256"], "base64": encoded.decode("ascii")}]
    del encoded
    directories = {"/data", "/packages"}
    total = db_size
    expected = {(s.volume, s.name) for s in (media, packages)}
    seen = set()
    for store in manifest["stores"]:
        identity_pair = (store["volume"], store["name"])
        if identity_pair not in expected or identity_pair in seen:
            raise ValueError("Snapshot store inventory changed")
        seen.add(identity_pair)
        mount = "/data" if store["volume"] == mounts["/data"] else "/packages"
        for relative, _, digest in store["entries"]:
            target = _absolute(mount, store["name"], relative.replace("\\", "/") if __import__("os").name == "nt" else relative)
            if digest is None:
                directories.add(target)
                continue
            path = root / store["volume"] / store["name"] / relative
            body = owned_file(path, private=True, limit=MAX_FULL_STATE_DATA_BYTES)
            total += len(body)
            if total > MAX_FULL_STATE_DATA_BYTES or hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("Snapshot file changed")
            encoded = base64.b64encode(body)
            del body
            files.append({"path": target, "sha256": digest, "base64": encoded.decode("ascii")})
            del encoded
    if seen != expected or len(files) + len(directories) > 2052 or len({f["path"] for f in files}) != len(files) or directories & {f["path"] for f in files}:
        raise ValueError("Snapshot payload inventory changed")
    payload = {"protocol": "lynewright.full-state-input.v1", "snapshot_manifest_sha256": evidence["manifest_sha256"],
               "paths": paths, "directories": sorted(directories), "files": sorted(files, key=lambda value: value["path"])}
    output = io.BytesIO()
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    for chunk in encoder.iterencode(payload):
        for offset in range(0, len(chunk), 1024 * 1024):
            raw_chunk = chunk[offset:offset + 1024 * 1024].encode("utf-8")
            if output.tell() + len(raw_chunk) > MAX_FULL_STATE_PAYLOAD_BYTES:
                raise ValueError("Snapshot payload limit")
            output.write(raw_chunk)
    body = output.getvalue()
    verify_artifact(config_path, snapshot_id, evidence, identity_protocol=_storage_protocol(config))
    recheck()
    if _member_layout(config, host, contract) != layout:
        raise ValueError("Generation layout changed")
    recheck()
    require_host_memory_capacity()
    return body, {"snapshot_id": snapshot_id, "snapshot_digest": snapshot["digest"], "fence_id": intent["fence_id"],
                  "fence_digest": intent["fence_digest"],
                  "snapshot_contract_sha256": intent["snapshot_contract_sha256"], "snapshot_manifest_sha256": evidence["manifest_sha256"],
                  "payload_sha256": hashlib.sha256(body).hexdigest(), "baseline_image_id": layout["image_id"],
                  "payload_bytes": len(body), "layout_sha256": hashlib.sha256(canonical(layout)).hexdigest(),
                  "payload_builder_sha256": _LOADED_PAYLOAD_BUILDER_SHA256, "cutover_authorized": False}


def recheck_full_binding(config_path: Path, actor: str, binding: dict) -> None:
    """Reverify the retained tree and live fence without rebuilding private payload bytes."""
    from deployer.management_service import ManagementIdentity, RestartManager
    identity = ManagementIdentity(config_path)
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _LOADED_PAYLOAD_BUILDER_SHA256:
        raise ValueError("Full-state payload builder changed; restart required")
    config = load_config(config_path)
    client = next((c for c in config.clients if c.id == actor and c.enabled and c.expires_at > time.time()), None)
    if client is None:
        raise ValueError("Snapshot unavailable")
    host = GenerationHost()
    journal_factory = RestartManager(identity, host).journal
    manager = SnapshotManager(identity, GenerationManager(identity, host, journal_factory), host, journal_factory)
    record = manager.verify(config, client, binding["snapshot_id"])
    intent, evidence = record["intent"], json.loads(record["evidence"])
    layout = _member_layout(config, host, intent["snapshot_contract"])
    expected = {"snapshot_digest": record["digest"], "fence_id": intent["fence_id"],
                "fence_digest": intent["fence_digest"],
                "snapshot_contract_sha256": intent["snapshot_contract_sha256"], "snapshot_manifest_sha256": evidence["manifest_sha256"],
                "baseline_image_id": layout["image_id"], "layout_sha256": hashlib.sha256(canonical(layout)).hexdigest(),
                "payload_builder_sha256": _LOADED_PAYLOAD_BUILDER_SHA256, "cutover_authorized": False}
    if any(binding.get(key) != value for key, value in expected.items()):
        raise ValueError("Snapshot binding changed")
    with journal_factory(config)._db() as db:
        claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
    if sorted(row["service"] for row in claims) != intent["services"]:
        raise ValueError("Fence claims unavailable")
