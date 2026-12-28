import asyncio
from types import SimpleNamespace

import pytest
from mcp.server.elicitation import elicit_with_validation
from mcp.types import ElicitResult
from pydantic import ValidationError

from app.services.mcp_human_approval import HumanApprovalForm


def test_real_mcp_form_accepts_primitive_choice_and_rejects_invalid_decision():
    async def respond(**kwargs):
        assert kwargs['requestedSchema']['properties']['decision']['enum']==['approve','reject']
        return ElicitResult(action='accept',content={'decision':'approve'})
    session=SimpleNamespace(elicit_form=respond)
    result=asyncio.run(elicit_with_validation(session,'Approve exact intent?',HumanApprovalForm))
    assert result.data.decision=='approve'
    with pytest.raises(ValidationError):
        HumanApprovalForm.model_validate({'decision':'anything-else'})


def test_explicit_telegram_channel_skips_client_prompt_and_routes_exact_request(monkeypatch):
    from app.services import mcp_human_approval as approvals

    actor = SimpleNamespace(client_id='codex', tenant_id='tenant')
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})),
    )))
    captured = {}

    async def telegram(**kwargs):
        captured.update(kwargs)
        return {'status': 'awaiting_telegram_approval', 'action_id': 'iax_test'}

    monkeypatch.setattr(approvals, '_telegram_approval', telegram)
    result = asyncio.run(approvals.request_human_approval(
        context=context, actor=actor, tool_name='environments.create', project_id='demo',
        subject={'name': 'Clean test', 'source_tenant_id': 'tenant'},
        prompt='Approve clean test?', telegram_summary='Approve clean test?', channel='telegram',
    ))

    assert result['status'] == 'awaiting_telegram_approval'
    assert captured['project_id'] == 'demo'
    assert captured['subject'] == {'name': 'Clean test', 'source_tenant_id': 'tenant'}
    assert captured['tool_name'] == 'environments.create'


def test_only_human_approval_tools_expose_approval_channel():
    from app.mcp_server import _assistant_tool_input_schema

    approval = _assistant_tool_input_schema(SimpleNamespace(
        name='environments.create',
        input_schema={'type': 'object', 'required': ['name'], 'properties': {'name': {'type': 'string'}}},
    ))
    read_only = _assistant_tool_input_schema(SimpleNamespace(
        name='assistant.context', input_schema={'type': 'object', 'properties': {}},
    ))

    assert approval['required'] == ['name']
    assert approval['properties']['approval_channel']['enum'] == ['auto', 'client', 'telegram']
    assert approval['properties']['approval_channel']['default'] == 'auto'
    assert 'approval_channel' not in read_only['properties']
