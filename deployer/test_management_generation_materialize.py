import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import management_generation_materialize as materializer
from deployer.management_config import SnapshotStore
from deployer.management_journal import ManagementJournal, canonical, expected_decision


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class FakeTargetVolumes:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir()
        self.created = []
        self.fail_role = None

    def create(self, installation, generation, nonce, role, protocol="device-inode.v1"):
        if self.fail_role == role:
            raise RuntimeError("interrupted volume creation")
        name = f"lynewright-{nonce[:24]}-{role}"
        if any(item["name"] == name for item in self.created):
            raise ValueError("target volume already exists")
        path = self.root / name
        path.mkdir(mode=0o700)
        self.created.append({"name": name, "path": path, "role": role,
                             "labels": {"lynewright.installation": installation,
                                        "lynewright.generation": generation,
                                        "lynewright.reservation": nonce}})
        if protocol != "device-inode.v1":
            self.created[-1]["identity_protocol"] = protocol
        return self.created[-1]

    def inspect(self, volume):
        protocol = volume.get("identity_protocol", "device-inode.v1")
        identity_fields = materializer._file_identity(volume["path"], protocol)
        identity = sha(canonical({"name": volume["name"], **identity_fields, "created": "fixture-created"}))
        if protocol != "device-inode.v1":
            identity_fields = {"identity_protocol": protocol}
        volume["identity"] = identity
        volume["created_at"] = "fixture-created"
        volume["labels"] = volume["labels"]
        return {"name": volume["name"], "created_at": "fixture-created", **identity_fields,
                "identity_sha256": identity,
                "mountpoint_sha256": sha(str(volume["path"]).encode()), "driver": "local"}

    def resolve(self, name, labels, identity, protocol="device-inode.v1"):
        volume = next(item for item in self.created if item["name"] == name)
        if volume["labels"] != labels or volume.get("identity_protocol", "device-inode.v1") != protocol:
            raise ValueError("volume labels changed")
        self.inspect(volume)
        if volume["identity"] != identity:
            raise ValueError("volume identity changed")
        return volume


@pytest.fixture
def approved_materializer(tmp_path, request, monkeypatch):
    protocol = getattr(request, "param", "device-inode.v1")
    v2 = protocol == "lynewright.ext4-storage-object.v2"
    if v2:
        from backend.app import storage_identity
        monkeypatch.setattr(storage_identity, "identity_digest", lambda path: sha(str(path.stat().st_ino).encode()))
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    services = ["api", "ingress", "mcp"]
    generation = SimpleNamespace(id="base", profile="managed-private-v1", volumes=["lynewright-source-data", "lynewright-source-packages"],
        members=[SimpleNamespace(service_id=value) for value in services])
    if v2:
        generation.storage_identity_protocol = protocol
    client = SimpleNamespace(id="operator", generation_materialize=True, generation_snapshot=True,
        generation_fence=True, services=services)
    stores = [SnapshotStore(volume="lynewright-state", name="lynewright.sqlite3", kind="sqlite"),
        SnapshotStore(volume="lynewright-state", name="media", kind="files"),
        SnapshotStore(volume="lynewright-packages", name="packages", kind="files")]
    config = SimpleNamespace(installation_id="install-a", audience="https://management.example/mcp",
        generation=generation, snapshot_stores=stores, approver_public_key=public.hex(),
        release_public_key="1" * 64, builder_public_key="2" * 64)
    config_path = tmp_path / "management.json"
    config_path.write_text("{}", encoding="utf-8")
    config_path.chmod(0o600)

    class Identity:
        path = config_path

        def authenticate(self, token):
            if token != "valid-token":
                raise ValueError("invalid token")
            return config, client

    journal = ManagementJournal(tmp_path / "journal.sqlite3", allowed_services=frozenset(services),
        approver_key=public, installation_id=config.installation_id, audience=config.audience)
    fence_id, snapshot_id = "b" * 32, "a" * 32
    generation_sha = "c" * 64
    fence_intent = {"id": fence_id, "actor": client.id, "action": "generation_fence", "services": services,
        "release_digest": "sha256:" + "0" * 64, "expected_version": "base", "rollback_digest": "sha256:" + "0" * 64,
        "expires_at": int(time.time()) + 3600, "installation_id": config.installation_id, "audience": config.audience,
        "nonce": "d" * 64, "generation_id": "base", "generation_sha256": generation_sha}
    fence = journal.create(client.id, fence_intent)
    decision = expected_decision(fence_intent, fence["digest"], "approve")
    fence = journal.decide(client.id, fence_id, decision, key.sign(canonical(decision)))
    journal.claim(client.id, fence_id)
    observation = {"generation_id": "base", "contract_sha256": generation_sha,
        "scope": "registered-rootless-container-consumers", "cutover_authorized": False,
        "members": {str(index): {"service_id": service, "running": False}
                    for index, service in enumerate(services)}}
    fence = journal.finish_fence(client.id, fence_id, observation)

    snapshot_contract = {"generation_contract": {"id": "base"}, "volume_identity": {"state": "e" * 64},
                         "stores": [store.model_dump() for store in stores]}
    if v2:
        snapshot_contract["generation_contract"]["generation"] = {"storage_identity_protocol": protocol}
    contract_digest = sha(canonical(snapshot_contract))
    snapshot_intent = {"id": snapshot_id, "actor": client.id, "action": "generation_snapshot", "services": services,
        "release_digest": "sha256:" + "0" * 64, "expected_version": "base", "rollback_digest": "sha256:" + "0" * 64,
        "expires_at": int(time.time()) + 3600, "installation_id": config.installation_id, "audience": config.audience,
        "nonce": "f" * 64, "generation_id": "base", "generation_sha256": generation_sha,
        "fence_id": fence_id, "fence_digest": fence["digest"], "snapshot_contract_sha256": contract_digest,
        "snapshot_contract": snapshot_contract}
    snapshot = journal.create(client.id, snapshot_intent)
    decision = expected_decision(snapshot_intent, snapshot["digest"], "approve")
    journal.decide(client.id, snapshot_id, decision, key.sign(canonical(decision)))
    journal.claim_snapshot(client.id, snapshot_id)

    artifact_root = tmp_path / "generation-snapshots" / snapshot_id
    (artifact_root / "lynewright-state" / "media").mkdir(parents=True)
    (artifact_root / "lynewright-packages" / "packages").mkdir(parents=True)
    db_path = artifact_root / "state.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA user_version=3")
        db.execute("CREATE TABLE retained (value TEXT NOT NULL)")
        db.execute("INSERT INTO retained VALUES ('committed source')")
    media_body = b"actual media bytes"
    package_body = b"actual package manifest"
    (artifact_root / "lynewright-state" / "media" / "asset.bin").write_bytes(media_body)
    (artifact_root / "lynewright-packages" / "packages" / "manifest.json").write_bytes(package_body)
    db_body = db_path.read_bytes()
    metadata = None if v2 else []
    entries = lambda body, name: [[".", metadata, None], [name, metadata, sha(body)]]
    manifest = {"database_sha256": sha(db_body), "stores": [
        {"volume": "lynewright-state", "name": "media", "entries": entries(media_body, "asset.bin")},
        {"volume": "lynewright-packages", "name": "packages", "entries": entries(package_body, "manifest.json")}]}
    if v2:
        manifest["storage_identity_protocol"] = protocol
    manifest_raw = canonical(manifest)
    (artifact_root / "manifest.json").write_bytes(manifest_raw)
    evidence = {"operation_id": snapshot_id, "fence_id": fence_id,
        "snapshot_contract_sha256": contract_digest, "manifest_sha256": sha(manifest_raw),
        "total_bytes": len(db_body) + len(media_body) + len(package_body), "file_count": 2,
        "cutover_authorized": False}
    snapshot = journal.finish_snapshot(client.id, snapshot_id, evidence)

    class Fences:
        def get(self, *_):
            return fence

    class Snapshots:
        def get(self, *_):
            return snapshot

        def observe(self, _):
            return {"contract_sha256": generation_sha,
                    "members": {str(index): {"running": False} for index in range(3)}}

    identity = Identity()
    volumes = FakeTargetVolumes(tmp_path / "target-volumes")
    manager = materializer.TargetStateMaterializer(identity, Snapshots(), Fences(), lambda _: journal, volumes)
    target_identity = {"artifact_digest": "sha256:" + "5" * 64, "target_version": "v3",
        "image_id": "sha256:" + "6" * 64, "schema_min": 3, "schema_max": 3, "schema_effect": "none"}
    bound = {"services": services, "fence": fence, "snapshot": snapshot, "manifest_root": artifact_root,
        "manifest": manifest, "sources": {}, "plan": {"release_identity": target_identity},
        "binding": {"target_spec_sha256": "7" * 64}, "spec": {}, "target_identity": target_identity,
        "baseline_identity": SimpleNamespace(artifact_digest="sha256:" + "4" * 64), "version": 3,
        "config_sha256": sha(config_path.read_bytes()), "trust_sha256": "8" * 64,
        "source_contract": snapshot_contract, "source_store_identity_sha256": "9" * 64}
    if v2:
        bound["storage_identity_protocol"] = protocol
    manager._bindings = lambda *_, **__: bound
    record = manager.prepare(config, client, fence_id, snapshot_id, "target-v3")
    decision = expected_decision(record["intent"], record["digest"], "approve")
    approved = journal.decide(client.id, record["id"], decision, key.sign(canonical(decision)))
    return {"manager": manager, "record": approved, "journal": journal, "config": config, "client": client,
        "identity": identity, "volumes": volumes, "artifact_root": artifact_root, "source_manifest": manifest,
        "source_bytes": {"db": db_body, "media": media_body, "packages": package_body}, "tmp": tmp_path,
        "key": key, "fence_id": fence_id, "snapshot_id": snapshot_id, "bound": bound}


@pytest.mark.parametrize("approved_materializer", ["device-inode.v1", "lynewright.ext4-storage-object.v2"],
                         indirect=True, ids=["v1", "v2"])
def test_approved_materialization_copies_verified_state_to_new_volumes(approved_materializer):
    state = approved_materializer
    before = {str(path.relative_to(state["artifact_root"])): sha(path.read_bytes())
              for path in state["artifact_root"].rglob("*") if path.is_file()}
    result = state["manager"].apply("valid-token", state["record"]["id"])
    assert result["status"] == "materialized" and result["launch_authorized"] is False
    assert result["cutover_authorized"] is False and result["manifest_sha256"]
    protocol = state["record"]["intent"].get("storage_identity_protocol")
    if protocol:
        path = state["tmp"] / "target-state-materializations" / state["record"]["id"] / "manifest.json"
        manifest = json.loads(path.read_bytes())
        assert manifest["storage_identity_protocol"] == protocol
        assert all(entry["identity_protocol"] == protocol for entry in manifest["volumes"])
        assert all("identity_sha256" in entry and not {"device", "inode"} & entry.keys()
                   for entry in manifest["volumes"] + manifest["files"])
    data, packages = (item for item in state["volumes"].created if item["role"] in {"data", "packages"})
    data_root, packages_root = Path(data["path"]), Path(packages["path"])
    with sqlite3.connect(data_root / "lynewright.sqlite3") as db:
        assert db.execute("SELECT value FROM retained").fetchone() == ("committed source",)
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
    assert (data_root / "media" / "asset.bin").read_bytes() == state["source_bytes"]["media"]
    assert (packages_root / "packages" / "manifest.json").read_bytes() == state["source_bytes"]["packages"]
    after = {str(path.relative_to(state["artifact_root"])): sha(path.read_bytes())
             for path in state["artifact_root"].rglob("*") if path.is_file()}
    assert after == before
    verified = state["manager"].verify(state["config"], state["client"], state["record"]["id"])
    assert verified["manifest_verified"] is True
    assert len(verified["volume_ids"]) == 2
    assert "manifest.json" not in json.dumps(verified)


@pytest.mark.parametrize("approved_materializer", ["lynewright.ext4-storage-object.v2"], indirect=True)
def test_signed_legacy_materialization_cannot_claim_v2_snapshot(approved_materializer):
    state = approved_materializer
    intent = dict(state["record"]["intent"], id="4" * 32, nonce="5" * 64)
    intent.pop("storage_identity_protocol")
    record = state["journal"].create(state["client"].id, intent)
    decision = expected_decision(intent, record["digest"], "approve")
    state["journal"].decide(state["client"].id, record["id"], decision, state["key"].sign(canonical(decision)))
    with pytest.raises(ValueError, match="source binding changed"):
        state["manager"].apply("valid-token", record["id"])
    assert state["volumes"].created == []


def test_materialization_is_approved_once_and_retains_partial_volumes(approved_materializer, monkeypatch):
    state = approved_materializer
    original = materializer._copy_file
    def interrupt_after_real_copy(*args, **kwargs):
        result = original(*args, **kwargs)
        raise RuntimeError("simulated interruption after a real copy")
    monkeypatch.setattr(materializer, "_copy_file", interrupt_after_real_copy)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        state["manager"].apply("valid-token", state["record"]["id"])
    record = state["journal"].get(state["client"].id, state["record"]["id"])
    assert record["status"] == "uncertain"
    assert len(state["volumes"].created) == 2
    assert any(any(Path(volume["path"]).iterdir()) for volume in state["volumes"].created)
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", state["record"]["id"])


def test_cross_client_and_invalid_authentication_cannot_materialize(approved_materializer):
    state = approved_materializer
    with pytest.raises(ValueError):
        state["manager"].apply("bad-token", state["record"]["id"])
    with pytest.raises(ValueError):
        state["journal"].get("another-client", state["record"]["id"])
    assert state["volumes"].created == []


@pytest.mark.parametrize("relative", ["../outside", "/absolute", "\\\\server\\share", "a/../../b"])
def test_materialization_path_policy_rejects_traversal(relative):
    with pytest.raises(ValueError):
        materializer._safe_parts(relative)


def test_target_file_and_size_changes_refuse_without_replay(approved_materializer):
    state = approved_materializer
    media = state["artifact_root"] / "lynewright-state" / "media" / "asset.bin"
    media.write_bytes(b"tampered")
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "uncertain"
    assert state["volumes"].created == []


def test_revoked_grant_or_changed_plan_refuses_before_first_target_effect(approved_materializer):
    state = approved_materializer
    state["client"].generation_materialize = False
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "uncertain"
    assert state["volumes"].created == []


def test_changed_target_plan_after_approval_leaves_claim_uncertain(approved_materializer):
    state = approved_materializer
    state["bound"]["binding"]["target_spec_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="approval no longer matches"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "uncertain"
    assert state["volumes"].created == []


def test_signature_expiry_and_cross_installation_fail_before_claim(approved_materializer, monkeypatch):
    state = approved_materializer
    import deployer.management_journal as management_journal
    from deployer.management_journal import ManagementJournal
    original_time = time.time()
    monkeypatch.setattr(management_journal.time, "time", lambda: original_time + 10000)
    with pytest.raises(ValueError, match="authorization changed"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["volumes"].created == []
    public = state["key"].public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    other_installation = ManagementJournal(state["journal"].path,
        allowed_services=frozenset(state["client"].services), approver_key=public,
        installation_id="install-b", audience=state["config"].audience)
    with pytest.raises(ValueError, match="Operation unavailable"):
        other_installation.get(state["client"].id, state["record"]["id"])


def test_changed_configuration_digest_refuses_approved_materialization(approved_materializer):
    state = approved_materializer
    path = state["identity"].path
    path.write_text('{"changed":true}', encoding="utf-8")
    original = state["manager"]._bindings
    def rebind(*args, **_kwargs):
        return original(*args) | {"config_sha256": sha(path.read_bytes())}
    state["manager"]._bindings = rebind
    with pytest.raises(ValueError, match="approval no longer matches"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "uncertain"
    assert state["volumes"].created == []


def test_tampered_human_signature_does_not_claim_or_write(approved_materializer):
    state = approved_materializer
    with state["journal"]._db() as db:
        db.execute("UPDATE operations SET signature=? WHERE id=?", (b"x" * 64, state["record"]["id"]))
    with pytest.raises(ValueError, match="signature"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "approved"
    assert state["volumes"].created == []


def test_duplicate_concurrent_claims_reserve_only_one_operation(approved_materializer):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    state = approved_materializer
    barrier = Barrier(2)
    def claim():
        barrier.wait()
        try:
            return state["journal"].claim_materialization(state["client"].id, state["record"]["id"])["status"]
        except ValueError:
            return "denied"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    assert sorted(results) == ["denied", "executing"]
    with state["journal"]._db() as db:
        assert db.execute("SELECT count(*) FROM generation_materializations").fetchone()[0] == 1
    assert state["volumes"].created == []


def test_quota_and_reused_target_volume_refuse_without_copy(approved_materializer):
    state = approved_materializer
    with state["journal"]._db() as db:
        db.executemany("INSERT INTO generation_materializations VALUES(?,?,?,'materialized',1,1,?)",
            [(f"prior-{i}", f"fence-{i}", f"generation-{i}", "a" * 64) for i in range(4)])
    with pytest.raises(ValueError, match="quota"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["volumes"].created == []


def test_interruption_before_volume_creation_is_held_without_replay(approved_materializer):
    state = approved_materializer
    state["volumes"].fail_role = "data"
    with pytest.raises(RuntimeError, match="interrupted volume"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "uncertain"
    reconciled = state["manager"].reconcile(state["config"], state["client"], state["record"]["id"])
    assert reconciled["status"] == "uncertain" and reconciled["replay_forbidden"] is True
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["volumes"].created == []


def test_crash_after_manifest_publication_reconciles_without_recopy(approved_materializer, monkeypatch):
    state = approved_materializer
    def crash(*_):
        raise RuntimeError("crash after publication")
    monkeypatch.setattr(state["journal"], "finish_materialization", crash)
    with pytest.raises(RuntimeError, match="after publication"):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert len(state["volumes"].created) == 2
    assert state["journal"].get(state["client"].id, state["record"]["id"])["status"] == "uncertain"
    result = state["manager"].reconcile(state["config"], state["client"], state["record"]["id"])
    assert result["status"] == "materialized" and result["manifest_verified"]
    assert len(state["volumes"].created) == 2


@pytest.mark.parametrize("store", ["media", "lynewright.sqlite3"])
def test_crash_recovery_rejects_self_consistent_changed_target_content(approved_materializer, monkeypatch, store):
    state = approved_materializer
    operation_id = state["record"]["id"]
    def crash(*_):
        raise RuntimeError("crash after publication")
    monkeypatch.setattr(state["journal"], "finish_materialization", crash)
    with pytest.raises(RuntimeError, match="after publication"):
        state["manager"].apply("valid-token", operation_id)
    path = state["identity"].path.parent / "target-state-materializations" / operation_id / "manifest.json"
    value = json.loads(path.read_bytes())
    entry = next(item for item in value["files"] if item["store"] == store)
    volume = next(item for item in state["volumes"].created if item["role"] == entry["volume_role"])
    target = Path(volume["path"]) / (store if store == "lynewright.sqlite3" else store + "/" + entry["path"])
    if store == "media":
        target.write_bytes(b"X" * target.stat().st_size)
    else:
        with sqlite3.connect(target) as db:
            db.execute("UPDATE retained SET value='different content'")
    entry["sha256"] = sha(target.read_bytes())
    assert target.stat().st_size == entry["size"]
    if store == "media":
        target_store = next(item for item in value["stores"] if item["name"] == store)
        next(item for item in target_store["entries"] if item["kind"] == "file")["sha256"] = entry["sha256"]
    path.write_bytes(canonical(value))
    result = state["manager"].reconcile(state["config"], state["client"], operation_id)
    assert result["status"] == "uncertain" and result["claim_held"]
    assert len(state["volumes"].created) == 2


def test_manifest_publication_syncs_parent_directory(approved_materializer, monkeypatch):
    state = approved_materializer
    calls = []
    monkeypatch.setattr(materializer, "_sync_directory", calls.append)
    state["manager"].apply("valid-token", state["record"]["id"])
    assert calls[-1] == state["identity"].path.parent


def test_fresh_manager_reads_durable_verified_manifest(approved_materializer):
    state = approved_materializer
    state["manager"].apply("valid-token", state["record"]["id"])
    from deployer.management_journal import ManagementJournal
    public = state["key"].public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    journal = ManagementJournal(state["journal"].path, allowed_services=frozenset(state["client"].services),
        approver_key=public, installation_id=state["config"].installation_id, audience=state["config"].audience)
    new_manager = materializer.TargetStateMaterializer(state["identity"], state["manager"].snapshots,
        state["manager"].fences, lambda _: journal, state["volumes"])
    new_manager._bindings = lambda *_, **__: state["bound"]
    readback = new_manager.verify(state["config"], state["client"], state["record"]["id"])
    assert readback["status"] == "materialized" and readback["manifest_verified"]
    assert len(readback["volume_ids"]) == 2


@pytest.mark.parametrize("parent_change", ["fence", "snapshot", "claims"])
def test_reconcile_rechecks_parent_claims_at_commit(approved_materializer, monkeypatch, parent_change):
    state = approved_materializer
    operation_id = state["record"]["id"]
    def crash(*_):
        raise RuntimeError("crash after publication")
    monkeypatch.setattr(state["journal"], "finish_materialization", crash)
    with pytest.raises(RuntimeError, match="after publication"):
        state["manager"].apply("valid-token", operation_id)
    verify = state["manager"]._verify_manifest
    def change_parent_after_verification(*args):
        result = verify(*args)
        intent = state["record"]["intent"]
        with state["journal"]._db() as db:
            if parent_change == "claims":
                db.execute("DELETE FROM service_claims WHERE operation_id=?", (intent["fence_id"],))
            else:
                parent_id = intent["fence_id"] if parent_change == "fence" else intent["snapshot_id"]
                db.execute("UPDATE operations SET status='uncertain' WHERE id=?", (parent_id,))
        return result
    monkeypatch.setattr(state["manager"], "_verify_manifest", change_parent_after_verification)
    with pytest.raises(ValueError, match="fence is no longer held"):
        state["manager"].reconcile(state["config"], state["client"], operation_id)
    assert state["journal"].get(state["client"].id, operation_id)["status"] == "uncertain"
    assert len(state["volumes"].created) == 2


def test_copy_helpers_write_and_verify_real_disposable_tree(tmp_path):
    source = tmp_path / "snapshot-store"
    (source / "nested" / "empty").mkdir(parents=True)
    body = b"copied bytes from retained snapshot"
    (source / "nested" / "asset.bin").write_bytes(body)
    target = tmp_path / "target-volume"
    target.mkdir()
    manager = materializer.TargetStateMaterializer.__new__(materializer.TargetStateMaterializer)
    manager._check = lambda *args, **kwargs: None
    store = {"entries": [[".", [], None], ["nested", [], None], ["nested/empty", [], None],
                          ["nested/asset.bin", [], sha(body)]]}
    remaining, copied = [1024], []
    result = manager._copy_tree("token", {}, "operation", source, store,
                                {"path": str(target)}, "media", remaining, copied)
    assert (target / "media" / "nested" / "asset.bin").read_bytes() == body
    assert (target / "media" / "nested" / "empty").is_dir()
    assert result["entries"][-1]["sha256"] == sha(body)
    assert copied[0]["sha256"] == sha(body) and remaining == [1024 - len(body)]
    with pytest.raises(FileExistsError):
        materializer._copy_file(source / "nested" / "asset.bin", target / "media" / "nested" / "asset.bin",
                                sha(body), 1024, lambda: None)


def test_copy_helpers_refuse_symlink_and_retain_partial_on_bound_failure(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"0123456789")
    destination = tmp_path / "partial.bin"
    with pytest.raises(ValueError, match="byte limit"):
        materializer._copy_file(source, destination, sha(source.read_bytes()), 4, lambda: None)
    assert destination.is_file() and destination.read_bytes() == b""
    link = tmp_path / "link.bin"
    try:
        link.symlink_to(source)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable to this test account")
    with pytest.raises(ValueError, match="Snapshot file identity changed"):
        materializer._copy_file(link, tmp_path / "link-copy.bin", sha(source.read_bytes()), 100, lambda: None)
    assert not (tmp_path / "link-copy.bin").exists()
