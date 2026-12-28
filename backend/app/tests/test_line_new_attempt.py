import pytest

from app.services.line_engine import ProductionLineEngine
from app.services.platform_services import PlatformConflictError, PlatformValidationError


def test_new_attempt_requires_explicit_choice_and_preserves_other_arguments():
    engine=ProductionLineEngine.__new__(ProductionLineEngine)
    run={'context':{},'stages':[{'stage_id':'stage','status':'failed'}]}
    stage={'id':'stage','kind':'operation','args_template':{'idempotency_key':'original-key','input':'unchanged'}}
    engine.get_run=lambda _:run
    engine._stage=lambda *a:stage
    engine._template_context=lambda *a:{}
    engine._stage_update=lambda *a,**k:None
    engine._set_run=lambda *a,**k:None
    events=[]
    engine._event=lambda *a,**k:events.append(k)
    calls=[]
    engine._schedule_stage=lambda *a,**k:calls.append(k)
    engine.retry_stage('run','stage')
    assert calls[-1]['payload'] is None
    engine.retry_stage('run','stage',new_attempt=True)
    assert calls[-1]['payload']['idempotency_key']!='original-key'
    assert calls[-1]['payload']['input']=='unchanged'
    assert stage['args_template']['idempotency_key']=='original-key'
    assert events[-1]['detail']=={'new_attempt':True,'phase':'start'}
    with pytest.raises(PlatformValidationError):
        engine.retry_stage('run','stage',new_attempt='yes')
    run['stages'][0]['status']='done'
    with pytest.raises(PlatformConflictError):
        engine.retry_stage('run','stage',new_attempt=True)
