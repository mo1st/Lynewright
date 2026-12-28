from types import SimpleNamespace
import sqlite3

import pytest

from app.services.line_runner import _tenant_invoke, ContractStepRunStore
from app.services.platform_services import PlatformOperationError, PlatformStore


@pytest.mark.parametrize('status', ['failed', 'cancelled', 'running'])
def test_retained_unsuccessful_execution_cannot_advance_line(monkeypatch, status):
    catalog = SimpleNamespace(
        resolve_operation=lambda *a, **k: {'descriptor': {'read_only': True}, 'operation_id': 'op'},
        invoke=lambda *a, **k: {'execution_id': 'execution', 'status': status, 'result': None},
    )
    monkeypatch.setattr('app.services.integration_operations.build_tenant_operation_catalog', lambda _: catalog)
    invoke = _tenant_invoke({'tenant_id': 'tenant', 'metadata': {'line_run_id': 'run'}})
    with pytest.raises(PlatformOperationError, match='did not succeed'):
        invoke('contract', 'operation', {}, 'project', None)
    catalog.invoke = lambda *a, **k: {'execution_id': 'execution', 'status': 'succeeded', 'result': {'artifacts': ['verified']}}
    assert invoke('contract', 'operation', {}, 'project', None) == {'artifacts': ['verified']}


def test_only_explicit_failed_retry_gets_new_execution_identity(monkeypatch):
    db=sqlite3.connect(':memory:')
    db.row_factory=sqlite3.Row
    try:
        store=ContractStepRunStore(PlatformStore(lambda:db),tenant_id='tenant')
        args=dict(contract='contract',operation='operation',payload={'idempotency_key':'stable-effect-key'},
                  run_key='run-key',project_id='project',actor=None,metadata={'line_run_id':'run'})
        first=store.schedule(**args)
        assert first['manual_retry_count']==0
        db.execute("UPDATE contract_step_runs SET status='failed'")
        db.commit()
        assert store.schedule(**args)['manual_retry_count']==0
        retried=store.schedule(**args,retry=True)
        assert retried['manual_retry_count']==1
        assert store.schedule(**args,retry=True)['manual_retry_count']==1
        calls=[]
        catalog=SimpleNamespace(resolve_operation=lambda *a,**k:{'descriptor':{'read_only':False},'operation_id':'op'},
            invoke=lambda *a,**k:calls.append(k) or {'execution_id':'new','status':'succeeded','result':{'ok':True}})
        monkeypatch.setattr('app.services.integration_operations.build_tenant_operation_catalog',lambda _:catalog)
        _tenant_invoke(retried)('contract','operation',args['payload'],'project',None)
        assert calls[0]['invocation_key']=='run-key:retry:1'
        assert calls[0]['arguments']['idempotency_key']=='stable-effect-key'
    finally:
        db.close()


@pytest.mark.parametrize('terminal,task,declared,allowed',[(False,'session',True,True),(True,'session',True,False),(False,'',True,False),(False,'session',False,False)])
def test_running_execution_requires_declared_active_async_task(monkeypatch,terminal,task,declared,allowed):
    result={'status':'processing','async_operation':{'terminal':terminal,'task_id':task,'state':'processing'}}
    descriptor={'read_only':True,'async':{'active_states':['processing']} if declared else None}
    catalog=SimpleNamespace(resolve_operation=lambda *a,**k:{'descriptor':descriptor,'operation_id':'op'},
        invoke=lambda *a,**k:{'execution_id':'execution','status':'running','result':result})
    monkeypatch.setattr('app.services.integration_operations.build_tenant_operation_catalog',lambda _:catalog)
    invoke=_tenant_invoke({'tenant_id':'tenant','metadata':{'line_run_id':'run'}})
    if allowed:
        assert invoke('contract','operation',{},'project',None)==result
    else:
        with pytest.raises(PlatformOperationError):
            invoke('contract','operation',{},'project',None)

