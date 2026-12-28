import json
import logging
import sqlite3
import time

import pytest
from starlette.testclient import TestClient

from deployer.management_config import token_digest
from deployer.management_schema_observer import observe_schema
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_service import TOKEN, Inspector, rpc


def test_sqlite_schema_observation_ignores_rows_and_detects_ddl(tmp_path):
    path = tmp_path / "application.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE private_records (secret TEXT)")
        db.execute("INSERT INTO private_records VALUES ('sensitive-value')")
    first = observe_schema(path)
    assert len(first["schema_sha256"]) == 64 and "sensitive-value" not in repr(first)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO private_records VALUES ('another-value')")
    assert observe_schema(path) == first
    with sqlite3.connect(path) as db:
        db.execute("CREATE INDEX private_index ON private_records(secret)")
    assert observe_schema(path)["schema_sha256"] != first["schema_sha256"]


def test_schema_tool_requires_current_grant_and_redacts_errors(tmp_path, monkeypatch):
    path = tmp_path / "application.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE secret_table (private TEXT)")
    config_path = tmp_path / "management.json"
    data = {"version": 1, "installation_id": "test", "audience": "https://management.example/mcp",
            "database_path": str(path), "clients": [{"id": "client", "token_sha256": token_digest(TOKEN),
            "expires_at": int(time.time()) + 300, "services": ["api"], "schema_inspect": True}],
            "services": [{"id": "api", "unit": "lynewright-api.service", "unit_sha256": "a" * 64}]}
    def save():
        config_path.write_text(json.dumps(data))
        config_path.chmod(0o600)
    save()
    monkeypatch.setitem(__import__("sys").modules, "app", None)
    mcp = create_management_mcp(ManagementIdentity(config_path), Inspector(), logging.Logger("test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        response = rpc(client, "management.sqlite_schema", {"service_id": "api"})
        assert response.json()["result"]["structuredContent"]["object_count"] == 1
        assert "secret_table" not in response.text and str(path) not in response.text
        assert rpc(client, "management.sqlite_schema", {"service_id": "api"}, token="lwm_" + "z" * 43).status_code == 401
        data["clients"][0]["schema_inspect"] = False
        save()
        assert rpc(client, "management.sqlite_schema", {"service_id": "api"}).json()["result"]["isError"]


def test_observer_refuses_missing_database_without_creating_it(tmp_path):
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(OSError):
        observe_schema(path)
    assert not path.exists()


def test_observer_reads_committed_wal_schema_only(tmp_path):
    path = tmp_path / "wal.sqlite3"
    with sqlite3.connect(path) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("CREATE TABLE one (value TEXT)")
        writer.commit()
        before = observe_schema(path)
        writer.execute("BEGIN")
        writer.execute("CREATE TABLE two (value TEXT)")
        assert observe_schema(path) == before
        writer.commit()
        assert observe_schema(path)["schema_sha256"] != before["schema_sha256"]
