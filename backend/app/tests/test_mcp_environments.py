from dataclasses import replace
import hashlib
import json
import sqlite3
import time

import pytest
from mcp.server.auth.provider import AccessToken

from app.services.mcp_environments import create_environment, bound_tenant, ensure_schema
from app.services.mcp_human_approval import bind_human_approval
from app.services.mcp_oauth import MCPOAuthService
from app.services.platform_capabilities import CapabilityActor, FULL_ACCESS_CAPABILITIES
from app.services.platform_services import PlatformStore, PlatformOperationError, PlatformValidationError


@pytest.fixture
def environment_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""CREATE TABLE users(id INTEGER PRIMARY KEY,email TEXT,role TEXT,is_active INTEGER);
        INSERT INTO users VALUES(1,'owner@example.test','admin',1);
        CREATE TABLE tenants(id TEXT PRIMARY KEY,slug TEXT,name TEXT,status TEXT DEFAULT 'active',created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE tenant_projects(project_id TEXT PRIMARY KEY,tenant_id TEXT,name TEXT,status TEXT DEFAULT 'active',created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE tenant_memberships(tenant_id TEXT,user_id INTEGER,role TEXT,is_active INTEGER DEFAULT 1,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        INSERT INTO tenants(id,slug,name) VALUES('original','original','Working demo');
        INSERT INTO tenant_projects(project_id,tenant_id,name) VALUES('demo','original','Demo');
        INSERT INTO tenant_memberships(tenant_id,user_id,role,is_active) VALUES('original',1,'admin',1);""")
    MCPOAuthService.ensure_schema(db)
    scopes = json.dumps(['environments:create','system:read','projects:read'])
    db.execute("INSERT INTO mcp_oauth_clients(client_id,client_name,redirect_uris_json,grant_types_json,response_types_json,token_endpoint_auth_method) VALUES ('client','Test','[]','[]','[]','none')")
    db.execute("INSERT INTO mcp_oauth_grants(grant_id,actor_id,client_id,admin_user_id,approved_scopes_json) VALUES ('grant','actor','client',1,?)", (scopes,))
    now = time.time()
    db.execute("INSERT INTO mcp_oauth_refresh_families VALUES ('family','grant','client','https://test.invalid/mcp',?,?,NULL)", (now,now+600))
    token_hash = hashlib.sha256(b'test-token').hexdigest()
    db.execute("INSERT INTO mcp_oauth_access_tokens VALUES (?,'grant','family',?,'https://test.invalid/mcp',?,?,NULL)", (token_hash,scopes,now,now+300))
    db.commit()
    actor = CapabilityActor(client_id='actor',name='Test',client_type='mcp-oauth',permission_mode='custom',
        granted_capabilities=frozenset(json.loads(scopes)),tenant_id='original',project_ids=('demo',),authorization_id=token_hash)
    yield db, PlatformStore(lambda: db), actor
    db.close()


def approval(actor, name='Clean test'):
    return bind_human_approval({'decision':'approve','approved_by':'human:1',
        'approval_subject':{'name':name,'source_tenant_id':actor.tenant_id}})


def test_create_is_empty_idempotent_and_switches_only_exact_grant(environment_db):
    db, store, actor = environment_db
    with approval(actor):
        created = create_environment(store, actor, name='Clean test')
        assert create_environment(store, actor, name='Clean test')['status'] == 'already_exists'
    assert created['tenant_id'] != 'original'
    assert db.execute('SELECT count(*) FROM tenants').fetchone()[0] == 2
    assert db.execute("SELECT name FROM tenants WHERE id='original'").fetchone()[0] == 'Working demo'
    assert bound_tenant(db, 'grant', 1) == created['tenant_id']
    assert bound_tenant(db, 'other-grant', 1) is None
    from app.services.tenant_schema import default_tenant_for_user
    assert default_tenant_for_user(db, 1) == 'original'
    service = MCPOAuthService(store,issuer_url='https://test.invalid',resource_url='https://test.invalid/mcp')
    actual = service.actor_for_access_token(AccessToken(token='test-token',client_id='client',scopes=list(actor.granted_capabilities)))
    assert actual.tenant_id == created['tenant_id']
    assert actual.project_ids == (created['default_project_id'],)
    assert actual.granted_capabilities == actor.granted_capabilities
    assert created['copied_from_source'] is False
    with approval(actual, 'Another'):
        with pytest.raises(PlatformOperationError, match='already owns'):
            create_environment(store, actual, name='Another')


@pytest.mark.parametrize('change', ['approval','scope','revoked','member','name','client_type'])
def test_creation_fails_closed(environment_db, change):
    db, store, actor = environment_db
    if change == 'scope':
        db.execute("UPDATE mcp_oauth_grants SET approved_scopes_json='[]'")
    elif change == 'revoked':
        db.execute("UPDATE mcp_oauth_access_tokens SET revoked_at_epoch=1")
    elif change == 'member':
        db.execute("UPDATE tenant_memberships SET is_active=0")
    elif change == 'client_type':
        actor = replace(actor, client_type='mcp')
    db.commit()
    with approval(actor, 'Wrong' if change == 'approval' else 'Clean test'):
        with pytest.raises((PlatformOperationError, PlatformValidationError)):
            create_environment(store, actor, name='Changed' if change == 'name' else 'Clean test')
    assert db.execute('SELECT count(*) FROM tenants').fetchone()[0] == 1


def test_failed_binding_rolls_back_workspace_and_membership(environment_db):
    db, store, actor = environment_db
    ensure_schema(db)
    db.execute("CREATE TRIGGER reject_binding BEFORE INSERT ON mcp_clean_environments BEGIN SELECT RAISE(ABORT,'test failure'); END")
    db.commit()
    with approval(actor), pytest.raises(sqlite3.IntegrityError):
        create_environment(store, actor, name='Clean test')
    assert db.execute('SELECT count(*) FROM tenants').fetchone()[0] == 1
    assert db.execute('SELECT count(*) FROM tenant_memberships').fetchone()[0] == 1


def test_environment_membership_revocation_does_not_fall_back_to_original(environment_db):
    db, store, actor = environment_db
    with approval(actor):
        created = create_environment(store, actor, name='Clean test')
    db.execute('UPDATE tenant_memberships SET is_active=0 WHERE tenant_id=?', (created['tenant_id'],))
    db.commit()
    with pytest.raises(PlatformOperationError):
        bound_tenant(db, 'grant', 1)


def test_environment_permission_is_not_legacy_full_access():
    assert 'environments:create' not in FULL_ACCESS_CAPABILITIES


def test_reconsent_keeps_environment_without_expanding_permissions(environment_db):
    from app.services.mcp_environments import reusable_environment_grant
    db, store, actor = environment_db
    with approval(actor):
        created = create_environment(store,actor,name='Clean test')
    assert reusable_environment_grant(db,'client',1,set(actor.granted_capabilities))['grant_id'] == 'grant'
    assert reusable_environment_grant(db,'client',1,{'system:read'}) is None
    assert reusable_environment_grant(db,'other-client',1,set(actor.granted_capabilities)) is None
    db.execute("INSERT INTO mcp_oauth_grants(grant_id,actor_id,client_id,admin_user_id,approved_scopes_json) VALUES ('renewed','renewed-actor','client',1,'[\"system:read\"]')")
    db.execute("INSERT INTO mcp_oauth_refresh_families VALUES ('renewed-family','renewed','client','https://test.invalid/mcp',?,?,NULL)", (time.time(),time.time()+600))
    db.execute("INSERT INTO mcp_oauth_access_tokens VALUES (?,'renewed','renewed-family','[\"system:read\"]','https://test.invalid/mcp',?,?,NULL)", (hashlib.sha256(b'renewed-token').hexdigest(),time.time(),time.time()+300))
    db.commit()
    assert bound_tenant(db,'renewed',1) == created['tenant_id']
    assert bound_tenant(db,'renewed',2) is None
    service = MCPOAuthService(store,issuer_url='https://test.invalid',resource_url='https://test.invalid/mcp')
    renewed = service.actor_for_access_token(AccessToken(token='renewed-token',client_id='client',scopes=['system:read']))
    assert renewed.tenant_id == created['tenant_id']
    assert renewed.project_ids == (created['default_project_id'],)
    assert renewed.granted_capabilities == frozenset({'system:read'})
    db.execute("UPDATE mcp_oauth_grants SET revoked_at='revoked' WHERE grant_id='grant'")
    db.commit()
    assert reusable_environment_grant(db,'client',1,set(actor.granted_capabilities)) is None
    assert bound_tenant(db,'renewed',1) == created['tenant_id']


@pytest.mark.parametrize('revoked', [False, True])
def test_real_consent_preserves_pending_request_identity_only_for_live_grant(environment_db, revoked):
    from app.models.mcp_oauth import MCPOAuthDecision
    from urllib.parse import urlsplit, parse_qs
    db, store, actor = environment_db
    with approval(actor):
        created = create_environment(store,actor,name='Clean test')
    if revoked:
        db.execute("UPDATE mcp_oauth_grants SET revoked_at='revoked' WHERE grant_id='grant'")
    request_id = 'lwq_' + 'a'*43
    scopes = sorted(actor.granted_capabilities)
    db.execute("""INSERT INTO mcp_oauth_requests
        (request_hash,client_id,redirect_uri,redirect_uri_explicit,code_challenge,requested_scopes_json,resource,created_at_epoch,expires_at_epoch)
        VALUES (?,'client','https://client.invalid/callback',1,?,?, 'https://test.invalid/mcp',?,?)""",
        (hashlib.sha256(request_id.encode()).hexdigest(),'a'*43,json.dumps(scopes),time.time(),time.time()+300))
    db.commit()
    service = MCPOAuthService(store,issuer_url='https://test.invalid',resource_url='https://test.invalid/mcp')
    url = service.decide(request_id,1,MCPOAuthDecision(approved=True,scopes=scopes,confirm_writes=True))
    code = parse_qs(urlsplit(url).query)['code'][0]
    grant_id = db.execute('SELECT grant_id FROM mcp_oauth_codes WHERE code_hash=?',(hashlib.sha256(code.encode()).hexdigest(),)).fetchone()[0]
    assert (grant_id == 'grant') is (not revoked)
    assert bound_tenant(db,grant_id,1) == created['tenant_id']



def test_moved_grant_cannot_delegate_back_to_original_workspace(environment_db):
    from app.services.runner_sdk_proxy import oauth_grants
    db, store, actor = environment_db
    with approval(actor):
        created = create_environment(store, actor, name='Clean test')
    with pytest.raises(PlatformOperationError, match='different isolated environment'):
        oauth_grants(db, tenant_id='original', project_id='demo', client_id=actor.client_id, authorization_id=actor.authorization_id)
    assert 'system:read' in oauth_grants(db, tenant_id=created['tenant_id'], project_id=created['default_project_id'],
        client_id=actor.client_id, authorization_id=actor.authorization_id)


def test_mcp_creation_uses_real_human_approval_and_exact_subject(environment_db, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.mcp_server import _invoke_with_human_approval
    _, store, actor = environment_db
    monkeypatch.setattr('app.services.assistant_tools._project', lambda *a: ('original', 'demo'))
    async def invoke(name, args):
        assert name == 'environments.create'
        assert 'approval_channel' not in args
        return create_environment(store, actor, name=args['name'])
    registry = SimpleNamespace(store=store,current_actor=lambda:actor,consume_actor_call=lambda _:None,
        get_definition=lambda _:SimpleNamespace(capability='environments:create'),invoke_current=invoke)
    async def elicit(*, message, schema):
        assert 'switching this OAuth connection' in message and 'Clean test' in message
        return SimpleNamespace(action='accept',data=SimpleNamespace(decision='approve',reason=''))
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))),elicit=elicit)
    assert asyncio.run(_invoke_with_human_approval(registry,'environments.create',{'name':'Clean test','project_id':'demo','approval_channel':'client'},context))['status'] == 'created'
