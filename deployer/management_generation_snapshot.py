"""Capture bounded registered state behind a scoped generation fence."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time

from deployer.management_candidate import _private_directory, _snapshot_bytes
from deployer.management_config import owned_file
from deployer.management_generation import contract_value
from deployer.management_journal import canonical


POLICY = {"protocol": "lynewright.generation-snapshot.v1", "max_bytes": 67108864,
          "max_files": 2048, "max_depth": 24, "max_manifest_bytes": 2097152, "sqlite_lock_seconds": 2,
          "capture_seconds": 30, "sqlite": "begin-immediate-and-backup",
          "files": "bounded-stable-double-read", "cutover_authorized": False,
          "scope": "registered-rootless-container-consumers"}
_ADAPTER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
MAX_MANIFEST = POLICY["max_manifest_bytes"]
_DEVICE_IDENTITY = 'device-inode.v1'
_EXT4_IDENTITY = 'lynewright.ext4-storage-object.v2'


def _storage_protocol(config):
    protocol = getattr(config.generation, 'storage_identity_protocol', None) if config.generation else None
    protocol = protocol or _DEVICE_IDENTITY
    if protocol not in {_DEVICE_IDENTITY, _EXT4_IDENTITY}:
        raise ValueError('Unsupported snapshot storage identity protocol')
    return protocol


def _mounted_below(roots: list[Path]) -> None:
    if sys.platform != "linux":
        return  # Local non-Linux tests use disposable directories, not host acceptance.
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            parts = line.split()
            if len(parts) < 6:
                raise ValueError("Mount inventory unavailable")
            name = parts[4].replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")
            mount = Path(name)
            if any(mount != root and root in mount.parents for root in roots):
                raise ValueError("Nested state mount unavailable")


def _identity(paths: dict, identity_protocol=_DEVICE_IDENTITY) -> dict:
    result = {}
    for name, value in sorted(paths.items()):
        path = Path(value)
        if identity_protocol == _DEVICE_IDENTITY:
            info = path.stat()
            result[name] = hashlib.sha256(canonical({"path": str(path), "device": info.st_dev, "inode": info.st_ino})).hexdigest()
        elif identity_protocol == _EXT4_IDENTITY:
            from backend.app.storage_identity import observe
            result[name] = hashlib.sha256(canonical({"protocol": identity_protocol, "path": str(path),
                                                      "object": observe(path)})).hexdigest()
        else:
            raise ValueError('Unsupported snapshot storage identity protocol')
    return result


def _database_identity(database: Path, identity_protocol: str) -> str:
    if identity_protocol == _DEVICE_IDENTITY:
        info = database.stat()
        value = {"device": info.st_dev, "inode": info.st_ino}
    elif identity_protocol == _EXT4_IDENTITY:
        from backend.app.storage_identity import observe
        value = {"protocol": identity_protocol, "object": observe(database)}
    else:
        raise ValueError('Unsupported snapshot storage identity protocol')
    return hashlib.sha256(canonical(value)).hexdigest()


def _manifest_metadata(info, identity_protocol):
    return _metadata(info) if identity_protocol == _DEVICE_IDENTITY else None


def _walk(path: Path, *, depth=0, deadline=None):
    if depth > POLICY["max_depth"] or (deadline is not None and time.monotonic() > deadline):
        raise ValueError("File store depth exceeded")
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("File store symlink refused")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError("File store ownership unverified")
    if stat.S_ISDIR(info.st_mode):
        yield path, info
        with os.scandir(path) as entries:
            names = []
            for entry in entries:
                names.append(entry.name)
                if len(names) > POLICY["max_files"] or (deadline is not None and time.monotonic() > deadline):
                    raise ValueError("File store limit")
            names.sort()
        for name in names:
            yield from _walk(path / name, depth=depth + 1, deadline=deadline)
    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        yield path, info
    else:
        raise ValueError("File store type refused")


def _metadata(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns if os.name == "posix" else 0)


def _read_file(path: Path, initial, destination: Path | None, deadline: float, budget: list[int]) -> str:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    out = None
    try:
        if _metadata(os.fstat(fd)) != _metadata(initial):
            raise ValueError("File store changed")
        if destination is not None:
            out = os.fdopen(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600), "wb")
        digest = hashlib.sha256()
        prefix = b""
        while True:
            if time.monotonic() > deadline:
                raise ValueError("Snapshot time limit")
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            prefix = (prefix + chunk[:16])[:16]
            if prefix == b"SQLite format 3\x00":
                raise ValueError("Additional SQLite store refused")
            budget[0] += len(chunk)
            if budget[0] > POLICY["max_bytes"]:
                raise ValueError("Snapshot byte limit")
            digest.update(chunk)
            if out:
                out.write(chunk)
        if _metadata(os.fstat(fd)) != _metadata(initial):
            raise ValueError("File store changed")
        if out:
            out.flush()
            os.fsync(out.fileno())
        return digest.hexdigest()
    finally:
        if out:
            out.close()
        os.close(fd)


def _validate_roots(config, paths: dict) -> Path:
    if not config.snapshot_stores or config.database_path is None:
        raise ValueError("Snapshot inventory unavailable")
    _mounted_below([Path(p) for p in paths.values()])
    deadline = time.monotonic() + POLICY["capture_seconds"]
    for volume, root in paths.items():
        stores = [s for s in config.snapshot_stores if s.volume == volume]
        expected = {s.name for s in stores}
        for s in stores:
            if s.kind == "sqlite":
                expected |= {s.name + "-wal", s.name + "-shm"}
        with os.scandir(root) as entries:
            actual = set()
            for entry in entries:
                actual.add(entry.name)
                if len(actual) > POLICY["max_files"] or time.monotonic() > deadline:
                    raise ValueError("Volume inventory limit")
        if not {s.name for s in stores} <= actual or not actual <= expected:
            raise ValueError("Unaccounted volume entry")
        for s in stores:
            source = Path(root) / s.name
            info = source.lstat()
            if stat.S_ISLNK(info.st_mode) or (s.kind == "sqlite" and not stat.S_ISREG(info.st_mode)) or (s.kind == "files" and not stat.S_ISDIR(info.st_mode)):
                raise ValueError("Snapshot store type refused")
            if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o022):
                raise ValueError("Snapshot store ownership unverified")
            if s.kind == "sqlite":
                if source != Path(config.database_path) or source.resolve() != source or info.st_nlink != 1:
                    raise ValueError("SQLite store identity changed")
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(str(source) + suffix)
                    if sidecar.exists() or sidecar.is_symlink():
                        item = sidecar.lstat()
                        if (not stat.S_ISREG(item.st_mode) or item.st_nlink != 1
                                or (os.name == "posix" and (item.st_uid != os.getuid() or item.st_mode & 0o022))):
                            raise ValueError("SQLite sidecar refused")
                sqlite_path = source
    return sqlite_path


def snapshot_contract(config, observation: dict) -> dict:
    identity_protocol = _storage_protocol(config)
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _ADAPTER_SHA256:
        raise ValueError("Snapshot adapter changed; restart required")
    paths = observation["_volume_paths"]
    database = _validate_roots(config, paths)
    return {"generation_contract": contract_value(config), "stores": [s.model_dump() for s in config.snapshot_stores],
            "volume_identity": _identity(paths, identity_protocol),
            "database_location_sha256": hashlib.sha256(str(database).encode()).hexdigest(),
            "database_file_identity_sha256": _database_identity(database, identity_protocol),
            "policy": POLICY, "adapter_sha256": _ADAPTER_SHA256}


def capture(config_path: Path, config, operation_id: str, fence_id: str, contract: dict, host, guard) -> dict:
    if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
        raise ValueError("Invalid snapshot identity")
    root = config_path.parent / "generation-snapshots"
    _private_directory(config_path.parent)
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _private_directory(root)
    deadline = time.monotonic() + POLICY["capture_seconds"]
    guard()
    before = host.observe(config, include_paths=True)
    if any(m["running"] for m in before["members"].values()) or snapshot_contract(config, before) != contract:
        raise ValueError("Fence changed")
    paths = before["_volume_paths"]
    source_path = _validate_roots(config, paths)
    # BEGIN IMMEDIATE holds SQLite's writer reservation throughout the separate backup and file capture.
    lock = sqlite3.connect(source_path, timeout=POLICY["sqlite_lock_seconds"], isolation_level=None)
    try:
        lock.execute("BEGIN IMMEDIATE")
        guard()
        current = host.observe(config, include_paths=True)
        if any(m["running"] for m in current["members"].values()) or snapshot_contract(config, current) != contract:
            raise ValueError("Fence changed")
        destination = root / operation_id
        destination.mkdir(mode=0o700)
        target_db = destination / "state.sqlite3"
        reader = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=2)
        writer = sqlite3.connect(target_db)
        try:
            page_size = reader.execute("PRAGMA page_size").fetchone()[0]
            def progress(status, remaining, total):
                if total * page_size > POLICY["max_bytes"] or time.monotonic() > deadline:
                    raise ValueError("SQLite snapshot limit")
            reader.backup(writer, pages=128, progress=progress, sleep=0.05)
            if writer.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("Snapshot journal normalization failed")
        finally:
            writer.close()
            reader.close()
        os.chmod(target_db, 0o600)
        db_body = _snapshot_bytes(target_db)
        budget = [len(db_body)]
        identity_protocol = _storage_protocol(config)
        manifest = {"database_sha256": hashlib.sha256(db_body).hexdigest(), "stores": []}
        if identity_protocol == _EXT4_IDENTITY:
            manifest['storage_identity_protocol'] = identity_protocol
        count = 0
        captured_stores = []
        for store in config.snapshot_stores:
            if store.kind != "files":
                continue
            source = Path(paths[store.volume]) / store.name
            target = destination / store.volume / store.name
            target.parent.mkdir(mode=0o700, exist_ok=True)
            previous = []
            manifest_entries = []
            for item, info in _walk(source, deadline=deadline):
                count += 1
                if count > POLICY["max_files"] or time.monotonic() > deadline:
                    raise ValueError("File store limit")
                rel = item.relative_to(source)
                output = target / rel
                if stat.S_ISDIR(info.st_mode):
                    output.mkdir(mode=0o700)
                    digest = None
                else:
                    if item.name.endswith(("-wal", "-shm", "-journal")):
                        raise ValueError("Additional SQLite sidecar refused")
                    digest = _read_file(item, info, output, deadline, budget)
                previous.append((str(rel), _metadata(info), digest))
                manifest_entries.append((str(rel), _manifest_metadata(info, identity_protocol), digest))
            captured_stores.append((source, previous))
            manifest["stores"].append({"volume": store.volume, "name": store.name, "entries": manifest_entries})
        def verify_sources():
            verification_budget = [0]
            for source, previous in captured_stores:
                after = []
                for item, info in _walk(source, deadline=deadline):
                    digest = None if stat.S_ISDIR(info.st_mode) else _read_file(item, info, None, deadline, verification_budget)
                    after.append((str(item.relative_to(source)), _metadata(info), digest))
                if previous != after:
                    raise ValueError("File store changed")
        verify_sources()
        guard()
        last = host.observe(config, include_paths=True)
        if any(m["running"] for m in last["members"].values()) or snapshot_contract(config, last) != contract:
            raise ValueError("Fence changed")
        verify_sources()
        if time.monotonic() > deadline:
            raise ValueError("Snapshot time limit")
        raw = canonical(manifest)
        if len(raw) > MAX_MANIFEST:
            raise ValueError("Snapshot manifest limit")
        fd = os.open(destination / "manifest.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":
            directories = [item for item, info in _walk(destination, deadline=deadline) if stat.S_ISDIR(info.st_mode)]
            for directory in [*reversed(directories), root]:
                fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        return {"operation_id": operation_id, "fence_id": fence_id,
                "snapshot_contract_sha256": hashlib.sha256(canonical(contract)).hexdigest(),
                "manifest_sha256": hashlib.sha256(raw).hexdigest(), "total_bytes": budget[0],
                "file_count": count, "scope": POLICY["scope"], "cutover_authorized": False}
    finally:
        lock.close()


def verify_artifact(config_path: Path, operation_id: str, evidence: dict, *, identity_protocol=_DEVICE_IDENTITY) -> None:
    if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
        raise ValueError("Invalid snapshot identity")
    root = config_path.parent / "generation-snapshots"
    _private_directory(root)
    destination = root / operation_id
    _private_directory(destination)
    raw = owned_file(destination / "manifest.json", private=True, limit=MAX_MANIFEST)
    if hashlib.sha256(raw).hexdigest() != evidence.get("manifest_sha256"):
        raise ValueError("Snapshot manifest changed")
    manifest = json.loads(raw)
    if (identity_protocol not in {_DEVICE_IDENTITY, _EXT4_IDENTITY}
            or manifest.get('storage_identity_protocol', _DEVICE_IDENTITY) != identity_protocol):
        raise ValueError('Snapshot manifest identity protocol changed')
    if identity_protocol == _EXT4_IDENTITY and any(metadata is not None
            for store in manifest.get('stores', []) for _, metadata, _ in store.get('entries', [])):
        raise ValueError('V2 snapshot manifest contains transient file identity')
    if hashlib.sha256(_snapshot_bytes(destination / "state.sqlite3")).hexdigest() != manifest["database_sha256"]:
        raise ValueError("Snapshot database changed")
    expected = {"manifest.json", "state.sqlite3"}
    budget = [0]
    deadline = time.monotonic() + POLICY["capture_seconds"]
    for store in manifest["stores"]:
        base = Path(store["volume"]) / store["name"]
        if base.is_absolute() or len(base.parts) != 2 or any(p in {".", ".."} for p in base.parts):
            raise ValueError("Snapshot manifest invalid")
        expected.add(str(base.parent))
        for relative, metadata, digest in store["entries"]:
            item = Path(relative)
            if item.is_absolute() or ".." in item.parts:
                raise ValueError("Snapshot manifest invalid")
            path = destination / base / item
            relative_output = str((base / item))
            expected.add(relative_output)
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("Snapshot artifact changed")
            if digest is None:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("Snapshot artifact changed")
            elif not stat.S_ISREG(info.st_mode) or _read_file(path, info, None, deadline, budget) != digest:
                raise ValueError("Snapshot artifact changed")
    actual = set()
    for item, _ in _walk(destination, deadline=deadline):
        if item != destination:
            actual.add(str(item.relative_to(destination)))
        if len(actual) > POLICY["max_files"] + 16 or time.monotonic() > deadline:
            raise ValueError("Snapshot artifact limit")
    if actual != expected:
        raise ValueError("Snapshot artifact inventory changed")


class SnapshotManager:
    def __init__(self, identity, fence, host, journal_factory):
        self.identity, self.fence, self.host, self.journal_factory = identity, fence, host, journal_factory

    def authorize(self, config, client, fence_id):
        if not client.generation_snapshot:
            raise ValueError("Snapshot unavailable")
        fence = self.fence.get(config, client, fence_id)
        if fence["status"] != "fenced":
            raise ValueError("Fence unavailable")
        return fence

    def observe(self, config, *, closed_ingress_may_run=False):
        """All members stopped; post-launch readback may tolerate only the generation's own registered ingress."""
        observation = self.host.observe(config, include_paths=True)
        roles = {member.container_id: member.role for member in config.generation.members}
        if any(item["running"] and not (closed_ingress_may_run and roles.get(cid) == "ingress")
               for cid, item in observation["members"].items()):
            raise ValueError("Generation is not stopped")
        return observation

    def prepare(self, config, client, fence_id):
        fence = self.authorize(config, client, fence_id)
        contract = snapshot_contract(config, self.observe(config))
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "generation_snapshot",
                  "services": fence["intent"]["services"], "release_digest": "sha256:" + "0" * 64,
                  "rollback_digest": "sha256:" + "0" * 64, "expected_version": config.generation.id,
                  "installation_id": config.installation_id, "audience": config.audience,
                  "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300,
                  "generation_id": config.generation.id, "generation_sha256": fence["intent"]["generation_sha256"],
                  "fence_id": fence_id, "fence_digest": fence["digest"],
                  "snapshot_contract_sha256": hashlib.sha256(canonical(contract)).hexdigest(), "snapshot_contract": contract}
        return self.journal_factory(config).create(client.id, intent) | {"snapshot_contract": contract}

    def get(self, config, client, operation_id):
        record = self.journal_factory(config).get(client.id, operation_id)
        intent = record["intent"]
        if intent.get("action") != "generation_snapshot":
            raise ValueError("Snapshot unavailable")
        fence = self.authorize(config, client, intent["fence_id"])
        if fence["digest"] != intent["fence_digest"]:
            raise ValueError("Snapshot fence changed")
        contract = intent["snapshot_contract"]
        if (hashlib.sha256(canonical(contract)).hexdigest() != intent["snapshot_contract_sha256"]
                or contract.get("generation_contract") != contract_value(config)
                or contract.get("stores") != [s.model_dump() for s in config.snapshot_stores]
                or config.database_path is None
                or contract.get("database_location_sha256") != hashlib.sha256(str(Path(config.database_path)).encode()).hexdigest()
                or contract.get("policy") != POLICY or contract.get("adapter_sha256") != _ADAPTER_SHA256
                or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _ADAPTER_SHA256):
            raise ValueError("Snapshot contract changed")
        return record | {"snapshot_contract": contract, "cutover_authorized": False}

    def apply(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        record = self.get(config, client, operation_id)
        journal = self.journal_factory(config)
        claimed = journal.claim_snapshot(client.id, operation_id)
        if claimed["status"] != "executing":
            return claimed
        intent = record["intent"]
        def guard():
            current, actor = self.identity.authenticate(token)
            if actor.id != client.id or intent["expires_at"] <= time.time():
                raise ValueError("Snapshot authorization expired")
            self.get(current, actor, operation_id)
        try:
            evidence = capture(self.identity.path, config, operation_id, intent["fence_id"], record["snapshot_contract"], self.host, guard)
            guard()
            return journal.finish_snapshot(client.id, operation_id, evidence)
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    def verify(self, config, client, operation_id):
        record = self.get(config, client, operation_id)
        if record["status"] != "captured":
            raise ValueError("Snapshot unavailable")
        evidence = json.loads(record["evidence"])
        verify_artifact(self.identity.path, operation_id, evidence, identity_protocol=_storage_protocol(config))
        return record | {"artifact_verified": True, "cutover_authorized": False}
