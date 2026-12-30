"""The process-wide integration composition, owned by the service layer.

These singletons used to live in `routers/integration_gateway.py`, which meant
anything needing the live contribution registry had to import a router. A
service reaching into the HTTP layer inverts the dependency: routers are one
way to enter the system, not the place the system is assembled.

The registry has to be shared rather than rebuilt, because contributions are
registered into it when an integration activates. A second instance would be
correct in shape and empty in content -- which fails as "the provider does not
implement this", the least obvious way for wiring to be wrong.
"""
from __future__ import annotations

import os
from threading import RLock

from app.services.integration_connections import ConnectionProfileService
from app.services.integration_contributions import ContributionRegistry
from app.services.integration_gateway import IntegrationGateway
from app.services.integration_lifecycle import IntegrationLifecycleRuntime
from app.services.integration_registry import IntegrationRegistry
from app.services.platform_services import PlatformStore
from app.services.integration_worker_invocations import (
    DatabaseContainerInvocationBridge,
    DatabaseWorkerInvocationBridge,
)


store = PlatformStore()
integrations = IntegrationRegistry(store)
connections = ConnectionProfileService(store, registry=integrations)
contributions = ContributionRegistry(integrations, connections=connections)
contributions.container_bridge = DatabaseContainerInvocationBridge(store)
# API and MCP containers are unprivileged with respect to the renderer.  They
# opt into the durable worker bridge explicitly; the worker composition sets
# ``LYNEWRIGHT_RUNTIME_EXECUTION_PLANE=worker`` and keeps direct local execution.
if os.getenv("LYNEWRIGHT_RUNTIME_EXECUTION_PLANE", "").strip().lower() == "api":
    contributions.worker_bridge = DatabaseWorkerInvocationBridge(store)
runtime = IntegrationLifecycleRuntime(integrations, contributions)
gateway = IntegrationGateway(store, connections, contributions)
_tenant_runtimes = {}
_tenant_lock = RLock()


def management_service(tenant_id: str, actor_id: str = "admin", *, server_admin: bool = False):
    """Shared management composition for HTTP and assistant entry points.

    ``server_admin``: the person behind the request administers the whole server (services/credential_access.py).
    """
    from app.services.integration_management import IntegrationManagementService
    from app.services.resource_lifecycle_host import get_resource_lifecycle_coordinator
    from app.services.tenant_schema import DEFAULT_TENANT_ID

    if tenant_id == DEFAULT_TENANT_ID:
        registry, profiles, providers, lifecycle = integrations, connections, contributions, runtime
    else:
        from app.services.integration_activation import bootstrap_installed_runtime_definitions
        with _tenant_lock:
            key = (id(store), tenant_id)
            if key not in _tenant_runtimes:
                registry = IntegrationRegistry(store, tenant_id=tenant_id)
                profiles = ConnectionProfileService(store, tenant_id=tenant_id, registry=registry)
                providers = ContributionRegistry(registry, connections=profiles)
                providers.container_bridge = DatabaseContainerInvocationBridge(store)
                if os.getenv('LYNEWRIGHT_RUNTIME_EXECUTION_PLANE', '').strip().lower() == 'api':
                    providers.worker_bridge = DatabaseWorkerInvocationBridge(store)
                lifecycle = IntegrationLifecycleRuntime(registry, providers)
                _tenant_runtimes[key] = registry, profiles, providers, lifecycle
            registry, profiles, providers, lifecycle = _tenant_runtimes[key]
            bootstrap_installed_runtime_definitions(registry, runtime=lifecycle)
            for record in registry.list():
                if not record['enabled'] and lifecycle.is_active(record['id']):
                    lifecycle.deactivate(record['id'])
            lifecycle.recover_enabled()
    return IntegrationManagementService(
        registry, profiles, providers, lifecycle=lifecycle,
        resource_lifecycle=get_resource_lifecycle_coordinator(tenant_id), actor_id=actor_id, server_admin=server_admin,
    )


__all__ = [
    "connections", "contributions", "gateway", "integrations", "runtime", "store", "management_service",
]
