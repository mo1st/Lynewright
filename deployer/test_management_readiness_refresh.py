import hashlib
import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer import managed_readiness_sign as signer
from deployer import management_readiness_refresh as refresh
from deployer.management_journal import canonical


def _member(role, index):
    return SimpleNamespace(role=role, service_id=role, container_id=f"{index:064x}",
        image_id="sha256:" + "d" * 64, runtime_sha256=hashlib.sha256(role.encode()).hexdigest())


@pytest.fixture
def env(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    members = [_member("api", 1), _member("mcp", 2), _member("ingress", 3)]
    generation = SimpleNamespace(id="source-v1", profile="managed-private-v1", members=members)
    config = SimpleNamespace(installation_id="test", audience="https://management.example/mcp", generation=generation)
    client = SimpleNamespace(id="manager", readiness_refresh=True,
        services=["api", "mcp", "ingress"], model_dump=lambda: {"id": "manager", "readiness_refresh": True,
        "services": ["api", "mcp", "ingress"]})
    config_path = tmp_path / "management.json"
    config_path.write_text('{"version":1}', encoding="utf-8")

    class Identity:
        path = config_path
        def authenticate(self, token):
            if token != "management-token":
                raise ValueError("invalid management token")
            return config, client

    class Journal:
        def verify_history(self, actor, operation, action, statuses):
            assert actor == "manager" and operation == "a" * 32 and action == "generation_source_resume"
            expected = {m.role: {"service_id": m.service_id, "container_id": m.container_id,
                "image_id": m.image_id, "runtime_sha256": m.runtime_sha256} for m in members}
            intent = {"installation_id": "test", "audience": "https://management.example/mcp",
                "source_generation": generation.id, "source_generation_sha256": "f" * 64,
                "actor": "manager", "source_members": expected}
            return {"digest": "9" * 64, "intent": intent, "evidence": json.dumps({"health": "identity_verified",
                "mcp_authenticated": False, "ingress_running": False, "public_traffic_restored": False})}

    private = {"LYNEWRIGHT_PUBLIC_URL": "https://private.example", "LYNEWRIGHT_BOOTSTRAP_EMAIL": "admin@example.test",
        "LYNEWRIGHT_BOOTSTRAP_PASSWORD": "secret-password", "LYNEWRIGHT_MANAGED_READINESS_KEY": "k" * 48}
    registration = {"image_id": "sha256:" + "d" * 64}
    binding = {"config_sha256": "b" * 64}
    resources = {"data": "lynewright-" + "1" * 32 + "-data", "data_identity": "a" * 64,
        "packages": "lynewright-" + "1" * 32 + "-packages", "packages_identity": "b" * 64,
        "network": "lynewright-" + "1" * 32 + "-network", "network_id": "c" * 64,
        "api": "1" * 64, "mcp": "2" * 64}
    processes = {"api": {"running": True, "runtime_sha256": "a" * 64, "process_sha256": "b" * 64},
        "mcp": {"running": True, "runtime_sha256": "c" * 64, "process_sha256": "d" * 64}}
    state = {"database_identity_sha256": "e" * 64, "stores_sha256": "f" * 64}
    snapshot = (registration, tmp_path, private, binding, resources, processes, "10.0.0.2", state, "8" * 64)
    monkeypatch.setattr(refresh, "_approver", lambda: public)
    monkeypatch.setattr(legacy, "_approver", lambda: public)
    monkeypatch.setattr(refresh, "contract_digest", lambda _config: "f" * 64)
    monkeypatch.setattr(refresh, "_state", lambda *_args: snapshot)
    monkeypatch.setattr(refresh, "_admin", lambda *_args: 7)
    monkeypatch.setattr(refresh, "_ingress_stopped", lambda _config: None)
    monkeypatch.setattr(legacy, "_sync_directory", lambda _path: None)
    monkeypatch.setattr(supervisor, "readiness", lambda *_args: {"status": "unready"})

    def probe(args, data, **_kwargs):
        request = json.loads(data)
        if args[-1] == legacy._ISSUE:
            value = {"access_token": "lwo_" + "n" * 40, "expires_in": 3600, "client_id": "client-new"}
        elif args[-1] == refresh._MCP_STATUS:
            value = {"accepted": False, "status": 401}
        elif args[-1] == refresh._MCP_REVOKE:
            assert request == {"token": "lwo_" + "o" * 40, "client_id": "client-old"}
            value = {"revocation_endpoint_accepted": True, "old_access_rejected": True}
        elif args[-1] == supervisor._READINESS_PROBE:
            value = {"role": request["role"], "nonce": request["nonce"],
                "database_identity_sha256": state["database_identity_sha256"],
                "stores_sha256": state["stores_sha256"], "mcp_authenticated": request["role"] == "mcp"}
        else:
            pytest.fail("unexpected readiness probe")
        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())

    monkeypatch.setattr(supervisor, "_bounded_probe", probe)
    manager = refresh.ReadinessRefreshManager(Identity(), lambda _config: Journal())
    return {"manager": manager, "key": key, "root": tmp_path, "snapshot": snapshot,
        "config": config, "client": client, "calls": []}


def _seed_old_token(env):
    path = env["root"] / "test.source-v1.mcp-token"
    path.write_bytes(("lwo_" + "o" * 40).encode())
    if os.name == "posix":
        path.chmod(0o600)
    intent = {"protocol": "lynewright.readiness-provision.v1", "id": "b" * 32, "nonce": "c" * 64,
        "installation_id": "test", "generation_id": "source-v1", "audience": "https://private.example/mcp",
        "destination": path.name, "scope": ["system:read"], "admin_id": 7,
        "expires_at": 1, "approver_sha256": hashlib.sha256(env["key"].public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).hexdigest(),
        "supervisor_sha256": supervisor._SOURCE, "provisioner_sha256": legacy._SOURCE}
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    evidence = {"client_id": "client-old", "expires_at": 1, "token_file_identity": legacy._token_identity(path)}
    with supervisor._journal(env["root"]) as db:
        legacy._table(db)
        db.execute("INSERT INTO readiness_provisions(id,nonce,installation,generation,status,intent,digest,signature,evidence) VALUES(?,?,?,?,?,?,?,?,?)",
            (intent["id"], intent["nonce"], "test", "source-v1", "verified", canonical(intent), digest,
             env["key"].sign(canonical(legacy._decision(intent, digest))), canonical(evidence)))


def _approved(env):
    manager = env["manager"]
    record = manager.prepare("management-token", "a" * 32)
    signer.validate(record)
    signature = env["key"].sign(canonical(legacy._decision(record["intent"], record["digest"]))).hex()
    assert manager.decide("management-token", record["id"], "approve", signature)["status"] == "approved"
    return record


def test_expired_previous_token_is_revoked_and_new_proof_passes_legacy_reader(env, monkeypatch):
    _seed_old_token(env)
    record = _approved(env)
    monkeypatch.setattr(supervisor, "readiness", lambda *_args: {"status": "ready", "mcp_authenticated": True})
    result = env["manager"].apply("management-token", record["id"])
    assert result["status"] == "verified" and result["old_access_rejected"] is True
    snapshot = env["snapshot"]
    intent, root = snapshot[0], snapshot[1]
    assert legacy.verify_credential("test", "source-v1", snapshot[0], root, snapshot[2], snapshot[3],
        snapshot[4], snapshot[5], root / "test.source-v1.mcp-token")[0] == snapshot[7]
    db = supervisor._journal(root)
    try:
        row = db.execute("SELECT evidence FROM readiness_provisions WHERE id=?", (record["id"],)).fetchone()
        evidence = json.loads(row[0])
        assert evidence["revocation_endpoint_accepted"] is True and evidence["old_access_rejected"] is True
        assert b"lwo_" not in (root / "generations.sqlite3").read_bytes()
        assert "lwo_" not in repr(result) and "secret-password" not in repr(record)
    finally:
        db.close()


def test_invalid_auth_signature_grant_change_and_expiry_refuse_before_issue(env, monkeypatch):
    with pytest.raises(ValueError, match="invalid management token"):
        env["manager"].prepare("wrong-client-token", "a" * 32)
    record = env["manager"].prepare("management-token", "a" * 32)
    with pytest.raises(ValueError, match="decision"):
        env["manager"].decide("management-token", record["id"], "approve", "0" * 128)
    client = env["client"]
    client.readiness_refresh = False
    with pytest.raises(ValueError, match="unavailable"):
        env["manager"].decide("management-token", record["id"], "approve", "0" * 128)
    client.readiness_refresh = True
    tampered = json.loads(record["intent"] and json.dumps(record["intent"]))
    tampered["token_destination"] = "other"
    with supervisor._journal(env["root"]) as db:
        legacy._table(db)
        db.execute("UPDATE readiness_provisions SET intent=? WHERE id=?", (canonical(tampered), record["id"]))
    with pytest.raises(ValueError):
        env["manager"].apply("management-token", record["id"])


def test_missing_previously_verified_file_and_lost_service_grant_refuse(env):
    _seed_old_token(env)
    (env["root"] / "test.source-v1.mcp-token").unlink()
    with pytest.raises(ValueError, match="credential file missing"):
        env["manager"].prepare("management-token", "a" * 32)


def test_lost_service_grant_refuses_before_issuance(env):
    record = _approved(env)
    env["client"].services = ["api", "mcp"]
    with pytest.raises(ValueError, match="unavailable"):
        env["manager"].apply("management-token", record["id"])


def test_uncertain_issue_reconciliation_never_replays_and_active_lock_blocks_reconcile(env, monkeypatch):
    record = _approved(env)
    original = supervisor._bounded_probe
    issued = []
    def lost(args, data, **kwargs):
        if args[-1] == legacy._ISSUE:
            issued.append(True)
            raise subprocess.TimeoutExpired("podman", 60)
        return original(args, data, **kwargs)
    monkeypatch.setattr(supervisor, "_bounded_probe", lost)
    with pytest.raises(subprocess.TimeoutExpired):
        env["manager"].apply("management-token", record["id"])
    assert env["manager"].get("management-token", record["id"])["status"] == "uncertain"
    with refresh.ReadinessRefreshManager.generation_lock(env["root"], "test", "source-v1"):
        with pytest.raises(ValueError, match="active"):
            env["manager"].reconcile("management-token", record["id"])
    result = env["manager"].reconcile("management-token", record["id"])
    assert result["status"] == "uncertain" and result["replay_forbidden"] is True
    assert len(issued) == 1
