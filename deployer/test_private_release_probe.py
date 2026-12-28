"""Unit checks for the image probe; these do not run core services or containers."""
import asyncio
import base64
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import types
from contextlib import closing

import pytest


_FILE = Path(__file__).resolve().parents[1] / "backend" / "private_release_probe.py"
_SPEC = importlib.util.spec_from_file_location("private_release_probe_test", _FILE)
probe = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(probe)


@pytest.fixture
def state(tmp_path):
    source = tmp_path / "original.sqlite3"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE records (value TEXT)")
        db.execute("INSERT INTO records VALUES ('private source')")
    files = []
    for name, body in (("/data/lynewright.sqlite3", source.read_bytes()),
                       ("/data/media/sample.txt", b"private media"),
                       ("/packages/packages/package.txt", b"private package")):
        files.append({"path": name, "sha256": probe._digest(body), "base64": base64.b64encode(body).decode()})
    packet = {"protocol": "lynewright.full-state-input.v1", "snapshot_manifest_sha256": "a" * 64,
        "paths": {"database": "/data/lynewright.sqlite3", "media": "/data/media", "packages": "/packages/packages"},
        "directories": ["/data", "/packages", "/data/media", "/packages/packages"], "files": files}
    destination = tmp_path / "disposable-root"
    destination.mkdir()
    return source, packet, destination


def test_complete_state_is_restored_only_to_private_copy(state):
    source, packet, root = state
    original = source.read_bytes()
    paths = probe.restore_state(packet, root)
    assert paths == packet["paths"]
    assert (root / "data/media/sample.txt").read_bytes() == b"private media"
    assert (root / "packages/packages/package.txt").read_bytes() == b"private package"
    with sqlite3.connect(root / "data/lynewright.sqlite3") as db:
        assert db.execute("SELECT value FROM records").fetchone()[0] == "private source"
        db.execute("UPDATE records SET value='candidate-only'")
    assert source.read_bytes() == original


@pytest.mark.parametrize("path", ["/etc/private", "/data/../etc/private", "/data//alias", "relative", "/data/a\\b", "/data/\nsecret"])
def test_state_path_escape_and_ambiguity_are_refused(state, path):
    _, packet, root = state
    packet["files"][1]["path"] = path
    with pytest.raises(ValueError):
        probe.restore_state(packet, root)


@pytest.mark.parametrize("fault", ["digest", "duplicate", "oversize", "wal"])
def test_invalid_state_or_unbound_database_is_refused(state, monkeypatch, fault):
    _, packet, root = state
    if fault == "digest":
        packet["files"][1]["sha256"] = "0" * 64
    elif fault == "duplicate":
        packet["files"].append(dict(packet["files"][1]))
    elif fault == "oversize":
        monkeypatch.setattr(probe, "MAX_DATA", 1)
    else:
        body = bytearray(base64.b64decode(packet["files"][0]["base64"]))
        body[18:20] = b"\x02\x02"
        packet["files"][0].update(sha256=probe._digest(body), base64=base64.b64encode(body).decode())
    with pytest.raises(ValueError):
        probe.restore_state(packet, root)


def test_image_identity_binds_version_modules_and_probe(tmp_path):
    (tmp_path / "app").mkdir()
    for name in ("app/main.py", "app/mcp_server.py", "private_release_probe.py"):
        (tmp_path / name).write_text("# reviewed fixture bytes\n")
    value = probe.image_identity(tmp_path, "v2")
    (tmp_path / "private-release-identity.json").write_bytes(probe._canonical(value))
    assert probe.verify_image_identity(tmp_path, "v2") == value
    with pytest.raises(ValueError, match="changed"):
        probe.verify_image_identity(tmp_path, "v3")
    (tmp_path / "app/main.py").write_text("# changed module\n")
    with pytest.raises(ValueError, match="changed"):
        probe.verify_image_identity(tmp_path, "v2")


def test_probe_entrypoint_refuses_non_container_platform_before_io(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["probe", "a" * 64, "v2"])
    with pytest.raises(ValueError, match="Podman container"):
        probe.main()


_IDENTITY_SPEC = importlib.util.spec_from_file_location("private_identity_test", _FILE.parent / "app/private_release_identity.py")
private_identity = importlib.util.module_from_spec(_IDENTITY_SPEC)
_IDENTITY_SPEC.loader.exec_module(private_identity)


@pytest.mark.parametrize("environment,provided", [("production", "a" * 64), ("development", "b" * 64), ("development", "non-ascii-\u00ff")])
def test_private_database_route_denies_before_connection(monkeypatch, environment, provided):
    monkeypatch.setenv("LYNEWRIGHT_ENV", environment)
    monkeypatch.setenv("LYNEWRIGHT_PRIVATE_RELEASE_NONCE", "a" * 64)
    request = types.SimpleNamespace(headers={"x-lynewright-private-probe": provided})
    def forbidden():
        pytest.fail("unauthorized identity request opened a database")
    response = private_identity.private_database_identity(request, forbidden)
    assert response.status_code == 404


def test_private_database_challenge_binds_actual_connection_without_exposing_data(state, monkeypatch):
    source, _, _ = state
    nonce = "a" * 64
    monkeypatch.setenv("LYNEWRIGHT_ENV", "development")
    monkeypatch.setenv("LYNEWRIGHT_PRIVATE_RELEASE_NONCE", nonce)
    request = types.SimpleNamespace(headers={"x-lynewright-private-probe": nonce})
    response = private_identity.private_database_identity(request, lambda: closing(sqlite3.connect(source)))
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert str(source).encode() not in response.body and b"private source" not in response.body
    class Reply:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self, limit):
            assert limit == 2049
            return response.body
    class Opener:
        def open(self, value, timeout):
            assert value.full_url == "http://127.0.0.1:8000/health/private-release" and timeout == 2
            return Reply()
    monkeypatch.setattr(probe.urllib.request, "build_opener", lambda *args: Opener())
    digest = probe.database_check("http://127.0.0.1:8000/health/private-release", nonce, str(source))
    assert len(digest) == 64
    other = source.parent / "other.sqlite3"
    with sqlite3.connect(other) as db:
        db.execute("CREATE TABLE other (value TEXT)")
    response = private_identity.private_database_identity(request, lambda: closing(sqlite3.connect(other)))
    with pytest.raises(ValueError, match="did not open restored"):
        probe.database_check("http://127.0.0.1:8000/health/private-release", nonce, str(source))


def test_private_database_identity_redacts_errors(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_ENV", "development")
    monkeypatch.setenv("LYNEWRIGHT_PRIVATE_RELEASE_NONCE", "a" * 64)
    request = types.SimpleNamespace(headers={"x-lynewright-private-probe": "a" * 64})
    def failed():
        raise RuntimeError("private credential and host path")
    response = private_identity.private_database_identity(request, failed)
    assert response.status_code == 503 and b"private credential" not in response.body


@pytest.mark.parametrize("fault", [None, "protocol", "server", "ping"])
def test_mcp_readiness_requires_protocol_identity_and_ping(fault):
    class Client:
        async def initialize(self):
            return {"protocolVersion": "wrong" if fault == "protocol" else "2025-06-18",
                    "serverInfo": {"name": "other" if fault == "server" else "Lynewright"}}
        async def ping(self):
            return {"unexpected": True} if fault == "ping" else {}
    if fault is None:
        assert asyncio.run(probe.check_mcp(Client()))["mcp_initialized"] is True
    else:
        with pytest.raises(ValueError):
            asyncio.run(probe.check_mcp(Client()))


@pytest.mark.parametrize("fault", [None, "schema", "api-exits"])
def test_fixed_dual_process_probe_uses_disposable_auth_and_cleans_children(state, monkeypatch, fault):
    source, _, root = state
    monkeypatch.setattr(probe.os, "environ", dict(probe.os.environ))
    monkeypatch.setattr(sys, "path", sys.path[:])
    paths = {"database": str(source), "media": str(root / "media"), "packages": str(root / "packages")}
    commands, children, clients = [], [], []
    class Child:
        def __init__(self):
            self.stopped = False
        def poll(self):
            return 0 if self.stopped else None
        def terminate(self):
            self.stopped = True
        def wait(self, timeout):
            assert timeout == 3
            return 0
    def popen(argv, **kwargs):
        commands.append((argv, kwargs))
        child = Child()
        children.append(child)
        return child
    monkeypatch.setattr(probe.subprocess, "Popen", popen)
    monkeypatch.setattr(probe, "health_check", lambda _: True)
    monkeypatch.setattr(probe, "database_check", lambda *args: "d" * 64)
    for name in ("app", "app.services"):
        module = types.ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    capabilities = types.ModuleType("app.services.platform_capabilities")
    class Actor:
        @staticmethod
        def platform_manager():
            return "private-only-manager"
    class Clients:
        def create_client(self, value, *, actor):
            assert actor == "private-only-manager"
            assert value["granted_capabilities"] == ["system:read"]
            assert value["audience"] == "mcp"
            clients.append("created")
            return {"id": "disposable-client", "access_token": "never-return-this-token"}
        def delete_client(self, client_id, *, actor):
            assert client_id == "disposable-client"
            clients.append("deleted")
    capabilities.CapabilityActor, capabilities.ClientAuthorizationService = Actor, Clients
    monkeypatch.setitem(sys.modules, capabilities.__name__, capabilities)
    mcp_module = types.ModuleType("app.services.mcp_client")
    class MCPClient:
        def __init__(self, url, token, timeout):
            assert url == "http://127.0.0.1:8001/mcp" and token == "never-return-this-token" and timeout == 3
        async def initialize(self):
            return {"protocolVersion": "2025-06-18", "serverInfo": {"name": "Lynewright"}}
        async def ping(self):
            if fault == "schema":
                with sqlite3.connect(source) as db:
                    db.execute("CREATE TABLE unexpected_migration (value TEXT)")
            if fault == "api-exits":
                children[0].stopped = True
            return {}
    mcp_module.MCPClient = MCPClient
    monkeypatch.setitem(sys.modules, mcp_module.__name__, mcp_module)
    if fault is not None:
        with pytest.raises(ValueError, match="changes schema" if fault == "schema" else "readiness lost"):
            probe.exercise_services(root, paths)
    else:
        outcome = probe.exercise_services(root, paths)
        assert outcome["schema_unchanged"] is True and "never-return-this-token" not in repr(outcome)
    assert clients == ["created", "deleted"] and all(child.stopped for child in children)
    assert [argv[-5:] for argv, _ in commands] == [
        ["app.main:app", "--host", "127.0.0.1", "--port", "8000"],
        ["app.mcp_server:app", "--host", "127.0.0.1", "--port", "8001"]]
    assert probe.os.environ["LYNEWRIGHT_DB_PATH"] == str(source)
    assert probe.os.environ["LYNEWRIGHT_RUNTIME_WORKER_ENABLED"] == "0"
