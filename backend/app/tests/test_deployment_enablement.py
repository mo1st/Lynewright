from types import SimpleNamespace

import pytest

from app.tests.test_integration_deployments import prepared
from app.services.mcp_human_approval import bind_human_approval
from app.services.platform_services import PlatformConflictError, PlatformOperationError


def ready(prepared):
    service, worker, intent, digest, db = prepared
    service.approve(intent.deployment_id, intent_hash=digest, actor='human')
    identity = service.authenticate(worker['token'])
    service.claim(identity)
    service.observe(identity, intent.deployment_id, image_id='sha256:' + 'd'*64)
    db.execute("UPDATE integration_deployments SET state='ready',ready_manifest=?,ready_at=observed_at",
               (intent.manifest_sha256,))
    db.commit()
    return service, intent, db


def test_enable_preview_requires_current_healthy_deployment_and_exact_scope(prepared):
    service, intent, db = ready(prepared)
    preview = service.prepare_enable(intent.deployment_id, project_id='test-project', client_id='client-a')
    assert preview['summary']['permission_mode'] == 'custom'
    assert preview['summary']['scope'] == 'tenant-wide'
    assert not preview['enabled']
    db.execute('DELETE FROM deployment_targets')
    db.commit()
    with pytest.raises(PlatformConflictError):
        service.prepare_enable(intent.deployment_id, project_id='test-project', client_id='client-a')


def test_enable_requires_exact_approval_then_uses_shared_management(prepared, monkeypatch):
    service, intent, db = ready(prepared)
    preview = service.prepare_enable(intent.deployment_id, project_id='test-project', client_id='client-a')
    monkeypatch.setattr('app.services.mcp_environments.oauth_owner_grant', lambda *args: None)
    calls = []
    manager = SimpleNamespace(
        ensure_runtime_definition_registered=lambda key: calls.append(('register', key)),
        set_authorization=lambda key, **kwargs: calls.append(('grants', kwargs)),
        set_integration_enabled=lambda key, **kwargs: calls.append(('enable', kwargs)))
    monkeypatch.setattr('app.services.integration_host.management_service', lambda *args, **_: manager)
    actor = SimpleNamespace(tenant_id='ten_default', client_id='client-a')
    args = dict(project_id='test-project', client_id='client-a', summary_hash=preview['summary_hash'], actor=actor)
    with pytest.raises(PlatformOperationError):
        service.enable(intent.deployment_id, **args)
    assert calls == []
    approval = {'decision':'approve', 'approved_by':'human', 'approval_project_id':'test-project',
                'approval_subject':{'deployment_id':intent.deployment_id, 'summary_hash':preview['summary_hash']}}
    with bind_human_approval(approval):
        service.enable(intent.deployment_id, **args)
    assert [call[0] for call in calls] == ['register', 'grants', 'enable']


def test_revoked_runner_cannot_be_enabled(prepared):
    service, intent, db = ready(prepared)
    db.execute("UPDATE integration_runner_tokens SET revoked_at='revoked'")
    db.commit()
    with pytest.raises(PlatformConflictError):
        service.prepare_enable(intent.deployment_id, project_id='test-project', client_id='client-a')


@pytest.mark.parametrize('tool', ['deployments.enable', 'integrations.enable_bundled'])
def test_mcp_enablement_binds_human_decision_to_preview(monkeypatch, tool):
    import asyncio
    from app.mcp_server import _invoke_with_human_approval
    from app.services.mcp_human_approval import current_human_approval
    from app.services.platform_capabilities import CapabilityActor
    actor = CapabilityActor(client_id='client-a', name='Test', client_type='mcp-oauth',
                            permission_mode='custom', granted_capabilities=frozenset({'integrations:install'}))
    preview = {'summary':{'granted_capabilities':['ai:use']}, 'summary_hash':'a'*64}
    monkeypatch.setattr('app.services.assistant_tools._project', lambda *_: ('tenant-a','project-a'))
    monkeypatch.setattr('app.services.integration_deployments.IntegrationDeployments',
                        lambda *args,**kwargs: SimpleNamespace(prepare_enable=lambda *args,**kwargs: preview))
    monkeypatch.setattr('app.services.bundled_integration_setup.BundledIntegrationSetup',
                        lambda *args,**kwargs: SimpleNamespace(prepare=lambda *args,**kwargs: preview))
    identity = {'deployment_id':'dep_'+'1'*32} if tool == 'deployments.enable' else {'integration_id':'lynewright.integration.fixture'}

    async def invoke(name, args):
        approval = current_human_approval()
        assert approval['approval_subject'] == {**identity,'summary_hash':'a'*64}
        assert approval['approval_project_id'] == 'project-a'
        return {'status':'enabled'}

    async def elicit(*, message, schema):
        assert 'ai:use' in message and 'tenant' in message
        return SimpleNamespace(action='accept',data=SimpleNamespace(decision='approve',reason=''))

    registry = SimpleNamespace(store=None,current_actor=lambda:actor,consume_actor_call=lambda _:None,
        get_definition=lambda _:SimpleNamespace(capability='integrations:install'),invoke_current=invoke)
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))),elicit=elicit)
    result = asyncio.run(_invoke_with_human_approval(registry,tool,
        {**identity,'summary_hash':'a'*64},context))
    assert result['status'] == 'enabled'
