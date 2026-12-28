import json
import time

import pytest

from deployer import management_storage_migration as migration
from deployer.management_journal import canonical, expected_decision
from deployer.management_storage_fence_release import MigrationFenceReleaseManager
from deployer.test_management_generation import installed
from deployer.test_management_service import TOKEN
from deployer.test_management_storage_adoption import _approve, adoption


@pytest.fixture
def release(adoption, monkeypatch):
    env = adoption
    attestation = env["manager"].prepare(TOKEN)
    _approve(env, attestation)
    env["manager"].apply(TOKEN, attestation["id"])

    def inspect(token):
        preview = original_inspect(token)
        preview["preview"]["volumes"][0].update(observed_v1="f" * 64, legacy_matches=False)
        return preview

    original_inspect = env["inspector"].inspect
    monkeypatch.setattr(env["inspector"], "inspect", inspect)
    config = env["identity"].configuration()
    observed = {
        "contract_sha256": migration.sha(migration.contract_value(config)),
        "members": {member.container_id: {"running": False} for member in config.generation.members},
    }
    monkeypatch.setattr(migration._AttestedSourceHost, "observe", lambda *_: observed)
    fences = migration.MigrationFenceManager(env["manager"])
    pending_fence = fences.prepare(TOKEN, attestation["id"])
    _approve(env, pending_fence)
    fence = fences.apply(TOKEN, pending_fence["id"])
    return env, attestation, fence, observed, MigrationFenceReleaseManager(env["manager"])


def _signature(env, record):
    decision = expected_decision(record["intent"], record["digest"], "approve")
    return env["key"].sign(canonical(decision)).hex()


def test_release_requires_new_signature_and_preserves_signed_parent_evidence(release):
    env, attestation, fence, observed, manager = release
    journal = env["journal"]
    prepared = manager.prepare(TOKEN, fence["id"])
    assert prepared["intent"]["fence_sha256"] == fence["digest"]
    assert prepared["intent"]["attestation_sha256"] == attestation["digest"]
    with pytest.raises(ValueError, match="not approved"):
        manager.apply(TOKEN, prepared["id"])
    with pytest.raises(ValueError, match="Invalid human signature"):
        manager.decide(TOKEN, prepared["id"], "approve", _signature(env, fence))
    approved = manager.decide(TOKEN, prepared["id"], "approve", _signature(env, prepared))
    assert approved["status"] == "approved"
    with pytest.raises(ValueError, match="dedicated atomic path"):
        journal.claim("operator", prepared["id"])

    result = manager.apply(TOKEN, prepared["id"])
    assert result["status"] == "released"
    assert json.loads(result["evidence"])["host_actions_performed"] is False
    assert all(item["running"] is False for item in observed["members"].values())
    parent = journal.get("operator", fence["id"])
    assert parent["status"] == "released" and parent["evidence"] == fence["evidence"]
    assert journal.verify_storage_attestation("operator", attestation["id"])["activation_authorized"] is False
    with journal._db() as db:
        assert db.execute("SELECT COUNT(*) FROM service_claims").fetchone()[0] == 0
    with pytest.raises(ValueError):
        migration.preflight(env["manager"], TOKEN, attestation["id"], fence["id"])
    fresh = MigrationFenceReleaseManager(env["manager"])
    assert fresh.get(TOKEN, prepared["id"]) == fresh.apply(TOKEN, prepared["id"]) == result


def test_replaying_release_preserves_a_later_fence(release):
    env, attestation, fence, _, manager = release
    first = manager.prepare(TOKEN, fence["id"])
    competing = manager.prepare(TOKEN, fence["id"])
    for pending in (first, competing):
        manager.decide(TOKEN, pending["id"], "approve", _signature(env, pending))
    manager.apply(TOKEN, first["id"])

    fences = migration.MigrationFenceManager(env["manager"])
    replacement = fences.prepare(TOKEN, attestation["id"])
    _approve(env, replacement)
    fences.apply(TOKEN, replacement["id"])
    assert manager.apply(TOKEN, first["id"])["status"] == "released"
    with pytest.raises(ValueError):
        manager.apply(TOKEN, competing["id"])
    assert env["journal"].verify_fence_claim("operator", replacement["id"])["digest"] == replacement["digest"]


@pytest.mark.parametrize("change", ["started", "observation", "partial_claim", "activation", "expired", "grant"])
def test_release_rechecks_authorization_and_keeps_remaining_claims(release, monkeypatch, change):
    env, _, fence, observed, manager = release
    journal = env["journal"]
    prepared = manager.prepare(TOKEN, fence["id"])
    manager.decide(TOKEN, prepared["id"], "approve", _signature(env, prepared))
    if change == "started":
        next(iter(observed["members"].values()))["running"] = True
    elif change == "observation":
        observed["unexpected_consumer"] = True
    elif change == "expired":
        monkeypatch.setattr(time, "time", lambda: prepared["intent"]["expires_at"] + 1)
    elif change == "grant":
        env["data"]["clients"][0]["expires_at"] += 60
        env["save"]()
    with journal._db() as db:
        if change == "partial_claim":
            db.execute("DELETE FROM service_claims WHERE operation_id=? AND service='api'", (fence["id"],))
        elif change == "activation":
            db.execute("UPDATE operations SET status='migrating' WHERE id=?", (fence["id"],))
        claims = db.execute("SELECT * FROM service_claims ORDER BY service").fetchall()
    with pytest.raises(ValueError):
        manager.apply(TOKEN, prepared["id"])
    with journal._db() as db:
        assert db.execute("SELECT * FROM service_claims ORDER BY service").fetchall() == claims
    assert journal.get("operator", prepared["id"])["status"] == "approved"
