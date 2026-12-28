import io
from contextlib import closing
import json
import sys
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.testclient import TestClient
import pytest

from deployer.managed_readiness_provision import _AUTH, _ISSUE


@pytest.mark.parametrize('authority', ['admin', 'disabled', 'editor'])
def test_fixed_provision_script_uses_real_admin_oauth_and_expiring_scope(monkeypatch, tmp_path, capsys, authority):
    for key, value in {'LYNEWRIGHT_ENV': 'production', 'LYNEWRIGHT_DB_PATH': str(tmp_path / 'db.sqlite3'),
                       'LYNEWRIGHT_SECRET_KEY': 's' * 40, 'LYNEWRIGHT_PUBLIC_URL': 'https://example.test',
                       'LYNEWRIGHT_CORS_ORIGINS': 'https://example.test', 'LYNEWRIGHT_MCP_OAUTH_ENABLED': '1',
                       'LYNEWRIGHT_MCP_PLUGINS': ''}.items():
        monkeypatch.setenv(key, value)
    from app.database import create_user, get_connection, init_db
    from app.routers import auth, mcp_oauth
    from app.mcp_server import create_mcp_http_app, create_mcp_server
    from app.services.mcp_oauth import MCPAuthorizationProvider
    from app.services.platform_services import PlatformStore
    init_db()
    password = 'Test-Only-Readiness-Password-87654321'
    user = create_user('admin@example.test', password, role='editor' if authority == 'editor' else 'admin')
    if authority == 'disabled':
        with closing(get_connection()) as db, db:
            db.execute('UPDATE users SET is_active=0 WHERE id=?', (user['id'],))
    api = FastAPI()
    api.include_router(auth.router)
    api.include_router(mcp_oauth.router)
    mcp, registry = create_mcp_server(store=PlatformStore())
    mcp_app = create_mcp_http_app(mcp, oauth_provider=MCPAuthorizationProvider(registry.oauth_service, registry.clients))

    class Wrapped:
        def __init__(self, response):
            self.status, self.headers, self.body = response.status_code, response.headers, response.content
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def read(self, size): return self.body[:size]

    with TestClient(api, base_url='http://127.0.0.1:8000') as api_client, TestClient(mcp_app, base_url='http://127.0.0.1:8001') as mcp_client:
        class Opener:
            def open(self, request, timeout):
                target = urlsplit(request.full_url)
                client = api_client if target.hostname == '127.0.0.1' else mcp_client
                path = target.path + ('?' + target.query if target.query else '')
                response = client.request(request.get_method(), path, headers=dict(request.header_items()),
                                          content=request.data, follow_redirects=False)
                return Wrapped(response)
        import urllib.request
        monkeypatch.setattr(urllib.request, 'build_opener', lambda *_args: Opener())
        payload = {'email': 'admin@example.test', 'password': password, 'admin_id': user['id'],
                   'mcp_ip': '10.88.0.3', 'origin': 'https://example.test', 'operation': 'a' * 32}
        monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
        if authority != 'admin':
            with pytest.raises((KeyError, ValueError)):
                exec(_AUTH, {})
            monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
            with pytest.raises((KeyError, ValueError)):
                exec(_ISSUE, {})
            with registry.clients.store.connection() as db:
                assert db.execute('SELECT count(*) FROM mcp_oauth_grants').fetchone()[0] == 0
            return
        exec(_AUTH, {})
        assert json.loads(capsys.readouterr().out) == {'admin_id': user['id']}
        monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(payload)))
        exec(_ISSUE, {})
        result = json.loads(capsys.readouterr().out)
        token = result['access_token']
        assert token.startswith('lwo_') and 1 <= result['expires_in'] <= 3600
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}
        init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18',
                'capabilities': {}, 'clientInfo': {'name': 'private-readiness', 'version': '1'}}}
        response = mcp_client.post('/mcp', json=init, headers=headers)
        assert response.status_code == 200 and 'Lynewright' in response.text
        with registry.clients.store.connection() as db:
            grant = db.execute('SELECT grant_id,approved_scopes_json FROM mcp_oauth_grants').fetchone()
            assert json.loads(grant['approved_scopes_json']) == ['system:read']
        registry.oauth_service.revoke_connection(grant['grant_id'], int(user['id']))
        assert mcp_client.post('/mcp', json=init, headers=headers).status_code == 401
