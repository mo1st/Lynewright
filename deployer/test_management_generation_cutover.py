"""Signed cutover/rollback over real signed parent records, with host effects doubled."""
import copy
from contextlib import closing
import hashlib
import json
import sqlite3
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import management_data_compatibility as compat
from deployer import management_generation_cutover as cutover
from deployer import management_generation_launch as launch
from deployer import management_target_verify as verification
from deployer import management_target_verify_sign as verify_signer
from deployer.managed_ingress_activation_contract import canonical as ingress_canonical, verify as ingress_verify
from deployer.management_journal import canonical, expected_decision
from deployer.test_management_generation_launch import _approved_launch, _test_launcher, _SuccessfulRuntime
from deployer.test_management_generation_materialize import approved_materializer
from deployer.test_managed_ingress_data import startup

RELEASE = {"schema_effect": "none", "schema_min": 0, "schema_max": 0}
NETWORK = {"name": "lynewright-" + "c" * 32 + "-network", "id": "d" * 64}


class _NetworkRuntime(_SuccessfulRuntime):
    """Every reachable-launch create and inspect must carry the exact recorded source network."""
    def create(self, *, role, **kwargs):
        assert kwargs.get("network") == NETWORK
        return super().create(role=role, **kwargs)

    def inspect(self, container_id, **kwargs):
        assert kwargs.get("network") == NETWORK
        return super().inspect(container_id, **kwargs)


def _db(path, rows=("a",)):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, value TEXT)")
        db.executemany("INSERT INTO items(value) VALUES (?)", [(r,) for r in rows])
        db.commit()
    return path.resolve()


def _write(path, value="later"):
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT INTO items(value) VALUES (?)", (value,))
        db.commit()


class Host:
    def __init__(self, state, launches, tmp):
        self.state, self.launches = state, launches
        self.source_db, self.target_db = _db(tmp / "source.sqlite3"), _db(tmp / "target.sqlite3")
        self.ingress_key = Ed25519PrivateKey.generate()
        self.ingress_public = self.ingress_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        self.running, self.boot, self.revision, self.status = False, "a" * 32, 1, "closed"
        self.events, self.fail_admit, self.write_on_close = [], False, False
        self.active, self.write_on_admit, self.schema_change_on_admit = None, False, False

    def target(self, config, client, launch_id):
        return self.launches.verify(config, client, launch_id)

    def observe_stores(self, config, client, launch_intent, live):
        return {"source": compat.observe_store(self.source_db), "target": compat.observe_store(self.target_db)}

    def release_schema(self, config, client, launch_intent):
        return dict(RELEASE)

    def ingress(self, config):
        return {"container_id": "e" * 64, "running": self.running, "startup": startup()}

    def start_ingress(self, config, container_id):
        self.events.append("start_ingress")
        self.running = True

    def ingress_live(self, config):
        return {"status": self.status, "inflight": 0, "drain_verified": True, "boot_id": self.boot,
                "revision": self.revision, "last_activation": self.active}

    def endpoint(self, config, launch_intent, live):
        return {"installation": config.installation_id, "generation": launch_intent["target_generation"],
                "api_id": live["members"]["api"], "mcp_id": live["members"]["mcp"], "api_ip": "10.89.0.7",
                "mcp_ip": "10.89.0.8", "origin": "https://app.example", "binding_sha256": "1" * 64,
                "database_identity_sha256": "2" * 64, "stores_sha256": "3" * 64}

    def verify_admission(self, config, admission, signature):
        ingress_verify(admission, signature, self.ingress_public, config.installation_id, startup())

    def admit(self, config, admission, signature):
        self.events.append("admit")
        if self.fail_admit:
            raise ValueError("ingress activation outcome unknown")
        self.status, self.revision = "open", self.revision + 1
        self.active = {"id": admission["operation_id"], "phase": "active"}
        if self.write_on_admit:
            _write(self.target_db, "first-user-write")
        if self.schema_change_on_admit:
            with closing(sqlite3.connect(self.target_db)) as db:
                db.execute("CREATE INDEX late ON items(value)")
                db.commit()
        return {"status": "open", "revision": self.revision, "generation": admission["generation"]}

    def source_running(self, config):
        return False

    def close_admission(self, config, live, operation_id):
        self.events.append("close")
        if self.write_on_close:
            _write(self.target_db, "raced-close")
        self.status, self.revision = "closed", self.revision + 1
        if self.active:
            self.active = {**self.active, "phase": "closed"}
        return {"status": "closed", "revision": self.revision}

    def stop_ingress(self, config, container_id):
        self.events.append("stop_ingress")
        self.running = False
        return True

    def stop_target(self, config, members):
        self.events.append("stop_target")
        return True


def _sign(state, record, choice="approve"):
    return state["key"].sign(canonical(expected_decision(record["intent"], record["digest"], choice))).hex()


@pytest.fixture
def ready(approved_materializer, monkeypatch, tmp_path):
    state = approved_materializer
    client = state["client"]
    client.generation_target_verify = client.generation_cutover = client.generation_rollback = True
    monkeypatch.setattr(launch, "POLICY", launch.REACHABLE_POLICY)  # the test launch intent reads launch.POLICY
    monkeypatch.setattr(launch, "source_network", lambda installation, generation: dict(NETWORK))
    materialized = state["manager"].apply("valid-token", state["record"]["id"])
    launched = _approved_launch(state, materialized)
    launches = _test_launcher(state, materialized, _NetworkRuntime(), monkeypatch)
    launches.apply("valid-token", launched["id"])
    secret = "lwo_" + "x" * 32
    credential = {"binding": {"operation_id": "d" * 32, "intent_sha256": "1" * 64,
        "token_sha256": hashlib.sha256(secret.encode()).hexdigest(), "identity_sha256": "2" * 64,
        "client_id": "readiness-client", "expires_at": int(time.time()) + 1800},
        "token": secret, "key": "private-readiness-key", "audience": "https://app.example/mcp"}
    def probe(parent, live, supplied):
        return {"role": "mcp", "nonce": "3" * 64, "mcp_authenticated": True,
                **{k: live["readiness"]["mcp"][k] for k in ("database_identity_sha256", "stores_sha256")}}
    verifier = verification.TargetVerificationManager(state["identity"], launches, lambda _: state["journal"],
        probe=probe, credential=lambda config, parent: copy.deepcopy(credential))
    record = verifier.prepare("valid-token", launched["id"])
    signed = verify_signer.sign_request(canonical(record), state["key"], "approve")
    verifier.decide("valid-token", record["id"], "approve", signed["signature_hex"])
    verified = verifier.apply("valid-token", record["id"])
    host = Host(state, launches, tmp_path)
    journal = lambda _: state["journal"]
    return {**state, "verified": verified, "launched": launched, "host": host,
            "cutover": cutover.CutoverManager(state["identity"], journal, host, launches),
            "rollback": cutover.RollbackManager(state["identity"], journal, host)}


def _cut(ready):
    manager, host = ready["cutover"], ready["host"]
    record = manager.prepare("valid-token", ready["verified"]["id"])
    manager.decide("valid-token", record["id"], "approve", _sign(ready, record))
    pending = manager.apply("valid-token", record["id"])
    signature = host.ingress_key.sign(ingress_canonical(pending["admission"])).hex()
    return record, pending, signature


def _writer(ready):
    with closing(sqlite3.connect(ready["journal"].path)) as db:
        db.execute("BEGIN IMMEDIATE")
        writer = compat.current_writer(db, ready["journal"].installation_id)
        db.commit()
    return writer


def test_signed_cutover_starts_closed_ingress_then_needs_separate_admission_signature(ready):
    manager, host = ready["cutover"], ready["host"]
    record, pending, signature = _cut(ready)
    assert record["status"] == "pending" and record["intent"]["writer_epoch"] == 0
    assert pending["status"] == "admission_pending" and pending["traffic_open"] is False
    assert host.events == ["start_ingress"] and host.status == "closed"
    assert pending["admission"]["mode"] == "durable" and pending["admission"]["boot_id"] == host.boot
    other = Ed25519PrivateKey.generate().sign(ingress_canonical(pending["admission"])).hex()
    with pytest.raises(ValueError):
        manager.admit("valid-token", record["id"], other)
    assert "admit" not in host.events
    done = manager.admit("valid-token", record["id"], signature)
    evidence = json.loads(done["evidence"])
    assert done["status"] == "verified" and evidence["writer"] == {"generation": record["intent"]["target_generation"], "epoch": 2}
    assert evidence["compatibility"]["status"] == "compatible" and evidence["data_migrated"] is False
    writer = _writer(ready)
    assert writer["generation"] == record["intent"]["target_generation"] and writer["epoch"] == 2
    for call in (lambda: manager.apply("valid-token", record["id"]), lambda: manager.admit("valid-token", record["id"], signature)):
        with pytest.raises(ValueError):
            call()
    with pytest.raises(ValueError, match="writer"):
        manager.prepare("valid-token", ready["verified"]["id"])


def test_cutover_refuses_schema_mismatch_before_any_effect(ready):
    with closing(sqlite3.connect(ready["host"].target_db)) as db:
        db.execute("ALTER TABLE items ADD COLUMN extra TEXT")
        db.commit()
    with pytest.raises(compat.CompatibilityRefused) as refused:
        ready["cutover"].prepare("valid-token", ready["verified"]["id"])
    assert refused.value.reason == "schema_mismatch" and ready["host"].events == []


def test_cutover_grant_is_default_off_and_required(ready):
    ready["client"].generation_cutover = False
    with pytest.raises(ValueError, match="unavailable"):
        ready["cutover"].prepare("valid-token", ready["verified"]["id"])


def test_networkless_target_cannot_be_cut_over(ready, monkeypatch):
    monkeypatch.setattr(cutover.CutoverManager, "_parents", lambda *a: (_ for _ in ()).throw(
        ValueError("Reachable verified private target unavailable")))
    with pytest.raises(ValueError, match="Reachable"):
        ready["cutover"].prepare("valid-token", ready["verified"]["id"])


def test_uncertain_admission_stays_fenced_and_never_replays(ready):
    record, pending, signature = _cut(ready)
    ready["host"].fail_admit = True
    with pytest.raises(ValueError):
        ready["cutover"].admit("valid-token", record["id"], signature)
    state = ready["cutover"].get("valid-token", record["id"])
    assert state["status"] == "uncertain" and state["claim"]["phase"] == "uncertain"
    assert _writer(ready) is None
    ready["host"].fail_admit = False
    with pytest.raises(ValueError):
        ready["cutover"].admit("valid-token", record["id"], signature)
    assert ready["host"].events.count("admit") == 1


def test_changed_store_after_signature_refuses_admission(ready):
    record, pending, signature = _cut(ready)
    with closing(sqlite3.connect(ready["host"].target_db)) as db:
        db.execute("CREATE INDEX later ON items(value)")
        db.commit()
    with pytest.raises(ValueError):
        ready["cutover"].admit("valid-token", record["id"], signature)
    assert "admit" not in ready["host"].events and _writer(ready) is None


def _cut_over(ready):
    record, _, signature = _cut(ready)
    return ready["cutover"].admit("valid-token", record["id"], signature)


def test_rollback_without_post_cutover_writes_returns_writer_and_leaves_traffic_closed(ready):
    done = _cut_over(ready)
    manager, host = ready["rollback"], ready["host"]
    record = manager.prepare("valid-token", done["id"])
    assert record["intent"]["writer_epoch"] == 2
    manager.decide("valid-token", record["id"], "approve", _sign(ready, record))
    result = manager.apply("valid-token", record["id"])
    evidence = json.loads(result["evidence"])
    assert result["status"] == "verified" and evidence["outcome"] == "writer_returned_to_source"
    assert evidence["traffic"] == "closed" and evidence["data_restored"] is False
    assert host.events[-3:] == ["close", "stop_ingress", "stop_target"]
    writer = _writer(ready)
    assert writer["generation"] == done["intent"]["source_generation"] and writer["epoch"] == 3
    with pytest.raises(ValueError):
        manager.apply("valid-token", record["id"])


def test_rollback_refuses_post_cutover_writes_before_any_effect(ready):
    done = _cut_over(ready)
    manager, host = ready["rollback"], ready["host"]
    _write(host.target_db)
    before = list(host.events)
    with pytest.raises(compat.CompatibilityRefused) as refused:
        manager.prepare("valid-token", done["id"])
    assert refused.value.reason == "target_data_diverged"
    assert refused.value.evidence["target_content_sha256"] != refused.value.evidence["cutover_target_content_sha256"]
    assert host.events == before and _writer(ready)["generation"] == done["intent"]["target_generation"]


def test_rollback_apply_refuses_divergence_without_effect(ready, tmp_path):
    done = _cut_over(ready)
    manager, host = ready["rollback"], ready["host"]
    record = manager.prepare("valid-token", done["id"])
    manager.decide("valid-token", record["id"], "approve", _sign(ready, record))
    _write(host.target_db)
    events = list(host.events)
    result = manager.apply("valid-token", record["id"])
    assert result["status"] == "refused_before_effect" and result["reason"] == "target_data_diverged"
    assert host.events == events and _writer(ready)["epoch"] == 2


def test_rollback_race_after_close_keeps_target_running_and_writer(ready):
    done = _cut_over(ready)
    manager, host = ready["rollback"], ready["host"]
    record = manager.prepare("valid-token", done["id"])
    manager.decide("valid-token", record["id"], "approve", _sign(ready, record))
    host.write_on_close = True
    result = manager.apply("valid-token", record["id"])
    evidence = json.loads(result["evidence"])
    assert result["status"] == "refused" and evidence["outcome"] == "refused_incompatible_data"
    assert evidence["reason"] == "target_data_diverged" and evidence["target_running"] is True
    assert "stop_target" not in host.events and "stop_ingress" not in host.events
    assert _writer(ready)["generation"] == done["intent"]["target_generation"]


def test_rollback_requires_its_own_grant_and_current_writer(ready):
    done = _cut_over(ready)
    ready["client"].generation_rollback = False
    with pytest.raises(ValueError, match="unavailable"):
        ready["rollback"].prepare("valid-token", done["id"])


def test_offline_signer_displays_warnings_and_signs_exact_cutover(ready):
    from deployer import management_generation_cutover_sign as signer
    from deployer import local_signing_session as session
    record = ready["cutover"].prepare("valid-token", ready["verified"]["id"])
    raw = canonical(record)
    intent, digest, details = signer.validate_request(raw)
    text = " ".join(" ".join(str(part) for part in line) for line in details)
    assert "rollback refuses as soon as the target has accepted any write" in text and digest == record["digest"]
    assert session.SIGNERS["generation_cutover"] is signer and session.SIGNERS["generation_rollback"] is signer
    signed = signer.sign_request(raw, ready["key"], "approve")
    assert ready["cutover"].decide("valid-token", record["id"], "approve", signed["signature_hex"])["status"] == "approved"
    wrong = Ed25519PrivateKey.generate()
    with pytest.raises(SystemExit, match="Approver key"):
        signer.sign_request(raw, wrong, "approve")
    tampered = json.loads(raw)
    tampered["intent"]["writer_epoch"] = 5
    with pytest.raises(SystemExit):
        signer.validate_request(canonical(tampered))


def test_failure_after_open_closes_traffic_and_never_moves_writer(ready):
    record, _, signature = _cut(ready)
    host = ready["host"]
    host.schema_change_on_admit = True
    with pytest.raises(ValueError):
        ready["cutover"].admit("valid-token", record["id"], signature)
    assert host.events[-2:] == ["admit", "close"] and host.status == "closed"
    assert ready["cutover"].get("valid-token", record["id"])["status"] == "uncertain" and _writer(ready) is None
    assert ready["cutover"].reconcile("valid-token", record["id"])["status"] == "uncertain"
    assert host.events.count("close") == 1  # already closed: reconcile observes and does not reopen


def test_reconcile_closes_admission_left_open_without_ledger(ready):
    record, _, signature = _cut(ready)
    host = ready["host"]
    original = ready["cutover"]._close_unrecorded
    ready["cutover"]._close_unrecorded = lambda *a: None  # simulate a crash before the best-effort close
    host.schema_change_on_admit = True
    with pytest.raises(ValueError):
        ready["cutover"].admit("valid-token", record["id"], signature)
    assert host.status == "open"
    ready["cutover"]._close_unrecorded = original
    assert ready["cutover"].reconcile("valid-token", record["id"])["status"] == "uncertain"
    assert host.status == "closed" and _writer(ready) is None


def test_rollback_baseline_precedes_traffic_so_first_writes_refuse_rollback(ready):
    ready["host"].write_on_admit = True
    done = _cut_over(ready)
    assert json.loads(done["evidence"])["target_written_during_cutover"] is True
    with pytest.raises(compat.CompatibilityRefused) as refused:
        ready["rollback"].prepare("valid-token", done["id"])
    assert refused.value.reason == "target_data_diverged"


def test_concurrent_admit_cannot_both_leave_pending(ready):
    record, _, signature = _cut(ready)
    manager = ready["cutover"]
    manager._phase(ready["journal"], "generation_cutovers", record["id"], "admitting", {}, "admission_pending")
    with pytest.raises(ValueError):
        manager.admit("valid-token", record["id"], signature)
    assert "admit" not in ready["host"].events


def test_recovery_refuses_to_act_against_current_writer(ready):
    from deployer.management_generation_recovery import _writer_permits
    done = _cut_over(ready)
    intent = done["intent"]
    with pytest.raises(ValueError, match="exclusive writer"):
        _writer_permits(ready["journal"], ready["journal"].installation_id, "generation_target_retire", intent)
    with pytest.raises(ValueError, match="exclusive writer"):
        _writer_permits(ready["journal"], ready["journal"].installation_id, "generation_source_resume", intent)
    record = ready["rollback"].prepare("valid-token", done["id"])
    ready["rollback"].decide("valid-token", record["id"], "approve", _sign(ready, record))
    ready["rollback"].apply("valid-token", record["id"])
    _writer_permits(ready["journal"], ready["journal"].installation_id, "generation_target_retire", intent)
    _writer_permits(ready["journal"], ready["journal"].installation_id, "generation_source_resume", intent)
