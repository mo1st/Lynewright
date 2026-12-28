import contextlib
import copy
import hashlib
import json
import sqlite3
import time

import pytest

from deployer import management_storage_adoption as storage_adoption
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, RestartManager
from deployer.test_management_generation import installed
from deployer.test_management_service import TOKEN


def _preview(generation, config, client, path):
    digest = lambda value: hashlib.sha256(canonical(value)).hexdigest()
    volumes = []
    for index, (role, volume) in enumerate(zip(("data", "packages"), generation.volumes), start=1):
        volumes.append({
            "role": role, "volume": volume, "retained_v1": f"{index:064x}",
            "observed_v1": f"{index:064x}", "legacy_matches": True,
            "proposed_v2": f"{index + 2:064x}",
            "object": {"protocol": storage_adoption.POLICY["identity_protocol"], "filesystem": "ext4",
                       "filesystem_id": f"{index:016x}", "inode": index, "kind": "directory"},
        })
    packet = {
        "protocol": "lynewright.storage-identity-preview.v1",
        "installation_id": config.installation_id, "generation_id": generation.id,
        "actor": client.id, "audience": config.audience,
        "management_config_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "grant_sha256": digest(client.model_dump()),
        "retained_binding_sha256": "c" * 64, "retained_resources_sha256": "d" * 64,
        "inspector_sha256": storage_adoption.INSPECTOR_SOURCE,
        "object_identity_sha256": storage_adoption._OBJECT_SOURCE, "volumes": volumes,
    }
    return {"status": "observation_only", "preview": packet, "preview_sha256": digest(packet),
            "approval_authority": False, "migration_available": False,
            "content_integrity_verified": False, "live_generation_verified": False,
            "journal_modified": False}


@pytest.fixture
def adoption(installed, monkeypatch, tmp_path):
    path, data, key, *_rest, save = installed
    data["generation"]["profile"] = "managed-private-v1"
    data["generation"]["volumes"] = ["lynewright-data", "lynewright-packages"]
    data["generation"]["release_identity"] = {
        "protocol": "lynewright.managed-release-identity.v1", "kind": "baseline",
        "installation_id": "test", "base_registration_sha256": "1" * 64,
        "bundle_id": "2" * 64, "artifact_digest": "sha256:" + "3" * 64,
        "image_id": "sha256:" + "a" * 64, "expected_version": "v1", "target_version": "v1",
        "release_key_sha256": "5" * 64, "builder_key_sha256": "6" * 64,
        "provenance_digest": "sha256:" + "7" * 64,
        "supervisor_min": 1, "supervisor_max": 1, "schema_min": 1, "schema_max": 1,
        "schema_effect": "none",
    }
    data["clients"][0]["storage_identity_adopt"] = True
    save()

    identity = ManagementIdentity(path)
    manager = storage_adoption.StorageAdoptionManager(identity, lambda config: RestartManager(identity, None).journal(config))
    manager.inspector.inspect = lambda token: _preview(identity.configuration().generation,
                                                        *identity.authenticate(token), path)
    valid_preview = manager.inspector.inspect(TOKEN)
    fake_root = tmp_path / "private-generation"
    fake_root.mkdir()
    monkeypatch.setattr("deployer.managed_generation_supervisor._identity",
                        lambda installation, generation: ({}, fake_root))
    monkeypatch.setattr("deployer.management_readiness_refresh.ReadinessRefreshManager.generation_lock",
                        lambda *args: contextlib.nullcontext())
    return {"path": path, "data": data, "key": key, "identity": identity, "manager": manager,
            "inspector": manager.inspector, "valid_preview": valid_preview,
            "journal": manager.journal_factory(identity.configuration()), "save": save}


def _prepare(env):
    return env["manager"].prepare(TOKEN)


def _approve(env, record):
    journal = env["journal"]
    decision = expected_decision(record["intent"], record["digest"], "approve")
    return journal.decide("operator", record["id"], decision,
                          env["key"].sign(canonical(decision)))


def test_migration_preflight_distinguishes_device_drift_from_anchor_replacement(adoption, monkeypatch):
    from deployer.management_storage_migration import preflight

    record = _prepare(adoption)
    _approve(adoption, record)
    adoption["manager"].apply(TOKEN, record["id"])
    changed = copy.deepcopy(adoption["valid_preview"])
    volume = changed["preview"]["volumes"][0]
    volume.update(observed_v1="f" * 64, legacy_matches=False)
    monkeypatch.setattr(adoption["inspector"], "inspect", lambda _: changed)
    result = preflight(adoption["manager"], TOKEN, record["id"])
    assert result["blockers"] == ["legacy_storage_identity_mismatch", "signed_source_fence_required"]
    assert result["activation_authorized"] is False
    assert adoption["journal"].get("operator", record["id"])["status"] == "adopted_not_active"

    volume["object"]["inode"] += 1
    with pytest.raises(ValueError, match="storage anchors changed"):
        preflight(adoption["manager"], TOKEN, record["id"])


@pytest.mark.parametrize("remapped", [False, True])
def test_migration_preflight_requires_stopped_runtime_and_active_fence_claim(adoption, monkeypatch, remapped):
    from deployer import management_storage_migration as migration

    adoption["data"]["clients"][0]["generation_fence"] = True
    adoption["save"]()
    manager, journal = adoption["manager"], adoption["journal"]
    record = _prepare(adoption)
    _approve(adoption, record)
    manager.apply(TOKEN, record["id"])
    config = adoption["identity"].configuration()
    contract = migration.contract_value(config)
    fence_contract = contract | {"adapter_sha256": migration._LEGACY_FENCE_ADAPTER} if remapped else contract
    if remapped:
        changed = copy.deepcopy(adoption["valid_preview"])
        changed["preview"]["volumes"][0].update(observed_v1="f" * 64, legacy_matches=False)
        monkeypatch.setattr(adoption["inspector"], "inspect", lambda _: changed)
    fence_intent = {
        "id": "b" * 32, "actor": "operator", "action": "generation_fence",
        "services": record["intent"]["services"], "release_digest": "sha256:" + "0" * 64,
        "rollback_digest": "sha256:" + "0" * 64, "expected_version": config.generation.id,
        "installation_id": config.installation_id, "audience": config.audience,
        "nonce": "e" * 64, "expires_at": int(time.time()) + 300,
        "generation_id": config.generation.id, "generation_sha256": migration.sha(fence_contract),
    }
    fence = journal.create("operator", fence_intent)
    _approve(adoption, fence)
    journal.claim("operator", fence["id"])
    observed = {
        "generation_id": config.generation.id, "contract_sha256": migration.sha(contract),
        "members": {member.container_id: {"service_id": member.service_id, "running": False}
                    for member in config.generation.members},
        "scope": "registered-rootless-container-consumers", "cutover_authorized": False,
    }
    journal.finish_fence("operator", fence["id"], observed | {"contract_sha256": fence_intent["generation_sha256"]})
    def observe(host, _config, *, include_paths=False):
        assert isinstance(host, migration._AttestedSourceHost) is remapped
        return observed | ({"_volume_paths": {}} if include_paths else {})
    monkeypatch.setattr(migration.GenerationHost, "observe", observe)
    if remapped:
        monkeypatch.setattr(migration._AttestedSourceHost, "volume_paths", {}, raising=False)
    result = migration.preflight(manager, TOKEN, record["id"], fence["id"])
    assert result["status"] == "source_verified"
    assert result["legacy_storage_remapped"] is remapped
    assert result["fence_sha256"] == fence["digest"] and result["activation_authorized"] is False

    next(iter(observed["members"].values()))["running"] = True
    with pytest.raises(ValueError, match="not fenced"):
        migration.preflight(manager, TOKEN, record["id"], fence["id"])
    with journal._db() as db:
        db.execute("DELETE FROM service_claims WHERE operation_id=? AND service=?",
                   (fence["id"], fence_intent["services"][0]))
    with pytest.raises(ValueError, match="fence claim changed"):
        migration.preflight(manager, TOKEN, record["id"], fence["id"])


def test_remapped_host_checks_signed_storage_objects_and_retained_bindings(adoption, monkeypatch, tmp_path):
    from deployer import management_storage_migration as migration

    config = adoption["identity"].configuration()
    anchor = migration._anchor(adoption["valid_preview"]["preview"])
    supervisor = migration.supervisor
    registration = {"image_id": config.generation.release_identity.image_id}
    binding = {"registration": registration, "supervisor_sha256": supervisor._SOURCE,
               "config_sha256": "e" * 64, "nonce": "f" * 32}
    resources = {"network": config.generation.networks[0], "network_id": "b" * 64,
                 **{m.role: m.container_id for m in config.generation.members if m.role != "ingress"}}
    paths = {}
    for item in anchor["volumes"]:
        resources[item["role"]] = item["volume"]
        resources[item["role"] + "_identity"] = item["retained_v1"]
        paths[item["volume"]] = tmp_path / item["volume"]
    anchor.update(retained_binding_sha256=migration.sha(binding), retained_resources_sha256=migration.sha(resources))

    def journal(*_args, **_kwargs):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE generations(installation,generation,phase,binding,resources)")
        db.execute("INSERT INTO generations VALUES(?,?,?,?,?)",
                   (config.installation_id, config.generation.id, "running", json.dumps(binding), json.dumps(resources)))
        return db

    monkeypatch.setattr(supervisor, "_journal", journal)
    monkeypatch.setattr(supervisor, "_identity", lambda *_: (registration, tmp_path))
    monkeypatch.setattr(supervisor, "_configuration", lambda *_: (None, binding["config_sha256"], {}))
    monkeypatch.setattr(supervisor, "baseline_release_identity", lambda *_: config.generation.release_identity)
    monkeypatch.setattr(supervisor, "_observe_network", lambda *_: None)
    monkeypatch.setattr(supervisor, "_guard", lambda *_: None)
    by_name = {item["volume"]: item for item in anchor["volumes"]}
    def observe_volume(name, _labels, expected, *, identity_protocol):
        assert expected == by_name[name]["proposed_v2"]
        assert identity_protocol == migration.storage_identity.PROTOCOL
        return str(paths[name]), expected
    monkeypatch.setattr(supervisor, "_observe_volume", observe_volume)
    monkeypatch.setattr(migration.storage_identity, "observe", lambda path: by_name[path.name]["object"])
    host = migration._AttestedSourceHost(anchor)
    host._verify_managed(config)
    assert host.volume_paths == {name: str(path) for name, path in paths.items()}
    observe_object = migration.storage_identity.observe
    monkeypatch.setattr(migration.storage_identity, "observe", lambda path: observe_object(path) | {"inode": 999})
    with pytest.raises(ValueError, match="storage object changed"):
        host._verify_managed(config)
    resources["network_id"] = "c" * 64
    with pytest.raises(ValueError, match="generation binding changed"):
        host._verify_managed(config)


def test_prepare_binds_distinct_grant_and_exact_approval(adoption):
    env = adoption
    manager = env["manager"]
    record = _prepare(env)
    intent = record["intent"]
    assert intent["action"] == "storage_identity_adopt"
    assert intent["preview"]["grant_sha256"] == storage_adoption.sha(env['identity'].authenticate(TOKEN)[1].model_dump())
    assert intent["preview"]["management_config_sha256"] == hashlib.sha256(env['path'].read_bytes()).hexdigest()
    _approve(env, record)
    assert manager.apply(TOKEN, record["id"])["status"] == "adopted_not_active"
    changed = copy.deepcopy(intent)
    changed["preview"]["grant_sha256"] = "e" * 64
    with pytest.raises(ValueError):
        manager.check(TOKEN, changed)


def test_release_identity_for_another_installation_is_rejected(adoption):
    intent = _prepare(adoption)["intent"]
    foreign = copy.deepcopy(intent)
    foreign["generation_contract"]["release_identity"]["installation_id"] = "elsewhere"
    foreign["generation_sha256"] = storage_adoption.sha(foreign["generation_contract"])
    with pytest.raises(ValueError):
        storage_adoption.validate_adoption(foreign)


def test_journal_rejects_wrong_embedded_approver_even_with_valid_signature(adoption):
    env = adoption
    intent = copy.deepcopy(_prepare(env)["intent"])
    intent.update(id="f" * 32, nonce="e" * 64, approver_public_key="8" * 64)
    record = env["journal"].create("operator", intent)
    _approve(env, record)
    with pytest.raises(ValueError):
        env["journal"].append_storage_attestation("operator", record["id"], lambda: None)


def test_direct_duplicate_append_returns_same_verified_attestation(adoption):
    env = adoption
    record = _prepare(env)
    _approve(env, record)
    first = env["journal"].append_storage_attestation("operator", record["id"], lambda: None)
    second = env["journal"].append_storage_attestation("operator", record["id"], lambda: None)
    assert first["status"] == second["status"] == "adopted_not_active"
    assert first["evidence"] == second["evidence"]
    with sqlite3.connect(env["journal"].path) as db:
        assert db.execute("select count(*) from storage_anchor_attestations").fetchone()[0] == 1


def test_apply_is_append_only_inactive_and_readable_from_fresh_manager(adoption):
    env = adoption
    before_config = env["path"].read_bytes()
    record = _prepare(env)
    _approve(env, record)
    result = env["manager"].apply(TOKEN, record["id"])
    assert result["status"] == "adopted_not_active"
    assert result["activation_authorized"] is False
    assert result["live_records_modified"] is False
    assert "claim" not in result and "migration" not in result
    assert env["path"].read_bytes() == before_config
    with sqlite3.connect(env["journal"].path) as db:
        assert db.execute("select count(*) from service_claims").fetchone()[0] == 0
        assert db.execute("select count(*) from storage_anchor_attestations").fetchone()[0] == 1
        assert db.execute("select count(*) from generation_materializations").fetchone()[0] == 0
    fresh = storage_adoption.StorageAdoptionManager(
        env["identity"], lambda config: RestartManager(env["identity"], None).journal(config))
    fresh.inspector.inspect = env["manager"].inspector.inspect
    readback = fresh.get(TOKEN, record["id"])
    assert readback["status"] == "adopted_not_active"
    assert readback["activation_authorized"] is False and readback["live_records_modified"] is False
    assert fresh.reconcile(TOKEN, record["id"])["replayed"] is False


def test_duplicate_operation_and_second_generation_attestation_are_refused(adoption):
    env = adoption
    first = _prepare(env)
    _approve(env, first)
    assert env["manager"].apply(TOKEN, first["id"])["status"] == "adopted_not_active"
    assert env["manager"].apply(TOKEN, first["id"])["status"] == "adopted_not_active"
    with pytest.raises(ValueError, match="already attested"):
        second = _prepare(env)
        _approve(env, second)
        env["manager"].apply(TOKEN, second["id"])


def test_conflicting_service_claim_blocks_append(adoption):
    env = adoption
    record = _prepare(env)
    _approve(env, record)
    with sqlite3.connect(env["journal"].path) as db:
        db.execute("insert into service_claims values (?, ?)", ("api", "occupied"))
    with pytest.raises(ValueError, match="conflicts with an active service claim"):
        env["manager"].apply(TOKEN, record["id"])
    assert env["journal"].get("operator", record["id"])["status"] == "approved"


def test_concurrent_approvals_cannot_claim_one_generation_twice(adoption):
    from concurrent.futures import ThreadPoolExecutor

    env = adoption
    records = [_prepare(env), _prepare(env)]
    for record in records:
        _approve(env, record)

    def apply(record):
        try:
            return env["manager"].apply(TOKEN, record["id"])["status"]
        except ValueError:
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(apply, records))
    assert outcomes.count("adopted_not_active") == 1
    assert outcomes.count("refused") == 1
    with sqlite3.connect(env["journal"].path) as db:
        assert db.execute("select count(*) from storage_anchor_attestations").fetchone()[0] == 1


def test_before_commit_failure_rolls_back_attestation(adoption, monkeypatch):
    env = adoption
    record = _prepare(env)
    _approve(env, record)
    calls = 0
    def fail_before_commit(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("drift")
    monkeypatch.setattr(env["manager"], "check", fail_before_commit)
    with pytest.raises(ValueError, match="drift"):
        env["manager"].apply(TOKEN, record["id"])
    with sqlite3.connect(env["journal"].path) as db:
        assert db.execute("select count(*) from storage_anchor_attestations").fetchone()[0] == 0
    assert env["journal"].get("operator", record["id"])["status"] == "approved"


def test_current_drift_and_expired_approval_block_apply(adoption, monkeypatch):
    env = adoption
    drift = _prepare(env)
    _approve(env, drift)
    env["manager"].inspector.inspect = lambda token: {**env["valid_preview"], "preview": {}}
    with pytest.raises(ValueError, match="observations changed"):
        env["manager"].apply(TOKEN, drift["id"])

    env["manager"].inspector.inspect = lambda token: _preview(env["identity"].configuration().generation,
                                                                *env["identity"].authenticate(token), env['path'])
    expired = _prepare(env)
    _approve(env, expired)
    future = int(time.time()) + 301
    monkeypatch.setattr(storage_adoption.time, "time", lambda: future)
    with pytest.raises(ValueError):
        env["manager"].apply(TOKEN, expired["id"])
