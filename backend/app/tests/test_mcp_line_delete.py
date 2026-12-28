import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.services.assistant_tools import _line_fingerprint
from app.services.mcp_human_approval import bind_human_approval
from app.services.platform_capabilities import allowed_capabilities
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError
from app.tests.test_assistant_mcp_tools import _runtime, _actor, PROJECT, TENANT


@pytest.fixture
def fixture(monkeypatch):
    runtime,store,engine=_runtime(monkeypatch)
    actor=replace(_actor(),granted_capabilities=_actor().granted_capabilities|{'lines:delete'})
    yield runtime,store,engine,actor
    store._connection_factory().close()


def approval(engine,line_id='assistant-review-line'):
    line=engine.db.get_line(line_id)
    return {'decision':'approve','approved_by':'telegram:reviewer','approval_project_id':PROJECT,
            'approval_subject':{'line_id':line_id,'project_id':PROJECT,'line_fingerprint':_line_fingerprint(line)}}


def test_delete_requires_new_permission_and_exact_human_approval(fixture):
    runtime,store,engine,actor=fixture
    args={'line_id':'assistant-review-line','project_id':PROJECT}
    assert 'lines:delete' not in allowed_capabilities(replace(_actor(),permission_mode='full'))
    with pytest.raises(PlatformOperationError,match='not authorized'):
        runtime.invoke('lines.delete',_actor(),args)
    with pytest.raises(PlatformOperationError,match='human approval'):
        runtime.invoke('lines.delete',actor,args)
    wrong=approval(engine)
    wrong['approval_subject']['line_fingerprint']='stale'
    with bind_human_approval(wrong),pytest.raises(PlatformConflictError,match='exact line'):
        runtime.invoke('lines.delete',actor,args)


def test_delete_refuses_active_runs_then_preserves_history(fixture):
    runtime,store,engine,actor=fixture
    args={'line_id':'assistant-review-line','project_id':PROJECT}
    run=engine.start(args['line_id'],variables={},project_id=PROJECT)
    with bind_human_approval(approval(engine)),pytest.raises(PlatformConflictError,match='active runs'):
        runtime.invoke('lines.delete',actor,args)
    engine.cancel(run['id'],actor_id='reviewer')
    with bind_human_approval(approval(engine)):
        result=runtime.invoke('lines.delete',actor,args)
    assert result['status']=='deleted' and result['run_history_preserved'] and result['media_preserved']
    assert engine.get_run(run['id'])['status']=='cancelled'
    with pytest.raises(PlatformNotFoundError):
        engine.db.get_line(args['line_id'])
    with store.connection() as db:
        event=db.execute("SELECT actor_id FROM line_run_events WHERE event_type='line.deleted'").fetchone()
    assert event['actor_id']=='telegram:reviewer'


def test_delete_rejects_other_projects_tenants_and_shared_lines(fixture):
    runtime,_,engine,actor=fixture
    with bind_human_approval(approval(engine)):
        with pytest.raises(PlatformNotFoundError):
            runtime.invoke('lines.delete',actor,{'line_id':'assistant-review-line','project_id':'other'})
        with pytest.raises(PlatformNotFoundError):
            runtime.invoke('lines.delete',replace(actor,tenant_id='other'),{'line_id':'assistant-review-line','project_id':PROJECT})
        engine.db.put_line('shared',name='Shared',project_id='',definition={'stages':[{'id':'notice','kind':'notify','message_template':'Shared'}]},enabled=False,actor_id='system')
        with pytest.raises(PlatformNotFoundError,match='project-owned'):
            runtime.invoke('lines.delete',actor,{'line_id':'shared','project_id':PROJECT})


def test_store_checks_approved_version_inside_delete_transaction(fixture):
    _,_,engine,_=fixture
    line=engine.db.get_line('assistant-review-line')
    engine.db.set_line_enabled(line['id'],enabled=False,expected_version=line['version'],actor_id='editor')
    with pytest.raises(PlatformConflictError,match='changed after approval'):
        engine.db.delete_line(line['id'],actor_id='reviewer',expected_version=line['version'])
    assert engine.db.get_line(line['id'])


def test_start_cannot_use_a_line_deleted_after_initial_read(fixture,monkeypatch):
    _,store,engine,_=fixture
    original=engine.db.get_line
    def stale_read(line_id):
        line=original(line_id)
        engine.db.delete_line(line_id,actor_id='reviewer',expected_version=line['version'])
        return line
    monkeypatch.setattr(engine.db,'get_line',stale_read)
    with pytest.raises(PlatformNotFoundError):
        engine.start('assistant-review-line',variables={},project_id=PROJECT)
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM line_runs').fetchone()[0]==0


@pytest.mark.parametrize('change_during_approval',[False,True])
def test_mcp_delete_prompt_binds_exact_line(fixture,change_during_approval):
    from app.mcp_server import _invoke_with_human_approval
    runtime,store,engine,actor=fixture
    async def invoke(name,args):return runtime.invoke(name,actor,args)
    registry=SimpleNamespace(store=store,current_actor=lambda:actor,consume_actor_call=lambda _:None,
        get_definition=lambda _:SimpleNamespace(capability='lines:delete'),invoke_current=invoke)
    async def elicit(*,message,schema):
        assert 'Run history, managed files and installed integrations are preserved' in message
        assert 'assistant-review-line' in message and 'Definition fingerprint:' in message
        if change_during_approval:
            line=engine.db.get_line('assistant-review-line')
            engine.db.set_line_enabled(line['id'],enabled=False,expected_version=line['version'],actor_id='editor')
        return SimpleNamespace(action='accept',data=SimpleNamespace(decision='approve',reason=''))
    context=SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))),elicit=elicit)
    call=_invoke_with_human_approval(registry,'lines.delete',{'line_id':'assistant-review-line','project_id':PROJECT},context)
    if change_during_approval:
        with pytest.raises(PlatformConflictError):asyncio.run(call)
    else:
        assert asyncio.run(call)['status']=='deleted'
