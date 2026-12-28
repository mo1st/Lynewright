import copy
from contextlib import closing
import hashlib
import json
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import management_target_verify as verification
from deployer import management_target_verify_sign as signer
from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as provision
from deployer.management_journal import canonical
from deployer.test_management_generation_materialize import approved_materializer
from deployer.test_management_generation_launch import _approved_launch, _test_launcher, _SuccessfulRuntime


@pytest.fixture
def target(approved_materializer, monkeypatch):
    state = approved_materializer
    state["client"].generation_target_verify = True
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    launched = _approved_launch(state, materialized)
    runtime = _SuccessfulRuntime()
    launches = _test_launcher(state, materialized, runtime, monkeypatch)
    launches.apply("valid-token", launched["id"])
    secret = "lwo_" + "x" * 32
    credential = {"binding": {"operation_id": "d" * 32, "intent_sha256": "1" * 64,
        "token_sha256": hashlib.sha256(secret.encode()).hexdigest(), "identity_sha256": "2" * 64,
        "client_id": "readiness-client", "expires_at": int(time.time()) + 1800},
        "token": secret, "key": "private-readiness-key", "audience": "https://app.example/mcp"}
    calls = []
    def probe(parent, live, supplied):
        assert supplied == credential
        calls.append(live["members"]["mcp"])
        return {"role": "mcp", "nonce": "3" * 64,
            **{k: live["readiness"]["mcp"][k] for k in ("database_identity_sha256", "stores_sha256")},
            "mcp_authenticated": True}
    manager = verification.TargetVerificationManager(state["identity"], launches, lambda _: state["journal"],
        probe=probe, credential=lambda config, parent: copy.deepcopy(credential))
    return {**state, "verification": manager, "launches": launches, "launched": launched,
            "credential": credential, "calls": calls, "runtime": runtime}


def approve(state):
    manager = state["verification"]
    record = manager.prepare("valid-token", state["launched"]["id"])
    signed = signer.sign_request(canonical(record), state["key"], "approve")
    manager.decide("valid-token", record["id"], "approve", signed["signature_hex"])
    return record


def test_signed_verification_preserves_source_and_durable_readback(target):
    record = approve(target)
    before = (target["artifact_root"] / "state.sqlite3").read_bytes()
    result = target["verification"].apply("valid-token", record["id"])
    evidence = json.loads(result["evidence"])
    assert result["status"] == "verified" and evidence["mcp_authenticated"] is True
    assert evidence["semantic_compatibility"] is False and evidence["cutover_authorized"] is False
    assert evidence["compatibility"] == verification.COMPATIBILITY
    assert len(target["calls"]) == 1
    assert target["journal"].get(target["client"].id, target["fence_id"])["status"] == "fenced"
    assert (target["artifact_root"] / "state.sqlite3").read_bytes() == before
    assert target["verification"].get("valid-token", record["id"])["status"] == "verified"
    assert target["credential"]["token"] not in result["evidence"]
    assert target["credential"]["key"] not in result["evidence"]
    with pytest.raises(ValueError):
        target["verification"].apply("valid-token", record["id"])


@pytest.mark.parametrize("field", ["token_sha256", "identity_sha256", "intent_sha256", "expires_at"])
def test_changed_or_expired_credential_never_probes(target, field):
    record = approve(target)
    target["credential"]["binding"][field] = 1 if field == "expires_at" else "9" * 64
    with pytest.raises(ValueError, match="changed|expired"):
        target["verification"].apply("valid-token", record["id"])
    assert not target["calls"]
    assert target["journal"].get(target["client"].id, record["id"])["status"] == "approved"


def test_failure_holds_claim_and_reconcile_never_replays(target):
    record = approve(target)
    def failed(*args):
        target["calls"].append("failed")
        raise ValueError("MCP rejected snapshot credential")
    target["verification"].probe = failed
    with pytest.raises(ValueError, match="rejected"):
        target["verification"].apply("valid-token", record["id"])
    assert target["verification"].reconcile("valid-token", record["id"])["status"] == "uncertain"
    assert target["calls"] == ["failed"]
    second = approve(target)
    with pytest.raises(ValueError, match="already claimed"):
        target["verification"].apply("valid-token", second["id"])
    assert target["journal"].get(target["client"].id, target["fence_id"])["status"] == "fenced"


def test_final_grant_recheck_refuses_success(target):
    record = approve(target)
    original = target["verification"].probe
    def changed(*args):
        result = original(*args)
        target["client"].generation_target_verify = False
        return result
    target["verification"].probe = changed
    with pytest.raises(ValueError, match="authorization"):
        target["verification"].apply("valid-token", record["id"])
    assert target["journal"].get(target["client"].id, record["id"])["status"] == "uncertain"


def test_readback_rejects_signature_and_evidence_tampering(target):
    record = approve(target)
    target["verification"].apply("valid-token", record["id"])
    with target["journal"]._db() as db:
        db.execute("UPDATE operations SET evidence='{}' WHERE id=?", (record["id"],))
    with pytest.raises(ValueError, match="evidence"):
        target["verification"].get("valid-token", record["id"])
    with target["journal"]._db() as db:
        db.execute("UPDATE operations SET signature=? WHERE id=?", (b"x" * 64, record["id"]))
    with pytest.raises(ValueError, match="approval"):
        target["verification"].get("valid-token", record["id"])


@pytest.mark.parametrize("change", ["grant", "target"])
def test_commit_rechecks_current_grant_and_live_target(target, monkeypatch, change):
    record = approve(target)
    finish = target["journal"].finish_target_verification
    def changed_before_transaction(*args, **kwargs):
        if change == "grant":
            target["client"].generation_target_verify = False
        else:
            target["runtime"].fail_readiness = True
        return finish(*args, **kwargs)
    monkeypatch.setattr(target["journal"], "finish_target_verification", changed_before_transaction)
    with pytest.raises(ValueError):
        target["verification"].apply("valid-token", record["id"])
    assert target["journal"].get(target["client"].id, record["id"])["status"] == "uncertain"
    with target["journal"]._db() as db:
        assert db.execute("SELECT operation_id FROM target_verification_claims").fetchone()[0] == record["id"]


def test_default_probe_is_bounded_stdin_only_and_checks_identity(target, monkeypatch):
    parent = target["launched"]["intent"]
    live = target["launches"].verify(target["config"], target["client"], target["launched"]["id"])
    def bounded(args, packet, timeout):
        request = json.loads(packet)
        assert timeout == verification.POLICY["timeout_seconds"]
        assert args[:3] == ["exec", "--interactive", live["members"]["mcp"]]
        assert request["token"] == target["credential"]["token"]
        assert request["token"] not in " ".join(args)
        assert request.get("identity_only") is None
        return SimpleNamespace(returncode=0, stdout=canonical({"role": "mcp", "nonce": request["nonce"],
            **{k: live["readiness"]["mcp"][k] for k in ("database_identity_sha256", "stores_sha256")},
            "mcp_authenticated": True}))
    monkeypatch.setattr(supervisor, "_bounded_probe", bounded)
    assert verification.authenticated_probe(parent, live, target["credential"])["mcp_authenticated"] is True
    monkeypatch.setattr(supervisor, "_bounded_probe", lambda *args, **kwargs: SimpleNamespace(returncode=0,
        stdout=canonical({"role": "mcp", "nonce": "0" * 64, "mcp_authenticated": False})))
    with pytest.raises(ValueError, match="unverified"):
        verification.authenticated_probe(parent, live, target["credential"])


@pytest.fixture
def retained_credential(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    token_path = tmp_path / "installation.source.mcp-token"
    token_path.write_bytes(b"lwo_" + b"x" * 32)
    token_path.chmod(0o600)
    path = tmp_path / "supervisor.sqlite3"
    registration = {"image_id": "sha256:" + "1" * 64}
    resources = {"api": "2" * 64, "mcp": "3" * 64}
    binding = {"registration": registration, "config_sha256": "4" * 64}
    private = {"LYNEWRIGHT_PUBLIC_URL": "https://app.example", "LYNEWRIGHT_MANAGED_READINESS_KEY": "readiness-secret"}
    intent = {"id": "5" * 32, "nonce": "6" * 64, "installation_id": "installation", "generation_id": "source",
        "protocol": "lynewright.readiness-provision.v1", "destination": token_path.name, "scope": ["system:read"],
        "resources": resources, "config_sha256": binding["config_sha256"], "audience": "https://app.example/mcp",
        "image_id": registration["image_id"], "supervisor_sha256": supervisor._SOURCE,
        "provisioner_sha256": provision._SOURCE, "approver_sha256": hashlib.sha256(public).hexdigest(),
        "grant_purpose": "private-managed-readiness", "max_token_seconds": 3600, "cutover_authorized": False,
        "expires_at": int(time.time()) + 300}
    evidence = {"client_id": "readiness-client", "expires_at": int(time.time()) + 1800,
        "token_file_identity": provision._token_identity(token_path),
        "token_sha256": hashlib.sha256(token_path.read_bytes()).hexdigest()}
    def store():
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        with closing(sqlite3.connect(path)) as db:
            provision._table(db)
            db.execute("CREATE TABLE IF NOT EXISTS generations (installation TEXT,generation TEXT,binding BLOB,resources BLOB)")
            db.execute("DELETE FROM generations")
            db.execute("INSERT INTO generations VALUES(?,?,?,?)", ("installation", "source", canonical(binding), canonical(resources)))
            db.execute("DELETE FROM readiness_provisions")
            db.execute("INSERT INTO readiness_provisions VALUES(?,?,?,?,?,?,?,?,?)", (intent["id"], intent["nonce"],
                "installation", "source", "verified", canonical(intent), digest,
                key.sign(canonical(provision._decision(intent, digest))), canonical(evidence)))
            db.commit()
    monkeypatch.setattr(supervisor, "_identity", lambda *args: (registration, tmp_path))
    monkeypatch.setattr(supervisor, "_configuration", lambda *args: (tmp_path / "private.env", binding["config_sha256"], private))
    monkeypatch.setattr(supervisor, "_journal", lambda *args, **kwargs: sqlite3.connect(path))
    monkeypatch.setattr(provision, "_approver", lambda: public)
    return SimpleNamespace(store=store, intent=intent, evidence=evidence, token_path=token_path,
        config=SimpleNamespace(installation_id="installation"), parent={"source_generation": "source"})


def test_default_credential_checks_real_signed_receipt_without_source_process(retained_credential):
    state = retained_credential
    state.store()
    value = verification.source_credential(state.config, state.parent)
    assert value["binding"]["token_sha256"] == state.evidence["token_sha256"]
    assert value["token"] == state.token_path.read_text()


def test_initial_v1_receipt_binds_token_file_identity_without_digest(retained_credential):
    """Real initial v1 provisioning records the protected file identity, never a token digest."""
    state = retained_credential
    state.evidence.pop("token_sha256")
    state.store()
    value = verification.source_credential(state.config, state.parent)
    assert value["binding"]["token_sha256"] == hashlib.sha256(state.token_path.read_bytes()).hexdigest()


@pytest.mark.parametrize("mutation", ["expired", "scope", "refresh_missing_hash", "changed_hash", "changed_file"])
def test_default_credential_refuses_unsafe_provenance(retained_credential, mutation):
    state = retained_credential
    if mutation == "expired":
        state.evidence["expires_at"] = 1
    elif mutation == "scope":
        state.intent["scope"] = ["system:write"]
    elif mutation == "refresh_missing_hash":
        state.evidence.pop("token_sha256")
        state.intent["refresh_protocol"] = "lynewright.readiness-refresh.v1"
    elif mutation == "changed_file":
        state.evidence.pop("token_sha256")
        state.token_path.write_bytes(b"lwo_" + b"y" * 40)
    else:
        state.evidence["token_sha256"] = "0" * 64
    state.store()
    with pytest.raises(ValueError, match="credential"):
        verification.source_credential(state.config, state.parent)


@pytest.mark.parametrize("mutation", [None, "scope", "grant_scope", "client", "audience", "expired", "revoked_token", "revoked_grant"])
def test_scope_guard_reads_real_sqlite_without_changes(tmp_path, mutation):
    path = tmp_path / "target.sqlite3"
    token = "lwo_" + "x" * 32
    scope = ["system:read", "system:diagnostics"] if mutation == "scope" else ["system:read"]
    granted = ["system:read", "system:diagnostics"] if mutation == "grant_scope" else ["system:read"]
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE mcp_oauth_access_tokens(token_hash TEXT,grant_id TEXT,scopes_json TEXT,resource TEXT,expires_at_epoch REAL,revoked_at_epoch REAL)")
        db.execute("CREATE TABLE mcp_oauth_grants(grant_id TEXT,approved_scopes_json TEXT,client_id TEXT,revoked_at TEXT)")
        db.execute("INSERT INTO mcp_oauth_grants VALUES(?,?,?,?)", ("grant", json.dumps(granted), "client",
                   "revoked" if mutation == "revoked_grant" else None))
        db.execute("INSERT INTO mcp_oauth_access_tokens VALUES(?,?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(),
            "grant", json.dumps(scope), "https://app.example/mcp", 1 if mutation == "expired" else time.time() + 100,
            time.time() if mutation == "revoked_token" else None))
    before = path.read_bytes()
    script = verification._PROBE.split(supervisor._READINESS_PROBE)[0]
    script = script.replace("file:/data/lynewright.sqlite3?mode=ro", path.as_uri() + "?mode=ro")
    packet = {"token": token, "client_id": "other" if mutation == "client" else "client",
              "audience": "https://other.example/mcp" if mutation == "audience" else "https://app.example/mcp"}
    result = subprocess.run([sys.executable, "-I", "-c", script], input=canonical(packet), capture_output=True, timeout=5)
    assert result.returncode == 0 if mutation is None else result.returncode != 0
    assert path.read_bytes() == before
    assert token.encode() not in result.stdout + result.stderr
