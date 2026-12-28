"""Signed restart flow with real manager/journal checks and external boundary doubles."""
import hashlib
import json

import pytest

from deployer import management_ingress_restart as restart
from deployer import managed_ingress_launcher as launcher
from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer.management_journal import ManagementJournal, canonical, expected_decision
from deployer.management_readiness_refresh import ReadinessRefreshManager
from deployer.test_management_ingress_restart import env


@pytest.fixture
def signed_flow(env, monkeypatch):
    manager = env["manager"]
    manager.identity.path = env["path"]
    env["running"], env["effects"] = False, []
    physical = {"container_id": env["cid"], "registration": {"image_id": "sha256:" + "a" * 64},
        "resources": {}, "binding": {"launcher_sha256": launcher._SOURCE}, "root": env["tmp"],
        "runtime": "6" * 64}
    proof = {"token_file_identity": "1" * 64, "token_sha256": hashlib.sha256(env["token_raw"]).hexdigest(),
        "expires_at": env["token_expiry"]}
    refresh_intent = {"source_resume_id": "7" * 32, "source_resume_digest": "8" * 64,
        "destination": "test.source-v1.mcp-token", "management_actor": "operator",
        "management_audience": env["config"].audience,
        "state_evidence": {"database_identity_sha256": "2" * 64, "stores_sha256": "3" * 64}}
    refresh_row = {"digest": "a" * 64, "status": "verified", "evidence": json.dumps(proof)}
    monkeypatch.setattr(manager, "_refresh_proof", lambda *_: (
        refresh_row, refresh_intent, restart._sha(canonical(proof))))
    monkeypatch.setattr(manager, "_refresh_row", lambda *_: (refresh_row, refresh_intent))
    monkeypatch.setattr(manager.readiness, "_approved", lambda *_args, **_kwargs: refresh_intent)
    resume = {"digest": "8" * 64}
    monkeypatch.setattr(manager, "_source_resume", lambda *_: resume)
    history = ManagementJournal.verify_history

    def source_history(self, actor, operation_id, action, statuses):
        if action == "generation_source_resume":
            assert actor == "operator" and operation_id == "7" * 32
            return resume
        return history(self, actor, operation_id, action, statuses)

    monkeypatch.setattr(ManagementJournal, "verify_history", source_history)

    def inspect(_config, _members, *, running=False):
        if running != "either" and env["running"] is not running:
            raise ValueError("Unexpected ingress process state")
        return physical

    monkeypatch.setattr(manager, "_physical", inspect)
    monkeypatch.setattr(manager.host, "observe", lambda _: {"members": {
        env["cid"]: {"running": env["running"], "role": "ingress", "service_id": "ingress"}}})

    def start(args):
        assert args == ["start", env["cid"]]
        env["effects"].append(args)
        env["running"] = True
        return b""

    monkeypatch.setattr(launcher.generation, "_run", start)
    monkeypatch.setattr(launcher.generation, "_json", lambda _: [{"Id": env["cid"]}])
    monkeypatch.setattr(launcher, "_inspect", lambda *_: {"running": env["running"], "runtime_sha256": physical["runtime"]})
    monkeypatch.setattr(launcher, "_image", lambda *_: [])
    live = {"status": "closed", "active_target": None, "inflight": 0, "drain_verified": True,
        "revision": 1, "last_close": None, "last_activation": None, "cutover_authorized": False,
        "boot_id": "0" * 32}
    env["live"] = live
    monkeypatch.setattr(launcher, "live", lambda *_: dict(live))
    monkeypatch.setattr(launcher, "probe", lambda *_: {"status": "verified", "activation_authorized": False, "boot_id": live["boot_id"]})
    monkeypatch.setattr(supervisor, "readiness", lambda *_: {"status": "ready", "mcp_authenticated": True,
        **refresh_intent["state_evidence"]})
    path = env["tmp"] / refresh_intent["destination"]
    path.write_bytes(env["token_raw"])
    path.chmod(0o600)
    def token_identity(_path, protocol="device-inode.v1"):
        assert protocol == "device-inode.v1"
        return "1" * 64

    monkeypatch.setattr(legacy, "_token_identity", token_identity)
    record = manager.prepare("valid-token", "7" * 32, "9" * 32)
    decision = expected_decision(record["intent"], record["digest"], "approve")
    signature = env["key"].sign(canonical(decision)).hex()
    assert manager.decide("valid-token", record["id"], "approve", signature)["status"] == "approved"
    return env | {"record": record, "physical": physical, "refresh_row": refresh_row}


def test_real_manager_checks_complete_signed_closed_restart(signed_flow):
    state = signed_flow
    manager, record = state["manager"], state["record"]
    result = manager.apply("valid-token", record["id"])
    assert result["status"] == "verified"
    assert manager.verify("valid-token", record["id"])["status"] == "verified"
    assert state["effects"] == [["start", state["cid"]]]
    assert state["live"]["status"] == "closed" and state["live"]["active_target"] is None
    with pytest.raises(ValueError):
        manager.apply("valid-token", record["id"])
    assert len(state["effects"]) == 1


def test_lost_start_ack_reconciles_without_second_start(signed_flow, monkeypatch):
    state = signed_flow
    manager, record = state["manager"], state["record"]
    start = launcher.generation._run

    def lost_ack(args):
        start(args)
        raise RuntimeError("lost start acknowledgement")

    monkeypatch.setattr(launcher.generation, "_run", lost_ack)
    with pytest.raises(RuntimeError, match="acknowledgement"):
        manager.apply("valid-token", record["id"])
    assert manager.get("valid-token", record["id"])["status"] == "uncertain"
    assert manager.reconcile("valid-token", record["id"])["status"] == "verified"
    assert len(state["effects"]) == 1


def test_same_generation_lock_blocks_restart_without_claim_or_effect(signed_flow):
    state = signed_flow
    with ReadinessRefreshManager.generation_lock(state["tmp"], "test", "source-v1"):
        with pytest.raises(ValueError, match="active"):
            state["manager"].apply("valid-token", state["record"]["id"])
    assert state["effects"] == []
    assert state["manager"].get("valid-token", state["record"]["id"])["status"] == "approved"


@pytest.mark.parametrize("change", ["grant", "config", "credential"])
def test_changed_approved_binding_refuses_before_start(signed_flow, change):
    state = signed_flow
    if change == "grant":
        state["client"].ingress_restart = False
    elif change == "config":
        state["path"].write_text('{"changed":true}')
    else:
        evidence = json.loads(state["refresh_row"]["evidence"])
        evidence["token_sha256"] = "e" * 64
        state["refresh_row"]["evidence"] = json.dumps(evidence)
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", state["record"]["id"])
    assert state["effects"] == []


@pytest.mark.parametrize("change", ["grant", "boot", "credential", "runtime"])
def test_probe_time_change_never_records_verified_or_repeats_start(signed_flow, monkeypatch, change):
    state = signed_flow
    probe = launcher.probe

    def change_during_probe(*args):
        result = probe(*args)
        if change == "grant":
            state["client"].ingress_restart = False
        elif change == "boot":
            state["live"]["boot_id"] = "f" * 32
        elif change == "credential":
            (state["tmp"] / "test.source-v1.mcp-token").write_bytes(b"lwo_" + b"z" * 40)
        else:
            state["physical"]["runtime"] = "f" * 64
        return result

    monkeypatch.setattr(launcher, "probe", change_during_probe)
    with pytest.raises(ValueError):
        state["manager"].apply("valid-token", state["record"]["id"])
    journal = state["factory"](state["config"])
    assert journal.get("operator", state["record"]["id"])["status"] == "uncertain"
    with journal._db() as db:
        assert db.execute("SELECT service FROM service_claims WHERE operation_id=?",
                          (state["record"]["id"],)).fetchall()
    assert state["effects"] == [["start", state["cid"]]]
