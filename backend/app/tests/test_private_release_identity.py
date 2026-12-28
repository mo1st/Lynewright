from contextlib import closing
import hashlib
import json
import sqlite3

from fastapi import FastAPI
from starlette.testclient import TestClient


def _environment(monkeypatch, tmp_path):
    path = tmp_path / "copied.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE private_records (value TEXT)")
    monkeypatch.setenv("LYNEWRIGHT_ENV", "development")
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(path))
    monkeypatch.setenv("LYNEWRIGHT_PACKAGES_DIR", str(tmp_path / "packages"))
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("LYNEWRIGHT_SECRET_KEY", "disposable-private-identity-test-" + "x" * 32)
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "http://127.0.0.1:8001")
    monkeypatch.setenv("LYNEWRIGHT_PLUGINS", "")
    monkeypatch.setenv("LYNEWRIGHT_MCP_PLUGINS", "")
    monkeypatch.setenv("LYNEWRIGHT_PRIVATE_RELEASE_NONCE", "a" * 64)
    return path


def _expected_identity(path):
    info = path.stat()
    raw = json.dumps({"device": info.st_dev, "inode": info.st_ino}, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def test_api_private_challenge_uses_connection_and_is_dormant_in_production(monkeypatch, tmp_path):
    path = _environment(monkeypatch, tmp_path)
    from app.routers.health import router
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/health/private-release").status_code == 404
        response = client.get("/health/private-release", headers={"X-Lynewright-Private-Probe": "a" * 64})
        assert response.status_code == 200
        assert response.json()["database_identity_sha256"] == _expected_identity(path)
        assert str(path) not in response.text
        monkeypatch.setenv("LYNEWRIGHT_ENV", "production")
        assert client.get("/health/private-release", headers={"X-Lynewright-Private-Probe": "a" * 64}).status_code == 404


def test_mcp_private_challenge_uses_registered_store_connection(monkeypatch, tmp_path):
    path = _environment(monkeypatch, tmp_path)
    from app.mcp_server import create_mcp_http_app, create_mcp_server
    from app.services.mcp_oauth import MCPAuthorizationProvider
    from app.services.platform_services import PlatformStore
    mcp, registry = create_mcp_server(store=PlatformStore())
    app = create_mcp_http_app(mcp, oauth_provider=MCPAuthorizationProvider(registry.oauth_service, registry.clients))
    with TestClient(app, base_url="http://127.0.0.1:8001") as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/health/private-release").status_code == 404
        response = client.get("/health/private-release", headers={"X-Lynewright-Private-Probe": "a" * 64})
        assert response.status_code == 200, response.text
        assert response.json()["database_identity_sha256"] == _expected_identity(path)
        assert str(path) not in response.text
