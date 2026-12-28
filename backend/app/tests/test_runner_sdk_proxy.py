import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest
from app.services.platform_services import PlatformStore,PlatformConflictError,PlatformNotFoundError
from app.services.runner_sdk_proxy import proxy_sdk,oauth_grants


def test_sdk_proxy_caches_generation_and_refuses_uncertain_replay(monkeypatch):
    connection=sqlite3.connect(":memory:");connection.row_factory=sqlite3.Row
    service=SimpleNamespace(store=PlatformStore(lambda:connection),tenant_id="tenant-test")
    calls=[]
    sdk=SimpleNamespace(project_id="project",_allow=lambda *_args,**_kwargs:None,ai=SimpleNamespace(generate_json=lambda **kwargs:calls.append(kwargs) or {"result":"unit-output"}))
    monkeypatch.setattr("app.services.runner_sdk_proxy.scoped_sdk",lambda *_args,**_kwargs:sdk)
    params={"instructions":"Unit test","context":{},"schema":{"type":"object"},"max_output":256}
    encoded=json.dumps({"method":"ai.generate_json","params":params},sort_keys=True,separators=(",",":"),ensure_ascii=False)
    key=hashlib.sha256(encoded.encode()).hexdigest()
    args=dict(request_id="request-1",call_key=key,method="ai.generate_json",params=params)
    try:
        assert proxy_sdk(service,{},**args)==proxy_sdk(service,{},**args)
        assert len(calls)==1
        connection.execute("UPDATE runner_sdk_calls SET state='running'");connection.commit()
        with pytest.raises(PlatformConflictError):proxy_sdk(service,{},**args)
        assert len(calls)==1
    finally:connection.close()


@pytest.mark.parametrize("revoked",[None,"token","family","grant","client","membership","project","expired"])
def test_oauth_delegation_checks_exact_authorization_and_current_scope(revoked):
    from app.services.mcp_oauth import MCPOAuthService
    from app.services.platform_services import PlatformOperationError
    import time
    db=sqlite3.connect(":memory:");db.row_factory=sqlite3.Row
    db.executescript("""CREATE TABLE users(id INTEGER PRIMARY KEY,role TEXT,is_active INTEGER);
        CREATE TABLE tenant_memberships(tenant_id TEXT,user_id INTEGER,role TEXT,is_active INTEGER);
        CREATE TABLE tenant_projects(tenant_id TEXT,project_id TEXT,status TEXT);
        INSERT INTO users VALUES(1,'admin',1);
        INSERT INTO tenant_memberships VALUES('tenant',1,'owner',1);
        INSERT INTO tenant_projects VALUES('tenant','project','active');""")
    MCPOAuthService.ensure_schema(db)
    db.execute("INSERT INTO mcp_oauth_clients(client_id,client_name,redirect_uris_json,grant_types_json,response_types_json,token_endpoint_auth_method) VALUES ('client','Fixture','[]','[]','[]','none')")
    db.execute("INSERT INTO mcp_oauth_grants(grant_id,actor_id,client_id,admin_user_id,approved_scopes_json) VALUES ('grant','actor','client',1,?)",(json.dumps(['ai:use','media:read']),))
    db.execute("INSERT INTO mcp_oauth_refresh_families VALUES ('family','grant','client','https://example.invalid/mcp',?,?,NULL)",(time.time(),time.time()+600))
    db.execute("INSERT INTO mcp_oauth_access_tokens VALUES ('hash','grant','family',?,'https://example.invalid/mcp',?,?,NULL)",(json.dumps(['media:read']),time.time(),time.time()+300))
    changes={"token":"UPDATE mcp_oauth_access_tokens SET revoked_at_epoch=1","family":"UPDATE mcp_oauth_refresh_families SET revoked_at_epoch=1",
        "grant":"UPDATE mcp_oauth_grants SET revoked_at='revoked'","client":"UPDATE mcp_oauth_clients SET disabled_at='disabled'",
        "membership":"UPDATE tenant_memberships SET is_active=0","project":"UPDATE tenant_projects SET status='archived'",
        "expired":"UPDATE mcp_oauth_access_tokens SET expires_at_epoch=0"}
    try:
        args=dict(tenant_id='tenant',project_id='project',client_id='actor',authorization_id='hash')
        with pytest.raises(PlatformOperationError):oauth_grants(db,**(args|{'authorization_id':'different-hash'}))
        with pytest.raises(PlatformOperationError):oauth_grants(db,**(args|{'project_id':'other-project'}))
        if revoked:
            db.execute(changes[revoked])
            with pytest.raises(PlatformOperationError):oauth_grants(db,**args)
        else:assert oauth_grants(db,**args)==frozenset({'media:read'})
    finally:db.close()
