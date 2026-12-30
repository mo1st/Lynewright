import sqlite3
from types import SimpleNamespace

import pytest

from app.services.bundled_integration_setup import BundledIntegrationSetup
from app.services.integration_registry import IntegrationRegistry
from app.services.mcp_human_approval import bind_human_approval
from app.services.platform_services import PlatformStore, PlatformOperationError, PlatformConflictError, PlatformNotFoundError
from app.tests.test_integration_lifecycle import manifest


@pytest.fixture
def setup(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    service = BundledIntegrationSetup(store, 'clean')
    declaration = manifest('lynewright.integration.fixture')
    declaration['requested_capabilities'] = ['media:read']
    item = SimpleNamespace(manifest=declaration)
    monkeypatch.setattr(service, 'candidates', lambda: [item])
    monkeypatch.setattr('app.services.mcp_environments.oauth_owner_grant', lambda *args: None)
    calls = []
    manager = SimpleNamespace(
        ensure_runtime_definition_registered=lambda key: calls.append('register'),
        set_authorization=lambda key, **kwargs: calls.append(kwargs),
        set_integration_enabled=lambda key, **kwargs: calls.append('enable'))
    monkeypatch.setattr('app.services.integration_host.management_service', lambda *args, **_: manager)
    yield service, declaration, calls, store
    db.close()


def test_preview_is_read_only_and_unknown_ids_fail(setup):
    service, declaration, calls, store = setup
    assert service.search('fixture')[0]['source'] == 'host-bundled'
    preview = service.prepare(declaration['id'], 'project')
    assert preview['summary']['granted_capabilities'] == ['media:read']
    assert IntegrationRegistry(store, tenant_id='clean').list() == []
    with pytest.raises(PlatformNotFoundError):
        service.prepare('not.shipped', 'project')


def test_enable_requires_exact_human_approval_and_rejects_identity_collision(setup):
    service, declaration, calls, store = setup
    preview = service.prepare(declaration['id'], 'project')
    actor = SimpleNamespace(tenant_id='clean', client_id='client')
    args = (declaration['id'], 'project', preview['summary_hash'], actor)
    with pytest.raises(PlatformOperationError):
        service.enable(*args)
    assert not calls
    approval = {'decision':'approve','approved_by':'human','approval_project_id':'project',
                'approval_subject':{'integration_id':declaration['id'],'summary_hash':preview['summary_hash']}}
    with bind_human_approval(approval):
        assert service.enable(*args)['status'] == 'enabled'
    assert calls == ['register', {'permission_mode':'custom','granted_capabilities':['media:read']}, 'enable']
    registry = IntegrationRegistry(store, tenant_id='clean')
    changed = dict(declaration, version='0.2.0')
    registry.refresh_manifest(changed)
    with bind_human_approval(approval), pytest.raises(PlatformConflictError):
        service.enable(*args)
