from contextlib import closing
import hashlib
import hmac
import json
import sqlite3

from fastapi import FastAPI
from starlette.testclient import TestClient


def _headers(role, nonce='a' * 64):
    mac = hmac.new(('r' * 40).encode(), (role + ':' + nonce).encode(), hashlib.sha256).hexdigest()
    return {'X-Lynewright-Readiness-Nonce': nonce, 'X-Lynewright-Readiness-Mac': mac}


def test_production_api_and_mcp_challenge_real_connections(monkeypatch, tmp_path):
    path = tmp_path / 'state.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE private_records (value TEXT)')
    (tmp_path / 'packages').mkdir()
    (tmp_path / 'media').mkdir()
    for key, value in {'LYNEWRIGHT_ENV': 'production', 'LYNEWRIGHT_MANAGED_READINESS_KEY': 'r' * 40,
                       'LYNEWRIGHT_DB_PATH': str(path), 'LYNEWRIGHT_SECRET_KEY': 's' * 40,
                       'LYNEWRIGHT_PUBLIC_URL': 'https://example.test', 'LYNEWRIGHT_CORS_ORIGINS': 'https://example.test',
                       'LYNEWRIGHT_PACKAGES_DIR': str(tmp_path / 'packages'), 'LYNEWRIGHT_MANAGED_MEDIA_DIR': str(tmp_path / 'media'),
                       'LYNEWRIGHT_MCP_OAUTH_ENABLED': '1', 'LYNEWRIGHT_MCP_PLUGINS': ''}.items():
        monkeypatch.setenv(key, value)
    from app.routers.health import router
    from app.mcp_server import create_mcp_http_app, create_mcp_server
    from app.services.mcp_oauth import MCPAuthorizationProvider
    from app.services.platform_services import PlatformStore
    api = FastAPI()
    api.include_router(router)
    mcp, registry = create_mcp_server(store=PlatformStore())
    with registry.clients.store.connection() as db:
        db.execute('PRAGMA database_list').fetchall()
    mcp_app = create_mcp_http_app(mcp, oauth_provider=MCPAuthorizationProvider(registry.oauth_service, registry.clients))
    results = []
    for role, app in (('api', api), ('mcp', mcp_app)):
        with TestClient(app, base_url='http://127.0.0.1:8001') as client:
            assert client.get('/health/managed-readiness').status_code == 404
            assert client.get('/health/managed-readiness', headers=_headers('api' if role == 'mcp' else 'mcp')).status_code == 404
            response = client.get('/health/managed-readiness', headers=_headers(role))
            assert response.status_code == 200, (role, response.text)
            value = response.json()
            mac = value.pop('response_mac')
            raw = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
            assert hmac.compare_digest(mac, hmac.new(('r' * 40).encode(), raw, hashlib.sha256).hexdigest())
            assert value['nonce'] == 'a' * 64 and value['role'] == role and str(path) not in response.text
            results.append(value['database_identity_sha256'])
    assert results[0] == results[1]
    from app.services.platform_capabilities import CapabilityActor
    actor = CapabilityActor.platform_manager()
    created = registry.clients.create_client({'name': 'readiness-fixture', 'client_type': 'mcp', 'audience': 'mcp',
                                               'permission_mode': 'custom', 'granted_capabilities': ['system:read']}, actor=actor)
    headers = {'Authorization': 'Bearer ' + created['access_token'], 'Accept': 'application/json, text/event-stream'}
    initialize = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18',
                  'capabilities': {}, 'clientInfo': {'name': 'readiness-test', 'version': '1'}}}
    mcp, fresh_registry = create_mcp_server(store=PlatformStore())
    mcp_app = create_mcp_http_app(mcp, oauth_provider=MCPAuthorizationProvider(fresh_registry.oauth_service, fresh_registry.clients))
    with TestClient(mcp_app, base_url='http://127.0.0.1:8001') as client:
        response = client.post('/mcp', json=initialize, headers=headers)
        assert response.status_code == 200 and '2025-06-18' in response.text and 'Lynewright' in response.text
        session = response.headers['mcp-session-id']
        session_headers = {**headers, 'MCP-Session-Id': session}
        notification = {'jsonrpc': '2.0', 'method': 'notifications/initialized', 'params': {}}
        assert client.post('/mcp', json=notification, headers=session_headers).status_code in {202, 204}
        ping = client.post('/mcp', json={'jsonrpc': '2.0', 'id': 2, 'method': 'ping', 'params': {}}, headers=session_headers)
        assert ping.status_code == 200 and '"result":{}' in ping.text.replace(' ', '')
        registry.clients.delete_client(created['id'], actor=actor)
        assert client.post('/mcp', json=initialize, headers=headers).status_code == 401
    monkeypatch.setenv('LYNEWRIGHT_ENV', 'development')
    with TestClient(api) as client:
        assert client.get('/health/managed-readiness', headers=_headers('api')).status_code == 404
    monkeypatch.setenv('LYNEWRIGHT_ENV', 'production')
    monkeypatch.delenv('LYNEWRIGHT_MANAGED_READINESS_KEY')
    with TestClient(api) as client:
        assert client.get('/health/managed-readiness', headers=_headers('api')).status_code == 404
