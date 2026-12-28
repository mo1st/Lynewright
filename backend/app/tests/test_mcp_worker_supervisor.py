from dataclasses import replace
import json

import pytest
from mcp.server.auth.provider import AccessToken

from app.tests.test_mcp_environments import environment_db
from app.services.integration_deployments import IntegrationDeployments
from app.services.mcp_environments import create_environment
from app.services.mcp_human_approval import bind_human_approval
from app.services.mcp_oauth import MCPOAuthService
from app.services.mcp_worker_supervisor import clean_environment_supervisor
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError

IMAGE = 'registry.example.test/runner@sha256:' + 'a' * 64


@pytest.fixture
def clean_worker(environment_db, monkeypatch):
    db, store, source_actor = environment_db
    monkeypatch.setenv('LYNEWRIGHT_DEPLOYMENTS_ENABLED', '1')
    monkeypatch.setenv('LYNEWRIGHT_SECRET_KEY', 'worker-supervisor-test-key-material')
    scopes = set(source_actor.granted_capabilities) | {'integrations:deploy'}
    source_actor = replace(source_actor, granted_capabilities=frozenset(scopes))
    encoded = json.dumps(sorted(scopes))
    db.execute('UPDATE mcp_oauth_grants SET approved_scopes_json=?', (encoded,))
    db.execute('UPDATE mcp_oauth_access_tokens SET scopes_json=?', (encoded,))
    db.commit()
    monkeypatch.setattr('app.services.choice_channel._telegram_target', lambda *_args: None)
    parent = IntegrationDeployments(store, tenant_id='original')
    source_worker = parent.enroll(name='Parent worker', base_image=IMAGE)
    with bind_human_approval({'decision':'approve', 'approved_by':'human:1',
        'approval_subject':{'name':'Clean test','source_tenant_id':'original'}}):
        environment = create_environment(store, source_actor, name='Clean test')
    target_actor = MCPOAuthService(store, issuer_url='https://test.invalid', resource_url='https://test.invalid/mcp').actor_for_access_token(
        AccessToken(token='test-token', client_id='client', scopes=list(scopes)))
    target_scopes = set(target_actor.granted_capabilities) | {'integrations:deploy'}
    target_actor = replace(target_actor, granted_capabilities=frozenset(target_scopes))
    db.execute('UPDATE tenant_memberships SET role=? WHERE tenant_id=? AND user_id=1', ('owner', environment['tenant_id']))
    db.commit()
    scope = clean_environment_supervisor(store, target_actor, environment['default_project_id'])
    yield db, store, source_worker, target_actor, environment, scope


def _approved(scope, project_id, *, name='Clean worker'):
    subject = {'name':name, 'base_image':IMAGE, 'project_id':project_id, 'supervisor':{
        key:scope[key] for key in ('source_tenant_id','source_project_id','source_worker_id','target_tenant_id','target_project_id')}}
    return bind_human_approval({'decision':'approve', 'approved_by':'human:1',
        'approval_subject':subject, 'approval_project_id':project_id})


def test_clean_worker_bootstrap_is_leased_scoped_and_consumed(clean_worker):
    db, store, source_worker, actor, environment, scope = clean_worker
    target = IntegrationDeployments(store, tenant_id=environment['tenant_id'])
    with _approved(scope, environment['default_project_id']):
        enrollment = target.enroll(name='Clean worker', base_image=IMAGE, bootstrap_actor=actor,
                                   project_id=environment['default_project_id'])
        assert target.enroll(name='Clean worker', base_image=IMAGE, bootstrap_actor=actor,
                             project_id=environment['default_project_id'])['worker_id'] == enrollment['worker_id']
    assert enrollment['bootstrap_state'] == 'pending_supervisor_setup'
    assert 'token' not in enrollment
    assert db.execute('SELECT count(*) FROM deployment_worker_supervisor_bindings').fetchone()[0] == 1

    identity = IntegrationDeployments(store, tenant_id='original').authenticate(source_worker['token'])
    claim = {'target_tenant_id':environment['tenant_id'], 'target_project_id':environment['default_project_id'],
             'claim_id':'a' * 48}
    first = IntegrationDeployments.claim_supervised_bootstrap(store, identity, **claim)
    replay = IntegrationDeployments.claim_supervised_bootstrap(store, identity, **claim)
    assert first['token'] == replay['token']
    assert IntegrationDeployments(store, tenant_id=environment['tenant_id']).authenticate(first['token'])['id'] == enrollment['worker_id']
    with pytest.raises(PlatformConflictError, match='Another approved bootstrap handoff'):
        IntegrationDeployments.claim_supervised_bootstrap(store, identity, **(claim | {'claim_id':'b' * 48}))

    with pytest.raises(PlatformNotFoundError):
        IntegrationDeployments.claim_supervised_bootstrap(store, identity, **(claim | {'target_project_id':'another'}))
    result = IntegrationDeployments.acknowledge_supervised_bootstrap(store, identity, **claim)
    assert result['status'] == 'consumed'
    assert db.execute('SELECT token_secret FROM deployment_worker_bootstrap').fetchone()[0] is None
    assert IntegrationDeployments.claim_supervised_bootstrap(store, identity, **claim)['status'] == 'consumed'
    assert IntegrationDeployments.acknowledge_supervised_bootstrap(store, identity, **claim)['status'] == 'consumed'


def test_parent_approval_route_checks_recorded_environment_owner(clean_worker):
    _db, store, _source_worker, actor, environment, scope = clean_worker
    from app.services.mcp_human_approval import _validate_clean_approval_route
    _validate_clean_approval_route(store=store, actor=actor, route_tenant_id=scope['source_tenant_id'],
        route_project_id=scope['source_project_id'], target_project_id=environment['default_project_id'])

    with pytest.raises(ValueError, match='not bound to this connection'):
        _validate_clean_approval_route(store=store, actor=actor, route_tenant_id='another-tenant',
            route_project_id=scope['source_project_id'], target_project_id=environment['default_project_id'])


def test_clean_workspace_build_approval_routes_to_parent_reviewer(clean_worker, monkeypatch):
    import time
    from app import mcp_server
    from app.services.assistant_tools import register_assistant_tools
    from app.services.source_builds import SourceBuilds

    _db, store, _source_worker, actor, environment, scope = clean_worker
    monkeypatch.setenv('LYNEWRIGHT_SOURCE_BUILDS_ENABLED', '1')
    actor = replace(actor, granted_capabilities=frozenset(set(actor.granted_capabilities) | {'integrations:approve-deployment'}))
    monkeypatch.setattr('app.services.assistant_tools.require_project_in_tenant', lambda **_kwargs: None)
    monkeypatch.setattr('app.services.choice_channel._telegram_target',
        lambda tenant_id, project_id: ({'id':'telegram'}, 'reviewer-chat')
        if (tenant_id, project_id) == (scope['source_tenant_id'], scope['source_project_id']) else None)
    registry = mcp_server.MCPToolRegistry(store)
    register_assistant_tools(registry, include_automation=True)
    monkeypatch.setattr(registry, 'current_actor', lambda: actor)
    monkeypatch.setattr(registry, 'consume_actor_call', lambda _actor: None)
    build_id = 'bld_' + '4' * 32
    digest = 'b' * 64
    intent = {
        'source': {'repository_url':'https://github.com/example/project', 'commit':'c' * 40, 'archive_sha256':'d' * 64},
        'dependencies': {'bundle_sha256':'e' * 64}, 'build_script':'build', 'entrypoint':'dist/server.js',
        'runtime_argv':['node','dist/server.js'], 'memory_bytes':1024, 'cpu_millis':500, 'pids':32,
        'build_disk_bytes':1000, 'build_timeout_seconds':60,
    }
    monkeypatch.setattr(SourceBuilds, 'get', lambda *_args, **_kwargs: {
        'id':build_id, 'intent_hash':digest, 'state':'awaiting_approval',
        'expires_at':time.time()+600, 'intent':intent,
    })
    captured = {}

    async def pending(**request):
        captured.update(request)
        return {'status':'awaiting_telegram_approval'}

    monkeypatch.setattr(mcp_server, 'request_human_approval', pending)
    pending_call = mcp_server._invoke_with_human_approval(registry, 'source_builds.approve', {
        'project_id':environment['default_project_id'], 'build_id':build_id,
        'intent_hash':digest, 'approval_channel':'telegram',
    }, None)
    try:
        pending_call.send(None)
    except StopIteration as completed:
        result = completed.value
    else:
        raise AssertionError('The mocked approval request unexpectedly yielded an async wait.')

    assert result['status'] == 'awaiting_telegram_approval'
    assert captured['route_tenant_id'] == scope['source_tenant_id']
    assert captured['project_id'] == scope['source_project_id']
    assert captured['target_project_id'] == environment['default_project_id']
    assert captured['subject']['target_tenant_id'] == environment['tenant_id']
    assert captured['subject']['target_project_id'] == environment['default_project_id']


def test_parent_telegram_build_approval_applies_only_to_its_clean_workspace(clean_worker, monkeypatch):
    from types import SimpleNamespace
    from app.services.mcp_human_approval import _approval_key, apply_telegram_source_build_approval
    from app.services.source_builds import SourceBuilds

    _db, store, _source_worker, actor, environment, scope = clean_worker
    subject = {
        'build_id':'bld_' + '5' * 32, 'intent_hash':'f' * 64,
        'target_tenant_id':environment['tenant_id'], 'target_project_id':environment['default_project_id'],
    }
    payload = {
        'kind':'mcp_human_approval', 'tool':'source_builds.approve',
        'client_id':actor.client_id, 'subject':subject,
    }
    payload['key'] = _approval_key(tool_name=payload['tool'], actor=SimpleNamespace(client_id=actor.client_id),
        project_id=scope['source_project_id'], subject=subject)
    action = {
        'tenant_id':scope['source_tenant_id'], 'project_id':scope['source_project_id'],
        'status':'approved', 'resolved_by':'reviewer', 'resolved_via':'telegram',
        'payload_ref':json.dumps(payload),
    }
    calls = []
    monkeypatch.setattr(SourceBuilds, '__init__', lambda self, **kwargs: calls.append(('init', kwargs)))
    monkeypatch.setattr(SourceBuilds, 'approve', lambda self, build_id, **kwargs: calls.append((build_id, kwargs)) or {'state':'queued'})

    assert apply_telegram_source_build_approval(action, store=store)['state'] == 'queued'
    assert calls[0][1]['tenant_id'] == environment['tenant_id']
    assert calls[1][1]['project_id'] == environment['default_project_id']

    invalid_subject = subject | {'target_project_id':'prj_' + '9' * 16}
    invalid_payload = payload | {'subject':invalid_subject}
    invalid_payload['key'] = _approval_key(tool_name=payload['tool'], actor=SimpleNamespace(client_id=actor.client_id),
        project_id=scope['source_project_id'], subject=invalid_subject)
    invalid_action = action | {'payload_ref':json.dumps(invalid_payload)}
    with pytest.raises(PlatformConflictError, match='not bound to this active clean workspace'):
        apply_telegram_source_build_approval(invalid_action, store=store)
    assert len(calls) == 2
