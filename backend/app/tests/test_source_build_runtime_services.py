"""Exact approvals, assignment fencing and private transport scope."""
import base64
import hashlib
import json
import sqlite3
import time

import pytest
from execution_contracts import NodeMcpBuildIntent, canonical_json
from execution_contracts.node_recipe import RECIPE_SHA256
from execution_contracts.mcp_service import TRANSPORT_RECIPE_SHA256
from execution_contracts.network_recipe import BROKER_RECIPE_SHA256
from app.services.source_builds import SourceBuilds
from app.services.source_runtimes import SourceRuntimes
from app.services.integration_deployments import IntegrationDeployments
from app.services.platform_services import PlatformStore, PlatformConflictError, PlatformNotFoundError, PlatformValidationError


def test_catalogue_only_blocks_source_effects(monkeypatch):
    from app.services.source_builds import source_build_policy
    from app.services.platform_services import PlatformOperationError
    monkeypatch.setenv('LYNEWRIGHT_SOURCE_BUILDS_ENABLED','1')
    monkeypatch.setenv('LYNEWRIGHT_INSTALL_POLICY','catalogue-only')
    with pytest.raises(PlatformOperationError,match='catalogue-only'):
        source_build_policy()


def test_absent_generated_entrypoint_requires_explicit_build_script(tmp_path):
    from tools.verification.source_fixtures import inputs
    from execution_contracts.source_inputs import verify_build_inputs, SourceInputError
    data = inputs(tmp_path)
    intent = NodeMcpBuildIntent.model_validate({
        **data, 'build_id':'bld_'+'1'*32, 'tenant_id':'ten_default', 'project_id':'project-a',
        'integration_id':'lynewright.fixture', 'worker_id':'dw_'+'2'*32,
        'target_platform':'linux/amd64', 'lockfile_version':3, 'recipe_version':1, 'recipe_sha256':RECIPE_SHA256,
        'node_version':'24.0.0', 'npm_version':'11.0.0', 'entrypoint':'dist/server.js',
        'runtime_argv':['node','dist/server.js'], 'builder_image':'localhost/fixture@sha256:'+'a'*64,
        'runtime_image':'localhost/fixture@sha256:'+'a'*64,
    })
    with pytest.raises(SourceInputError, match='no build script'):
        verify_build_inputs(intent, tmp_path/'source.tar.gz', tmp_path/'dependencies.zip')
    selected = intent.model_copy(update={'build_script':'build', 'build_script_policy':'package_script'})
    verify_build_inputs(selected, tmp_path/'source.tar.gz', tmp_path/'dependencies.zip')
    existing = intent.model_copy(update={'entrypoint':'server.js', 'runtime_argv':['node','server.js']})
    verify_build_inputs(existing, tmp_path/'source.tar.gz', tmp_path/'dependencies.zip')


def test_telegram_approval_queues_exact_build_and_rejects_tampering(monkeypatch):
    from types import SimpleNamespace
    from app.services.mcp_human_approval import _approval_key, apply_telegram_source_build_approval
    subject = {'build_id':'bld_'+'1'*32, 'intent_hash':'a'*64}
    payload = {'kind':'mcp_human_approval', 'tool':'source_builds.approve', 'client_id':'client-a', 'subject':subject}
    payload['key'] = _approval_key(tool_name=payload['tool'], actor=SimpleNamespace(client_id='client-a'), project_id='project-a', subject=subject)
    assert len(json.dumps(payload, separators=(',', ':'))) <= 500
    action = {'tenant_id':'ten_default', 'project_id':'project-a', 'status':'approved', 'resolved_by':'reviewer', 'resolved_via':'telegram', 'payload_ref':json.dumps(payload)}
    calls = []
    monkeypatch.setattr(SourceBuilds, '__init__', lambda self, **kwargs: None)
    monkeypatch.setattr(SourceBuilds, 'approve', lambda self, build_id, **kwargs: calls.append((build_id, kwargs)) or {'state':'queued'})
    assert apply_telegram_source_build_approval(action)['state'] == 'queued'
    assert calls[0][1]['client_id'] == 'client-a'
    payload['subject']['intent_hash'] = 'b'*64
    action['payload_ref'] = json.dumps(payload)
    with pytest.raises(PlatformConflictError, match='exact request'):
        apply_telegram_source_build_approval(action)
    assert len(calls) == 1
    assert apply_telegram_source_build_approval({'payload_ref':'ordinary-reference'}) is None
    assert apply_telegram_source_build_approval({'payload_ref':'[]'}) is None


def test_scoped_build_history_explains_reconnection_and_keeps_isolation(prepared):
    _, _, builds, _, _, intent, _ = prepared
    with pytest.raises(PlatformNotFoundError, match='MCP client identity'):
        builds.get(intent.build_id, project_id='project-a', client_id='new-client')
    summary = builds.list(project_id='project-a', client_id='new-client')
    assert summary['items'] == []
    assert summary['scope'] == 'current_mcp_client'


def test_approved_build_retry_is_idempotent(prepared):
    db, _, builds, _, _, intent, digest = prepared
    builds.approve(intent.build_id, intent_hash=digest, project_id='project-a', client_id='client-a', actor='telegram:reviewer')
    assert builds.approve(intent.build_id, intent_hash=digest, project_id='project-a', client_id='client-a', actor='telegram:reviewer')['state'] == 'queued'
    assert db.execute('SELECT COUNT(*) FROM source_build_approvals').fetchone()[0] == 1


def test_source_build_mcp_approval_composes_prompt_before_telegram(prepared, monkeypatch):
    import asyncio
    from app import mcp_server
    from app.services.assistant_tools import register_assistant_tools
    from app.services.platform_capabilities import CapabilityActor
    _, deployments, _, _, _, intent, digest = prepared
    registry = mcp_server.MCPToolRegistry(deployments.store)
    register_assistant_tools(registry, include_automation=True)
    actor = CapabilityActor(client_id='client-a', name='Fixture', client_type='mcp',
        permission_mode='custom', granted_capabilities=frozenset({'integrations:approve-deployment'}),
        tenant_id='ten_default', project_ids=('project-a',))
    monkeypatch.setattr(registry, 'current_actor', lambda: actor)
    monkeypatch.setattr(registry, 'consume_actor_call', lambda _: None)
    monkeypatch.setattr('app.services.assistant_tools.require_project_in_tenant', lambda **_: {'project_id':'project-a'})
    async def pending(**request):
        assert 'Runtime argv:' in request['telegram_summary']
        assert 'server.js' in request['telegram_summary']
        assert request['subject'] == {'build_id':intent.build_id, 'intent_hash':digest}
        return {'status':'awaiting_telegram_approval'}
    monkeypatch.setattr(mcp_server, 'request_human_approval', pending)
    result = asyncio.run(mcp_server._invoke_with_human_approval(registry, 'source_builds.approve',
        {'project_id':'project-a', 'build_id':intent.build_id, 'intent_hash':digest}, None))
    assert result['status'] == 'awaiting_telegram_approval'


@pytest.fixture
def prepared(monkeypatch):
    for key in ('LYNEWRIGHT_DEPLOYMENTS_ENABLED','LYNEWRIGHT_SOURCE_BUILDS_ENABLED','LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED','LYNEWRIGHT_SOURCE_BROKER_ENABLED'):
        monkeypatch.setenv(key,'1')
    monkeypatch.setenv('LYNEWRIGHT_INSTALL_POLICY','confirm')
    db = sqlite3.connect(':memory:'); db.row_factory = sqlite3.Row
    store = PlatformStore(lambda:db)
    deployments = IntegrationDeployments(store)
    worker = deployments.enroll(name='Fixture',base_image='localhost/fixture@sha256:'+'a'*64)
    identity = deployments.authenticate(worker['token'])
    db.execute('CREATE TABLE IF NOT EXISTS tenant_projects(project_id TEXT PRIMARY KEY,tenant_id TEXT,status TEXT)')
    db.execute("INSERT INTO tenant_projects(project_id,tenant_id,status) VALUES('project-a','ten_default','active')")
    builds = SourceBuilds(store); builds.schema(db)
    intent = NodeMcpBuildIntent.model_validate({
        'build_id':'bld_'+'1'*32,'tenant_id':'ten_default','project_id':'project-a','integration_id':'lynewright.fixture',
        'worker_id':identity['id'],'source':{'repository_url':'https://github.com/acme/fixture','commit':'a'*40,
            'media_id':'med_'+'2'*24,'archive_sha256':'b'*64,'archive_bytes':1024},
        'lockfile_sha256':'c'*64,'lockfile_version':3,'dependencies':{'media_id':'med_'+'3'*24,
            'bundle_sha256':'d'*64,'bundle_bytes':2048,'lockfile_sha256':'c'*64,'manifest_sha256':'e'*64,'package_count':1,'target_platform':'linux/amd64'},
        'target_platform':'linux/amd64','recipe_version':1,'recipe_sha256':RECIPE_SHA256,'node_version':'24.0.0','npm_version':'11.0.0',
        'entrypoint':'server.js','runtime_argv':['node','server.js'],'builder_image':'localhost/fixture@sha256:'+'a'*64,
        'runtime_image':'localhost/fixture@sha256:'+'a'*64})
    encoded = canonical_json(intent); digest = hashlib.sha256(encoded.encode()).hexdigest()
    db.execute("INSERT INTO integration_source_builds(id,tenant_id,project_id,client_id,draft_id,worker_id,intent_json,intent_hash,state,created_by,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?, 'awaiting_approval',?,?,?)",
        (intent.build_id,'ten_default','project-a','client-a','drf_'+'4'*24,identity['id'],encoded,digest,'fixture',time.time(),time.time()+600)); db.commit()
    monkeypatch.setattr(builds,'_current',lambda row:intent)
    runtimes = SourceRuntimes(store)
    runtimes.report_capabilities(identity,{'worker_id':identity['id'],'observed_at':int(time.time()),'private_mcp_enabled':True,
        'rootless_podman':True,'cgroup_v2':True,'network_isolated':True,'platforms':['linux/amd64'],'transports':['mcp_http','mcp_stdio'],
        'transport_recipe_sha256':TRANSPORT_RECIPE_SHA256,'max_runtimes':4,'max_total_memory_bytes':1073741824,
        'max_memory_bytes':1073741824,'max_cpu_millis':2000,'max_pids':256,'brokered_http':True,'companion_services':True,'broker_recipe_sha256':BROKER_RECIPE_SHA256})
    yield db, deployments, builds, runtimes, identity, intent, digest
    db.close()


def successful(prepared):
    db, deployments, builds, runtimes, identity, intent, digest = prepared
    builds.approve(intent.build_id,intent_hash=digest,actor='user:human',project_id='project-a',client_id='client-a')
    envelope = builds.claim(identity)
    result = {'build_id':intent.build_id,'intent_sha256':digest,'builder_image':intent.builder_image,'output_image_id':'sha256:'+'f'*64,
        'source_archive_sha256':intent.source.archive_sha256,'lockfile_sha256':intent.lockfile_sha256,'dependency_bundle_sha256':intent.dependencies.bundle_sha256,
        'recipe_sha256':intent.recipe_sha256,'target_platform':intent.target_platform,'provenance_sha256':'0'*64,'completed_at':int(time.time()),'status':'built'}
    builds.complete(identity,intent.build_id,lease_id=envelope['lease_id'],result=result)
    return envelope,result


def running(prepared,hosting=None):
    _,_,_,runtimes,identity,intent,_ = prepared
    successful(prepared)
    runtime = runtimes.prepare(intent.build_id,project_id='project-a',client_id='client-a',hosting=hosting)
    assert runtimes.claim(identity) == []
    runtimes.approve(runtime['id'],project_id='project-a',client_id='client-a',intent_hash=runtime['intent_hash'],actor='user:human')
    envelope = runtimes.claim(identity)[0]
    runtimes.observe(identity,runtime['id'],lease_id=envelope['lease_id'],state='running',image_id=runtime['intent']['image_id'])
    return runtime,envelope


def test_hosted_discovery_probe_and_enable_preserve_approved_identity(prepared,monkeypatch):
    from app.services.integration_drafts import IntegrationDraftService
    from app.services.integration_management import IntegrationManagementService
    from app.services.integration_registry import IntegrationRegistry
    from app.services.integration_connections import ConnectionProfileService
    from app.services.integration_contributions import ContributionRegistry
    db,_,_,runtimes,_,intent,_=prepared
    runtime,_=running(prepared)
    calls=[]
    def forward(self,runtime_id,*,project_id,integration_id,payload,headers):
        self.require_connection(runtime_id,project_id=project_id,integration_id=integration_id)
        calls.append(payload['method'])
        method=payload['method']
        result=({'protocolVersion':'2025-06-18','capabilities':{'tools':{}},'serverInfo':{'name':'fixture','version':'1'}} if method=='initialize' else
                {'tools':[{'name':'fixture','description':'Read fixture','inputSchema':{'type':'object'},'annotations':{'readOnlyHint':True}}]} if method=='tools/list' else
                {'content':[{'type':'text','text':'verified fixture'}]} if method=='tools/call' else {})
        body=json.dumps({'jsonrpc':'2.0','id':payload.get('id'),'result':result}).encode() if 'id' in payload else b''
        return {'status_code':200 if body else 202,'content_type':'application/json','headers':{'content-type':'application/json','mcp-session-id':'fixture-session'},'body':body}
    monkeypatch.setattr(SourceRuntimes,'forward',forward)
    monkeypatch.setattr('app.services.application_logging.log_event',lambda **kwargs:None)
    draft=runtimes.create_draft(runtime['id'],project_id='project-a',client_id='client-a',actor='fixture')
    assert not draft['validation_errors'],draft
    value=draft['draft_json'];assert value['id']==intent.integration_id
    assert value['operations'][0]['enabled'] is False
    registry=IntegrationRegistry(runtimes.store,tenant_id='ten_default')
    connections=ConnectionProfileService(runtimes.store,tenant_id='ten_default',registry=registry)
    manager=IntegrationManagementService(registry,connections,ContributionRegistry(registry,connections=connections),actor_id='fixture')
    service=IntegrationDraftService(manager,project_id='project-a',actor_id='fixture',store=runtimes.store)
    value['operations'][0]['enabled']=True
    service.update(draft['id'],value)
    probed=service.probe(draft['id'],operation_id='fixture')
    assert probed['status']=='probed'
    confirmation=service.prepare_enable(draft['id'])['install_confirmation']
    enabled=service.enable(draft['id'],confirm=confirmation)
    assert enabled['status']=='enabled'
    assert connections.list(intent.integration_id,project_id='project-a')[0]['origin_kind']=='managed_source'
    assert 'tools/call' in calls


def test_build_requires_exact_approval_and_claim_is_once(prepared):
    _,_,builds,_,identity,intent,digest = prepared
    assert builds.claim(identity) is None
    with pytest.raises(PlatformConflictError): builds.approve(intent.build_id,intent_hash='0'*64,actor='user',project_id='project-a')
    builds.approve(intent.build_id,intent_hash=digest,actor='user',project_id='project-a')
    assert builds.claim(identity)['intent_hash'] == digest
    assert builds.claim(identity) is None


def test_completion_retry_is_idempotent_and_scope_is_strict(prepared):
    _,_,builds,_,identity,intent,_ = prepared
    envelope,result = successful(prepared)
    assert builds.complete(identity,intent.build_id,lease_id=envelope['lease_id'],result=result)['state'] == 'built'
    with pytest.raises(PlatformNotFoundError): builds.get(intent.build_id,project_id='other')
    with pytest.raises(PlatformNotFoundError): builds.get(intent.build_id,client_id='other')
    with pytest.raises(PlatformNotFoundError): builds.complete(identity,intent.build_id,lease_id='0'*48,result=result)


def test_cancel_invalidates_active_build_lease(prepared):
    _,_,builds,_,identity,intent,digest = prepared
    builds.approve(intent.build_id,intent_hash=digest,actor='user',project_id='project-a')
    envelope = builds.claim(identity)
    builds.cancel(intent.build_id,project_id='project-a')
    with pytest.raises(PlatformConflictError): builds.lease(identity,intent.build_id,envelope['lease_id'])


def test_runtime_is_separate_approval_and_bound_to_integration(prepared):
    _,_,_,runtimes,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    assert runtimes.require_connection(runtime['id'],project_id='project-a',integration_id='lynewright.fixture')
    with pytest.raises(PlatformConflictError): runtimes.require_connection(runtime['id'],project_id='project-a',integration_id='lynewright.other')
    with pytest.raises(PlatformNotFoundError): runtimes.get(runtime['id'],client_id='other')
    runtimes.stop(runtime['id'],project_id='project-a')
    with pytest.raises(PlatformConflictError): runtimes.lease(identity,runtime['id'],lease_id=envelope['lease_id'])
    with pytest.raises(PlatformConflictError): runtimes.require_connection(runtime['id'],project_id='project-a',integration_id='lynewright.fixture')


def test_runtime_recovery_lease_requires_unchanged_approval_and_worker(prepared):
    db,_,_,runtimes,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    db.execute("UPDATE source_runtimes SET state='needs_attention' WHERE id=?",(runtime['id'],));db.commit()
    claimed = runtimes.claim(identity)
    assert len(claimed) == 1 and claimed[0]['action'] == 'observe'
    lease = runtimes.check_lease(identity,runtime['id'],lease_id=envelope['lease_id'])
    assert lease['active'] is True
    assert lease['intent_hash'] == runtime['intent_hash']
    db.execute("UPDATE source_runtime_approvals SET intent_hash=? WHERE runtime_id=?",('0'*64,runtime['id']));db.commit()
    changed = runtimes.check_lease(identity,runtime['id'],lease_id=envelope['lease_id'])
    assert changed['active'] is False and changed['terminal'] is False
    assert changed['reason'] == 'approval_changed'
    db.execute("UPDATE source_runtimes SET state='stopped' WHERE id=?",(runtime['id'],));db.commit()
    stopped = runtimes.check_lease(identity,runtime['id'],lease_id=envelope['lease_id'])
    assert stopped['active'] is False and stopped['terminal'] is True


def test_recovery_lease_only_accepts_recoverable_attention_codes(prepared):
    db,_,_,runtimes,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    for error_code in ('', 'container_not_running', 'runtime_container_not_running', 'runtime_start_failed', 'runtime_requires_attention',
                       'broker_companion_start_failed', 'broker_companion_unhealthy', 'worker_capacity_exhausted'):
        db.execute("UPDATE source_runtimes SET state='needs_attention',error_code=? WHERE id=?",(error_code,runtime['id']));db.commit()
        assert runtimes.check_lease(identity,runtime['id'],lease_id=envelope['lease_id'])['active'] is True
    db.execute("UPDATE source_runtimes SET error_code='approval_revoked' WHERE id=?",(runtime['id'],));db.commit()
    lease = runtimes.check_lease(identity,runtime['id'],lease_id=envelope['lease_id'])
    assert lease['active'] is False and lease['terminal'] is False
    assert lease['reason'] == 'not_recoverable'


@pytest.mark.parametrize(('state','error_code'),[
    ('stopped',''), ('needs_attention','worker_revoked'), ('needs_attention','runtime_requires_attention'),
])
def test_legacy_runtime_lease_returns_409_for_inactive_runtime(prepared,state,error_code):
    from fastapi import HTTPException
    from app.routers import integration_deployments as router
    db,deployments,_,_,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    db.execute("UPDATE source_runtimes SET state=?,error_code=? WHERE id=?",(state,error_code,runtime['id']));db.commit()
    with pytest.raises(HTTPException) as exc:
        router.runtime_lease(runtime['id'],router.SourceLease(lease_id=envelope['lease_id']),(deployments,identity))
    assert exc.value.status_code == 409


def test_legacy_runtime_lease_keeps_active_response_and_assignment_fencing(prepared):
    from fastapi import HTTPException
    from app.routers import integration_deployments as router
    _,deployments,_,_,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    payload = router.SourceLease(lease_id=envelope['lease_id'])
    assert router.runtime_lease(runtime['id'],payload,(deployments,identity)) == {'active':True}
    other = deployments.enroll(name='Other fixture worker',base_image='localhost/fixture@sha256:'+'a'*64)
    other_identity = deployments.authenticate(other['token'])
    for assigned_identity,lease_id in ((other_identity,envelope['lease_id']),(identity,'0'*48)):
        with pytest.raises(HTTPException) as exc:
            router.runtime_lease(runtime['id'],router.SourceLease(lease_id=lease_id),(deployments,assigned_identity))
        assert exc.value.status_code == 409


def test_recovery_lease_route_returns_structured_inactive_status(prepared):
    from app.routers import integration_deployments as router
    db,deployments,_,_,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    db.execute("UPDATE source_runtimes SET state='needs_attention',error_code='approval_revoked' WHERE id=?",(runtime['id'],));db.commit()
    result = router.runtime_recovery_lease(runtime['id'],router.SourceLease(lease_id=envelope['lease_id']),
                                           (deployments,identity))
    assert result['active'] is False
    assert result['reason'] == 'not_recoverable'


def test_legacy_needs_attention_rows_hold_capacity_after_migration(prepared):
    from execution_contracts.source_runtime import SourceRuntimeIntent
    db,_,_,runtimes,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    db.execute("UPDATE source_runtimes SET state='needs_attention' WHERE id=?",(runtime['id'],))
    # Upgrade shape: the column already exists with 0 from an earlier rollout, marker absent.
    db.execute("UPDATE source_runtimes SET capacity_held=0 WHERE id=?",(runtime['id'],))
    db.execute("DROP TABLE source_runtime_migrations")
    db.commit()
    SourceRuntimes.schema(db)
    assert db.execute("SELECT capacity_held FROM source_runtimes WHERE id=?",(runtime['id'],)).fetchone()[0] == 1
    # A legacy observation (no capacity_held field) must not release the hold.
    runtimes.observe(identity,runtime['id'],lease_id=envelope['lease_id'],state='needs_attention',
                     image_id=runtime['intent']['image_id'],error_code='runtime_container_not_running')
    assert db.execute("SELECT capacity_held FROM source_runtimes WHERE id=?",(runtime['id'],)).fetchone()[0] == 1
    report = json.loads(db.execute("SELECT report_json FROM source_runtime_capabilities WHERE worker_id=?",(identity['id'],)).fetchone()[0])
    report.update(max_runtimes=1,observed_at=int(time.time()))
    runtimes.report_capabilities(identity,report)
    other = SourceRuntimeIntent.model_validate(runtime['intent']).model_copy(update={'runtime_id':'srt_'+'9'*32})
    with pytest.raises(PlatformConflictError,match='capacity'):
        with runtimes.store.connection() as check_db:
            runtimes._capacity(check_db,other)
    runtimes.observe(identity,runtime['id'],lease_id=envelope['lease_id'],state='needs_attention',
                     image_id=runtime['intent']['image_id'],error_code='container_not_running',capacity_held=False)
    SourceRuntimes.schema(db)
    assert db.execute("SELECT capacity_held FROM source_runtimes WHERE id=?",(runtime['id'],)).fetchone()[0] == 0
    # The one-time migration never runs again.
    assert db.execute("SELECT COUNT(*) FROM source_runtime_migrations WHERE name='capacity_held_v1'").fetchone()[0] == 1


def test_capacity_hold_follows_observed_state(prepared):
    db,_,_,runtimes,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    held = lambda: db.execute("SELECT capacity_held FROM source_runtimes WHERE id=?",(runtime['id'],)).fetchone()[0]
    observe = lambda **kw: runtimes.observe(identity,runtime['id'],lease_id=envelope['lease_id'],
                                            image_id=runtime['intent']['image_id'],**kw)
    observe(state='running'); assert held() == 1
    observe(state='needs_attention',error_code='runtime_container_not_running'); assert held() == 1
    observe(state='needs_attention',error_code='container_missing',capacity_held=False); assert held() == 0
    observe(state='needs_attention',error_code='container_not_running',capacity_held=True); assert held() == 1
    observe(state='stopped'); assert held() == 0


def test_revocation_blocks_build_and_runtime_protocol(prepared):
    from fastapi import HTTPException
    from app.routers import integration_deployments as router
    db,deployments,builds,runtimes,identity,_,_ = prepared
    runtime,envelope = running(prepared)
    deployments.revoke_worker(identity['id'])
    assert db.execute("SELECT capacity_held FROM source_runtimes WHERE id=?",(runtime['id'],)).fetchone()[0] == 1
    with pytest.raises(HTTPException) as exc:
        router.runtime_lease(runtime['id'],router.SourceLease(lease_id=envelope['lease_id']),(deployments,identity))
    assert exc.value.status_code == 409
    with pytest.raises(PlatformNotFoundError): builds.claim(identity)
    with pytest.raises(PlatformNotFoundError): runtimes.require_connection(runtime['id'],project_id='project-a',integration_id='lynewright.fixture')


def test_companion_memory_counts_toward_worker_capacity(prepared):
    _,_,_,runtimes,_,intent,_ = prepared
    successful(prepared)
    with pytest.raises(PlatformConflictError,match='capacity'):
        runtimes.prepare(intent.build_id,project_id='project-a',client_id='client-a',hosting={'egress_profile':'brokered_http',
            'companions':[{'name':'backend','image':'docker.io/acme/backend@sha256:'+'a'*64,'port':8080,'memory_bytes':1073741824}]})


def test_broker_is_explicit_and_cannot_be_enabled_by_stale_worker(prepared):
    db,_,_,runtimes,_,intent,_ = prepared
    successful(prepared)
    db.execute('UPDATE source_runtime_capabilities SET received_at=?',(time.time()-100,)); db.commit()
    with pytest.raises(PlatformConflictError,match='fresh'):
        runtimes.prepare(intent.build_id,project_id='project-a',client_id='client-a',hosting={'egress_profile':'brokered_http','network':{'allowed_hosts':['*']}})


def test_mcp_claim_fences_body_and_limits_responses(prepared):
    db,_,_,runtimes,identity,_,_ = prepared
    runtime,_ = running(prepared)
    db.execute("INSERT INTO source_mcp_requests(id,runtime_id,worker_id,state,payload_json,headers_json,created_at,expires_at) VALUES('smr_a',?,?,'queued',?,'{}',?,?)",
               (runtime['id'],identity['id'],json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list'}),time.time(),time.time()+20)); db.commit()
    request = runtimes.claim_request(identity)
    assert request['payload']['method'] == 'tools/list'
    assert runtimes.claim_request(identity) is None
    assert db.execute("SELECT payload_json FROM source_mcp_requests WHERE id='smr_a'").fetchone()[0] == '{}'
    with pytest.raises(PlatformValidationError): runtimes.complete_request(identity,'smr_a',lease_id=request['lease_id'],response={'status_code':200,'headers':{'authorization':'secret'},'body_base64':''})
    response = {'status_code':200,'headers':{'content-type':'application/json'},'body_base64':base64.b64encode(b'{}').decode()}
    runtimes.complete_request(identity,'smr_a',lease_id=request['lease_id'],response=response)
    with pytest.raises(PlatformConflictError): runtimes.complete_request(identity,'smr_a',lease_id=request['lease_id'],response=response)


def test_image_release_requires_stopped_runtimes_and_is_fenced(prepared):
    db,_,builds,runtimes,identity,intent,_=prepared
    runtime,envelope=running(prepared)
    with pytest.raises(PlatformConflictError,match='Stop every runtime'):
        builds.release(intent.build_id,project_id='project-a',client_id='client-a',actor='user:owner')
    runtimes.stop(runtime['id'],project_id='project-a')
    runtimes.observe(identity,runtime['id'],lease_id=envelope['lease_id'],state='stopped',image_id=runtime['intent']['image_id'])
    builds.release(intent.build_id,project_id='project-a',client_id='client-a',actor='user:owner')
    cleanup=builds.claim(identity)
    assert cleanup['action']=='release'
    with pytest.raises(PlatformConflictError):builds.complete_release(identity,intent.build_id,lease_id='0'*48)
    assert builds.complete_release(identity,intent.build_id,lease_id=cleanup['lease_id'])['released']
    assert builds.complete_release(identity,intent.build_id,lease_id=cleanup['lease_id'])['released']
    assert db.execute('SELECT requested_by FROM source_build_releases').fetchone()[0]=='user:owner'
    with pytest.raises(PlatformConflictError):runtimes.prepare(intent.build_id,project_id='project-a',client_id='client-a')

