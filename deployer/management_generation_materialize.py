"""Approved, bounded copy of one verified snapshot into fresh target volumes."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sqlite3
import stat
import time

from deployer.management_candidate import _private_directory
from deployer.management_config import owned_file
from deployer.management_generation_snapshot import (
    SnapshotManager, _DEVICE_IDENTITY, _EXT4_IDENTITY, _storage_protocol, snapshot_contract, verify_artifact,
)
from deployer.management_journal import canonical
from deployer import managed_generation_supervisor as supervisor
from deployer.managed_profile_bootstrap import baseline_release_identity


POLICY = {"protocol": "lynewright.target-state-materialization.v1", "max_bytes": 67108864,
          "max_files": 2048, "max_depth": 24, "max_retained_targets": 4,
          "max_retained_bytes": 268435456, "deadline_seconds": 600,
          "copy": "exclusive-no-follow-content-verified", "sqlite": "normalized-snapshot-main-db",
          "replay_after_claim": False, "launch_authorized": False, "cutover_authorized": False}
LAYOUT = [
    {"source_kind": "sqlite", "source_name": "lynewright.sqlite3", "target_role": "data",
     "target_name": "lynewright.sqlite3", "destination": "/data/lynewright.sqlite3"},
    {"source_kind": "files", "source_name": "media", "target_role": "data",
     "target_name": "media", "destination": "/data/media"},
    {"source_kind": "files", "source_name": "packages", "target_role": "packages",
     "target_name": "packages", "destination": "/packages/packages"},
]
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _file_identity(path: Path, protocol: str) -> dict:
    if protocol == _EXT4_IDENTITY:
        from backend.app.storage_identity import identity_digest
        return {"identity_sha256": identity_digest(path)}
    info = path.lstat()
    return {"device": info.st_dev, "inode": info.st_ino}


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _load_manifest(config_path: Path, snapshot_id: str, evidence: dict) -> tuple[Path, dict]:
    root = config_path.parent / "generation-snapshots" / snapshot_id
    _private_directory(root.parent)
    _private_directory(root)
    raw = owned_file(root / "manifest.json", private=True, limit=2097152)
    if _sha(raw) != evidence.get("manifest_sha256"):
        raise ValueError("Snapshot manifest changed")
    return root, json.loads(raw)


def _layout_sources(config, manifest: dict) -> dict:
    configured = {(store.kind, store.name): store for store in config.snapshot_stores}
    if set(configured) != {("sqlite", "lynewright.sqlite3"), ("files", "media"), ("files", "packages")}:
        raise ValueError("Unsupported registered state layout")
    files = {(store["volume"], store["name"]): store for store in manifest.get("stores", [])}
    result = {}
    for item in LAYOUT:
        store = configured[(item["source_kind"], item["source_name"])]
        key = (store.volume, store.name)
        if item["source_kind"] == "files":
            record = files.pop(key, None)
            if record is None:
                raise ValueError("Snapshot store inventory changed")
            result[item["source_name"]] = record
        elif store.name != "lynewright.sqlite3":
            raise ValueError("Snapshot database layout changed")
    if files:
        raise ValueError("Unregistered snapshot content")
    return result


def _safe_parts(relative: str) -> tuple[str, ...]:
    if not isinstance(relative, str) or "\x00" in relative or relative.startswith(("/", "\\")):
        raise ValueError("Unsafe snapshot path")
    value = relative.replace("\\", "/")
    if value == ".":
        return ()
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Unsafe snapshot path")
    return path.parts


def _copy_file(source: Path, destination: Path, expected: str, limit: int, guard) -> tuple[str, int]:
    guard()
    path_info = source.lstat()
    if stat.S_ISLNK(path_info.st_mode) or not stat.S_ISREG(path_info.st_mode) or path_info.st_nlink != 1:
        raise ValueError("Snapshot file identity changed")
    source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    target_fd = None
    digest = hashlib.sha256()
    total = 0
    try:
        source_info = os.fstat(source_fd)
        if (not stat.S_ISREG(source_info.st_mode) or source_info.st_nlink != 1
                or (source_info.st_dev, source_info.st_ino) != (path_info.st_dev, path_info.st_ino)):
            raise ValueError("Snapshot file identity changed")
        target_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        while True:
            guard()
            chunk = os.read(source_fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError("Target-state byte limit")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(target_fd, view)
                view = view[written:]
        if (os.fstat(source_fd).st_ino, os.fstat(source_fd).st_size, os.fstat(source_fd).st_mtime_ns) != (
                source_info.st_ino, source_info.st_size, source_info.st_mtime_ns):
            raise ValueError("Snapshot file changed during copy")
        os.fsync(target_fd)
        if digest.hexdigest() != expected:
            raise ValueError("Snapshot file digest changed")
        return digest.hexdigest(), total
    finally:
        if target_fd is not None:
            os.close(target_fd)
        os.close(source_fd)


def prepared_release_plan(root, installation: str, target_generation: str) -> tuple[dict, dict]:
    """Binding and spec of the exact prepared target release plan; refuses any other phase."""
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute('SELECT binding,spec,phase FROM release_plans WHERE installation=? AND generation=?',
                         (installation, target_generation)).fetchone()
    if row is None or row[2] != 'prepared':
        raise ValueError('Prepared target release unavailable')
    return json.loads(row[0]), json.loads(row[1])


class PodmanTargetVolumes:
    """Only creates and inspects fixed-name local volumes through the supervisor boundary."""

    def create(self, installation: str, generation: str, nonce: str, role: str,
               identity_protocol: str = 'device-inode.v1') -> dict:
        if role not in {"data", "packages"}:
            raise ValueError("Invalid target store role")
        name = f"lynewright-{nonce[:24]}-{role}"
        labels = supervisor._labels(installation, generation, nonce)
        existing = supervisor._command(["volume", "exists", name])
        if existing.returncode != 1:
            raise ValueError("Target volume name is already in use")
        args = ["volume", "create", *["--label=" + k + "=" + v for k, v in labels.items()], name]
        created = supervisor._run(args).decode("ascii").strip()
        if created != name:
            raise ValueError("Target volume creation unverified")
        if identity_protocol == 'device-inode.v1':
            path, identity = supervisor._observe_volume(name, labels, initialize=True)
        else:
            path, identity = supervisor._observe_volume(name, labels, initialize=True,
                                                        identity_protocol=identity_protocol)
        if any(Path(path).iterdir()):
            raise ValueError("Target volume is not empty")
        values = supervisor._json(["volume", "inspect", "--format=json", name])
        if len(values) != 1 or values[0].get("Name") != name:
            raise ValueError("Target volume ownership unverified")
        result = {"name": name, "path": path, "identity": identity, "labels": labels,
                  "created_at": values[0].get("CreatedAt")}
        if identity_protocol != 'device-inode.v1':
            result['identity_protocol'] = identity_protocol
        return result

    def inspect(self, volume: dict) -> dict:
        identity_protocol = volume.get("identity_protocol", 'device-inode.v1')
        if identity_protocol == 'device-inode.v1':
            path, identity = supervisor._observe_volume(volume["name"], volume["labels"], volume["identity"])
        else:
            path, identity = supervisor._observe_volume(volume["name"], volume["labels"], volume["identity"],
                                                        identity_protocol=identity_protocol)
        if path != volume["path"]:
            raise ValueError("Target volume identity changed")
        values = supervisor._json(["volume", "inspect", "--format=json", volume["name"]])
        if (len(values) != 1 or values[0].get("Name") != volume["name"]
                or values[0].get("CreatedAt") != volume["created_at"]):
            raise ValueError("Target volume unavailable")
        fields = ({"identity_protocol": identity_protocol} if identity_protocol == _EXT4_IDENTITY
                  else _file_identity(Path(path), identity_protocol))
        return {"name": volume["name"], "created_at": volume["created_at"], **fields,
                "identity_sha256": identity, "mountpoint_sha256": _sha(path.encode()), "driver": "local"}

    def resolve(self, name: str, labels: dict, identity: str,
                identity_protocol: str = 'device-inode.v1') -> dict:
        values = supervisor._json(["volume", "inspect", "--format=json", name])
        if len(values) != 1 or values[0].get("Name") != name:
            raise ValueError("Target volume unavailable")
        path, observed = supervisor._observe_volume(name, labels, identity,
                                                    identity_protocol=identity_protocol)
        if observed != identity:
            raise ValueError("Target volume identity changed")
        result = {"name": name, "path": path, "identity": identity, "labels": labels,
                  "created_at": values[0].get("CreatedAt")}
        if identity_protocol != 'device-inode.v1':
            result['identity_protocol'] = identity_protocol
        return result


class TargetStateMaterializer:
    def __init__(self, identity, snapshots: SnapshotManager, fences, journal_factory, host=None):
        self.identity, self.snapshots, self.fences = identity, snapshots, fences
        self.journal_factory = journal_factory
        self.host = host or PodmanTargetVolumes()

    def _services(self, config, client) -> list[str]:
        generation = config.generation
        services = sorted(member.service_id for member in generation.members) if generation else []
        if (not client.generation_materialize or not client.generation_snapshot or not client.generation_fence
                or generation is None or generation.profile != "managed-private-v1" or not config.snapshot_stores
                or not config.approver_public_key or not set(services) <= set(client.services)):
            raise ValueError("Target-state materialization unavailable")
        return services

    def _bindings(self, config, client, fence_id, snapshot_id, target_generation, *, closed_ingress_may_run=False):
        services = self._services(config, client)
        fence = self.fences.get(config, client, fence_id)
        snapshot = self.snapshots.get(config, client, snapshot_id)
        if (fence["status"] != "fenced" or snapshot["status"] != "captured"
                or snapshot["intent"]["fence_id"] != fence_id
                or snapshot["intent"]["fence_digest"] != fence["digest"]
                or fence["intent"]["services"] != services):
            raise ValueError("Verified source fence and snapshot required")
        from deployer.managed_generation_supervisor import observe_target_release, _identity as managed_identity, _journal
        plan = observe_target_release(config.installation_id, target_generation, self.identity.path.parent)
        if plan["status"] != "prepared" or plan["source_generation"] != config.generation.id:
            raise ValueError("Prepared target release unavailable")
        _, root = managed_identity(config.installation_id, target_generation)
        binding, spec = prepared_release_plan(root, config.installation_id, target_generation)
        protocol = _storage_protocol(config)
        if (binding["source_generation"] != config.generation.id
                or spec["target_generation"] != target_generation
                or binding.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol
                or spec.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol
                or spec["release_identity"]["image_id"] != plan["release_identity"]["image_id"]):
            raise ValueError("Prepared target release changed")
        snapshot_evidence = json.loads(snapshot["evidence"])
        source_contract = snapshot["intent"]["snapshot_contract"]
        manifest_root, manifest = _load_manifest(self.identity.path, snapshot_id, snapshot_evidence)
        sources = _layout_sources(config, manifest)
        # The parent status carries a signed stop receipt; a fresh observation is required as well.
        observed = self.snapshots.observe(config, closed_ingress_may_run=closed_ingress_may_run)
        roles = {member.container_id: member.role for member in config.generation.members}
        if (any(item["running"] and not (closed_ingress_may_run and roles.get(cid) == "ingress")
                for cid, item in observed["members"].items())
                or observed["contract_sha256"] != fence["intent"]["generation_sha256"]
                or (protocol == _EXT4_IDENTITY and snapshot_contract(config, observed) != source_contract)
                or manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol
                or snapshot_contract_hash(source_contract) != snapshot["intent"]["snapshot_contract_sha256"]):
            raise ValueError("Fenced source observation changed")
        target_identity = plan["release_identity"]
        baseline_identity = baseline_release_identity(config.installation_id)
        if target_identity["schema_effect"] != "none":
            raise ValueError("Target schema effect is unsupported")
        with sqlite3.connect((manifest_root / "state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok" or not target_identity["schema_min"] <= version <= target_identity["schema_max"]:
            raise ValueError("Snapshot state is incompatible with target release")
        raw_config = owned_file(self.identity.path, private=True, limit=65536)
        if snapshot_evidence["file_count"] + 1 > POLICY["max_files"]:
            raise ValueError("Target-state file limit")
        trust = {"approver_public_key": config.approver_public_key,
                 "release_public_key": config.release_public_key, "builder_public_key": config.builder_public_key}
        return {"services": services, "fence": fence, "snapshot": snapshot, "manifest_root": manifest_root,
                "manifest": manifest, "sources": sources, "plan": plan, "binding": binding, "spec": spec,
                "target_identity": target_identity, "version": version, "config_sha256": _sha(raw_config),
                "baseline_identity": baseline_identity, "storage_identity_protocol": protocol,
                "trust_sha256": _sha(canonical(trust)), "source_contract": source_contract,
                "source_store_identity_sha256": _sha(canonical(source_contract["volume_identity"]))}

    def _bound(self, config, client, intent, *, closed_ingress_may_run=False):
        args = config, client, intent["fence_id"], intent["snapshot_id"], intent["target_generation"]
        if "target_bundle_id" in intent:
            from deployer.management_storage_target import bind_target
            return bind_target(self, *args, intent["target_bundle_id"])
        return self._bindings(*args, closed_ingress_may_run=closed_ingress_may_run)

    def _target_protocol(self, config, intent):
        if "target_bundle_id" in intent:
            if _storage_protocol(config) != _DEVICE_IDENTITY:
                raise ValueError("Migration requires a legacy source")
            return _EXT4_IDENTITY
        return _storage_protocol(config)

    def prepare(self, config, client, fence_id: str, snapshot_id: str, target_generation: str,
                target_bundle_id: str | None = None) -> dict:
        source = {"fence_id": fence_id, "snapshot_id": snapshot_id, "target_generation": target_generation}
        if target_bundle_id is not None:
            source["target_bundle_id"] = target_bundle_id
        bound = self._bound(config, client, source)
        protocol = bound.get("storage_identity_protocol", _DEVICE_IDENTITY)
        verify_artifact(self.identity.path, snapshot_id, json.loads(bound["snapshot"]["evidence"]),
                        identity_protocol=protocol)
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "generation_materialize",
            "services": bound["services"], "release_digest": bound["target_identity"]["artifact_digest"],
            "rollback_digest": bound["baseline_identity"].artifact_digest,
            "expected_version": bound["target_identity"]["target_version"], "installation_id": config.installation_id,
            "audience": config.audience, "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + POLICY["deadline_seconds"],
            "target_generation": target_generation, "source_generation": config.generation.id,
            "target_plan_sha256": bound["binding"]["target_spec_sha256"],
            "release_identity_sha256": _sha(canonical(bound["target_identity"])),
            "image_id": bound["target_identity"]["image_id"], "snapshot_id": snapshot_id,
            "snapshot_digest": bound["snapshot"]["digest"],
            "snapshot_manifest_sha256": json.loads(bound["snapshot"]["evidence"])["manifest_sha256"],
            "snapshot_total_bytes": json.loads(bound["snapshot"]["evidence"])["total_bytes"],
            "snapshot_file_count": json.loads(bound["snapshot"]["evidence"])["file_count"],
            "schema_user_version": bound["version"],
            "snapshot_contract_sha256": bound["snapshot"]["intent"]["snapshot_contract_sha256"],
            "source_generation_sha256": bound["fence"]["intent"]["generation_sha256"],
            "fence_id": fence_id, "fence_digest": bound["fence"]["digest"],
            "source_store_identity_sha256": bound["source_store_identity_sha256"],
            "materialization_policy": POLICY, "policy_sha256": _sha(canonical(POLICY)),
            "layout": LAYOUT, "layout_sha256": _sha(canonical({"layout": LAYOUT})),
            "config_sha256": bound["config_sha256"], "trust_sha256": bound["trust_sha256"],
            "materializer_sha256": _SOURCE, "approver_public_key": config.approver_public_key}
        if protocol == _EXT4_IDENTITY:
            intent["storage_identity_protocol"] = protocol
        if target_bundle_id is not None:
            intent["target_bundle_id"] = target_bundle_id
        record = self.journal_factory(config).create(client.id, intent)
        return record | {"materialization_policy": POLICY, "layout": LAYOUT,
                         "launch_authorized": False, "cutover_authorized": False}

    def _check(self, token: str, intent: dict, operation_id: str, *, executing=True):
        config, client = self.identity.authenticate(token)
        if client.id != intent["actor"] or intent["expires_at"] <= time.time():
            raise ValueError("Target-state authorization expired")
        journal = self.journal_factory(config)
        record = journal.get(client.id, operation_id)
        if (record["digest"] != _sha(canonical(intent))
                or record["status"] != ("executing" if executing else record["status"])):
            raise ValueError("Target-state claim changed")
        journal.verify_approval(client.id, operation_id, status="executing")
        bound = self._bound(config, client, intent)
        if (not client.generation_materialize or intent["materializer_sha256"] != _SOURCE
                or intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
                    != bound.get("storage_identity_protocol", _DEVICE_IDENTITY)
                or _sha(Path(__file__).read_bytes()) != _SOURCE
                or intent["policy_sha256"] != _sha(canonical(POLICY))
                or intent["layout_sha256"] != _sha(canonical({"layout": LAYOUT}))
                or intent["config_sha256"] != bound["config_sha256"]
                or intent["trust_sha256"] != bound["trust_sha256"]
                or intent["target_plan_sha256"] != bound["binding"]["target_spec_sha256"]
                or intent["fence_digest"] != bound["fence"]["digest"]
                or intent["source_generation_sha256"] != bound["fence"]["intent"]["generation_sha256"]
                or intent["snapshot_digest"] != bound["snapshot"]["digest"]
                or intent["snapshot_contract_sha256"] != bound["snapshot"]["intent"]["snapshot_contract_sha256"]
                or intent["snapshot_manifest_sha256"] != json.loads(bound["snapshot"]["evidence"])["manifest_sha256"]
                or intent["snapshot_total_bytes"] != json.loads(bound["snapshot"]["evidence"])["total_bytes"]
                or intent["snapshot_file_count"] != json.loads(bound["snapshot"]["evidence"])["file_count"]
                or intent["source_store_identity_sha256"] != bound["source_store_identity_sha256"]
                or intent["release_identity_sha256"] != _sha(canonical(bound["target_identity"]))):
            raise ValueError("Target-state approval no longer matches")
        return config, client, bound, journal

    def _create_volume(self, token, intent, operation_id, nonce, role):
        self._check(token, intent, operation_id)
        identity_protocol = intent.get("storage_identity_protocol", 'device-inode.v1')
        if identity_protocol == 'device-inode.v1':
            volume = self.host.create(intent["installation_id"], intent["target_generation"], nonce, role)
        else:
            volume = self.host.create(intent["installation_id"], intent["target_generation"], nonce, role,
                                      identity_protocol)
        self._check(token, intent, operation_id)
        inspected = self.host.inspect(volume)
        if any(Path(volume["path"]).iterdir()):
            raise ValueError("Target volume is not empty")
        return volume, inspected

    def _copy_tree(self, token, intent, operation_id, source_root: Path, store: dict, volume: dict,
                   target_name: str, remaining: list[int], file_entries: list[dict]) -> dict:
        target_root = Path(volume["path"]) / target_name
        self._check(token, intent, operation_id)
        target_root.mkdir(mode=0o700)
        expected = []
        for relative, metadata, digest in store["entries"]:
            parts = _safe_parts(relative)
            source = source_root.joinpath(*parts)
            target = target_root.joinpath(*parts)
            if not parts:
                if digest is not None or not stat.S_ISDIR(source.lstat().st_mode):
                    raise ValueError("Snapshot store root changed")
                expected.append({"path": ".", "kind": "directory"})
                continue
            if digest is None:
                self._check(token, intent, operation_id)
                target.mkdir(mode=0o700)
                if not stat.S_ISDIR(source.lstat().st_mode):
                    raise ValueError("Snapshot directory changed")
                expected.append({"path": "/".join(parts), "kind": "directory"})
            else:
                parent_info = target.parent.lstat()
                if not stat.S_ISDIR(parent_info.st_mode) or stat.S_ISLNK(parent_info.st_mode):
                    raise ValueError("Target directory identity changed")
                value, size = _copy_file(source, target, digest, remaining[0],
                                         lambda: self._check(token, intent, operation_id))
                remaining[0] -= size
                if remaining[0] < 0:
                    raise ValueError("Target-state byte limit")
                expected.append({"path": "/".join(parts), "kind": "file", "size": size, "sha256": value})
                file_entries.append({"volume_role": "data" if target_name == "media" else "packages",
                                     "store": target_name, "path": "/".join(parts), "size": size,
                                     "sha256": value, **_file_identity(target, intent.get("storage_identity_protocol", _DEVICE_IDENTITY))})
        return {"name": target_name, "kind": "files", "entries": expected}

    def apply(self, token: str, operation_id: str) -> dict:
        config, client = self.identity.authenticate(token)
        record = self.journal_factory(config).get(client.id, operation_id)
        intent = record["intent"]
        bound = self._bound(config, client, intent)
        journal = self.journal_factory(config)
        claim = journal.claim_materialization(client.id, operation_id)
        if claim["status"] != "executing":
            return claim | {"launch_authorized": False, "cutover_authorized": False}
        try:
            self._check(token, intent, operation_id)
            snapshot_evidence = json.loads(bound["snapshot"]["evidence"])
            protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
            verify_artifact(self.identity.path, intent["snapshot_id"], snapshot_evidence, identity_protocol=protocol)
            source_root, manifest = _load_manifest(self.identity.path, intent["snapshot_id"], snapshot_evidence)
            sources = _layout_sources(config, manifest)
            target_dir = self.identity.path.parent / "target-state-materializations"
            self._check(token, intent, operation_id)
            try:
                target_dir.mkdir(mode=0o700)
            except FileExistsError:
                pass
            _private_directory(target_dir)
            publication = target_dir / operation_id
            self._check(token, intent, operation_id)
            publication.mkdir(mode=0o700)
            nonce = intent["nonce"][:32]
            volumes = {}
            volume_summaries = []
            file_entries = []
            for role in ("data", "packages"):
                volume, summary = self._create_volume(token, intent, operation_id, nonce, role)
                volumes[role] = volume
                volume_summaries.append({"role": role, **summary})
            remaining = [POLICY["max_bytes"]]
            copied = []
            db_source = source_root / "state.sqlite3"
            db_target = Path(volumes["data"]["path"]) / "lynewright.sqlite3"
            database = manifest.get("database_sha256")
            db_digest, db_size = _copy_file(db_source, db_target, database, remaining[0],
                                             lambda: self._check(token, intent, operation_id))
            remaining[0] -= db_size
            file_entries.append({"volume_role": "data", "store": "lynewright.sqlite3", "path": "lynewright.sqlite3",
                                 "size": db_size, "sha256": db_digest, **_file_identity(db_target, protocol)})
            with sqlite3.connect(db_target.as_uri() + "?mode=ro", uri=True) as db:
                if (db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                        or db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete"
                        or db.execute("PRAGMA user_version").fetchone()[0] != bound["version"]):
                    raise ValueError("Materialized database verification failed")
            copied.append({"role": "data", **self._copy_tree(token, intent, operation_id, source_root / next(
                store.volume for store in config.snapshot_stores if store.name == "media") / "media",
                sources["media"], volumes["data"], "media", remaining, file_entries)})
            copied.append({"role": "packages", **self._copy_tree(token, intent, operation_id, source_root / next(
                store.volume for store in config.snapshot_stores if store.name == "packages") / "packages",
                sources["packages"], volumes["packages"], "packages", remaining, file_entries)})
            self._check(token, intent, operation_id)
            verify_artifact(self.identity.path, intent["snapshot_id"], snapshot_evidence, identity_protocol=protocol)
            # Persist copied directory entries before publishing their manifest.
            from deployer.management_generation_snapshot import _walk
            for volume in volumes.values():
                directories = [path for path, info in _walk(Path(volume["path"])) if stat.S_ISDIR(info.st_mode)]
                for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
                    _sync_directory(directory)
            raw_manifest = {"protocol": POLICY["protocol"], "operation_id": operation_id,
                "installation_id": intent["installation_id"], "source_generation": intent["source_generation"],
                "target_generation": intent["target_generation"], "target_plan_sha256": intent["target_plan_sha256"],
                "release_identity_sha256": intent["release_identity_sha256"], "image_id": intent["image_id"],
                "source_fence_id": intent["fence_id"], "source_fence_digest": intent["fence_digest"],
                "source_snapshot_id": intent["snapshot_id"], "source_snapshot_digest": intent["snapshot_digest"],
                "source_snapshot_manifest_sha256": intent["snapshot_manifest_sha256"],
                "source_snapshot_total_bytes": intent["snapshot_total_bytes"],
                "source_snapshot_file_count": intent["snapshot_file_count"],
                "snapshot_contract_sha256": intent["snapshot_contract_sha256"],
                "source_store_identity_sha256": intent["source_store_identity_sha256"],
                "schema_user_version": bound["version"], "policy_sha256": intent["policy_sha256"],
                "layout_sha256": intent["layout_sha256"], "volumes": volume_summaries,
                "stores": copied, "files": file_entries, "total_bytes": POLICY["max_bytes"] - remaining[0],
                "file_count": len(file_entries), "launch_authorized": False, "cutover_authorized": False}
            if protocol == _EXT4_IDENTITY:
                raw_manifest["storage_identity_protocol"] = protocol
            if len(file_entries) > POLICY["max_files"]:
                raise ValueError("Target-state file limit")
            for volume in volumes.values():
                self.host.inspect(volume)
            raw = canonical(raw_manifest)
            if len(raw) > 2097152:
                raise ValueError("Target-state manifest limit")
            self._check(token, intent, operation_id)
            fd = os.open(publication / "manifest.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(publication)
            _sync_directory(target_dir)
            _sync_directory(target_dir.parent)
            manifest_sha = _sha(raw)
            evidence = {"operation_id": operation_id, "target_generation": intent["target_generation"],
                "manifest_sha256": manifest_sha, "total_bytes": raw_manifest["total_bytes"],
                "file_count": raw_manifest["file_count"],
                "volume_ids": [volume["name"] for volume in volume_summaries],
                "volume_identity_sha256": _sha(canonical(volume_summaries)),
                "database_sha256": db_digest, "media_sha256": _sha(canonical(copied[0])),
                "packages_sha256": _sha(canonical(copied[1])),
                "launch_authorized": False, "cutover_authorized": False}
            if protocol == _EXT4_IDENTITY:
                self._verify_manifest(config, intent, evidence)
            self._check(token, intent, operation_id)
            return journal.finish_materialization(client.id, operation_id, evidence) | evidence
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            with journal._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE generation_materializations SET phase='uncertain' WHERE operation_id=? AND phase='executing'",
                           (operation_id,))
                db.commit()
            raise

    def _verify_manifest(self, config, intent, evidence) -> dict:
        from deployer.management_generation_snapshot import _walk
        target_dir = self.identity.path.parent / "target-state-materializations" / intent["id"]
        _private_directory(target_dir)
        raw = owned_file(target_dir / "manifest.json", private=True, limit=2097152)
        if _sha(raw) != evidence.get("manifest_sha256"):
            raise ValueError("Target-state manifest changed")
        value = json.loads(raw)
        protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
        if (value.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol
                or protocol != self._target_protocol(config, intent)
                or value.get("operation_id") != intent["id"] or value.get("target_generation") != intent["target_generation"]
                or value.get("installation_id") != intent["installation_id"]
                or value.get("source_generation") != intent["source_generation"]
                or value.get("target_plan_sha256") != intent["target_plan_sha256"]
                or value.get("release_identity_sha256") != intent["release_identity_sha256"]
                or value.get("image_id") != intent["image_id"]
                or value.get("source_fence_id") != intent["fence_id"]
                or value.get("source_fence_digest") != intent["fence_digest"]
                or value.get("source_snapshot_id") != intent["snapshot_id"]
                or value.get("source_snapshot_digest") != intent["snapshot_digest"]
                or value.get("source_snapshot_manifest_sha256") != intent["snapshot_manifest_sha256"]
                or value.get("source_snapshot_total_bytes") != intent["snapshot_total_bytes"]
                or value.get("source_snapshot_file_count") != intent["snapshot_file_count"]
                or value.get("snapshot_contract_sha256") != intent["snapshot_contract_sha256"]
                or value.get("source_store_identity_sha256") != intent["source_store_identity_sha256"]
                or value.get("schema_user_version") != intent["schema_user_version"]
                or value.get("launch_authorized") is not False or value.get("cutover_authorized") is not False
                or value.get("policy_sha256") != intent["policy_sha256"] or value.get("layout_sha256") != intent["layout_sha256"]):
            raise ValueError("Target-state manifest binding changed")
        if (evidence.get("total_bytes") != value.get("total_bytes")
                or evidence.get("file_count") != value.get("file_count")
                or evidence.get("volume_ids") != [item.get("name") for item in value.get("volumes", [])]
                or evidence.get("volume_identity_sha256") != _sha(canonical(value.get("volumes", [])))):
            raise ValueError("Target-state outcome evidence changed")
        # Crash recovery may reconstruct evidence, so compare content to the approved source too.
        _, source_manifest = _load_manifest(self.identity.path, intent["snapshot_id"],
            {"manifest_sha256": intent["snapshot_manifest_sha256"]})
        if source_manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol:
            raise ValueError("Source snapshot storage protocol changed")
        sources = _layout_sources(config, source_manifest)
        expected_files = {("data", "lynewright.sqlite3", "lynewright.sqlite3"): source_manifest["database_sha256"]}
        expected_stores = {}
        for name, role in (("media", "data"), ("packages", "packages")):
            entries = {}
            for relative, _, digest in sources[name]["entries"]:
                path = "/".join(_safe_parts(relative)) or "."
                if path in entries:
                    raise ValueError("Duplicate snapshot entry")
                entries[path] = ("directory", None) if digest is None else ("file", digest)
                if digest is not None:
                    expected_files[(role, name, path)] = digest
            expected_stores[(role, name)] = entries
        actual_stores = {}
        for store in value["stores"]:
            entries = {item["path"]: (item["kind"], item.get("sha256")) for item in store["entries"]}
            if len(entries) != len(store["entries"]):
                raise ValueError("Duplicate target-state entry")
            actual_stores[(store["role"], store["name"])] = entries
        actual_files = {(item["volume_role"], item["store"], item["path"]): item["sha256"] for item in value["files"]}
        if (len(value["stores"]) != 2 or actual_stores != expected_stores
                or len(actual_files) != len(value["files"]) or actual_files != expected_files):
            raise ValueError("Target-state content does not match approved snapshot")
        host = self.host
        volumes = {item["role"]: item for item in value["volumes"]}
        if set(volumes) != {"data", "packages"}:
            raise ValueError("Target-state volumes unavailable")
        roots = {}
        for role, item in volumes.items():
            if (item.get("name") != f"lynewright-{intent['nonce'][:24]}-{role}"
                    or item.get("name") in set(config.generation.volumes)):
                raise ValueError("Target-state volume name is not fresh")
            labels = supervisor._labels(intent["installation_id"], intent["target_generation"], intent["nonce"][:32])
            name = item["name"]
            # Inspection reconstructs the fixed local-volume identity; no manifest path is trusted.
            if protocol == _EXT4_IDENTITY:
                volume = host.resolve(name, labels, item["identity_sha256"], protocol)
            else:
                volume = host.resolve(name, labels, item["identity_sha256"])
            actual = host.inspect(volume)
            if (any(actual.get(key) != item.get(key) for key in
                    ("name", "created_at", "device", "inode", "identity_sha256", "mountpoint_sha256", "driver", "identity_protocol"))
                    or (protocol == _EXT4_IDENTITY and (actual.get("identity_protocol") != protocol
                        or {"device", "inode"} & set(item)))):
                raise ValueError("Target-state volume identity changed")
            roots[role] = Path(volume["path"])
        expected_files = {}
        expected_directories = {}
        expected_inventory = {"data": {"lynewright.sqlite3"}, "packages": set()}
        materialized_size = 0
        for store in value["stores"]:
            role, name = store["role"], store["name"]
            if role not in roots or name not in {"media", "packages"}:
                raise ValueError("Target-state store binding changed")
            base = roots[role] / name
            expected_inventory[role].add(name)
            for item in store["entries"]:
                parts = _safe_parts(item["path"])
                path = base.joinpath(*parts)
                expected_inventory[role].add("/".join([name, *parts]))
                (expected_directories if item["kind"] == "directory" else expected_files)[path] = item
        for entry in value["files"]:
            role, store = entry["volume_role"], entry["store"]
            if role not in roots or store not in {"lynewright.sqlite3", "media", "packages"}:
                raise ValueError("Target-state store binding changed")
            parts = _safe_parts(entry["path"])
            path = roots[role].joinpath(*(([store] if store != "lynewright.sqlite3" else []) + list(parts)))
            info = path.lstat()
            identity = _file_identity(path, protocol)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or any(entry.get(key) != item for key, item in identity.items())
                    or (protocol == _EXT4_IDENTITY and {"device", "inode"} & set(entry))
                    or info.st_size != entry.get("size")
                    or _sha(owned_file(path, private=True, limit=POLICY["max_bytes"])) != entry["sha256"]
                    or _file_identity(path, protocol) != identity):
                raise ValueError("Target-state file changed")
            materialized_size += info.st_size
            if materialized_size > POLICY["max_bytes"]:
                raise ValueError("Target-state byte limit")
            expected_files.pop(path, None)
            expected_inventory[role].add("/".join(([store] if store != "lynewright.sqlite3" else []) + list(parts)))
        if expected_files or any(not p.is_dir() or p.is_symlink() for p in expected_directories):
            raise ValueError("Target-state tree changed")
        stores_by_name = {item["name"]: item for item in value["stores"]}
        database = next((item for item in value["files"] if item["store"] == "lynewright.sqlite3"), None)
        if (database is None or value.get("total_bytes") != materialized_size
                or value.get("file_count") != len(value["files"])
                or evidence.get("database_sha256") != database["sha256"]
                or evidence.get("media_sha256") != _sha(canonical(stores_by_name.get("media")))
                or evidence.get("packages_sha256") != _sha(canonical(stores_by_name.get("packages")))):
            raise ValueError("Target-state manifest totals changed")
        for role, root in roots.items():
            actual = set()
            for path, _ in _walk(root):
                if path != root:
                    actual.add(str(path.relative_to(root)).replace("\\", "/"))
                    if len(actual) > POLICY["max_files"] * 2 + 2:
                        raise ValueError("Target-state inventory limit")
            if actual != expected_inventory[role]:
                raise ValueError("Target-state volume inventory changed")
        dbpath = roots["data"] / "lynewright.sqlite3"
        with sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True) as db:
            if (db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete"
                    or db.execute("PRAGMA user_version").fetchone()[0] != value.get("schema_user_version")):
                raise ValueError("Target-state database changed")
        return value

    def get(self, config, client, operation_id: str) -> dict:
        record = self.journal_factory(config).get(client.id, operation_id)
        intent = record["intent"]
        if intent.get("action") != "generation_materialize":
            raise ValueError("Target-state operation unavailable")
        self._services(config, client)
        if (intent["services"] != sorted(member.service_id for member in config.generation.members)
                or ("target_bundle_id" in intent and not client.storage_identity_adopt)
                or intent.get("storage_identity_protocol", _DEVICE_IDENTITY) != self._target_protocol(config, intent)
                or intent["config_sha256"] != _sha(owned_file(self.identity.path, private=True, limit=65536))):
            raise ValueError("Target-state grants or configuration changed")
        summary = {"launch_authorized": False, "cutover_authorized": False,
                   "replay_forbidden": record["status"] in {"executing", "uncertain", "materialized"}}
        return record | summary

    def verify(self, config, client, operation_id: str) -> dict:
        record = self.get(config, client, operation_id)
        if record["status"] != "materialized":
            raise ValueError("Target-state manifest unavailable")
        bound = self._bound(config, client, record["intent"])
        if (record["intent"]["target_plan_sha256"] != bound["binding"]["target_spec_sha256"]
                or record["intent"]["snapshot_digest"] != bound["snapshot"]["digest"]):
            raise ValueError("Target-state source binding changed")
        verify_artifact(self.identity.path, record["intent"]["snapshot_id"], json.loads(bound["snapshot"]["evidence"]),
                        identity_protocol=self._target_protocol(config, record["intent"]))
        self._verify_manifest(config, record["intent"], json.loads(record["evidence"]))
        return record | json.loads(record["evidence"]) | {"manifest_verified": True}

    def reconcile(self, config, client, operation_id: str) -> dict:
        record = self.get(config, client, operation_id)
        if record["status"] == "materialized":
            return self.verify(config, client, operation_id)
        if record["status"] != "uncertain":
            raise ValueError("Target-state operation is not reconcilable")
        try:
            bound = self._bound(config, client, record["intent"])
            if (record["intent"]["target_plan_sha256"] != bound["binding"]["target_spec_sha256"]
                    or record["intent"]["snapshot_digest"] != bound["snapshot"]["digest"]):
                raise ValueError("Target-state source binding changed")
            verify_artifact(self.identity.path, record["intent"]["snapshot_id"], json.loads(bound["snapshot"]["evidence"]),
                            identity_protocol=self._target_protocol(config, record["intent"]))
            try:
                evidence = json.loads(record["evidence"])
            except (ValueError, TypeError):
                evidence = {}
            if not isinstance(evidence, dict) or not re.fullmatch(r"[a-f0-9]{64}", evidence.get("manifest_sha256", "")):
                evidence = self._evidence_from_manifest(record["intent"])
            self._verify_manifest(config, record["intent"], evidence)
        except (OSError, ValueError, KeyError, TypeError):
            return record | {"claim_held": True, "replay_forbidden": True,
                             "launch_authorized": False, "cutover_authorized": False}
        result = self.journal_factory(config).reconcile_materialization(client.id, operation_id, evidence)
        return result | {"manifest_verified": True, "launch_authorized": False, "cutover_authorized": False}

    def _evidence_from_manifest(self, intent: dict) -> dict:
        path = self.identity.path.parent / "target-state-materializations" / intent["id"] / "manifest.json"
        raw = owned_file(path, private=True, limit=2097152)
        value = json.loads(raw)
        stores = {item["name"]: item for item in value["stores"]}
        database = next(item for item in value["files"] if item["store"] == "lynewright.sqlite3")
        return {"operation_id": intent["id"], "target_generation": intent["target_generation"],
            "manifest_sha256": _sha(raw), "total_bytes": value["total_bytes"], "file_count": value["file_count"],
            "volume_ids": [item["name"] for item in value["volumes"]],
            "volume_identity_sha256": _sha(canonical(value["volumes"])), "database_sha256": database["sha256"],
            "media_sha256": _sha(canonical(stores["media"])), "packages_sha256": _sha(canonical(stores["packages"])),
            "launch_authorized": False, "cutover_authorized": False}


def snapshot_contract_hash(value: dict) -> str:
    return _sha(canonical(value))
