import json
import threading
import time
from types import SimpleNamespace

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import management_generation_launch as launch
from deployer import management_generation_recovery as recovery
from deployer.management_journal import canonical, expected_decision
from deployer.test_management_generation_launch import _approved_launch, _test_launcher
from deployer.test_management_generation_materialize import approved_materializer


def _source_registry(state):
    protocol = getattr(state["config"].generation, "storage_identity_protocol", None)
    roles = ("api", "ingress", "mcp")
    members = [SimpleNamespace(role=role, service_id=role, container_id=str(index + 1) * 64,
        image_id="sha256:" + "1" * 64, runtime_sha256=str(index + 4) * 64) for index, role in enumerate(roles)]
    state["config"].generation = SimpleNamespace(id="base", profile="managed-private-v1",
        release_identity=SimpleNamespace(image_id="sha256:" + "1" * 64), members=members,
        volumes=["lynewright-source-data", "lynewright-source-packages"], networks=["lynewright-source-net"])
    if protocol:
        state["config"].generation.storage_identity_protocol = protocol
    state["client"].generation_target_retire = True
    state["client"].generation_source_resume = True
    state["client"].services = ["api", "ingress", "mcp"]
    return {member.role: member.container_id for member in members}


class Runtime:
    def __init__(self):
        self.running = {}
        self.effects = []
        self.volumes = None

    def create(self, *, role, **kwargs):
        cid = ("a" if role == "api" else "b") * 64
        self.running[cid] = False
        return cid

    def start(self, cid):
        self.running[cid] = True

    def inspect(self, cid, **kwargs):
        if cid not in self.running or kwargs["generation"] != "target-v3" or kwargs["role"] not in {"api", "mcp"}:
            raise ValueError("unowned target")
        if kwargs.get("running") is not None and self.running[cid] is not kwargs["running"]:
            raise ValueError("unexpected state")
        return {"container_id": cid, "running": self.running[cid]}

    def readiness(self, cid, role, key, nonce, protocol="device-inode.v1"):
        return {"role": role, **launch._store_identities(self.volumes, protocol), "identity_probe": True}

    def assert_no_consumers(self, volumes, allowed_ids=frozenset()):
        assert set(self.running) <= set(allowed_ids) if allowed_ids else not self.running
        self.volumes = volumes


class SourceHost:
    def __init__(self, source):
        self.running = {cid: False for cid in source.values()}
        self.source = source

    def observe(self, config):
        assert config.generation.profile == "managed-private-v1"
        return {"members": {cid: {"role": role, "running": self.running[cid]}
                            for role, cid in self.source.items()}}


@pytest.fixture
def approved_recovery(approved_materializer, monkeypatch):
    state = approved_materializer
    state["identity"].configuration = lambda: state["config"]
    source = _source_registry(state)
    monkeypatch.setattr(recovery, "contract_digest", lambda config: "c" * 64)
    monkeypatch.setattr(recovery, "_trust_digest", lambda config: "8" * 64)
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    record = _approved_launch(state, materialized)
    runtime = Runtime()
    launches = _test_launcher(state, materialized, runtime, monkeypatch)
    # The trusted launcher used by the recovery observer is exercised with exact saved IDs.
    monkeypatch.setattr(recovery, "_environment", lambda *args: {"LYNEWRIGHT_ENV": "production"})
    launch_result = launches.apply("valid-token", record["id"])
    assert launch_result["status"] == "verified"
    host = SourceHost(source)
    def configuration(root, installation):
        return (state["tmp"] / "private.env", state["bound"]["config_sha256"],
                {"LYNEWRIGHT_MANAGED_READINESS_KEY": "test-readiness-key"})
    monkeypatch.setattr(supervisor, "_identity", lambda installation, generation: ({"image_id": "sha256:" + "1" * 64}, state["tmp"]))
    monkeypatch.setattr(supervisor, "_configuration", configuration)
    monkeypatch.setattr(supervisor, "_run", lambda args, **kwargs: _effect(args, runtime, host))
    manager = recovery.GenerationRecoveryManager(state["identity"], host, launches,
        lambda config: state["journal"], source_health=lambda *_: {"status": "identity_verified",
            "mcp_authenticated": False, "database_identity_sha256": "d" * 64, "stores_sha256": "e" * 64})
    return state | {"source": source, "host": host, "runtime": runtime, "launches": launches,
                    "manager": manager, "launch_record": launch_result}


def _effect(args, runtime, host):
    if args[0] == "stop" and len(args) == 3 and args[1] == "--time=30" and args[2] in runtime.running:
        runtime.effects.append(("stop", args[2]))
        runtime.running[args[2]] = False
    elif args[0] == "start" and len(args) == 2 and args[1] in host.running:
        runtime.effects.append(("start", args[1]))
        host.running[args[1]] = True
    else:
        raise ValueError("unexpected fixed runtime operation")
    return b""


def _approve(state, record):
    decision = expected_decision(record["intent"], record["digest"], "approve")
    return state["journal"].decide(state["client"].id, record["id"], decision,
        state["key"].sign(canonical(decision)))


@pytest.mark.parametrize("approved_materializer", ["lynewright.ext4-storage-object.v2"], indirect=True)
def test_released_cross_protocol_retirement_is_readonly_signed_history(approved_recovery, monkeypatch):
    from deployer import management_storage_migration as migration
    from deployer import management_storage_fence_release as release

    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    config, client = state["config"], state["client"]
    action = "generation_target_retire"
    record = manager.prepare_retire(config, client, state["launch_record"]["id"])
    _approve(state, record)
    record = manager.apply("valid-token", record["id"], action)
    def save_signed(intent, status):
        digest = recovery._sha(canonical(intent))
        decision = expected_decision(intent, digest, "approve")
        with journal._db() as db:
            db.execute("UPDATE operations SET intent=?,digest=?,decision=?,signature=?,status=? WHERE id=?",
                (canonical(intent).decode(), digest, canonical(decision).decode(),
                 state["key"].sign(canonical(decision)), status, intent["id"]))
        return digest

    # Model retained cross-protocol history with independently signed, fully validated rows.
    fence = journal.get(client.id, state["fence_id"])["intent"] | {
        "action": "storage_migration_fence", "attestation_id": "e" * 32,
        "attestation_sha256": "a" * 64, "anchor_sha256": "b" * 64,
        "observation_sha256": "d" * 64, "management_config_sha256": "e" * 64,
        "grant_sha256": "f" * 64, "verifier_sha256": migration._SOURCE,
        "approver_public_key": config.approver_public_key, "policy": migration.FENCE_POLICY}
    fence_digest = save_signed(fence, "fenced")
    with journal._db() as db:
        db.execute("UPDATE operations SET evidence=? WHERE id=?",
            (canonical(journal._migration_fence_evidence(fence)).decode(), fence["id"]))
    parent = journal.get(client.id, record["intent"]["parent_launch_id"])["intent"]
    materialized = journal.get(client.id, parent["materialization_id"])["intent"] | {
        "target_bundle_id": "7" * 64, "fence_digest": fence_digest}
    materialized_digest = save_signed(materialized, "materialized")
    parent = parent | {"fence_digest": fence_digest, "materialization_digest": materialized_digest}
    parent_digest = save_signed(parent, "retired")
    record["intent"] |= {"fence_digest": fence_digest, "parent_launch_digest": parent_digest}
    save_signed(record["intent"], "verified")
    config.generation.storage_identity_protocol = "device-inode.v1"
    client.storage_identity_adopt = True
    release_intent = fence | {"id": "6" * 32, "nonce": "6" * 64,
        "action": "storage_migration_fence_release", "policy": release.RELEASE_POLICY,
        "verifier_sha256": release._SOURCE, "fence_id": fence["id"], "fence_sha256": fence_digest}
    release_record = journal.create(client.id, release_intent)
    _approve(state, release_record)
    assert journal.commit_migration_fence_release(client.id, release_record["id"], lambda _: None)["status"] == "released"
    assert journal.verify_migration_fence_release(client.id, release_record["id"])
    def unexpected_effect(*args, **kwargs):
        raise AssertionError("Historical recovery must not perform a host action")
    monkeypatch.setattr(supervisor, "_run", unexpected_effect)

    for source in (recovery._SOURCE, recovery._RETIRE_HISTORY_RECOVERY):
        intent = dict(record["intent"], recovery_sha256=source)
        save_signed(intent, "verified")
        before = journal.get(client.id, record["id"])
        assert manager.get(config, client, record["id"], action)["replay_forbidden"]
        assert manager.verify(config, client, record["id"], action)["target_stopped_verified"]
        assert journal.get(client.id, record["id"]) == before
        with pytest.raises(ValueError):
            manager.prepare_retire(config, client, intent["parent_launch_id"])
        with pytest.raises(ValueError):
            manager.prepare_resume(config, client, intent["parent_launch_id"], record["id"])
        with pytest.raises(ValueError):
            manager.apply("valid-token", record["id"], action)
        for status in ("pending", "approved", "uncertain"):
            save_signed(intent, status)
            with pytest.raises(ValueError):
                manager.get(config, client, record["id"], action)
            with pytest.raises(ValueError):
                manager.verify(config, client, record["id"], action)
            with pytest.raises(ValueError):
                manager.apply("valid-token", record["id"], action)
            with pytest.raises(ValueError):
                manager.reconcile("valid-token", record["id"], action)
            if status == "pending":
                decision = expected_decision(intent, recovery._sha(canonical(intent)), "approve")
                with pytest.raises(ValueError):
                    manager.decide("valid-token", action, record["id"], "approve",
                        state["key"].sign(canonical(decision)).hex())
        save_signed(intent, "verified")

    for read in (manager.get, manager.verify):
        config_bytes = state["identity"].path.read_bytes()
        try:
            state["identity"].path.write_bytes(b'{"changed":true}')
            with pytest.raises(ValueError, match="authorization changed"):
                read(config, client, record["id"], action)
        finally:
            state["identity"].path.write_bytes(config_bytes)
        with monkeypatch.context() as changed:
            changed.setattr(recovery, "_trust_digest", lambda _: "f" * 64)
            with pytest.raises(ValueError, match="authorization changed"):
                read(config, client, record["id"], action)
        with monkeypatch.context() as changed:
            changed.setattr(manager.launches.runtime, "inspect", lambda *args, **kwargs: {"running": True})
            with pytest.raises(ValueError, match="not stopped"):
                read(config, client, record["id"], action)
        with monkeypatch.context() as changed:
            changed.setattr(client, "services", [])
            with pytest.raises(ValueError):
                read(config, client, record["id"], action)
        with monkeypatch.context() as changed:
            changed.setattr(recovery, "_SOURCE", "f" * 64)
            with pytest.raises(ValueError, match="authorization changed"):
                read(config, client, record["id"], action)
        resources = journal.get_generation_launch(parent["id"])["resources"]
        try:
            with journal._db() as db:
                db.execute("UPDATE generation_launches SET resources=? WHERE operation_id=?",
                    (canonical(resources | {"changed": True}).decode(), parent["id"]))
            with pytest.raises(ValueError, match="resource binding changed"):
                read(config, client, record["id"], action)
        finally:
            with journal._db() as db:
                db.execute("UPDATE generation_launches SET resources=? WHERE operation_id=?",
                    (canonical(resources).decode(), parent["id"]))

    save_signed(dict(record["intent"], recovery_sha256="f" * 64), "verified")
    with pytest.raises(ValueError, match="authorization changed"):
        manager.get(config, client, record["id"], action)
    save_signed(dict(record["intent"], recovery_sha256=recovery._RETIRE_HISTORY_RECOVERY), "verified")
    with journal._db() as db:
        db.execute("UPDATE operations SET signature=? WHERE id=?", (b"x" * 64, record["id"]))
    with pytest.raises(ValueError, match="Invalid parent approval"):
        manager.get(config, client, record["id"], action)


def test_exact_predecessor_launcher_can_only_be_retired_with_a_fresh_signature(approved_recovery, monkeypatch):
    state = approved_recovery
    manager = state["manager"]
    parent = state["launch_record"]
    original_digest = parent["digest"]
    prior_source = parent["intent"]["launcher_sha256"]
    assert "9c8dd9cd63ce6a55cb7b7fc5467c258fe2bd88764b59ae7909e0e7ecea8e79c0" in recovery._RETIRE_ONLY_LAUNCHERS
    # Treat the legitimately signed fixture as the supported predecessor of a newer verifier.
    monkeypatch.setattr(recovery, "_RETIRE_ONLY_LAUNCHERS", frozenset({prior_source}))
    monkeypatch.setattr(manager, "launches_source_sha", lambda: "f" * 64)
    retire = manager.prepare_retire(state["config"], state["client"], parent["id"])
    assert retire["intent"]["parent_launch_digest"] == original_digest
    with pytest.raises(ValueError):
        manager.apply("valid-token", retire["id"], "generation_target_retire")
    assert not state["runtime"].effects
    _approve(state, retire)
    assert manager.apply("valid-token", retire["id"], "generation_target_retire")["status"] == "verified"
    assert manager.verify(state["config"], state["client"], retire["id"],
                          "generation_target_retire")["target_stopped_verified"]
    with pytest.raises(ValueError, match="binding changed"):
        manager.prepare_resume(state["config"], state["client"], parent["id"], retire["id"])
    assert state["journal"].get(state["client"].id, parent["id"])["digest"] == original_digest
    assert all(effect == "stop" for effect, _ in state["runtime"].effects)


def test_unrecognized_predecessor_launcher_is_rejected_for_retirement(approved_recovery, monkeypatch):
    state = approved_recovery
    manager = state["manager"]
    monkeypatch.setattr(manager, "launches_source_sha", lambda: "f" * 64)
    monkeypatch.setattr(recovery, "_RETIRE_ONLY_LAUNCHERS", frozenset({"e" * 64}))
    with pytest.raises(ValueError, match="binding changed"):
        manager.prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    assert not state["runtime"].effects


@pytest.mark.parametrize("approved_materializer", ["device-inode.v1", "lynewright.ext4-storage-object.v2"],
                         indirect=True, ids=["v1", "v2"])
def test_signed_target_retire_then_exact_source_resume_keeps_ingress_stopped(approved_recovery):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    launch_record = state["launch_record"]
    source_fence = journal.get(state["client"].id, state["fence_id"])
    launch_history = journal.get(state["client"].id, launch_record["id"])
    launch_state = journal.get_generation_launch(launch_record["id"])
    # A newly enabled recovery grant may use current config approval without changing signed parent history.
    state["identity"].path.write_text('{"generation_target_retire":true,"generation_source_resume":true}', encoding="utf-8")
    state["identity"].path.chmod(0o600)
    retire = manager.prepare_retire(state["config"], state["client"], launch_record["id"])
    assert retire["intent"].get("storage_identity_protocol") == launch_record["intent"].get("storage_identity_protocol")
    assert retire["intent"]["parent_launch_digest"] == launch_record["digest"]
    assert retire["intent"]["parent_resources_sha256"] == recovery._sha(canonical(launch_state["resources"]))
    _approve(state, retire)
    stopped = manager.apply("valid-token", retire["id"], "generation_target_retire")
    assert stopped["status"] == "verified"
    assert {cid for kind, cid in state["runtime"].effects if kind == "stop"} == set(launch_state["resources"]["members"].values())
    assert state["journal"].get(state["client"].id, launch_record["id"])["evidence"] == launch_history["evidence"]
    assert state["journal"].get(state["client"].id, state["fence_id"])["evidence"] == source_fence["evidence"]
    assert manager.verify(state["config"], state["client"], retire["id"], "generation_target_retire")["target_stopped_verified"]

    resume = manager.prepare_resume(state["config"], state["client"], launch_record["id"], retire["id"])
    assert resume["intent"].get("storage_identity_protocol") == retire["intent"].get("storage_identity_protocol")
    _approve(state, resume)
    result = manager.apply("valid-token", resume["id"], "generation_source_resume")
    assert result["status"] == "verified"
    assert [kind for kind, _ in state["runtime"].effects] == ["stop", "stop", "start", "start"]
    assert state["host"].running[state["source"]["api"]] is True
    assert state["host"].running[state["source"]["mcp"]] is True
    assert state["host"].running[state["source"]["ingress"]] is False
    assert json.loads(result["evidence"])["public_traffic_restored"] is False
    assert journal.get(state["client"].id, state["fence_id"])["status"] == "resumed"
    with journal._db() as db:
        assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 0
    assert manager.verify(state["config"], state["client"], resume["id"], "generation_source_resume")["public_traffic_restored"] is False
    with pytest.raises(ValueError):
        manager.apply("valid-token", retire["id"], "generation_target_retire")
    with pytest.raises(ValueError):
        manager.apply("valid-token", resume["id"], "generation_target_retire")
    assert len(state["runtime"].effects) == 4


def test_recovery_claim_is_atomic_and_concurrent_duplicate_has_no_second_effect(approved_recovery):
    state = approved_recovery
    record = state["manager"].prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, record)
    errors = []
    def claim():
        try:
            state["journal"].claim_generation_retire(state["client"].id, record["id"],
                state["journal"].get_generation_launch(state["launch_record"]["id"])["resources"])
        except ValueError as exc:
            errors.append(str(exc))
    threads = [threading.Thread(target=claim) for _ in range(2)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(errors) == 1
    assert not state["runtime"].effects


def test_tampered_signature_expired_and_wrong_route_fail_before_effect(approved_recovery, monkeypatch):
    state = approved_recovery
    record = state["manager"].prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, record)
    with state["journal"]._db() as db:
        db.execute("UPDATE operations SET signature=? WHERE id=?", (b"x" * 64, record["id"]))
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", record["id"], "generation_target_retire")
    assert not state["runtime"].effects

    other = state["manager"].prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", other["id"], "generation_source_resume")
    assert not state["runtime"].effects


def test_reconciliation_observes_partial_stopped_state_without_more_effects(approved_recovery):
    state = approved_recovery
    record = state["manager"].prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, record)
    state["journal"].claim_generation_retire(state["client"].id, record["id"],
        state["journal"].get_generation_launch(state["launch_record"]["id"])["resources"])
    state["runtime"].running["a" * 64] = False
    state["journal"].update_generation_recovery(state["client"].id, record["id"], "stopped_api",
        state["journal"].get_generation_launch(state["launch_record"]["id"])["resources"])
    state["journal"].mark_uncertain(state["client"].id, record["id"])
    result = state["manager"].reconcile("valid-token", record["id"], "generation_target_retire")
    assert result["status"] == "uncertain" and result["claim_held"] and result["replay_forbidden"]
    assert not state["runtime"].effects


def test_source_health_failure_keeps_fence_and_never_replays(approved_recovery):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    retire = manager.prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, retire)
    manager.apply("valid-token", retire["id"], "generation_target_retire")
    manager.source_health = lambda *_: {"status": "unavailable", "mcp_authenticated": False}
    resume = manager.prepare_resume(state["config"], state["client"], state["launch_record"]["id"], retire["id"])
    _approve(state, resume)
    with pytest.raises(ValueError, match="Private source health"):
        manager.apply("valid-token", resume["id"], "generation_source_resume")
    assert journal.get(state["client"].id, state["fence_id"])["status"] == "resuming"
    assert journal.get(state["client"].id, resume["id"])["status"] == "uncertain"
    effects = list(state["runtime"].effects)
    with pytest.raises(ValueError):
        manager.apply("valid-token", resume["id"], "generation_source_resume")
    assert state["runtime"].effects == effects


def test_uncertain_source_resume_reconciliation_observes_without_start_replay(approved_recovery, monkeypatch):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    retire = manager.prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, retire)
    manager.apply("valid-token", retire["id"], "generation_target_retire")
    resume = manager.prepare_resume(state["config"], state["client"], state["launch_record"]["id"], retire["id"])
    _approve(state, resume)
    original = supervisor._run
    def crash_after_mcp_start(args, **kwargs):
        result = original(args, **kwargs)
        if args == ["start", state["source"]["mcp"]]:
            raise OSError("lost acknowledgement after start")
        return result
    monkeypatch.setattr(supervisor, "_run", crash_after_mcp_start)
    with pytest.raises(OSError, match="lost acknowledgement"):
        manager.apply("valid-token", resume["id"], "generation_source_resume")
    assert journal.get(state["client"].id, resume["id"])["status"] == "uncertain"
    effects = list(state["runtime"].effects)
    monkeypatch.setattr(supervisor, "_run", original)
    resolved = manager.reconcile("valid-token", resume["id"], "generation_source_resume")
    assert resolved["status"] == "verified"
    assert state["runtime"].effects == effects
    assert [kind for kind, _ in effects] == ["stop", "stop", "start", "start"]


def test_revoked_resume_grant_after_health_keeps_source_claimed(approved_recovery):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    retire = manager.prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, retire)
    manager.apply("valid-token", retire["id"], "generation_target_retire")
    def revoke(_installation, _generation):
        state["client"].generation_source_resume = False
        return {"status": "identity_verified", "mcp_authenticated": False,
                "database_identity_sha256": "d" * 64, "stores_sha256": "e" * 64}
    manager.source_health = revoke
    resume = manager.prepare_resume(state["config"], state["client"], state["launch_record"]["id"], retire["id"])
    state["client"].generation_source_resume = True
    _approve(state, resume)
    with pytest.raises(ValueError):
        manager.apply("valid-token", resume["id"], "generation_source_resume")
    assert journal.get(state["client"].id, state["fence_id"])["status"] == "resuming"
    assert journal.get(state["client"].id, resume["id"])["status"] == "uncertain"
    with journal._db() as db:
        assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 3


@pytest.mark.parametrize("identity_protocol", ["device-inode.v1", "lynewright.ext4-storage-object.v2"])
def test_source_readiness_uses_fresh_identity_only_hmac_and_matches_actual_files(tmp_path, monkeypatch, identity_protocol):
    root = tmp_path / "runtime"
    root.mkdir()
    data, packages = root / "data", root / "packages"
    (data / "media").mkdir(parents=True)
    (packages / "packages").mkdir(parents=True)
    (data / "lynewright.sqlite3").write_bytes(b"db")
    registration = {"installation_id": "install-a", "runtime_uid": 1000}
    resources = {"data": "data-vol", "data_identity": "a" * 64,
        "packages": "packages-vol", "packages_identity": "b" * 64,
        "network": "private-net", "network_id": "c" * 64,
        "api": "d" * 64, "mcp": "e" * 64, "ingress": "f" * 64}
    binding = {"registration": registration, "supervisor_sha256": supervisor._SOURCE,
        "config_sha256": "0" * 64, "nonce": "1" * 64, "storage_identity_protocol": identity_protocol}
    with supervisor._journal(root, create=True) as db:
        db.execute("INSERT INTO generations VALUES(?,?,?,?,?)", (
            "install-a", "source-v1", "running", canonical(binding), canonical(resources)))
    monkeypatch.setattr(supervisor, "_identity", lambda *_: (registration, root))
    monkeypatch.setattr(supervisor, "_configuration", lambda *_: (root / "private.env", "0" * 64,
        {"LYNEWRIGHT_MANAGED_READINESS_KEY": "readiness-key"}))
    monkeypatch.setattr(supervisor, "_guard", lambda *_: {"env": "fixed"})
    stable = {"api": {"running": True}, "mcp": {"running": True}, "ingress": {"running": False}}
    monkeypatch.setattr(supervisor, "_observe", lambda *_: stable)
    paths = {"data-vol": data, "packages-vol": packages}
    monkeypatch.setattr(supervisor, "_storage_protocol", lambda *_: identity_protocol)
    monkeypatch.setattr(supervisor, "_observe_volume", lambda name, *_, **__: (str(paths[name]), "a" * 64))
    calls = []
    def store_identities_for_protocol(volumes, protocol="device-inode.v1"):
        calls.append(protocol)
        return {"database_identity_sha256": "d" * 64, "stores_sha256": "e" * 64}
    monkeypatch.setattr(launch, "_store_identities", store_identities_for_protocol)
    store_identities = store_identities_for_protocol({"data": {"path": data}, "packages": {"path": packages}}, identity_protocol)
    source = {"api": "d" * 64, "mcp": "e" * 64, "ingress": "f" * 64}
    source_members = [SimpleNamespace(role=role, service_id=role, container_id=cid,
        image_id="sha256:" + "1" * 64, runtime_sha256="2" * 64) for role, cid in source.items()]
    config = SimpleNamespace(installation_id="install-a", generation=SimpleNamespace(id="source-v1",
        profile="managed-private-v1", release_identity=SimpleNamespace(image_id="sha256:" + "1" * 64),
        members=source_members, storage_identity_protocol=identity_protocol))
    host = SourceHost(source)
    host.running[source["api"]] = True
    host.running[source["mcp"]] = True
    requests = []
    class IdentityRuntime:
        def readiness(self, cid, role, readiness_key, nonce, protocol="device-inode.v1"):
            assert protocol == identity_protocol
            requests.append((cid, role, readiness_key, nonce))
            return {"role": role, **store_identities, "identity_probe": True}
    identity = SimpleNamespace(configuration=lambda: config)
    manager = object.__new__(recovery.GenerationRecoveryManager)
    manager.identity, manager.host = identity, host
    manager.launches = SimpleNamespace(runtime=IdentityRuntime())
    result = manager._source_readiness("install-a", "source-v1")
    assert result == {"status": "identity_verified", "mcp_authenticated": False, **store_identities}
    assert calls[-3:] == [identity_protocol] * 3
    assert [role for _, role, _, _ in requests] == ["api", "mcp"]
    assert requests[0][3] != requests[1][3] and all(key == "readiness-key" for _, _, key, _ in requests)
