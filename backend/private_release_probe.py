"""Fixed first-party probe for an offline disposable full-state container.

Never run the probe against a live filesystem. The management launcher must
first verify its isolated container and feed only an approved snapshot copy.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.request


ROOT = Path(__file__).resolve().parent
MAX_INPUT = 32 * 1024 * 1024
MAX_DATA = 16 * 1024 * 1024
MAX_ENTRIES = 2052
_HEX = re.compile(r"[a-f0-9]{64}")


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def image_identity(root: Path, version: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", version):
        raise ValueError("Invalid release version")
    identity = {"protocol": "lynewright.core-image.v1", "version": version}
    for key, name in (("api_module_sha256", "app/main.py"), ("mcp_module_sha256", "app/mcp_server.py"),
                      ("probe_sha256", "private_release_probe.py")):
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("Unsupported image layout")
        identity[key] = _digest(path.read_bytes())
    return identity


def verify_image_identity(root: Path, version: str) -> dict:
    path = root / "private-release-identity.json"
    if path.is_symlink() or path.stat().st_size > 4096:
        raise ValueError("Invalid image identity")
    value = json.loads(path.read_bytes())
    if value != image_identity(root, version):
        raise ValueError("Image identity changed")
    return value


def _state_path(text: str, root: Path) -> Path:
    if not isinstance(text, str) or any(ord(c) < 32 for c in text) or "\\" in text:
        raise ValueError("Invalid state path")
    logical = PurePosixPath(text)
    if (not logical.is_absolute() or logical.as_posix() != text or ".." in logical.parts
            or len(logical.parts) < 2 or len(logical.parts) > 27 or logical.parts[1] not in {"data", "packages"}):
        raise ValueError("State path outside private roots")
    return root.joinpath(*logical.parts[1:])


def restore_state(packet: dict, root: Path) -> dict[str, str]:
    if (not isinstance(packet, dict) or set(packet) != {"protocol", "snapshot_manifest_sha256", "paths", "directories", "files"}
            or packet["protocol"] != "lynewright.full-state-input.v1"
            or not isinstance(packet["snapshot_manifest_sha256"], str) or not _HEX.fullmatch(packet["snapshot_manifest_sha256"])
            or not isinstance(packet["directories"], list) or not isinstance(packet["files"], list)
            or len(packet["directories"]) + len(packet["files"]) > MAX_ENTRIES
            or not isinstance(packet["paths"], dict) or set(packet["paths"]) != {"database", "media", "packages"}):
        raise ValueError("Invalid full-state input")
    paths = {name: _state_path(value, root) for name, value in packet["paths"].items()}
    declared = set()
    directories = []
    for name in packet["directories"]:
        target = _state_path(name, root)
        if name in declared:
            raise ValueError("Duplicate state path")
        declared.add(name)
        directories.append(target)
    for directory in sorted(directories, key=lambda p: (len(p.parts), str(p))):
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("Unsafe state directory")
    total = 0
    for entry in packet["files"]:
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256", "base64"}:
            raise ValueError("Invalid state file")
        target = _state_path(entry["path"], root)
        if entry["path"] in declared or not isinstance(entry["sha256"], str) or not _HEX.fullmatch(entry["sha256"]):
            raise ValueError("Invalid or duplicate state file")
        declared.add(entry["path"])
        body = base64.b64decode(entry["base64"], validate=True)
        total += len(body)
        if total > MAX_DATA or _digest(body) != entry["sha256"]:
            raise ValueError("State file digest or size mismatch")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
    if (not paths["database"].is_file() or not paths["media"].is_dir() or not paths["packages"].is_dir()
            or paths["media"] == paths["packages"]):
        raise ValueError("Missing required state stores")
    with paths["database"].open("rb") as stream:
        header = stream.read(100)
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise ValueError("State database is not self-contained")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(paths["database"]) + suffix).exists():
            raise ValueError("State database has unexpected sidecars")
    return dict(packet["paths"])


def schema_digest(path: str) -> str:
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        rows = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name,tbl_name").fetchmany(10001)
        if len(rows) > 10000:
            raise ValueError("Schema limit")
        value = {"objects": rows, "application_id": db.execute("PRAGMA application_id").fetchone()[0],
                 "user_version": db.execute("PRAGMA user_version").fetchone()[0]}
        raw = _canonical(value)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("Schema limit")
        return _digest(raw)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        raise ValueError("Probe redirect refused")


def health_check(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(url, timeout=1) as response:
        body = response.read(1025)
        return response.status == 200 and len(body) <= 1024 and json.loads(body) == {"status": "ok"}


def database_check(url: str, nonce: str, database: str) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, headers={"X-Lynewright-Private-Probe": nonce})
    with opener.open(request, timeout=2) as response:
        body = response.read(2049)
        if response.status != 200 or len(body) > 2048:
            raise ValueError("Private database identity unavailable")
        value = json.loads(body)
    path = Path(database).resolve()
    info = path.stat()
    expected = {"protocol": "lynewright.private-database.v1", "nonce_sha256": _digest(nonce.encode()),
        "database_identity_sha256": _digest(_canonical({"device": info.st_dev, "inode": info.st_ino})),
        "database_location_sha256": _digest(str(path).encode())}
    if value != expected:
        raise ValueError("Private service did not open restored database")
    return value["database_identity_sha256"]


async def check_mcp(client) -> dict:
    value = await client.initialize()
    if (not isinstance(value, dict) or value.get("protocolVersion") != "2025-06-18"
            or not isinstance(value.get("serverInfo"), dict) or value["serverInfo"].get("name") != "Lynewright"):
        raise ValueError("Unexpected MCP identity or protocol")
    if await client.ping() != {}:
        raise ValueError("Unexpected MCP ping")
    return {"mcp_initialized": True, "mcp_protocol": value["protocolVersion"], "mcp_server_name": value["serverInfo"]["name"]}


def exercise_services(root: Path, paths: dict[str, str]) -> dict:
    sys.path.insert(0, str(root))
    nonce = secrets.token_hex(32)
    # All changes, including disposable authentication, affect the tmpfs copy only.
    os.environ.update({"LYNEWRIGHT_ENV": "development", "LYNEWRIGHT_SECRET_KEY": secrets.token_urlsafe(48),
        "LYNEWRIGHT_DB_PATH": paths["database"], "LYNEWRIGHT_MANAGED_MEDIA_DIR": paths["media"],
        "LYNEWRIGHT_PACKAGES_DIR": paths["packages"], "LYNEWRIGHT_MCP_OAUTH_ENABLED": "0",
        "LYNEWRIGHT_PUBLIC_URL": "http://127.0.0.1:8001", "LYNEWRIGHT_RUNTIME_EXECUTION_PLANE": "api",
        "LYNEWRIGHT_RUNTIME_WORKER_ENABLED": "0", "LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS": "1",
        "LYNEWRIGHT_TELEGRAM_ENABLED": "0", "LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED": "0", "LYNEWRIGHT_DEMO": "0",
        "LYNEWRIGHT_PRIVATE_RELEASE_NONCE": nonce})
    before = schema_digest(paths["database"])
    children = []
    try:
        for module, port in (("app.main:app", "8000"), ("app.mcp_server:app", "8001")):
            children.append(subprocess.Popen([sys.executable, "-I", "-m", "uvicorn", "--app-dir", str(root),
                module, "--host", "127.0.0.1", "--port", port], cwd=root,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        deadline = time.monotonic() + 40
        while True:
            if any(child.poll() is not None for child in children) or time.monotonic() > deadline:
                raise ValueError("Private services not ready")
            try:
                if health_check("http://127.0.0.1:8000/health") and health_check("http://127.0.0.1:8001/health"):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        import httpx
        from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService
        from app.services.mcp_client import MCPClient

        class LocalProbeClient(MCPClient):
            async def _pinned_transport(self):
                # Literal loopback only, in the verified network=none container.
                return httpx.AsyncHTTPTransport(retries=0)

        actor = CapabilityActor.platform_manager()
        clients = ClientAuthorizationService()
        created = clients.create_client({"name": "private-validation-" + secrets.token_hex(16), "client_type": "mcp",
            "audience": "mcp", "permission_mode": "custom", "granted_capabilities": ["system:read"]}, actor=actor)
        try:
            result = asyncio.run(check_mcp(LocalProbeClient("http://127.0.0.1:8001/mcp", created["access_token"], timeout=3)))
        finally:
            clients.delete_client(created["id"], actor=actor)
        api_database = database_check("http://127.0.0.1:8000/health/private-release", nonce, paths["database"])
        mcp_database = database_check("http://127.0.0.1:8001/health/private-release", nonce, paths["database"])
        after = schema_digest(paths["database"])
        if before != after:
            raise ValueError("Private startup changes schema")
        if any(child.poll() is not None for child in children):
            raise ValueError("Private service readiness lost")
        return {"api_ready": True, **result, "schema_unchanged": True,
                "schema_before_sha256": before, "schema_after_sha256": after, "database_identity_verified": True,
                "api_database_identity_sha256": api_database, "mcp_database_identity_sha256": mcp_database}
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)


def main() -> None:
    if sys.argv[1:] == ["--write-identity"]:
        value = image_identity(ROOT, os.environ.get("LYNEWRIGHT_RELEASE_VERSION", "development"))
        fd = os.open(ROOT / "private-release-identity.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical(value))
        return
    if len(sys.argv) != 3 or not _HEX.fullmatch(sys.argv[1]):
        raise ValueError("Invalid probe invocation")
    if sys.platform != "linux" or os.geteuid() == 0 or not Path("/run/.containerenv").is_file():
        raise ValueError("Probe requires the verified non-root Podman container")
    identity = verify_image_identity(ROOT, sys.argv[2])
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT or _digest(raw) != sys.argv[1]:
        raise ValueError("Private input changed")
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate input key")
            value[key] = item
        return value
    packet = json.loads(raw, object_pairs_hook=unique)
    paths = restore_state(packet, Path("/"))
    manifest_sha256 = packet["snapshot_manifest_sha256"]
    del raw
    del packet
    with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
        observations = exercise_services(ROOT, paths)
    result = {"protocol": "lynewright.full-state-result.v1", "version": identity["version"],
        **{name: identity[name] for name in ("api_module_sha256", "mcp_module_sha256", "probe_sha256")},
        **observations, "snapshot_payload_sha256": sys.argv[1],
        "snapshot_manifest_sha256": manifest_sha256}
    print(_canonical(result).decode())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit(2) from None
