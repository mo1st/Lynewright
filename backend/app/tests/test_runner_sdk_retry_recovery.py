import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from app.services.integration_worker_invocations import IntegrationWorkerInvocationStore
from app.services.platform_services import PlatformStore, PlatformOperationError
from app.services.runner_sdk_proxy import proxy_sdk


@pytest.mark.parametrize('changed',[None,'tenant','project','caller','arguments','idempotency','incomplete','authorization','framework_retry','wrong_stage'])
def test_retry_reuses_only_exact_completed_generation(monkeypatch, changed):
    db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
    store=PlatformStore(lambda:db)
    IntegrationWorkerInvocationStore.ensure_schema(db)
    args=json.dumps(['generate_files',{'idempotency_key':'same-stage','instructions':'generate'}])
    kwargs=json.dumps({'_lynewright_sdk_actor':{'client_id':'line:run'}})
    context=json.dumps({'project_id':'project'})
    for request_id,status in [('old','failed'),('new','running')]:
        db.execute("""INSERT INTO integration_worker_invocations
            (tenant_id,id,contribution_id,integration_id,operation,args_json,kwargs_json,context_json,status)
            VALUES ('tenant',?,'provider','integration','generate_files',?,?,?,?)""",
            (request_id,args,kwargs,context,status))
    db.commit()
    if changed in {'framework_retry','wrong_stage'}:
        from app.services.line_runner import ContractStepRunStore
        queue=ContractStepRunStore(store,tenant_id='tenant')
        for request_id in ('old','new'):
            context={'project_id':'project','actor_type':'automation','client_id':'line:run','idempotency_key':request_id}
            db.execute('UPDATE integration_worker_invocations SET args_json=?,context_json=? WHERE id=?',
                (json.dumps(['generate_files',{'instructions':'generate'}]),json.dumps(context),request_id))
            db.commit()
            queue.schedule(contract='contract',operation='generate_files',payload={'idempotency_key':request_id},
                run_key=request_id,project_id='project',actor=None,
                metadata={'line_run_id':'run','stage_id':request_id if changed=='wrong_stage' else 'website','phase':'start'})
    calls=[]
    sdk=SimpleNamespace(project_id='project',_allow=lambda *_a,**_k:None,
        ai=SimpleNamespace(generate_json=lambda **kwargs:calls.append(kwargs) or {'files':['retained']}))
    monkeypatch.setattr('app.services.runner_sdk_proxy.scoped_sdk',lambda *_a,**_k:sdk)
    service=SimpleNamespace(store=store,tenant_id='tenant')
    params={'instructions':'Generate','context':{},'schema':{'type':'object'},'max_output':256}
    key=hashlib.sha256(json.dumps({'method':'ai.generate_json','params':params},sort_keys=True,separators=(',',':')).encode()).hexdigest()
    invocation=dict(call_key=key,method='ai.generate_json',params=params)
    assert proxy_sdk(service,{},request_id='old',**invocation)=={'files':['retained']}
    if changed=='tenant':db.execute("UPDATE integration_worker_invocations SET tenant_id='other' WHERE id='old'")
    elif changed=='project':db.execute("UPDATE integration_worker_invocations SET context_json=? WHERE id='old'",(json.dumps({'project_id':'other'}),))
    elif changed=='caller':db.execute("UPDATE integration_worker_invocations SET kwargs_json='{}' WHERE id='old'")
    elif changed=='arguments':db.execute("UPDATE integration_worker_invocations SET args_json=? WHERE id='old'",(json.dumps(['generate_files',{'idempotency_key':'same-stage','instructions':'different'}]),))
    elif changed=='idempotency':db.execute("UPDATE integration_worker_invocations SET args_json=?",(json.dumps(['generate_files',{'instructions':'generate'}]),))
    elif changed=='incomplete':db.execute("UPDATE runner_sdk_calls SET state='running'")
    elif changed=='authorization':
        def denied(*_a,**_k):raise PlatformOperationError('Revoked')
        sdk._allow=denied
    db.commit()
    if changed=='authorization':
        with pytest.raises(PlatformOperationError):proxy_sdk(service,{},request_id='new',**invocation)
        assert len(calls)==1
    else:
        assert proxy_sdk(service,{},request_id='new',**invocation)=={'files':['retained']}
        assert len(calls)==(1 if changed in {None,'framework_retry'} else 2)
    db.close()
