"""Deployment approval is separate from assistant intent and worker execution."""
import hashlib
import json
import sqlite3
import time

import pytest
from execution_contracts import DeploymentIntent, canonical_json

from app.services.integration_deployments import IntegrationDeployments, manifest_hash
from app.services.platform_services import PlatformStore, PlatformConflictError, PlatformNotFoundError, PlatformValidationError
from app.services.integration_registry import IntegrationRegistry
from app.tests.test_catalogue_installation import _native_manifest


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED","1")
    db=sqlite3.connect(":memory:"); db.row_factory=sqlite3.Row
    store=PlatformStore(lambda:db)
    registry=IntegrationRegistry(store)
    integration_id="lynewright.integration.deployment-test"
    record=registry.register(_native_manifest(integration_id))
    service=IntegrationDeployments(store)
    worker=service.enroll(name="Test worker",base_image="registry.example.test/runner/base@sha256:"+"a"*64)
    intent=DeploymentIntent(schema_version=1,deployment_id="dep_"+"1"*32,tenant_id="ten_default",project_id="test-project",
        integration_id=integration_id,worker_id=worker["worker_id"],kind="container",
        image="registry.example.test/runner/adapter@sha256:"+"b"*64,manifest_module="fixture_native.manifest",
        manifest_sha256=manifest_hash(record["manifest"]),cpu_millis=1000,memory_bytes=268435456,pids=64)
    encoded=canonical_json(intent); digest=hashlib.sha256(encoded.encode()).hexdigest()
    service.schema(db)
    db.execute("""INSERT INTO integration_deployments
        (id,tenant_id,project_id,client_id,installation_id,integration_id,worker_id,intent_json,intent_hash,snapshot_json,
         state,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,'awaiting_approval',?,?,?)""",
        (intent.deployment_id,"ten_default","test-project","client-a","install-test",integration_id,worker["worker_id"],encoded,digest,'{}',"assistant",time.time(),time.time()+600))
    db.commit()
    monkeypatch.setattr(service,"_current",lambda *_args,**_kwargs:(record,intent))
    yield service,worker,intent,digest,db
    db.close()


def test_request_is_not_worker_admitted_before_human_approval(prepared):
    service,worker,intent,digest,db=prepared
    identity=service.authenticate(worker["token"])
    assert service.claim(identity) is None
    assert db.execute("SELECT count(*) FROM deployment_approvals").fetchone()[0]==0


def test_failed_deployment_replacement_needs_fresh_approval_and_new_credential(prepared):
    service,worker,intent,digest,db=prepared
    assert 'replaces_deployment_id' not in intent.model_dump(mode='json')
    service.approve(intent.deployment_id,intent_hash=digest,actor='reviewer:first')
    old_token=service.claim(service.authenticate(worker['token']))['runner_token']
    with pytest.raises(PlatformConflictError):
        service.prepare_replacement(integration_id=intent.integration_id,project_id=intent.project_id,client_id='new-client',actor='assistant')
    db.execute("UPDATE integration_deployments SET state='needs_attention' WHERE id=?",(intent.deployment_id,))
    db.commit()
    with pytest.raises(PlatformConflictError,match='revoked'):
        service.prepare_replacement(integration_id=intent.integration_id,project_id=intent.project_id,client_id='new-client',actor='assistant')
    IntegrationRunnerService=__import__('app.services.integration_runner',fromlist=['IntegrationRunnerService']).IntegrationRunnerService
    IntegrationRunnerService(service.store).revoke(intent.integration_id)
    with pytest.raises(PlatformNotFoundError):
        service.prepare_replacement(integration_id=intent.integration_id,project_id='other-project',client_id='new-client',actor='assistant')
    replacement=service.prepare_replacement(integration_id=intent.integration_id,project_id=intent.project_id,client_id='new-client',actor='assistant')
    assert replacement['state']=='awaiting_approval'
    assert replacement['intent']['replaces_deployment_id']==intent.deployment_id
    assert service.claim(service.authenticate(worker['token'])) is None
    with pytest.raises(PlatformConflictError,match='pending'):
        service.prepare_replacement(integration_id=intent.integration_id,project_id=intent.project_id,client_id='new-client',actor='assistant')
    service.approve(replacement['id'],intent_hash=replacement['intent_hash'],actor='reviewer:replacement')
    envelope=service.claim(service.authenticate(worker['token']))
    assert envelope['runner_token']!=old_token
    assert envelope['intent']['replaces_deployment_id']==intent.deployment_id
    assert IntegrationRunnerService(service.store).authenticate(old_token) is None
    assert db.execute('SELECT count(*) FROM deployment_approvals').fetchone()[0]==2
    assert db.execute('SELECT deployment_id FROM deployment_targets').fetchone()[0]==replacement['id']


def test_worker_inventory_does_not_imply_source_build_support(prepared):
    service, worker, *_rest = prepared
    result = service.workers()
    assert result[0]["id"] == worker["worker_id"]
    assert result[0]["source_build_ready"] is False
    assert result[0]["source_build_status"] == "disabled"
    assert "token" not in result[0] and "token_hash" not in result[0]


def test_approval_pins_hash_issues_scoped_runner_and_does_not_enable(prepared):
    service,worker,intent,digest,db=prepared
    with pytest.raises(PlatformConflictError): service.approve(intent.deployment_id,intent_hash="0"*64,actor="user:admin")
    service.approve(intent.deployment_id,intent_hash=digest,actor="user:admin")
    identity=service.authenticate(worker["token"])
    first=service.claim(identity); second=service.claim(identity)
    assert first["runner_token"]==second["runner_token"]
    assert first["intent_hash"]==digest
    assert db.execute("SELECT count(*) FROM integration_runner_tokens").fetchone()[0]==1
    assert db.execute("SELECT approved_by FROM deployment_approvals").fetchone()[0]=="user:admin"
    assert not IntegrationRegistry(service.store).get(intent.integration_id)["enabled"]


def test_scope_and_worker_isolation(prepared):
    service,worker,intent,digest,db=prepared
    with pytest.raises(PlatformNotFoundError): service.get(intent.deployment_id,client_id="different-client")
    with pytest.raises(PlatformNotFoundError): service.get(intent.deployment_id,project_id="different-project")
    service.approve(intent.deployment_id,intent_hash=digest,actor="user:admin")
    other=service.enroll(name="Other worker",base_image="registry.example.test/runner/base@sha256:"+"c"*64)
    with pytest.raises(PlatformNotFoundError): service.observe(service.authenticate(other["token"]),intent.deployment_id,image_id="sha256:"+"a"*64)


def test_revocation_stops_claims_and_revokes_runtime_credential(prepared):
    service,worker,intent,digest,db=prepared
    service.approve(intent.deployment_id,intent_hash=digest,actor="user:admin")
    service.revoke_worker(worker["worker_id"])
    with pytest.raises(PlatformNotFoundError): service.authenticate(worker["token"])
    assert db.execute("SELECT revoked_at FROM integration_runner_tokens").fetchone()[0]
    assert service.get(intent.deployment_id)["state"]=="needs_attention"


def test_container_observation_alone_does_not_prove_readiness(prepared):
    service,worker,intent,digest,db=prepared
    service.approve(intent.deployment_id,intent_hash=digest,actor="user:admin")
    identity=service.authenticate(worker["token"]); service.claim(identity)
    result=service.observe(identity,intent.deployment_id,image_id="sha256:"+"d"*64)
    assert not result["runtime_ready"]
    db.execute("UPDATE integration_deployments SET ready_manifest=?,ready_at=?",(intent.manifest_sha256,time.time()));db.commit()
    result=service.observe(identity,intent.deployment_id,image_id="sha256:"+"d"*64)
    assert result["runtime_ready"]
    assert result["functional_execution_verified"] is False


def test_recovery_lease_preserves_approval_then_closes_after_final_failure(prepared):
    service,worker,intent,digest,db=prepared
    service.approve(intent.deployment_id,intent_hash=digest,actor="reviewer")
    identity=service.authenticate(worker["token"])
    service.claim(identity)
    image_id="sha256:"+"d"*64
    service.observe(identity,intent.deployment_id,image_id=image_id)
    db.execute("UPDATE integration_deployments SET ready_manifest=?,ready_at=? WHERE id=?",
               (intent.manifest_sha256,time.time(),intent.deployment_id));db.commit()
    service.observe(identity,intent.deployment_id,image_id=image_id)
    active=service.check_lease(identity,intent.deployment_id)
    assert active["active"] is True and active["intent_hash"]==digest
    db.execute("UPDATE integration_deployments SET dispatch_until=0 WHERE id=?",(intent.deployment_id,));db.commit()
    assert service.check_lease(identity,intent.deployment_id)["active"] is True
    with pytest.raises(PlatformValidationError):
        service.observe(identity,intent.deployment_id,error_code="worker_policy_or_runtime_failure",recoverable=True)
    service.observe(identity,intent.deployment_id,error_code="runtime_start_failed",recoverable=True)
    assert db.execute("SELECT revoked_at FROM integration_runner_tokens").fetchone()[0] is None
    assert service.check_lease(identity,intent.deployment_id)["active"] is True
    service.observe(identity,intent.deployment_id,error_code="recovery_attempts_exhausted")
    closed=service.check_lease(identity,intent.deployment_id)
    assert closed["active"] is False and closed["terminal"] is True


def test_expired_preview_never_issues_runner_token(prepared):
    service,worker,intent,digest,db=prepared
    db.execute("UPDATE integration_deployments SET expires_at=0");db.commit()
    with pytest.raises(PlatformConflictError): service.approve(intent.deployment_id,intent_hash=digest,actor="user:admin")
    assert db.execute("SELECT count(*) FROM integration_runner_tokens").fetchone()[0]==0


def test_runtime_observation_is_not_redispatched_when_readiness_is_late(prepared,monkeypatch):
    service,worker,intent,digest,db=prepared
    service.approve(intent.deployment_id,intent_hash=digest,actor="user:admin")
    identity=service.authenticate(worker["token"]);service.claim(identity)
    service.observe(identity,intent.deployment_id,image_id="sha256:"+"d"*64)
    monkeypatch.setattr(service,"_current",lambda *_args,**_kwargs:pytest.fail("Observed runtime must not be redispatched"))
    assert service.claim(identity) is None
    db.execute("UPDATE integration_deployments SET ready_manifest=?,ready_at=?",(intent.manifest_sha256,time.time()-120));db.commit()
    result=service.observe(identity,intent.deployment_id,image_id="sha256:"+"d"*64)
    assert result["state"]=="ready"
    assert not result["runtime_ready"]
    assert service.claim(identity) is None
    assert db.execute("SELECT revoked_at FROM integration_runner_tokens").fetchone()[0] is None


# --- a new catalogue serial must not invalidate an unchanged approved entry ---

def _snapshot_check(prepared, monkeypatch, current_snapshot):
    import app.services.integration_deployments as module
    from types import SimpleNamespace

    service, intent, db = prepared[0], prepared[2], prepared[4]
    approved = {"entry": {"id": intent.integration_id, "version": "1.0.0", "sha256": "a" * 64},
                "serial": 5, "signing_key_id": "68513a46881967bb", "index_sha256": "1" * 64}
    row = db.execute("SELECT * FROM integration_deployments WHERE id=?", (intent.deployment_id,)).fetchone()
    row = {**dict(row), "snapshot_json": json.dumps(approved)}
    monkeypatch.setattr("app.services.tenancy.require_project_in_tenant", lambda **_k: None)
    monkeypatch.setattr(module, "CatalogueService", lambda: SimpleNamespace(installation_snapshot=lambda *_a: current_snapshot(approved)))
    monkeypatch.setattr(module, "get_provenance", lambda *_a: {"status": "current", "kind": "catalogue"})
    return IntegrationDeployments._current(service, row)  # the fixture stubs the bound method


def test_new_catalogue_serial_with_identical_entry_keeps_deployment_valid(prepared, monkeypatch):
    _integration, intent = _snapshot_check(prepared, monkeypatch, lambda approved: {
        **approved, "serial": 6, "index_sha256": "2" * 64})
    assert intent.deployment_id == prepared[2].deployment_id


def test_changed_entry_still_invalidates_the_deployment(prepared, monkeypatch):
    with pytest.raises(PlatformConflictError, match="approved deployment inputs changed"):
        _snapshot_check(prepared, monkeypatch, lambda approved: {
            **approved, "serial": 6, "entry": {**approved["entry"], "sha256": "b" * 64}})
