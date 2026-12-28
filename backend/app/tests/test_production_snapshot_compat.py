"""Schema and API compatibility checks for databases that may already hold newer columns."""
from __future__ import annotations

import sqlite3

import pytest

from app.mcp_server import _validate_tool_input_size
from app.services.integration_connections import ConnectionProfileService
from app.services.line_engine import ProductionLineStore
from app.services.operator_remediation import ChangePlanService
from app.services.platform_services import PlatformStore, PlatformValidationError
from app.services.tool_models import MAX_MCP_REQUEST_BODY_BYTES, MAX_TOOL_INPUT_BYTES


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    return db


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def test_schema_setup_is_idempotent_when_the_columns_already_exist() -> None:
    db = _db()
    for _ in range(2):
        ProductionLineStore.ensure_schema(db)
        ConnectionProfileService.ensure_schema(db)
        ChangePlanService.ensure_schema(db)
    assert "line_version" in _columns(db, "line_runs")
    assert "revision" in _columns(db, "platform_integration_connections")
    assert "owner_client_id" in _columns(db, "operator_change_plans")


def test_change_plan_owner_column_is_added_to_a_legacy_table_without_losing_rows() -> None:
    db = _db()
    ChangePlanService.ensure_schema(db)
    db.execute("ALTER TABLE operator_change_plans DROP COLUMN owner_client_id")
    db.execute("INSERT INTO operator_change_plans(id,tenant_id,problem,action_name) VALUES('ocp_x','t','p','a')")
    ChangePlanService.ensure_schema(db)
    ChangePlanService.ensure_schema(db)
    row = db.execute("SELECT owner_client_id FROM operator_change_plans WHERE id='ocp_x'").fetchone()
    assert row["owner_client_id"] == ""


def test_plan_listing_is_scoped_to_owner_client() -> None:
    db = _db()
    service = ChangePlanService(PlatformStore(lambda: db), tenant_id="t")
    mine = service.create(problem="p", action_name="runs.retry_stage", owner_client_id="client-a", correlation_id="c1")
    service.create(problem="p", action_name="runs.retry_stage", owner_client_id="client-b", correlation_id="c2")
    assert [item["id"] for item in service.list(owner_client_id="client-a")] == [mine["id"]]


def test_mcp_tool_input_size_is_bounded_and_only_patches_get_the_larger_limit() -> None:
    _validate_tool_input_size("runs.list", {"value": "x" * 100})
    oversized = {"value": "x" * (MAX_TOOL_INPUT_BYTES + 1)}
    with pytest.raises(PlatformValidationError):
        _validate_tool_input_size("runs.list", oversized)
    _validate_tool_input_size("source_workspaces.apply_patch", oversized)
    with pytest.raises(PlatformValidationError):
        _validate_tool_input_size("source_workspaces.apply_patch", {"value": "x" * (MAX_MCP_REQUEST_BODY_BYTES + 1)})


def test_line_start_pins_revision_and_rejects_a_concurrent_change(monkeypatch):
    from app.services.line_engine import ProductionLineEngine
    db = _db()
    try:
        platform = PlatformStore(lambda: db)
        engine = ProductionLineEngine(store=platform, tenant_id='fixture')
        definition = {'stages': [{'id': 'notice', 'kind': 'notify', 'message_template': 'Ready'}]}
        line = engine.db.put_line('line', name='Fixture', project_id='project', definition=definition, enabled=True, actor_id='fixture')
        monkeypatch.setattr(engine, '_advance', lambda *a, **k: None)
        run = engine.start('line', project_id='project', variables={})
        assert run['line_version'] == line['version']
        original = engine.db.get_line
        def changed(line_id):
            snapshot = original(line_id)
            db.execute('UPDATE production_lines SET version=version+1 WHERE tenant_id=? AND id=?', ('fixture', line_id))
            db.commit()
            return snapshot
        monkeypatch.setattr(engine.db, 'get_line', changed)
        from app.services.platform_services import PlatformConflictError
        with pytest.raises(PlatformConflictError, match='changed before'):
            engine.start('line', project_id='project', variables={})
        assert db.execute('SELECT COUNT(*) FROM line_runs').fetchone()[0] == 1
    finally:
        db.close()


def test_source_workspace_list_and_get_are_client_scoped():
    from types import SimpleNamespace
    from app.services.source_workspaces import SourceWorkspaceService
    from app.services.platform_services import PlatformNotFoundError
    db = _db()
    try:
        platform = PlatformStore(lambda: db)
        drafts = SimpleNamespace(store=platform, tenant_id='tenant', project_id='project')
        owner = SourceWorkspaceService(drafts, client_id='owner', actor='fixture')
        other = SourceWorkspaceService(drafts, client_id='other', actor='fixture')
        with db:
            db.execute('INSERT INTO source_workspaces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', ('sw_fixture','tenant','project','owner','draft','draft','a'*64,'a'*64,'.','worker','{}',0,1,1))
        assert [row['workspace_id'] for row in owner.list()['items']] == ['sw_fixture']
        assert other.list()['items'] == []
        with pytest.raises(PlatformNotFoundError):
            other.get('sw_fixture')
    finally:
        db.close()


def test_repairs_enforce_owner_project_and_exact_human_approval(monkeypatch):
    from app.services.assistant_tools import register_assistant_tools
    from app.services.core_tools import CoreToolRuntime
    from app.services.platform_capabilities import CapabilityActor
    from app.services.platform_services import PlatformNotFoundError, PlatformOperationError
    db = _db()
    try:
        platform = PlatformStore(lambda: db)
        plans = ChangePlanService(platform, tenant_id='tenant')
        plan = plans.create(problem='fixture', action_name='runs.retry_stage', project_id='project', owner_client_id='owner')
        runtime = CoreToolRuntime(store=platform)
        register_assistant_tools(runtime, include_automation=True)
        monkeypatch.setattr('app.services.assistant_tools.require_project_in_tenant', lambda **kwargs: {})
        owner = CapabilityActor('owner','Owner','mcp','custom',frozenset({'system:diagnostics'}), tenant_id='tenant', project_ids=('project',))
        other = CapabilityActor('other','Other','mcp','custom',frozenset({'system:diagnostics'}), tenant_id='tenant', project_ids=('project',))
        assert [item['id'] for item in runtime.invoke('repairs.list', owner, {'project_id':'project'})['items']] == [plan['id']]
        assert runtime.invoke('repairs.list', other, {'project_id':'project'})['items'] == []
        with pytest.raises(PlatformNotFoundError):
            runtime.invoke('repairs.apply', other, {'project_id':'project','plan_id':plan['id']})
        with pytest.raises(PlatformOperationError, match='human approval'):
            runtime.invoke('repairs.approve', owner, {'project_id':'project','plan_id':plan['id']})
    finally:
        db.close()


def test_source_promote_and_rollback_refuse_changed_approval_subject(monkeypatch):
    from app.services.platform_services import PlatformConflictError
    from app.services.source_runtimes import SourceRuntimes
    runtime = SourceRuntimes.__new__(SourceRuntimes)
    preview = {'expected_active_revision':2,'expected_active_fingerprint':'active','deployment_plan_fingerprint':'plan',
               'previous_runtime_id':'old','configuration_sha256':'config','grants_sha256':'grants',
               'verification_fingerprint':'verified','runtime_id':'old'}
    monkeypatch.setattr(runtime, 'promotion_snapshot', lambda *args, **kwargs: dict(preview))
    monkeypatch.setattr(runtime, 'rollback_snapshot', lambda *args, **kwargs: dict(preview))
    calls = []
    monkeypatch.setattr(runtime, '_apply_revision', lambda **kwargs: calls.append(kwargs) or {'ok': True})
    promote = dict(plan_id='plan-id', runtime_id='new', integration_id='integration', connection_id='connection', verification_id='verification', project_id='project', client_id='client', expected_revision=2, expected_fingerprint='active', expected_plan_fingerprint='plan')
    with pytest.raises(PlatformConflictError):
        runtime.promote(**{**promote, 'expected_revision':1})
    assert calls == []
    assert runtime.promote(**promote) == {'ok': True}
    assert calls[-1]['action'] == 'promote' and calls[-1]['expected_verification_fingerprint'] == 'verified'
    rollback = dict(plan_id='rollback', integration_id='integration', connection_id='connection', deployment_id='deployment', project_id='project', client_id='client', expected_revision=2, expected_fingerprint='active', runtime_id='old', expected_plan_fingerprint='plan')
    with pytest.raises(PlatformConflictError):
        runtime.rollback(**{**rollback, 'runtime_id':'wrong'})
    assert len(calls) == 1
    assert runtime.rollback(**rollback) == {'ok': True}
    assert calls[-1]['action'] == 'rollback' and calls[-1]['parent_deployment_id'] == 'deployment'


def test_source_workspace_file_tools_reject_unsafe_and_stale_input(monkeypatch):
    from app.services.source_workspaces import SourceWorkspaceService
    from app.services.platform_services import PlatformConflictError
    service = SourceWorkspaceService.__new__(SourceWorkspaceService)
    files = {'a.txt': b'hello source\n', 'binary': b'\x00\xff'}
    monkeypatch.setattr(service, '_current_files', lambda _: ({'revision': 3}, {}, {}, '.', dict(files), {}, {}))
    assert service.list_files('workspace')['files'] == ['a.txt', 'binary']
    assert service.read_file('workspace', path='a.txt')['content'] == 'hello source\n'
    files['long.txt'] = b'line of text\n' * 9_000 + b'password=' + b'q7' * 40 + b'\n'
    with pytest.raises(PlatformValidationError, match='offset and length'):
        service.read_file('workspace', path='long.txt')
    first = service.read_file('workspace', path='long.txt', offset=0)
    rest = service.read_file('workspace', path='long.txt', offset=first['next_offset'])
    assert len(first['content']) == 100_000 and rest['next_offset'] is None
    assert (first['content'] + rest['content']).startswith('line of text') and 'q7' not in rest['content']
    del files['long.txt']
    assert service.search('workspace', query='SOURCE')['matches'][0]['path'] == 'a.txt'
    with pytest.raises(PlatformValidationError):
        service.read_file('workspace', path='../secret')
    with pytest.raises(PlatformValidationError):
        service.read_file('workspace', path='binary')
    with pytest.raises(PlatformConflictError, match='stale'):
        service.apply_patch('workspace', expected_revision=2, changes=[])
    with pytest.raises(PlatformConflictError, match='changed'):
        service.apply_patch('workspace', expected_revision=3, changes=[{'path':'a.txt','before_sha256':'0'*64,'content':'new'}])
