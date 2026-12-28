"""Refresh flow against the legacy proof reader, with external boundaries doubled."""
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer import managed_readiness_sign as signer
from deployer import management_readiness_refresh as refresh
from deployer.management_journal import canonical
from deployer.test_managed_generation_supervisor import host
from deployer.test_managed_readiness_provision import provisioning, approve
from deployer.test_readiness_refresh_checks import _identity


@pytest.fixture
def refresh_flow(provisioning, monkeypatch):
    state, key = provisioning
    prior = legacy.prepare("test", "g1")
    approve(prior, key)
    legacy.apply("test", "g1", prior["id"])
    # The old proof is real and signed; time and process/OAuth boundaries are controlled.
    clock = time.time() + 3601
    monkeypatch.setattr(refresh.time, "time", lambda: clock)
    identity, config, client = _identity(state)
    monkeypatch.setattr(refresh, "contract_digest", lambda _: "c" * 64)
    monkeypatch.setattr(refresh, "_source_resume", lambda *args: {"digest": "d" * 64})
    monkeypatch.setattr(refresh, "_ingress_stopped", lambda _: None)
    manager = refresh.ReadinessRefreshManager(identity, lambda _: None)
    old, new = "lwo_" + "t" * 40, "lwo_" + "n" * 40
    effects = []
    base_probe = supervisor._bounded_probe

    def probe(args, data, **kwargs):
        value = json.loads(data)
        if args[-1] == refresh._MCP_STATUS:
            assert value == {"token": old}
            result = {"accepted": False, "status": 401}
        elif args[-1] == legacy._ISSUE:
            effects.append("issue")
            result = {"access_token": new, "client_id": "client-new", "expires_in": 3600}
        elif args[-1] == refresh._MCP_REVOKE:
            assert value == {"token": old, "client_id": "client-1"}
            effects.append("revoke")
            result = {"revocation_endpoint_accepted": True, "old_access_rejected": True}
        elif args[-1] == supervisor._READINESS_PROBE:
            if not value.get("identity_only") and value["role"] == "mcp":
                assert value["token"] == new
            result = {"role": value["role"], "nonce": value["nonce"],
                "database_identity_sha256": "d" * 64, "stores_sha256": "e" * 64,
                "mcp_authenticated": value["role"] == "mcp" and not value.get("identity_only")}
        else:
            return base_probe(args, data, **kwargs)
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())

    monkeypatch.setattr(supervisor, "_bounded_probe", probe)
    record = manager.prepare("management-token", "e" * 32)
    signer.validate(record)
    signature = key.sign(canonical(legacy._decision(record["intent"], record["digest"]))).hex()
    assert manager.decide("management-token", record["id"], "approve", signature)["status"] == "approved"
    return manager, record, effects, state, new


def test_expired_credential_refresh_publishes_legacy_compatible_proof(refresh_flow):
    manager, record, effects, state, new = refresh_flow
    result = manager.apply("management-token", record["id"])
    assert result["status"] == "verified"
    assert effects == ["issue", "revoke"]
    assert (state[0] / "test.g1.mcp-token").read_text() == new
    assert supervisor.readiness("test", "g1")["mcp_authenticated"] is True
    assert manager.verify("management-token", record["id"])["status"] == "verified"
    assert "lwo_" not in repr(result) + repr(manager.get("management-token", record["id"]))
    assert new.encode() not in (state[0] / "generations.sqlite3").read_bytes()
    with pytest.raises(ValueError):
        manager.apply("management-token", record["id"])
    assert effects == ["issue", "revoke"]


def test_publish_ack_loss_reconciles_without_issuing_or_revoking_again(refresh_flow, monkeypatch):
    manager, record, effects, state, new = refresh_flow
    publish = manager._publish

    def lost_ack(*args):
        publish(*args)
        raise RuntimeError("lost publication acknowledgement")

    monkeypatch.setattr(manager, "_publish", lost_ack)
    with pytest.raises(RuntimeError, match="acknowledgement"):
        manager.apply("management-token", record["id"])
    assert manager.get("management-token", record["id"])["status"] == "uncertain"
    assert manager.reconcile("management-token", record["id"])["status"] == "verified"
    assert supervisor.readiness("test", "g1")["mcp_authenticated"] is True
    assert effects == ["issue", "revoke"]


def test_final_compatibility_probe_failure_can_be_reconciled(refresh_flow, monkeypatch):
    manager, record, effects, state, new = refresh_flow
    readiness = supervisor.readiness
    monkeypatch.setattr(supervisor, "readiness", lambda *_: {"status": "unavailable"})
    with pytest.raises(ValueError, match="compatibility"):
        manager.apply("management-token", record["id"])
    assert manager.get("management-token", record["id"])["status"] == "uncertain"
    monkeypatch.setattr(supervisor, "readiness", readiness)
    assert manager.reconcile("management-token", record["id"])["status"] == "verified"
    assert effects == ["issue", "revoke"]


def test_other_actor_cannot_fence_or_read_completed_refresh(refresh_flow):
    manager, record, effects, state, new = refresh_flow
    manager.apply("management-token", record["id"])
    config, client = manager.identity.authenticate("management-token")
    client.id = "intruder"
    for call in (manager.get, manager.verify, manager.reconcile):
        with pytest.raises(ValueError):
            call("management-token", record["id"])
    client.id = "operator"
    assert manager.get("management-token", record["id"])["status"] == "verified"
    assert effects == ["issue", "revoke"]


def test_concurrent_reconcile_cannot_steal_live_issuance(refresh_flow, monkeypatch):
    manager, record, effects, state, new = refresh_flow
    issuing, finish = threading.Event(), threading.Event()
    probe = supervisor._bounded_probe

    def pause_issue(args, data, **kwargs):
        if args[-1] == legacy._ISSUE:
            issuing.set()
            assert finish.wait(10)
        return probe(args, data, **kwargs)

    monkeypatch.setattr(supervisor, "_bounded_probe", pause_issue)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(manager.apply, "management-token", record["id"])
        try:
            assert issuing.wait(10)
            with pytest.raises(ValueError, match="active"):
                manager.reconcile("management-token", record["id"])
        finally:
            finish.set()
        assert future.result(timeout=15)["status"] == "verified"
    assert effects == ["issue", "revoke"]


@pytest.mark.parametrize("changed", ["grant", "source_resume", "ingress"])
def test_authority_change_after_issue_blocks_revocation_and_publication(refresh_flow, monkeypatch, changed):
    manager, record, effects, state, new = refresh_flow
    probe = supervisor._bounded_probe
    _, client = manager.identity.authenticate("management-token")

    def change_after_issue(args, data, **kwargs):
        result = probe(args, data, **kwargs)
        if args[-1] == legacy._ISSUE:
            if changed == "grant":
                client.readiness_refresh = False
            elif changed == "source_resume":
                monkeypatch.setattr(refresh, "_source_resume", lambda *args: {"digest": "f" * 64})
            else:
                def running(_):
                    raise ValueError("ingress running")
                monkeypatch.setattr(refresh, "_ingress_stopped", running)
        return result

    monkeypatch.setattr(supervisor, "_bounded_probe", change_after_issue)
    with pytest.raises(ValueError):
        manager.apply("management-token", record["id"])
    assert effects == ["issue"]
    assert (state[0] / "test.g1.mcp-token").read_text() == "lwo_" + "t" * 40
    client.readiness_refresh = True
    assert manager.get("management-token", record["id"])["status"] == "uncertain"


@pytest.mark.parametrize("changed", ["file", "expiry", "health", "store_identity"])
def test_readonly_verify_binds_exact_credential_without_rewriting_history(refresh_flow, monkeypatch, changed):
    manager, record, effects, state, new = refresh_flow
    manager.apply("management-token", record["id"])
    before = manager.get("management-token", record["id"])
    ready = supervisor.readiness("test", "g1")
    if changed == "file":
        (state[0] / "test.g1.mcp-token").write_text("lwo_" + "z" * 40)
        # Even another healthy credential must not verify this older issuance receipt.
        monkeypatch.setattr(supervisor, "readiness", lambda *_: ready)
    elif changed == "expiry":
        monkeypatch.setattr(refresh.time, "time", lambda: before["evidence"]["expires_at"] + 1)
    elif changed == "health":
        monkeypatch.setattr(supervisor, "readiness", lambda *_: {"status": "unavailable"})
    else:
        monkeypatch.setattr(supervisor, "readiness", lambda *_: ready | {"stores_sha256": "f" * 64})
    with pytest.raises(ValueError):
        manager.verify("management-token", record["id"])
    assert manager.get("management-token", record["id"]) == before
    assert effects == ["issue", "revoke"]
