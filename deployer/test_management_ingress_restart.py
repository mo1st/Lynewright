import hashlib
import json
import os
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deployer import managed_ingress_launcher as launcher
from deployer import managed_readiness_provision as legacy
from deployer import managed_generation_supervisor as supervisor
from deployer import management_ingress_restart as restart
from deployer.management_journal import ManagementJournal, canonical, expected_decision


@pytest.fixture
def env(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    cid = "a" * 64
    generation = SimpleNamespace(id="source-v1", profile="managed-private-v1", members=[
        SimpleNamespace(role=role, service_id=role, container_id=(cid if role == "ingress" else ("b" if role == "api" else "c") * 64))
        for role in ("ingress", "api", "mcp")])
    config = SimpleNamespace(installation_id="test", audience="https://management.example/mcp",
        generation=generation, approver_public_key=public.hex(), release_public_key=None, builder_public_key=None,
        services=[SimpleNamespace(id=role, model_dump=lambda role=role: {"id": role}) for role in ("ingress", "api", "mcp")])
    client = SimpleNamespace(id="operator", ingress_restart=True, generation_source_resume=True,
        readiness_refresh=True, services=["api", "ingress", "mcp"], model_dump=lambda: {"id": "operator",
            "ingress_restart": True, "generation_source_resume": True, "readiness_refresh": True,
            "services": ["api", "ingress", "mcp"]})
    path = tmp_path / "management.json"
    path.write_text('{"version":1}', encoding="utf-8")

    class Identity:
        def authenticate(self, token):
            if token != "valid-token":
                raise ValueError("invalid token")
            return config, client

    def journal_factory(_config):
        return ManagementJournal(tmp_path / "management.sqlite", allowed_services=frozenset({"ingress"}),
            approver_key=public, installation_id="test", audience=config.audience)

    class Host:
        def observe(self, _config):
            return {"members": {cid: {"running": True, "role": "ingress", "service_id": "ingress"}}}

    class Readiness:
        def verify(self, *_args):
            return {"status": "verified"}
        def _approved(self, *_args, **_kwargs):
            return {"destination": "test.source-v1.mcp-token"}

    manager = restart.IngressRestartManager(Identity(), Host(), journal_factory,
        SimpleNamespace(inspect=lambda _service: {"ownership_verified": True}), Readiness())
    monkeypatch.setattr(restart, "contract_digest", lambda _config: "d" * 64)
    monkeypatch.setattr(restart, "_trust", lambda _config: "e" * 64)
    monkeypatch.setattr(manager, "_physical_root", lambda _config: tmp_path)
    return {"tmp": tmp_path, "key": key, "public": public, "config": config, "client": client,
        "manager": manager, "factory": journal_factory, "cid": cid, "path": path,
        "token_raw": b"lwo_" + b"t" * 40, "token_expiry": int(time.time()) + 300}


def _intent(env, **updates):
    base = {"id": "1" * 32, "actor": "operator", "action": "generation_ingress_restart", "services": ["ingress"],
        "release_digest": "sha256:" + "0" * 64, "rollback_digest": "sha256:" + "0" * 64,
        "expected_version": "source-v1", "installation_id": "test", "audience": env["config"].audience,
        "nonce": "2" * 64, "expires_at": int(time.time()) + 300, "generation_id": "source-v1",
        "generation_sha256": "d" * 64, "container_id": env["cid"], "launcher_sha256": "3" * 64,
        "image_registration_sha256": "4" * 64, "ingress_binding_sha256": "5" * 64, "runtime_sha256": "f" * 64,
        "source_resume_id": "7" * 32, "source_resume_digest": "8" * 64, "refresh_id": "9" * 32,
        "refresh_digest": "a" * 64,
        "service_config_sha256": "c" * 64, "trust_sha256": "e" * 64,
        "management_actor": "operator", "grant_sha256": "d" * 64, "management_config_sha256": "f" * 64,
        "ingress_restart_sha256": restart._SOURCE, "approver_public_key": env["public"].hex(),
        "policy": restart.POLICY, "policy_sha256": hashlib.sha256(canonical(restart.POLICY)).hexdigest()}
    proof = {"token_file_identity": "1" * 64, "token_sha256": hashlib.sha256(env["token_raw"]).hexdigest(),
        "expires_at": env["token_expiry"]}
    base["readiness_evidence_sha256"] = restart._sha(canonical(proof))
    if getattr(env["config"].generation, 'storage_identity_protocol', None) == 'lynewright.ext4-storage-object.v2':
        base['storage_identity_protocol'] = 'lynewright.ext4-storage-object.v2'
    return base | updates


def _approved(env, **changes):
    journal = env["factory"](env["config"])
    intent = _intent(env, **changes)
    record = journal.create("operator", intent)
    decision = expected_decision(intent, record["digest"], "approve")
    return journal.decide("operator", intent["id"], decision, env["key"].sign(canonical(decision)))


def test_signed_restart_runs_once_and_persists_bounded_verified_evidence(env, monkeypatch):
    record = _approved(env)
    effects = []
    monkeypatch.setattr(launcher.generation, "_run", lambda args: effects.append(args) or b"")
    monkeypatch.setattr(launcher.generation, "_json", lambda _args: [{"Id": env["cid"]}])
    monkeypatch.setattr(launcher, "_inspect", lambda *_args: {"running": True, "runtime_sha256": "f" * 64})
    monkeypatch.setattr(launcher, "_image", lambda *_args: [])
    monkeypatch.setattr(launcher, "live", lambda *_args: {"status": "closed", "active_target": None,
        "inflight": 0, "drain_verified": True, "revision": 1, "last_close": None,
        "last_activation": None, "cutover_authorized": False, "boot_id": "0" * 32})
    monkeypatch.setattr(launcher, "probe", lambda *_args: {"status": "verified", "activation_authorized": False, "boot_id": "0" * 32})
    monkeypatch.setattr(supervisor, "readiness", lambda *_args: {"status": "ready", "mcp_authenticated": True,
        "database_identity_sha256": "2" * 64, "stores_sha256": "3" * 64})
    monkeypatch.setattr(legacy, "_token_identity", lambda _path, _protocol='device-inode.v1': "1" * 64)
    (env["tmp"] / "test.source-v1.mcp-token").write_bytes(env["token_raw"])
    if os.name == "posix":
        (env["tmp"] / "test.source-v1.mcp-token").chmod(0o600)
    manager = env["manager"]
    physical = {"container_id": env["cid"], "registration": {}, "resources": {}, "binding": {}, "root": env["tmp"]}
    def approved(_token, operation_id, allowed, *, running=False):
        current = env["factory"](env["config"]).get("operator", operation_id)
        if current["status"] not in allowed:
            raise ValueError("Operation already claimed")
        return env["config"], env["client"], env["factory"](env["config"]), current, current["intent"], physical
    monkeypatch.setattr(manager, "_approved", approved)
    monkeypatch.setattr(manager, "_refresh_row", lambda *_: ({"evidence": json.dumps({"token_file_identity": "1" * 64,
        "token_sha256": hashlib.sha256(env["token_raw"]).hexdigest(), "expires_at": env["token_expiry"]})},
        {"destination": "test.source-v1.mcp-token", "state_evidence": {
            "database_identity_sha256": "2" * 64, "stores_sha256": "3" * 64}}))
    monkeypatch.setattr(launcher.generation, "_json", lambda _args: [{"Id": env["cid"]}])
    result = manager.apply("valid-token", record["id"])
    assert effects == [["start", env["cid"]]]
    assert result["status"] == "verified"
    evidence = json.loads(result["evidence"])
    assert evidence["boot_id"] == "0" * 32 and evidence["target_probe"] == "verified"
    assert evidence["traffic_activation"] is False and evidence["cutover_authorized"] is False
    with pytest.raises(ValueError):
        manager.apply("valid-token", record["id"])
    assert len(effects) == 1


def test_v2_ingress_restart_binds_protocol_and_uses_persistent_token_identity(env, monkeypatch):
    env['config'].generation.storage_identity_protocol = 'lynewright.ext4-storage-object.v2'
    record = _approved(env)
    assert record['intent']['storage_identity_protocol'] == 'lynewright.ext4-storage-object.v2'
    protocols = []
    monkeypatch.setattr(legacy, "_token_identity", lambda _path, protocol='device-inode.v1':
        protocols.append(protocol) or '1' * 64)
    monkeypatch.setattr(launcher.generation, "_run", lambda _args: b"")
    monkeypatch.setattr(launcher.generation, "_json", lambda _args: [{"Id": env["cid"]}])
    monkeypatch.setattr(launcher, "_inspect", lambda *_args: {"running": True, "runtime_sha256": "f" * 64})
    monkeypatch.setattr(launcher, "_image", lambda *_args: [])
    monkeypatch.setattr(launcher, "live", lambda *_args: {"status": "closed", "active_target": None,
        "inflight": 0, "drain_verified": True, "revision": 1, "last_close": None,
        "last_activation": None, "cutover_authorized": False, "boot_id": "0" * 32})
    monkeypatch.setattr(launcher, "probe", lambda *_args: {"status": "verified", "activation_authorized": False, "boot_id": "0" * 32})
    monkeypatch.setattr(supervisor, "readiness", lambda *_args: {"status": "ready", "mcp_authenticated": True,
        "database_identity_sha256": "2" * 64, "stores_sha256": "3" * 64})
    (env["tmp"] / "test.source-v1.mcp-token").write_bytes(env["token_raw"])
    if os.name == "posix":
        (env["tmp"] / "test.source-v1.mcp-token").chmod(0o600)
    manager = env["manager"]
    physical = {"container_id": env["cid"], "registration": {},
        "resources": {}, "binding": {}, "root": env["tmp"]}
    def approved(_token, operation_id, allowed, *, running=False):
        current = env["factory"](env["config"]).get("operator", operation_id)
        if current["status"] not in allowed:
            raise ValueError("Operation already claimed")
        return env["config"], env["client"], env["factory"](env["config"]), current, current["intent"], physical
    monkeypatch.setattr(manager, "_approved", approved)
    monkeypatch.setattr(manager, "_refresh_row", lambda *_: ({"evidence": json.dumps({"token_file_identity": "1" * 64,
        "token_sha256": hashlib.sha256(env["token_raw"]).hexdigest(), "expires_at": env["token_expiry"]})},
        {"destination": "test.source-v1.mcp-token", "state_evidence": {
            "database_identity_sha256": "2" * 64, "stores_sha256": "3" * 64}}))
    result = manager.apply("valid-token", record["id"])
    assert result["status"] == "verified"
    assert protocols and set(protocols) == {'lynewright.ext4-storage-object.v2'}


def test_intent_tampering_expiry_cross_actor_and_wrong_installation_are_denied(env):
    record = _approved(env)
    journal = env["factory"](env["config"])
    altered = record["intent"] | {"container_id": "f" * 64}
    with journal._db() as db:
        db.execute("UPDATE operations SET intent=? WHERE id=?", (canonical(altered), record["id"]))
    with pytest.raises(ValueError):
        journal.claim("operator", record["id"])
    with pytest.raises(ValueError):
        journal.get("other-client", record["id"])
    with pytest.raises(ValueError):
        ManagementJournal(env["tmp"] / "other.sqlite", allowed_services=frozenset({"ingress"}),
            approver_key=env["public"], installation_id="other", audience=env["config"].audience).create("operator", _intent(env))
    with pytest.raises(ValueError):
        _approved(env, expires_at=int(time.time()) - 1)


def test_concurrent_claim_is_single_winner_and_uncertain_cannot_be_replayed(env):
    record = _approved(env)
    journal = env["factory"](env["config"])
    results = []
    def claim():
        try:
            journal.claim("operator", record["id"])
            results.append("claimed")
        except ValueError:
            results.append("denied")
    import threading
    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join(3)
    assert sorted(results) == ["claimed", "denied"]
    journal.mark_uncertain("operator", record["id"])
    with pytest.raises(ValueError):
        journal.claim("operator", record["id"])


def test_physical_binding_requires_exact_owned_stopped_registered_container(env, monkeypatch):
    manager = env["manager"]
    members = {member.role: member for member in env["config"].generation.members}
    registration = {"image_id": "sha256:" + "1" * 64, "installation_id": "test"}
    binding = {"container_id": env["cid"], "launcher_sha256": launcher._SOURCE}
    resources = {"network": "managed-network"}
    with supervisor._journal(env["tmp"]) as db:
        db.execute("CREATE TABLE ingress_containers (installation TEXT,generation TEXT,phase TEXT,binding BLOB,container_id TEXT)")
        db.execute("INSERT INTO ingress_containers VALUES(?,?,?,?,?)", ("test", "source-v1", "running", canonical(binding), env["cid"]))
    monkeypatch.setattr(launcher, "_facts", lambda *_: ({}, env["tmp"], registration, {"nonce": "n"}, resources, {}))
    monkeypatch.setattr(launcher, "_image", lambda *_: [])
    monkeypatch.setattr(launcher.generation, "_labels", lambda *_: {})
    monkeypatch.setattr(launcher.generation, "_json", lambda *_: [{"Id": env["cid"]}])
    monkeypatch.setattr(launcher, "known_consumer", lambda *_: True)
    monkeypatch.setattr(launcher, "_inspect", lambda *_: {"running": False, "runtime_sha256": "f" * 64})
    monkeypatch.setattr(restart, "contract_digest", lambda _config: "d" * 64)
    monkeypatch.setattr(manager.host, "observe", lambda _config: {"contract_sha256": "d" * 64,
        "members": {env["cid"]: {"running": False, "traffic": "process-stopped",
            "role": "ingress", "service_id": "ingress"}}})
    physical = manager._physical(env["config"], members)
    assert physical["container_id"] == env["cid"] and physical["runtime"] == "f" * 64
    monkeypatch.setattr(manager.host, "observe", lambda _config: {"contract_sha256": "d" * 64,
        "members": {env["cid"]: {"running": True, "role": "ingress", "service_id": "ingress"}}})
    with pytest.raises(ValueError, match="runtime state"):
        manager._physical(env["config"], members)


def test_health_failure_keeps_durable_claim_uncertain_and_never_restarts_again(env, monkeypatch):
    record = _approved(env)
    effects = []
    monkeypatch.setattr(launcher.generation, "_run", lambda args: effects.append(args) or b"")
    monkeypatch.setattr(launcher.generation, "_json", lambda _args: [{"Id": env["cid"]}])
    monkeypatch.setattr(launcher, "_inspect", lambda *_args: {"running": True, "runtime_sha256": "f" * 64})
    monkeypatch.setattr(launcher, "_image", lambda *_args: [])
    monkeypatch.setattr(launcher, "live", lambda *_args: {"status": "open", "active_target": None,
        "inflight": 0, "drain_verified": True, "revision": 1, "last_close": None,
        "last_activation": None, "cutover_authorized": False, "boot_id": "0" * 32})
    manager = env["manager"]
    physical = {"container_id": env["cid"], "registration": {}, "resources": {}, "binding": {}, "root": env["tmp"]}
    def approved(_token, operation_id, allowed, *, running=False):
        current = env["factory"](env["config"]).get("operator", operation_id)
        return env["config"], env["client"], env["factory"](env["config"]), current, current["intent"], physical
    monkeypatch.setattr(manager, "_approved", approved)
    with pytest.raises(ValueError, match="closed"):
        manager.apply("valid-token", record["id"])
    assert effects == [["start", env["cid"]]]
    assert env["factory"](env["config"]).get("operator", record["id"])["status"] == "uncertain"
    assert manager.reconcile("valid-token", record["id"])["replay_forbidden"] is True
    assert len(effects) == 1
