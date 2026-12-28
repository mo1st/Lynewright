from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.services.assistant_tools import register_assistant_tools
from app.services.core_tools import CoreToolRuntime
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformOperationError, PlatformNotFoundError


def test_artifact_links_require_both_permissions_and_stay_run_project_scoped(monkeypatch):
    actor=CapabilityActor('client','Test','mcp','custom',frozenset({'media:read','runs:read'}),
                          tenant_id='tenant',project_ids=('project',))
    runtime=CoreToolRuntime()
    register_assistant_tools(runtime)
    monkeypatch.setattr('app.services.assistant_tools._project',lambda *_: ('tenant','project'))
    monkeypatch.setattr('app.services.assistant_tools.ProductionLineEngine',lambda *a,**k: None)
    run={'id':'run','stages':[{'stage_id':'download','output':{'items':[{'media_id':'owned'}]}}]}
    monkeypatch.setattr('app.services.assistant_tools._run_for_project',lambda engine,key,project: run)
    calls=[]
    def links(value,**kwargs):
        calls.append(kwargs)
        assert value['output']==run['stages'][0]['output']
        return [{'media_id':'owned','url':'https://example.test/short-lived'}]
    monkeypatch.setattr('app.services.review_media.review_media_descriptors',links)
    args={'run_id':'run','stage_id':'download'}
    for capability in ('media:read','runs:read'):
        restricted=replace(actor,granted_capabilities=actor.granted_capabilities-{capability})
        with pytest.raises(PlatformOperationError):runtime.invoke('runs.artifacts',restricted,args)
    assert calls==[]
    result=runtime.invoke('runs.artifacts',actor,args)
    assert result['stages'][0]['artifacts'][0]['media_id']=='owned'
    assert calls[0]['tenant_id']=='tenant' and calls[0]['project_id']=='project' and calls[0]['run_id']=='run'
    with pytest.raises(PlatformNotFoundError):runtime.invoke('runs.artifacts',actor,{**args,'stage_id':'other'})
