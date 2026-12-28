from dataclasses import replace
import json
import time

import pytest

from app.tests.test_mcp_environments import environment_db
from app.services.integration_deployments import IntegrationDeployments
from app.services.mcp_human_approval import bind_human_approval
from app.services.platform_services import PlatformConflictError, PlatformOperationError, PlatformNotFoundError

IMAGE = 'registry.example.test/runner@sha256:' + 'a'*64


@pytest.fixture
def enrollment(environment_db, monkeypatch):
    db, store, actor = environment_db
    monkeypatch.setenv('LYNEWRIGHT_DEPLOYMENTS_ENABLED','1')
    monkeypatch.setenv('LYNEWRIGHT_SECRET_KEY','worker-enrollment-test-key-material-only')
    scopes = set(actor.granted_capabilities) | {'integrations:deploy'}
    actor = replace(actor,granted_capabilities=frozenset(scopes))
    db.execute('UPDATE mcp_oauth_grants SET approved_scopes_json=?',(json.dumps(sorted(scopes)),))
    db.execute('UPDATE mcp_oauth_access_tokens SET scopes_json=?',(json.dumps(sorted(scopes)),))
    db.commit()
    yield db, IntegrationDeployments(store,tenant_id='original'), actor


def approved(name='Clean worker', image=IMAGE):
    return bind_human_approval({'decision':'approve','approved_by':'human:1',
        'approval_project_id':'demo','approval_subject':{'name':name,'base_image':image,'project_id':'demo'}})


def enroll(service,actor):
    return service.enroll(name='Clean worker',base_image=IMAGE,bootstrap_actor=actor,project_id='demo')


def test_enrollment_is_secret_free_idempotent_and_handoff_is_one_time(enrollment):
    db, service, actor = enrollment
    with approved():
        result = enroll(service,actor)
        assert enroll(service,actor)['worker_id'] == result['worker_id']
    assert result['runtime_readiness'] == 'not_assessed'
    assert result['bootstrap_state'] == 'pending_operator_setup'
    assert 'token' not in result and 'token_secret' not in result
    assert db.execute('SELECT count(*) FROM deployment_workers').fetchone()[0] == 1
    row = db.execute('SELECT * FROM deployment_worker_bootstrap').fetchone()
    assert row['token_secret'].startswith('enc:v1:')
    handoff = service.consume_worker_bootstrap(result['worker_id'])
    assert service.authenticate(handoff['token'])['tenant_id'] == 'original'
    assert handoff['token'] not in json.dumps(result)
    assert db.execute('SELECT token_secret FROM deployment_worker_bootstrap').fetchone()[0] is None
    with pytest.raises(PlatformConflictError):
        service.consume_worker_bootstrap(result['worker_id'])
    with approved():
        assert enroll(service,actor)['bootstrap_state'] == 'consumed'


@pytest.mark.parametrize('change',['no_approval','wrong_subject','wrong_project','revoked','scope','viewer','wrong_tenant'])
def test_worker_enrollment_fails_closed(enrollment,change):
    db, service, actor = enrollment
    if change == 'revoked':
        db.execute('UPDATE mcp_oauth_access_tokens SET revoked_at_epoch=1')
    elif change == 'scope':
        db.execute("UPDATE mcp_oauth_grants SET approved_scopes_json='[]'")
    elif change == 'viewer':
        db.execute("UPDATE tenant_memberships SET role='viewer'")
    elif change == 'wrong_project':
        actor = replace(actor,project_ids=())
    elif change == 'wrong_tenant':
        service.tenant_id = 'other'
    db.commit()
    context = approved('Wrong worker') if change == 'wrong_subject' else approved()
    if change == 'no_approval':
        context = bind_human_approval({})
    with context, pytest.raises((PlatformOperationError, PlatformNotFoundError)):
        enroll(service,actor)
    assert db.execute('SELECT count(*) FROM deployment_workers').fetchone()[0] == 0


@pytest.mark.parametrize('change',['expired','revoked','other_tenant'])
def test_operator_handoff_refuses_expired_revoked_and_other_tenant(enrollment,change):
    db, service, actor = enrollment
    with approved():
        result = enroll(service,actor)
    if change == 'expired':
        db.execute('UPDATE deployment_worker_bootstrap SET expires_at=?',(time.time()-1,))
    elif change == 'revoked':
        db.execute('UPDATE deployment_workers SET enabled=0')
    else:
        service.tenant_id = 'other'
    db.commit()
    with pytest.raises(PlatformConflictError):
        service.consume_worker_bootstrap(result['worker_id'])
    assert db.execute('SELECT consumed_at FROM deployment_worker_bootstrap').fetchone()[0] is None


def test_secret_storage_failure_rolls_back_worker(enrollment,monkeypatch):
    db, service, actor = enrollment
    def fail(_):
        raise RuntimeError('test encryption unavailable')
    monkeypatch.setattr('app.services.integration_deployments.encrypt_secret',fail)
    with approved(), pytest.raises(RuntimeError):
        enroll(service,actor)
    assert db.execute('SELECT count(*) FROM deployment_workers').fetchone()[0] == 0


def test_real_mcp_enrollment_prompt_binds_worker_and_image(enrollment,monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.mcp_server import _invoke_with_human_approval
    _, service, actor = enrollment
    monkeypatch.setattr('app.services.assistant_tools._project',lambda *a:('original','demo'))
    async def invoke(name,args):
        assert name == 'deployments.enroll_worker'
        return service.enroll(name=args['name'],base_image=args['base_image'],bootstrap_actor=actor,project_id='demo')
    async def elicit(*,message,schema):
        assert 'one-time local host-operator handoff' in message
        assert IMAGE in message and 'Clean worker' in message
        return SimpleNamespace(action='accept',data=SimpleNamespace(decision='approve',reason=''))
    registry = SimpleNamespace(store=service.store,current_actor=lambda:actor,consume_actor_call=lambda _:None,
        get_definition=lambda _:SimpleNamespace(capability='integrations:deploy'),invoke_current=invoke)
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))),elicit=elicit)
    result = asyncio.run(_invoke_with_human_approval(registry,'deployments.enroll_worker',{'name':'Clean worker','base_image':IMAGE},context))
    assert result['state'] == 'enrolled' and 'token' not in result
