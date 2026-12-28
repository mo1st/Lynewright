"""Explicit tenant setup for code already shipped and trusted by the host."""
import hashlib
import json

from app.services.integration_deployments import manifest_hash
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError


class BundledIntegrationSetup:
    def __init__(self, store, tenant_id):
        self.store, self.tenant_id = store, tenant_id

    def candidates(self):
        from app.services.production_integrations import discover_shipped_manifests
        return [item for item in discover_shipped_manifests() if item.source == 'bundled']

    def search(self, query=''):
        return [{'integration_id':item.manifest['id'], 'name':item.manifest['name'],
                 'version':item.manifest['version'], 'contracts':item.manifest.get('provides', []),
                 'source':'host-bundled'} for item in self.candidates()
                if query.lower() in json.dumps(item.manifest).lower()]

    def prepare(self, integration_id, project_id):
        item = next((item for item in self.candidates() if item.manifest['id'] == integration_id), None)
        if item is None:
            raise PlatformNotFoundError('This integration is not bundled in the running host build.')
        summary = {'tenant_id':self.tenant_id, 'project_id':project_id, 'integration_id':integration_id,
                   'source':'host-bundled', 'version':item.manifest['version'],
                   'manifest_sha256':manifest_hash(item.manifest),
                   'granted_capabilities':sorted(item.manifest.get('requested_capabilities', [])),
                   'permission_mode':'custom', 'scope':'tenant-wide'}
        digest = hashlib.sha256(json.dumps(summary, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return {'summary':summary, 'summary_hash':digest}

    def enable(self, integration_id, project_id, summary_hash, actor):
        from app.services.mcp_environments import oauth_owner_grant
        from app.services.mcp_human_approval import current_human_approval
        from app.services.integration_host import management_service
        from app.services.production_integrations import ensure_installed
        from app.services.integration_registry import IntegrationRegistry
        from app.services.integration_provenance import get_provenance
        with self.store.connection() as db:
            oauth_owner_grant(db, actor, 'integrations:install')
        preview = self.prepare(integration_id, project_id)
        approval = current_human_approval() or {}
        if (actor.tenant_id != self.tenant_id or summary_hash != preview['summary_hash']
                or approval.get('decision') != 'approve' or approval.get('approval_project_id') != project_id
                or approval.get('approval_subject') != {'integration_id':integration_id,'summary_hash':summary_hash}):
            raise PlatformOperationError('Exact human approval for this bundled integration is required.')
        registry = IntegrationRegistry(self.store, tenant_id=self.tenant_id)
        try:
            existing = registry.get(integration_id)
        except PlatformNotFoundError:
            existing = None
        if existing:
            provenance = get_provenance(self.store, self.tenant_id, integration_id) or {}
            if (provenance.get('kind') != 'bundled'
                    or manifest_hash(existing['manifest']) != preview['summary']['manifest_sha256']):
                raise PlatformConflictError('An existing different integration owns this identity.')
        item = next(item for item in self.candidates() if item.manifest['id'] == integration_id)
        if manifest_hash(item.manifest) != preview['summary']['manifest_sha256']:
            raise PlatformConflictError('The bundled manifest changed during approval.')
        if ensure_installed(registry, item.manifest, source='bundled') not in {'installed','present'}:
            raise PlatformOperationError('The bundled integration could not be registered.')
        manager = management_service(self.tenant_id, str(approval.get('approved_by') or actor.client_id))
        manager.ensure_runtime_definition_registered(integration_id)
        manager.set_authorization(integration_id, permission_mode='custom',
                                  granted_capabilities=preview['summary']['granted_capabilities'])
        if not registry.get(integration_id)['enabled']:
            manager.set_integration_enabled(integration_id, enabled=True)
        elif not manager.lifecycle.is_active(integration_id):
            manager.lifecycle.activate(integration_id)
        return {**preview, 'status':'enabled'}
