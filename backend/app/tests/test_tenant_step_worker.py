import sqlite3

from app.services.line_runner import ContractStepRunStore, process_claimed_step
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformStore


def test_host_worker_claims_other_tenants_without_crossing_actor_or_result_scope():
    db = sqlite3.connect(':memory:', check_same_thread=False)
    db.row_factory = sqlite3.Row
    store = PlatformStore(lambda: db)
    host = ContractStepRunStore(store)
    one = ContractStepRunStore(store, tenant_id='one')
    two = ContractStepRunStore(store, tenant_id='two')
    for tenant, queue in [('one',one),('two',two)]:
        actor = CapabilityActor(client_id='actor-'+tenant, name='Test', client_type='automation',
            permission_mode='custom', granted_capabilities=frozenset({'mcp:client:use'}),
            tenant_id=tenant, project_ids=('project-'+tenant,), on_behalf_of='human')
        queue.schedule(contract='contract',operation='operation',payload={},run_key='same-key',
                       project_id='project-'+tenant,actor=actor,notify_failure=False)
    assert host.claim_next(worker_id='worker') is None
    first = host.claim_next_for_worker(worker_id='worker')
    assert first['tenant_id'] == 'one'
    assert first['actor'].tenant_id == 'one'
    assert first['actor'].project_ids == ('project-one',)
    assert first['actor'].on_behalf_of == 'human'
    def invoke(contract, operation, payload, project_id, actor):
        assert actor.tenant_id == 'one' and project_id == 'project-one'
        return {'status':'done','tenant':'one'}
    result = process_claimed_step(first, 'worker', store=host, invoke=invoke)
    assert result['status'] == 'succeeded'
    assert one.get('same-key')['result']['tenant'] == 'one'
    assert two.get('same-key')['status'] == 'queued'
    assert host.claim_next_for_worker(worker_id='worker')['tenant_id'] == 'two'
    assert host.claim_next_for_worker(worker_id='other-worker') is None
    db.close()


def test_legacy_queued_actor_recovers_only_its_recorded_job_scope():
    import pytest
    from app.services.line_runner import _actor_from
    from app.services.platform_services import PlatformOperationError
    legacy = {'client_id':'actor','permission_mode':'custom','granted_capabilities':['media:read']}
    actor = _actor_from(legacy, tenant_id='clean', project_id='project')
    assert actor.tenant_id == 'clean' and actor.project_ids == ('project',)
    assert actor.granted_capabilities == frozenset({'media:read'})
    with pytest.raises(PlatformOperationError):
        _actor_from({**legacy,'tenant_id':'other'}, tenant_id='clean', project_id='project')
