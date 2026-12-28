import sqlite3

from app.services.platform_services import PlatformStore
from app.services.integration_registry import IntegrationRegistry
from app.services.integration_lifecycle import IntegrationRuntimeDefinition
from app.tests.test_integration_lifecycle import manifest


def test_tenant_runtime_is_shared_isolated_and_recovers_enabled_intent(monkeypatch):
    from app.services import integration_host as host
    db = sqlite3.connect(':memory:', check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    monkeypatch.setattr(host, 'store', store)
    monkeypatch.setattr(host, '_tenant_runtimes', {})
    integration_id = 'lynewright.integration.tenant-test'
    first = IntegrationRegistry(store, tenant_id='first')
    second = IntegrationRegistry(store, tenant_id='second')
    first.register(manifest(integration_id))
    second.register(manifest(integration_id))
    first.enable(integration_id)
    activations = []

    def bootstrap(registry, *, runtime):
        if not runtime.definitions_for(integration_id):
            def activate(context):
                activations.append(registry.tenant_id)
                context.contribute(local_id='service.echo', kind='service', handler=lambda value: value)
            runtime.register_definition(IntegrationRuntimeDefinition(integration_id, activate=activate))

    monkeypatch.setattr('app.services.integration_activation.bootstrap_installed_runtime_definitions', bootstrap)
    one = host.management_service('first')
    two = host.management_service('second')
    assert one.lifecycle.is_active(integration_id)
    assert not two.lifecycle.is_active(integration_id)
    assert host.management_service('first').lifecycle is one.lifecycle
    assert activations == ['first']
    first.disable(integration_id)
    assert not host.management_service('first').lifecycle.is_active(integration_id)
    second.enable(integration_id)
    assert host.management_service('second').lifecycle.is_active(integration_id)
    assert activations == ['first', 'second']
    db.close()
