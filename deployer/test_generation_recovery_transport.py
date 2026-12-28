"""Signed recovery handlers over real MCP; container/release observations are doubles."""
import json
import logging
import sys
import time

import pytest

from starlette.testclient import TestClient

from deployer import management_service
from deployer.management_journal import canonical, expected_decision, validate_intent
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_generation_recovery import approved_recovery, _approve
from deployer.test_management_generation_materialize import approved_materializer
from deployer.test_management_materialize_transport import _registry
from deployer.test_management_service import TOKEN, rpc


def test_signed_mcp_retirement_and_private_resume_preserve_history(approved_recovery, monkeypatch):
    state = approved_recovery
    monkeypatch.setitem(sys.modules, "app", None)
    path = state["identity"].path
    data = _registry(state, grant=False)
    client_config = data["clients"][0]
    client_config.update(generation_fence=False, generation_snapshot=False,
                        generation_target_retire=True, generation_source_resume=True)
    generation = state["config"].generation
    data["generation"].update(id=generation.id, volumes=generation.volumes, networks=generation.networks,
        members=[vars(member) for member in generation.members])
    data["generation"]["release_identity"].update(image_id="sha256:" + "1" * 64)
    data["snapshot_stores"] = []
    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)
    save()
    state["manager"].identity = ManagementIdentity(path)
    monkeypatch.setattr(management_service, "GenerationRecoveryManager", lambda *args, **kwargs: state["manager"])
    monkeypatch.setattr(management_service.RestartManager, "journal", lambda *_: state["journal"])
    def endpoint():
        mcp = create_management_mcp(ManagementIdentity(path), management_service.UserServiceInspector(),
                                    logging.Logger("recovery-transport"))
        return TestClient(mcp.streamable_http_app(), base_url="https://management.example")
    def call(client, name, args):
        response = rpc(client, "management." + name, args)
        result = response.json()["result"]
        assert not result.get("isError"), response.text
        return result["structuredContent"]
    def approve(client, name, record):
        decision = expected_decision(record["intent"], record["digest"], "approve")
        return call(client, name + "_decide", {"operation_id": record["id"], "choice": "approve",
            "signature_hex": state["key"].sign(canonical(decision)).hex()})
    launch_id = state["launch_record"]["id"]
    original_launch = state["journal"].get(state["client"].id, launch_id)
    original_fence = state["journal"].get(state["client"].id, state["fence_id"])
    with endpoint() as client:
        assert rpc(client, "", method="tools/list", token=None).status_code == 401
        names = {item["name"] for item in rpc(client, "", method="tools/list").json()["result"]["tools"]}
        assert "management.generation_target_retire_prepare" in names
        assert "management.generation_source_resume_apply" in names
        retire = call(client, "generation_target_retire_prepare", {"launch_id": launch_id})
        assert approve(client, "generation_target_retire", retire)["status"] == "approved"
        wrong = rpc(client, "management.generation_source_resume_apply", {"operation_id": retire["id"]})
        assert wrong.json()["result"]["isError"] and not state["runtime"].effects
        stopped = call(client, "generation_target_retire_apply", {"operation_id": retire["id"]})
        assert stopped["status"] == "verified"
        resume = call(client, "generation_source_resume_prepare", {"launch_id": launch_id, "retire_id": retire["id"]})
        assert approve(client, "generation_source_resume", resume)["status"] == "approved"
        client_config["generation_source_resume"] = False
        save()
        revoked = rpc(client, "management.generation_source_resume_apply", {"operation_id": resume["id"]})
        assert revoked.json()["result"]["isError"]
        assert [effect[0] for effect in state["runtime"].effects] == ["stop", "stop"]
        client_config["generation_source_resume"] = True
        save()
        result = call(client, "generation_source_resume_apply", {"operation_id": resume["id"]})
        assert result["status"] == "verified"
        assert [effect[0] for effect in state["runtime"].effects] == ["stop", "stop", "start", "start"]
        evidence = json.loads(result["evidence"])
        assert evidence["public_traffic_restored"] is False and evidence["mcp_authenticated"] is False
        assert state["host"].running[state["source"]["ingress"]] is False
        for suffix, record in (("generation_target_retire", retire), ("generation_source_resume", resume)):
            duplicate = rpc(client, "management." + suffix + "_apply", {"operation_id": record["id"]})
            assert duplicate.json()["result"]["isError"]
        assert len(state["runtime"].effects) == 4
    with endpoint() as fresh:
        for suffix, record in (("generation_target_retire", retire), ("generation_source_resume", resume)):
            assert call(fresh, suffix + "_verify", {"operation_id": record["id"]})["status"] == "verified"
    assert state["journal"].get(state["client"].id, launch_id)["evidence"] == original_launch["evidence"]
    assert state["journal"].get(state["client"].id, state["fence_id"])["evidence"] == original_fence["evidence"]
    with state["journal"]._db() as db:
        assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 0


@pytest.mark.parametrize("changed", ["retire", "launch", "signature"])
def test_resume_commit_rechecks_approval_chain_before_releasing_claims(approved_recovery, monkeypatch, changed):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    retire = manager.prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, retire)
    manager.apply("valid-token", retire["id"])
    resume = manager.prepare_resume(state["config"], state["client"], state["launch_record"]["id"], retire["id"])
    _approve(state, resume)
    finish = journal.finish_generation_resume
    def change_before_commit(*args, **kwargs):
        with journal._db() as db:
            if changed == "signature":
                db.execute("UPDATE operations SET signature=? WHERE id=?", (b"x" * 64, resume["id"]))
            else:
                parent_id = retire["id"] if changed == "retire" else state["launch_record"]["id"]
                db.execute("UPDATE operations SET status='uncertain' WHERE id=?", (parent_id,))
        return finish(*args, **kwargs)
    monkeypatch.setattr(journal, "finish_generation_resume", change_before_commit)
    with pytest.raises(ValueError):
        manager.apply("valid-token", resume["id"])
    assert journal.get(state["client"].id, resume["id"])["status"] == "uncertain"
    assert journal.get(state["client"].id, state["fence_id"])["status"] == "resuming"
    with journal._db() as db:
        assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 3
    assert [kind for kind, _ in state["runtime"].effects] == ["stop", "stop", "start", "start"]


@pytest.mark.parametrize("action", ["generation_target_retire", "generation_source_resume"])
def test_expired_recovery_reconciles_only_observed_completed_effects(approved_recovery, monkeypatch, action):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    retire = manager.prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    _approve(state, retire)
    if action == "generation_source_resume":
        manager.apply("valid-token", retire["id"])
        record = manager.prepare_resume(state["config"], state["client"], state["launch_record"]["id"], retire["id"])
        _approve(state, record)
        method = "finish_generation_resume"
    else:
        record, method = retire, "finish_generation_retire"
    finish = getattr(journal, method)
    def lose_ack(*args, **kwargs):
        raise RuntimeError("lost completion acknowledgement")
    monkeypatch.setattr(journal, method, lose_ack)
    with pytest.raises(RuntimeError, match="acknowledgement"):
        manager.apply("valid-token", record["id"])
    effects = list(state["runtime"].effects)
    monkeypatch.setattr(journal, method, finish)
    monkeypatch.setattr(time, "time", lambda: record["intent"]["expires_at"] + 1)
    resolved = manager.reconcile("valid-token", record["id"], action)
    assert resolved["status"] == "verified"
    assert state["runtime"].effects == effects


def test_unknown_create_ack_refuses_retirement_and_preserves_source_claims(approved_recovery):
    state = approved_recovery
    journal = state["journal"]
    launch_id = state["launch_record"]["id"]
    resources = journal.get_generation_launch(launch_id)["resources"]
    resources["members"].pop("mcp")
    resources["uncertain_from_phase"] = "creating_mcp"
    with journal._db() as db:
        db.execute("UPDATE operations SET status='uncertain' WHERE id=?", (launch_id,))
        db.execute("UPDATE generation_launches SET phase='uncertain',resources=? WHERE operation_id=?",
                   (canonical(resources), launch_id))
    with pytest.raises(ValueError, match="identity uncertain"):
        state["manager"].prepare_retire(state["config"], state["client"], launch_id)
    assert not state["runtime"].effects
    assert journal.get(state["client"].id, state["fence_id"])["status"] == "fenced"
    with journal._db() as db:
        assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 3


@pytest.mark.parametrize("defect", ["missing_id", "invalid_image", "same_source_target"])
def test_recovery_intent_rejects_malformed_or_shared_member_identity(approved_recovery, defect):
    state = approved_recovery
    record = state["manager"].prepare_retire(state["config"], state["client"], state["launch_record"]["id"])
    intent = json.loads(canonical(record["intent"]))
    if defect == "missing_id":
        intent["source_members"]["api"].pop("container_id")
    elif defect == "invalid_image":
        intent["source_members"]["api"]["image_id"] = "latest"
    else:
        intent["target_members"]["api"] = intent["source_members"]["api"]["container_id"]
    with pytest.raises(ValueError, match="member identity"):
        validate_intent(intent, frozenset(state["client"].services), state["config"].installation_id,
                        state["config"].audience)
    assert not state["runtime"].effects


@pytest.mark.parametrize("startup", [False, True])
def test_interrupted_create_origin_survives_repeated_uncertainty(approved_recovery, startup):
    state = approved_recovery
    journal, launch_id = state["journal"], state["launch_record"]["id"]
    resources = journal.get_generation_launch(launch_id)["resources"]
    resources["members"].pop("mcp")
    with journal._db() as db:
        db.execute("UPDATE operations SET status='executing' WHERE id=?", (launch_id,))
        db.execute("UPDATE generation_launches SET phase='creating_mcp',resources=? WHERE operation_id=?",
                   (canonical(resources), launch_id))
    if startup:
        journal.interrupt_executions()
    else:
        journal.mark_uncertain(state["client"].id, launch_id)
    journal.mark_uncertain(state["client"].id, launch_id)
    claim = journal.get_generation_launch(launch_id)
    assert claim["phase"] == "uncertain" and claim["resources"]["uncertain_from_phase"] == "creating_mcp"
    with pytest.raises(ValueError, match="identity uncertain"):
        state["manager"].prepare_retire(state["config"], state["client"], launch_id)
    assert not state["runtime"].effects


def test_late_uncertainty_cannot_change_retired_launch_claim(approved_recovery):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    launch_id = state["launch_record"]["id"]
    retire = manager.prepare_retire(state["config"], state["client"], launch_id)
    _approve(state, retire)
    manager.apply("valid-token", retire["id"])
    before = journal.get_generation_launch(launch_id)
    journal.mark_uncertain(state["client"].id, launch_id)
    assert journal.get(state["client"].id, launch_id)["status"] == "retired"
    assert journal.get_generation_launch(launch_id) == before


def test_unclaimed_duplicate_preview_does_not_block_private_source_recovery(approved_recovery):
    state = approved_recovery
    manager, journal = state["manager"], state["journal"]
    launch_id = state["launch_record"]["id"]
    preview_intent = dict(state["launch_record"]["intent"], id="d" * 32, nonce="8" * 64)
    preview = journal.create(state["client"].id, preview_intent)
    _approve(state, preview)
    retire = manager.prepare_retire(state["config"], state["client"], launch_id)
    _approve(state, retire)
    manager.apply("valid-token", retire["id"])
    resume = manager.prepare_resume(state["config"], state["client"], launch_id, retire["id"])
    _approve(state, resume)
    assert manager.apply("valid-token", resume["id"])["status"] == "verified"
    with pytest.raises(ValueError):
        journal.claim_generation_launch(state["client"].id, preview["id"], {})
    assert [kind for kind, _ in state["runtime"].effects] == ["stop", "stop", "start", "start"]
