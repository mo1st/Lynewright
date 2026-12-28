from dataclasses import replace

import pytest

from app.services.integration_operations import IntegrationOperationCatalog
from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformValidationError
from app.tests.test_line_integration_catalogue import _manager, _close, _authority, _authorize, PROJECT


@pytest.fixture
def raw_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv('LYNEWRIGHT_INSTALL_POLICY', 'open')
    monkeypatch.setattr('app.services.application_logging.log_event', lambda **_: None)
    manager, opened = _manager(tmp_path)
    integration = 'lynewright.fixture.raw-mcp'
    manager.create_manual(integration_id=integration, name='Generic MCP', runtime_kind='mcp',
        endpoint_url='https://mcp.example.test/mcp', project_id=PROJECT)
    connection = manager.connections.list(integration)[0]['id']
    tools = [
        {'name':'read_value', 'description':'Read a value', 'input_schema':{'type':'object',
            'properties':{'value':{'type':'string'}}, 'required':['value'], 'additionalProperties':False},
            'safety_known':True, 'read_only':True, 'destructive':False},
        {'name':'write_value', 'input_schema':{'type':'object'}, 'safety_known':True, 'read_only':False, 'destructive':False},
        {'name':'unknown', 'input_schema':{'type':'object'}, 'safety_known':False},
    ]
    manager.connections.configure(integration, connection, metadata={'mcp':{'tools':tools}})
    manager.approve_mcp_tools(integration, connection, [t['name'] for t in tools])
    _authorize(manager, integration)
    manager.integrations.enable(integration)
    yield manager, IntegrationOperationCatalog(manager), integration, connection
    _close(opened)


def test_approved_mcp_reads_are_discovered_with_schema_and_scope(raw_mcp):
    manager, catalog, integration, connection = raw_mcp
    actor = _authority()
    items = catalog.search(actor, project_id=PROJECT)
    assert [x['operation'] for x in items] == ['read_value']
    assert items[0]['source'] == 'mcp_discovery' and items[0]['kind'] == 'mcp'
    assert items[0]['input_schema']['properties']['arguments']['required'] == ['value']
    assert not catalog.search(actor, project_id='other-project')
    limited = replace(actor, permission_mode='custom', granted_capabilities=frozenset({'network:use'}))
    assert not catalog.search(limited, project_id=PROJECT)
    manager.approve_mcp_tools(integration, connection, [])
    assert not catalog.search(actor, project_id=PROJECT)


def test_mcp_read_invocation_validates_and_uses_existing_dispatch(raw_mcp, monkeypatch):
    manager, catalog, integration, connection = raw_mcp
    actor = _authority(); item = catalog.search(actor, project_id=PROJECT)[0]
    calls = []
    def read(i, c, tool, arguments):
        calls.append((i, c, tool, arguments))
        return {'result':{'content':[{'type':'text','text':arguments['value']}]}}
    monkeypatch.setattr(manager, 'probe_mcp_tool', read)
    with pytest.raises(PlatformValidationError, match='value'):
        catalog.invoke(actor, project_id=PROJECT, operation_id=item['operation_id'], arguments={'arguments':{}})
    result = catalog.invoke(actor, project_id=PROJECT, operation_id=item['operation_id'], arguments={'arguments':{'value':'checked'}})
    assert result['status'] == 'succeeded'
    assert result['result']['output']['content'][0]['text'] == 'checked'
    assert calls == [(integration, connection, 'read_value', {'value':'checked'})]
    prepared = catalog.prepare(actor, project_id=PROJECT, operation_id=item['operation_id'], arguments={'arguments':{'value':'revoked'}})
    manager.approve_mcp_tools(integration, connection, [])
    with pytest.raises(PlatformOperationError):
        catalog.invoke(actor, project_id=PROJECT, operation_id=item['operation_id'], prepared_invocation_id=prepared['prepared_invocation_id'])
    assert len(calls) == 1


def test_mcp_read_tool_error_is_a_failed_execution(raw_mcp, monkeypatch):
    manager, catalog, _, _ = raw_mcp
    actor = _authority(); item = catalog.search(actor, project_id=PROJECT)[0]
    monkeypatch.setattr(manager, 'probe_mcp_tool', lambda *args: {'result':{'isError':True,'content':[]}})
    with pytest.raises(PlatformOperationError, match='returned an error'):
        catalog.invoke(actor, project_id=PROJECT, operation_id=item['operation_id'], arguments={'arguments':{'value':'x'}})


def test_mcp_read_operation_runs_in_a_production_line(raw_mcp, monkeypatch):
    from app.tests.test_line_integration_catalogue import _catalog, _save_and_start, _wait, _stage, _mapped_trace_count
    manager, _, _, _ = raw_mcp
    catalog = _catalog(manager, monkeypatch)
    item = catalog.search(_authority(), project_id=PROJECT)[0]
    monkeypatch.setattr(manager, 'probe_mcp_tool', lambda *args: {'result':{'content':[{'type':'text','text':'line evidence'}]}})
    engine, started = _save_and_start(manager, catalog, {'stages':[_stage(item, args={'arguments':{'value':'line'}})]})
    completed = _wait(engine, started['id'])
    assert completed['status'] == 'done', completed
    assert completed['stages'][0]['output']['output']['content'][0]['text'] == 'line evidence'
    assert _mapped_trace_count(manager) == 1


def test_assistant_read_endpoint_keeps_project_and_read_only_guards(raw_mcp, monkeypatch):
    from app.services.core_tools import CoreToolRuntime
    from app.services.assistant_tools import register_assistant_tools
    manager, catalog, _, _ = raw_mcp
    actor = replace(_authority(), tenant_id='ten_default', client_type='mcp', project_ids=(PROJECT,))
    runtime = CoreToolRuntime(store=manager.store)
    register_assistant_tools(runtime, include_automation=True)
    monkeypatch.setattr('app.services.assistant_tools.require_project_in_tenant', lambda **_: {})
    monkeypatch.setattr('app.services.integration_operations.build_tenant_operation_catalog', lambda _: catalog)
    monkeypatch.setattr(manager, 'probe_mcp_tool', lambda *args: {'result':{'content':[]}})
    operation = catalog.search(actor, project_id=PROJECT)[0]['operation_id']
    args = {'project_id':PROJECT, 'operation_id':operation, 'arguments':{'arguments':{'value':'x'}}}
    assert runtime.invoke('operations.read', actor, args)['status'] == 'succeeded'
    with pytest.raises(PlatformNotFoundError):
        runtime.invoke('operations.read', actor, {**args, 'project_id':'other-project'})
    monkeypatch.setattr(catalog, 'describe', lambda *a, **kw: {'source':'service_contract','read_only':False})
    with pytest.raises(PlatformOperationError, match='only invokes approved read-only'):
        runtime.invoke('operations.read', actor, args)


def test_mcp_adapter_text_result_has_a_declared_output_envelope(raw_mcp, monkeypatch):
    manager, catalog, _, _ = raw_mcp
    actor = _authority(); item = catalog.search(actor, project_id=PROJECT)[0]
    monkeypatch.setattr(manager, 'probe_mcp_tool', lambda *args: {'result':'A real text result with https://example.com/'})
    result = catalog.invoke(actor, project_id=PROJECT, operation_id=item['operation_id'], arguments={'arguments':{'value':'x'}})
    assert result['status'] == 'succeeded'
    assert result['result'] == {'output':'A real text result with https://example.com/'}


def test_native_read_uses_catalog_scope_permissions_schema_and_tracing(tmp_path, monkeypatch):
    import importlib
    from app.services.assistant_tools import register_assistant_tools
    from app.services.core_tools import CoreToolRuntime
    from app.services.integration_lifecycle import IntegrationLifecycleRuntime
    from app.services.production_integrations import ensure_discovered_integrations_installed, compile_installed_definitions
    from app.tests.test_line_integration_catalogue import _native_package

    monkeypatch.setenv('LYNEWRIGHT_INSTALL_POLICY', 'open')
    monkeypatch.setenv('LYNEWRIGHT_ALLOW_INPROCESS_PACKAGES', '1')
    monkeypatch.setattr('app.services.application_logging.log_event', lambda **_: None)
    distribution, integration = 'lynewright-native-read-fixture', 'lynewright.integration.fixture-native-read'
    _native_package(tmp_path, distribution=distribution, module='fixture_native_read', integration_id=integration)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv('LYNEWRIGHT_INTEGRATION_PACKAGES', distribution)
    importlib.invalidate_caches()
    manager, opened = _manager(tmp_path)
    try:
        assert ensure_discovered_integrations_installed(manager.integrations)[integration] == 'installed'
        definition = next(x for x in compile_installed_definitions(manager.integrations)['definitions'] if x.integration_id == integration)
        lifecycle = IntegrationLifecycleRuntime(manager.integrations, manager.contributions)
        lifecycle.register_definition(definition)
        manager.integrations.enable(integration)
        lifecycle.activate(integration)
        catalog = IntegrationOperationCatalog(manager)
        actor = replace(_authority(), tenant_id='ten_default', client_type='mcp', project_ids=(PROJECT,))
        runtime = CoreToolRuntime(store=manager.store)
        register_assistant_tools(runtime, include_automation=True)
        monkeypatch.setattr('app.services.assistant_tools.require_project_in_tenant', lambda **_: {})
        monkeypatch.setattr('app.services.integration_operations.build_tenant_operation_catalog', lambda _: catalog)
        item = next(x for x in catalog.search(actor, project_id=PROJECT) if x['integration_id'] == integration)
        assert item['source'] == 'service_contract' and item['capability'] == 'system:read'
        args = {'project_id': PROJECT, 'operation_id': item['operation_id'], 'arguments': {'value': 'native'}}
        result = runtime.invoke('operations.read', actor, args)
        assert result['status'] == 'succeeded' and result['result'] == {'value': 'native'}
        assert result['execution_id'] and catalog.executions.get_execution(result['execution_id'])['status'] == 'succeeded'
        assert runtime.invoke('operations.read', actor, args)['execution_id'] != result['execution_id']
        from app.tests.test_line_integration_catalogue import _mapped_trace_count
        assert _mapped_trace_count(manager) == 2
        with pytest.raises(PlatformValidationError):
            runtime.invoke('operations.read', actor, {**args, 'arguments': {}})
        with pytest.raises(PlatformNotFoundError):
            runtime.invoke('operations.read', actor, {**args, 'project_id': 'other-project'})
        with pytest.raises(PlatformValidationError):
            runtime.invoke('operations.read', actor, {**args, 'arguments': {'value': 'x', 'project_id': 'other-project'}})
        limited = replace(actor, permission_mode='custom', granted_capabilities=frozenset({'mcp:client:use'}))
        assert not [x for x in catalog.search(limited, project_id=PROJECT) if x['integration_id'] == integration]
        with pytest.raises(PlatformOperationError):
            runtime.invoke('operations.read', limited, args)
        from app.services.integration_service_contracts import IntegrationServiceContractRegistry
        with monkeypatch.context() as scoped:
            def fail(*a, **kw):
                raise RuntimeError('private-provider-detail')
            scoped.setattr(IntegrationServiceContractRegistry, 'invoke', fail)
            with pytest.raises(RuntimeError):
                runtime.invoke('operations.read', actor, {**args, 'arguments': {'value': 'failure'}})
        with manager.store.connection() as db:
            events = db.execute("SELECT status, message FROM platform_operation_trace_events WHERE status='failed'").fetchall()
        assert events and all('private-provider-detail' not in row['message'] for row in events)
        original_prepare = catalog.prepare
        def revoked_after_prepare(*a, **kw):
            prepared = original_prepare(*a, **kw)
            manager.integrations.disable(integration)
            return prepared
        monkeypatch.setattr(catalog, 'prepare', revoked_after_prepare)
        with pytest.raises(PlatformOperationError):
            runtime.invoke('operations.read', actor, {**args, 'arguments': {'value': 'changed'}})
    finally:
        _close(opened)


def test_native_read_rejects_conflicting_declared_risk():
    metadata = {'operation_schemas': {'x': {'type': 'object', 'read_only': True, 'risk_class': 'DESTRUCTIVE'}}}
    definition = IntegrationOperationCatalog._schema_definition_service(metadata, {'name': 'x'})
    assert definition['risk_class'] == 'DESTRUCTIVE'
    metadata['operation_schemas']['x'] = {'type': 'object', 'read_only': 'true'}
    assert IntegrationOperationCatalog._schema_definition_service(metadata, {'name': 'x'})['read_only'] is False


def test_native_runtime_read_receives_authorized_project(raw_mcp, monkeypatch):
    from app.services.core_tools import CoreToolRuntime
    from app.services.assistant_tools import register_assistant_tools
    from app.services.tool_models import CoreToolDefinition
    manager, _, _, _ = raw_mcp
    native = CoreToolRuntime(store=manager.store)
    native.register_tool(CoreToolDefinition(
        name='fixture.project_read', capability='system:read', read_only=True, risk_class='READ_ONLY',
        input_schema={'type':'object','properties':{'project_id':{'type':'string'}},'additionalProperties':False},
        handler=lambda actor, args: {'project_id': args.get('project_id', 'fallback')},
    ))
    catalog = IntegrationOperationCatalog(manager, native_runtime=native)
    actor = replace(_authority(), tenant_id='ten_default', client_type='mcp', project_ids=(PROJECT, 'other-project'))
    runtime = CoreToolRuntime(store=manager.store)
    register_assistant_tools(runtime, include_automation=True)
    monkeypatch.setattr('app.services.assistant_tools.require_project_in_tenant', lambda **_: {})
    monkeypatch.setattr('app.services.integration_operations.build_tenant_operation_catalog', lambda _: catalog)
    operation = next(x for x in catalog.search(actor, project_id=PROJECT) if x['source'] == 'native_runtime')
    arguments = {}
    result = runtime.invoke('operations.read', actor, {'project_id':PROJECT, 'operation_id':operation['operation_id'], 'arguments':arguments})
    assert result['result']['project_id'] == PROJECT
    assert arguments == {}
    with pytest.raises(PlatformValidationError):
        runtime.invoke('operations.read', actor, {'project_id':PROJECT, 'operation_id':operation['operation_id'], 'arguments':{'project_id':'other-project'}})


def test_executor_operations_read_only_boundary(raw_mcp, monkeypatch):
    from app.integrations.recoverable_executor.provider import RecoverableExecutor
    from app.services.assistant_tools import register_assistant_tools
    from app.services.core_tools import CoreToolRuntime
    from app.services.tool_models import CoreToolDefinition

    manager, _, _, _ = raw_mcp
    schema = RecoverableExecutor.operation_schemas["capabilities"]
    native = CoreToolRuntime(store=manager.store)
    native.register_tool(CoreToolDefinition(
        name="capabilities", capability=schema["caller_capability"],
        description=schema["description"], read_only=schema["read_only"],
        risk_class=schema["risk_class"],
        input_schema={"type": "object", "properties": {"project_id": {"type": "string"}}, "additionalProperties": False},
        handler=lambda _actor, _args: {"service_status": "ready"},
    ))
    catalog = IntegrationOperationCatalog(manager, native_runtime=native)
    actor = replace(
        _authority(), tenant_id="ten_default", client_type="mcp", project_ids=(PROJECT,),
        permission_mode="custom",
        granted_capabilities=frozenset({"integrations:discover", "mcp:client:use", "network:use"}),
    )
    runtime = CoreToolRuntime(store=manager.store)
    register_assistant_tools(runtime, include_automation=True)
    monkeypatch.setattr("app.services.assistant_tools.require_project_in_tenant", lambda **_: {})
    monkeypatch.setattr("app.services.integration_operations.build_tenant_operation_catalog", lambda _: catalog)

    operation = next(
        item for item in catalog.search(actor, project_id=PROJECT)
        if item["operation"] == "capabilities"
    )
    assert operation["source"] == "native_runtime"
    args = {"project_id": PROJECT, "operation_id": operation["operation_id"], "arguments": {}}
    result = runtime.invoke("operations.read", actor, args)
    assert result["status"] == "succeeded"
    assert result["result"] == {"service_status": "ready"}

    limited = replace(
        actor, granted_capabilities=frozenset({"integrations:discover", "mcp:client:use"}),
    )
    search = runtime.invoke(
        "operations.search", limited, {"project_id": PROJECT, "query": "capabilities"},
    )
    assert search["items"] == []
    with pytest.raises(PlatformOperationError):
        runtime.invoke("operations.read", limited, args)

    original_describe = catalog.describe
    refused = {}
    for name in ("submit", "result", "cancel"):
        schema = RecoverableExecutor.operation_schemas[name]
        refused[name] = {
            "source": "native_runtime", "read_only": schema["read_only"],
            "risk_class": schema["risk_class"], "destructive": False,
            "requires_approval": not schema["read_only"], "revision": "fixture",
        }

    def describe(actor, *, project_id, operation_id):
        if operation_id in refused:
            return refused[operation_id]
        return original_describe(actor, project_id=project_id, operation_id=operation_id)

    monkeypatch.setattr(catalog, "describe", describe)
    monkeypatch.setattr(catalog, "invoke", lambda *args, **kwargs: pytest.fail("refused operation was dispatched"))
    for name in ("submit", "result", "cancel"):
        with pytest.raises(PlatformOperationError, match="This endpoint only invokes approved read-only operations"):
            runtime.invoke(
                "operations.read", actor,
                {"project_id": PROJECT, "operation_id": name, "arguments": {}},
            )
