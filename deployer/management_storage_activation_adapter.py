"""Capture a private v2 snapshot of the attested, stopped legacy source."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from deployer import management_generation_snapshot as snapshots
from deployer.management_candidate import _private_directory, _snapshot_bytes
from deployer.management_config import owned_file
from deployer.management_generation import contract_value
from deployer.management_journal import canonical


ADAPTER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
POLICY = snapshots.POLICY | {"protocol": "lynewright.stopped-source-v2-snapshot.v1",
                             "sqlite": "self-contained-source-copy-and-check", "max_snapshots": 4}


class StageReceiptMissing(FileNotFoundError):
    """No final receipt was published."""


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _no_sidecars(database):
    # shortcut: refuse SQLite sidecars until the offline capture can verify a copied WAL independently.
    if any(os.path.lexists(database.with_name(database.name + suffix))
           for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Migration source SQLite has sidecars")


def _observe(config, host):
    generation = contract_value(config)
    if (hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != ADAPTER_SHA256
            or hashlib.sha256(Path(snapshots.__file__).read_bytes()).hexdigest() != snapshots._ADAPTER_SHA256
            or snapshots._storage_protocol(config) != snapshots._DEVICE_IDENTITY):
        raise ValueError("Legacy migration adapter unavailable")
    observation = host.observe(config, include_paths=True)
    members, paths = observation["members"], observation["_volume_paths"]
    if (observation["contract_sha256"] != _digest(generation)
            or set(members) != {member.container_id for member in config.generation.members}
            or any(member["running"] is not False for member in members.values())
            or set(paths) != set(config.generation.volumes)):
        raise ValueError("Migration source fence changed")
    database = snapshots._validate_roots(config, paths)
    _no_sidecars(database)
    contract = {"generation_contract_sha256": _digest(generation),
                "observation_sha256": _digest({k: v for k, v in observation.items() if k != "_volume_paths"}),
                "stores": [store.model_dump() for store in config.snapshot_stores],
                "volume_identity": snapshots._identity(paths, snapshots._EXT4_IDENTITY),
                "database_file_identity_sha256": snapshots._database_identity(database, snapshots._EXT4_IDENTITY),
                "adapter_sha256": ADAPTER_SHA256, "snapshot_adapter_sha256": snapshots._ADAPTER_SHA256,
                "policy": POLICY}
    return contract, paths, database


def source_contract(config, host):
    return _observe(config, host)[0]


def _database_bytes(source):
    before = source.lstat()
    _no_sidecars(source)
    body = owned_file(source, private=False, limit=POLICY["max_bytes"])
    _no_sidecars(source)
    if (before.st_nlink != 1 or snapshots._metadata(source.lstat()) != snapshots._metadata(before)
            or len(body) < 100 or body[:16] != b"SQLite format 3\x00"):
        raise ValueError("Migration source SQLite changed")
    return body, snapshots._metadata(before)


def _write(path, body):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())


def _sync(path, flags):
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def capture_v2(config_path, config, operation_id, fence_id, contract, host, guard):
    """Write only an exclusive snapshot directory, after the caller claims approval."""
    if any(not re.fullmatch(r"[a-f0-9]{32}", value) for value in (operation_id, fence_id)):
        raise ValueError("Invalid migration snapshot identity")
    deadline = time.monotonic() + POLICY["capture_seconds"]
    guard()
    current, paths, database = _observe(config, host)
    if current != contract:
        raise ValueError("Migration source contract changed")
    root = config_path.parent / "generation-snapshots"
    if any(root.is_relative_to(Path(path)) for path in paths.values()):
        raise ValueError("Migration snapshot overlaps source storage")
    _private_directory(config_path.parent)
    root.mkdir(mode=0o700, exist_ok=True)
    _private_directory(root)
    destination = root / operation_id
    destination.mkdir(mode=0o700)

    body, metadata = _database_bytes(database)
    source_digest = hashlib.sha256(body).hexdigest()
    target_database = destination / "state.sqlite3"
    _write(target_database, body)
    del body
    # Only the private copy may enter SQLite or have its journaling mode changed.
    with closing(sqlite3.connect(target_database, timeout=POLICY["sqlite_lock_seconds"])) as db:
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        if (db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",)
                or db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",)):
            raise ValueError("Migration SQLite copy failed validation")
    _sync(target_database, os.O_RDWR)
    normalized = _snapshot_bytes(target_database)
    budget = [len(normalized)]
    manifest = {"storage_identity_protocol": snapshots._EXT4_IDENTITY,
                "database_sha256": hashlib.sha256(normalized).hexdigest(), "stores": []}
    del normalized

    def read_stores(copy):
        inventory = []
        file_count = 0
        read_budget = budget if copy else [0]
        for store in config.snapshot_stores:
            if store.kind != "files":
                continue
            source = Path(paths[store.volume]) / store.name
            target = destination / store.volume / store.name
            if copy:
                target.parent.mkdir(mode=0o700, exist_ok=True)
            entries = []
            for item, info in snapshots._walk(source, deadline=deadline):
                file_count += 1
                if file_count > POLICY["max_files"]:
                    raise ValueError("Migration file store limit")
                relative = item.relative_to(source)
                output = target / relative
                if stat.S_ISDIR(info.st_mode):
                    if copy:
                        output.mkdir(mode=0o700)
                    digest = None
                else:
                    if item.name.endswith(("-wal", "-shm", "-journal")):
                        raise ValueError("Additional SQLite sidecar refused")
                    digest = snapshots._read_file(item, info, output if copy else None, deadline, read_budget)
                entries.append((str(relative), snapshots._metadata(info), digest))
            inventory.append(entries)
            if copy:
                manifest["stores"].append({"volume": store.volume, "name": store.name,
                                           "entries": [(name, None, digest) for name, _, digest in entries]})
        return inventory, file_count

    first_inventory, file_count = read_stores(copy=True)
    guard()
    if _observe(config, host) != (contract, paths, database) or read_stores(copy=False)[0] != first_inventory:
        raise ValueError("Migration file store or fence changed")
    body, after_metadata = _database_bytes(database)
    if metadata != after_metadata or hashlib.sha256(body).hexdigest() != source_digest:
        raise ValueError("Migration source SQLite changed")
    guard()
    if _observe(config, host) != (contract, paths, database) or time.monotonic() > deadline:
        raise ValueError("Migration source fence changed or capture timed out")

    raw = canonical(manifest)
    if len(raw) > snapshots.MAX_MANIFEST:
        raise ValueError("Migration snapshot manifest limit")
    _write(destination / "manifest.json", raw)
    if os.name == "posix":
        directories = [item for item, info in snapshots._walk(destination, deadline=deadline) if stat.S_ISDIR(info.st_mode)]
        for directory in [*reversed(directories), root, config_path.parent]:
            _sync(directory, os.O_RDONLY | os.O_DIRECTORY)
    evidence = {"operation_id": operation_id, "fence_id": fence_id,
                "snapshot_contract_sha256": _digest(contract), "manifest_sha256": hashlib.sha256(raw).hexdigest(),
                "total_bytes": budget[0], "file_count": file_count, "scope": POLICY["scope"],
                "cutover_authorized": False}
    verify_v2(config_path, operation_id, evidence)
    guard()
    receipt = root / (operation_id + ".receipt.json")
    pending = root / (operation_id + ".receipt.pending")
    _write(pending, canonical(evidence))
    if os.name == "nt":
        os.rename(pending, receipt)  # Windows rename refuses an existing destination.
    else:
        try:
            os.link(pending, receipt)
        finally:
            pending.unlink()
        _sync(root, os.O_RDONLY | os.O_DIRECTORY)
    return evidence


def verify_v2(config_path, operation_id, evidence):
    if evidence.get("operation_id") != operation_id or evidence.get("cutover_authorized") is not False:
        raise ValueError("Migration snapshot evidence changed")
    snapshots.verify_artifact(config_path, operation_id, evidence, identity_protocol=snapshots._EXT4_IDENTITY)


def read_v2(config_path, operation_id, fence_id, contract):
    if any(not re.fullmatch(r"[a-f0-9]{32}", value) for value in (operation_id, fence_id)):
        raise ValueError("Invalid migration snapshot identity")
    root = config_path.parent / "generation-snapshots"
    try:
        _private_directory(root)
        raw = owned_file(root / (operation_id + ".receipt.json"), private=True, limit=2048)
    except FileNotFoundError:
        raise StageReceiptMissing("Private storage staging receipt is absent") from None
    evidence = json.loads(raw)
    if (not isinstance(evidence, dict) or canonical(evidence) != raw
            or set(evidence) != {"operation_id", "fence_id", "snapshot_contract_sha256", "manifest_sha256",
                                "total_bytes", "file_count", "scope", "cutover_authorized"}
            or evidence["fence_id"] != fence_id or evidence["snapshot_contract_sha256"] != _digest(contract)
            or evidence["scope"] != POLICY["scope"]
            or type(evidence["total_bytes"]) is not int or not 0 <= evidence["total_bytes"] <= POLICY["max_bytes"]
            or type(evidence["file_count"]) is not int or not 0 <= evidence["file_count"] <= POLICY["max_files"]):
        raise ValueError("Migration snapshot receipt changed")
    verify_v2(config_path, operation_id, evidence)
    return evidence
