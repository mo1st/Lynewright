import json
import time

import pytest
from execution_contracts import canonical_json

from app.tests.test_source_build_runtime_services import prepared as source_setup
from app.tests.test_integration_deployments import prepared as deployment_setup
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError


def test_source_review_renewal_is_not_execution_approval(source_setup):
    db, _, service, _, _, intent, digest = source_setup
    expired = time.time()-1
    db.execute('UPDATE integration_source_builds SET expires_at=?',(expired,));db.commit()
    args = dict(intent_hash=digest,project_id='project-a',client_id='client-a')
    with pytest.raises(PlatformConflictError):
        service.approve(intent.build_id,actor='human',**args)
    with pytest.raises(PlatformNotFoundError):
        service.refresh_approval_window(intent.build_id,**(args|{'client_id':'other'}))
    with pytest.raises(PlatformConflictError):
        service.refresh_approval_window(intent.build_id,**(args|{'intent_hash':'0'*64}))
    result = service.refresh_approval_window(intent.build_id,**args)
    assert result['state']=='awaiting_approval' and result['expires_at']>time.time()
    assert result['intent_hash']==digest and result['intent']==json.loads(canonical_json(intent))
    assert db.execute('SELECT count(*) FROM source_build_approvals').fetchone()[0]==0
    service.approve(intent.build_id,actor='human',**args)
    with pytest.raises(PlatformConflictError):
        service.refresh_approval_window(intent.build_id,**args)


def test_deployment_review_renewal_is_not_execution_approval(deployment_setup):
    service, _, intent, digest, db = deployment_setup
    db.execute('UPDATE integration_deployments SET expires_at=?',(time.time()-1,));db.commit()
    args = dict(intent_hash=digest,project_id='test-project',client_id='client-a')
    with pytest.raises(PlatformConflictError):
        service.approve(intent.deployment_id,intent_hash=digest,actor='human')
    with pytest.raises(PlatformNotFoundError):
        service.refresh_approval_window(intent.deployment_id,**(args|{'client_id':'other'}))
    with pytest.raises(PlatformConflictError):
        service.refresh_approval_window(intent.deployment_id,**(args|{'intent_hash':'0'*64}))
    result = service.refresh_approval_window(intent.deployment_id,**args)
    assert result['state']=='awaiting_approval' and result['expires_at']>time.time()
    assert result['intent_hash']==digest and result['intent']==intent.model_dump(mode='json')
    assert db.execute('SELECT count(*) FROM deployment_approvals').fetchone()[0]==0
    assert db.execute('SELECT count(*) FROM integration_runner_tokens').fetchone()[0]==0
    service.approve(intent.deployment_id,intent_hash=digest,actor='human')
    with pytest.raises(PlatformConflictError):
        service.refresh_approval_window(intent.deployment_id,**args)


@pytest.mark.parametrize('kind',['source','deployment'])
def test_changed_inputs_cannot_renew_review(source_setup,deployment_setup,monkeypatch,kind):
    if kind=='source':
        db,_,service,_,_,intent,digest=source_setup
        object_id=intent.build_id;table='integration_source_builds';project='project-a'
    else:
        service,_,intent,digest,db=deployment_setup
        object_id=intent.deployment_id;table='integration_deployments';project='test-project'
    expired=time.time()-1
    db.execute(f'UPDATE {table} SET expires_at=?',(expired,));db.commit()
    def changed(*args,**kwargs):
        raise PlatformConflictError('Current inputs changed')
    monkeypatch.setattr(service,'_current',changed)
    with pytest.raises(PlatformConflictError,match='inputs changed'):
        service.refresh_approval_window(object_id,intent_hash=digest,project_id=project,client_id='client-a')
    assert db.execute(f'SELECT expires_at FROM {table} WHERE id=?',(object_id,)).fetchone()[0]==expired
