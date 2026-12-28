from __future__ import annotations

import importlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services.vps_access.audit import AuditLog
from app.services.vps_access.policy import load_policy
from app.services.vps_access.reader_service import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, VpsReaderServer
from app.services.vps_access.spool import write_snapshot


ACTOR = {"client_id": "reader-test", "tenant_id": "tenant-test"}


def _server(tmp_path: Path, *, label: str = "lynewright", spool_time: float | None = None):
    prod = tmp_path / "production"
    fixture = tmp_path / "fixture"
    prod.mkdir()
    fixture.mkdir()
    (prod / "readme.txt").write_text("Lynewright safe\n" + "needle " + "x" * 300 + "\n", encoding="utf-8")
    (prod / "binary.bin").write_bytes(b"\x00binary")
    (prod / ".env").write_text("LW-CANARY-FAKE-SECRET\n", encoding="utf-8")
    (fixture / "canary.txt").write_text("LW-CANARY-PUBLIC\n", encoding="utf-8")
    (fixture / ".env").write_text("LW-CANARY-FAKE-SECRET\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    try:
        (fixture / "link-out").symlink_to(tmp_path / "outside.txt")
        os.link(tmp_path / "outside.txt", fixture / "hard-out")
    except (OSError, NotImplementedError):
        pass
    document = {"projects": {
        "lynewright-production": {"root": str(prod), "environment": "production", "writable": False,
            "log_services": ["api"], "managed_services": [], "test_commands": [], "log_source": "spool"},
        "validation-fixture": {"root": str(fixture), "environment": "test", "writable": False,
            "log_services": [], "managed_services": [], "test_commands": [], "log_source": "spool"},
    }, "deny_globs": [], "deny_paths": []}
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(document), encoding="utf-8")
    policy = load_policy(str(policy_path))
    spool = tmp_path / "spool"
    write_snapshot(spool, "api", {
        "logs": {"withheld": False, "lines": ["ready", "token=do-not-return", "x" * 700]},
        "inspect": {"Name": "/api", "State": {"Status": "running", "Running": True,
            "Health": {"Status": "healthy"}, "StartedAt": "today", "ExitCode": 0},
            "RestartCount": 1, "ImageName": "example/api:1", "Image": "a" * 64,
            "Labels": {"com.docker.compose.project": label, "com.docker.compose.service": "api"}},
        "stats": {"name": "api", "cpu_percent": "1%", "memory_usage": "2MiB", "memory_limit": "8MiB", "pids": 2},
    }, now=spool_time)
    write_snapshot(spool, "host", {"resources": {"cpu_load": [0.1, 0.2, 0.3],
        "memory": {"total_bytes": 1000, "available_bytes": 400},
        "stats": [{"name": "api", "cpu_percent": "1%", "memory_usage": "2MiB", "memory_limit": "8MiB", "pids": 2}]}}, now=spool_time)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    audit = AuditLog(db)
    server = VpsReaderServer(policy, audit, spool_dir=str(spool), allow_peer_uids={os.getuid()} if hasattr(os, "getuid") else {0})
    return server, db, policy, spool


def _request(server: VpsReaderServer, operation: str, args: dict, *, actor: dict | None = None,
             request_id: str = "request-1", peer_pid: int = 1234) -> dict:
    document = {"v": 1, "id": request_id, "op": operation, "actor": actor or ACTOR, "args": args}
    raw = json.dumps(document, separators=(",", ":")).encode()
    return json.loads(server._handle_raw(raw, 1000, peer_pid))


def test_allowlisted_operations_return_environment_and_hide_unlisted_fields(tmp_path: Path) -> None:
    server, _db, policy, _spool = _server(tmp_path)
    projects = _request(server, "projects.list", {})
    assert projects["code"] == "ok"
    assert projects["data"]["projects"] == [
        {"project_id": "lynewright-production", "environment": "production"},
        {"project_id": "validation-fixture", "environment": "test"},
    ]

    listed = _request(server, "files.list", {"project": "lynewright-production"})
    assert all(set(item) == {"name", "type", "size_bytes"} for item in listed["data"]["files"])
    assert "path" not in json.dumps(listed["data"]["files"])
    assert listed["data"]["hidden_count"] == 1
    assert ".env" not in json.dumps(listed["data"]["files"])
    assert listed["environment"] == "production"

    read = _request(server, "files.read", {"project": "lynewright-production", "path": "readme.txt"})
    assert read["data"]["text"].startswith("Lynewright safe")
    assert read["data"]["environment"] == "production"
    binary = _request(server, "files.read", {"project": "lynewright-production", "path": "binary.bin"})
    assert binary["code"] == "binary_withheld" and binary["data"] is None

    search = _request(server, "files.search", {"project": "lynewright-production", "query": "needle"})
    assert search["code"] == "ok"
    assert len(search["data"]["results"][0]["snippet"]) <= 200

    logs = _request(server, "logs.tail", {"project": "lynewright-production", "service": "api", "lines": 500})
    assert logs["code"] == "ok" and len(logs["data"]["lines"]) <= 500
    assert "do-not-return" not in json.dumps(logs)
    assert len(logs["data"]["lines"][-1]) <= 500

    inspect = _request(server, "services.inspect", {"project": "lynewright-production", "service": "api"})
    assert set(inspect["data"]["inspect"]) <= {"Name", "State", "RestartCount", "ImageName", "Image", "Labels"}
    assert "environment" in inspect["data"]
    resources = _request(server, "resources.snapshot", {})
    assert resources["code"] == "ok" and resources["environment"] == "production"
    assert resources["data"]["memory"]["total_bytes"] == 1000
    assert set(policy.projects) == {"lynewright-production", "validation-fixture"}


def test_request_validation_environment_mismatch_and_fail_closed_errors(tmp_path: Path) -> None:
    server, db, _policy, _spool = _server(tmp_path, label="wrong-compose")
    unknown = _request(server, "nope", {})
    assert unknown["code"] == "unknown_operation"
    bad_args = _request(server, "files.list", {"project": "lynewright-production", "exec": "no"})
    assert bad_args["code"] == "invalid_request"
    missing = _request(server, "files.list", {"project": "missing"})
    assert missing["code"] == "unknown_project"
    mismatch = _request(server, "files.list", {"project": "lynewright-production"})
    assert mismatch["code"] == "environment_mismatch"

    server._dispatch = lambda *_args: (_ for _ in ()).throw(RuntimeError("private failure text"))
    failure = _request(server, "projects.list", {})
    assert failure["code"] == "internal_error"
    assert "private failure text" not in json.dumps(failure)
    assert server.audit.verify_chain()
    db.close()


def test_resources_snapshot_requires_a_production_policy_project(tmp_path: Path) -> None:
    server, _db, policy, _spool = _server(tmp_path)
    policy.projects.pop("lynewright-production")
    response = _request(server, "resources.snapshot", {})
    assert response["code"] == "unknown_project"
    assert response["data"] is None


def test_sensitive_names_symlinks_and_hardlinks_are_refused(tmp_path: Path) -> None:
    server, _db, _policy, _spool = _server(tmp_path)
    denied = _request(server, "files.read", {"project": "validation-fixture", "path": ".env"})
    assert denied["code"] == "denied_name"
    canary = _request(server, "files.read", {"project": "validation-fixture", "path": "canary.txt"})
    assert canary["data"]["text"].startswith("LW-CANARY-PUBLIC")
    fixture = tmp_path / "fixture"
    if (fixture / "link-out").is_symlink():
        assert _request(server, "files.read", {"project": "validation-fixture", "path": "link-out"})["code"] == "symlink_escape"
    if (fixture / "hard-out").exists():
        assert _request(server, "files.read", {"project": "validation-fixture", "path": "hard-out"})["code"] == "hardlink_refused"
    assert _request(server, "files.read", {"project": "lynewright-production", "path": "../../etc/passwd"})["code"] == "outside_root"
    assert _request(server, "files.read", {"project": "lynewright-production", "path": "/etc/passwd"})["code"] == "outside_root"


def test_protocol_limits_audit_hashes_and_rate_limit(tmp_path: Path) -> None:
    server, db, _policy, _spool = _server(tmp_path)
    big = b"{" + b"x" * (MAX_REQUEST_BYTES + 1)
    assert json.loads(server._handle_raw(big, 1000, 1234))["code"] == "request_too_large"
    assert json.loads(server._handle_raw(b"{bad", 1000, 1234))["code"] == "invalid_request"
    assert _request(server, "projects.list", {}, request_id="after-invalid")["code"] == "ok"

    for _ in range(29):
        response = _request(server, "files.read", {"project": "validation-fixture", "path": "canary.txt"},
                            request_id=f"audit-{_}")
        assert response["code"] == "ok"
    row = db.execute("SELECT target,detail_json FROM vps_audit WHERE tool='files.read' ORDER BY sequence DESC LIMIT 1").fetchone()
    assert len(row[0]) == 64 and "canary.txt" not in row[1]
    detail = json.loads(row[1])
    assert detail["request_id"].startswith("audit-") and detail["peer_uid"] == 1000
    limited = _request(server, "projects.list", {}, request_id="limited")
    assert limited["code"] == "rate_limited"
    assert server.audit.verify_chain()


def test_peer_credentials_and_unauthorized_connection_sends_no_data(tmp_path: Path) -> None:
    if os.name != "posix" or not hasattr(socket, "SO_PEERCRED"):
        pytest.skip("SO_PEERCRED is Linux-only")
    server, _db, _policy, _spool = _server(tmp_path)
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        pid, uid = os.getpid(), os.getuid()
        assert server.peer_credentials(left) == (uid, pid)
        right.sendall(b"{}\n")
        right.shutdown(socket.SHUT_WR)
        server.serve_connection(left, (uid + 5000, pid))
        left.close()
        # Closing with the request still unread makes Linux send RST instead of EOF; either way no data is sent.
        try:
            assert right.recv(1) == b""
        except ConnectionResetError:
            pass
    finally:
        left.close()
        right.close()


def test_search_limit_allows_only_two_concurrent_calls(tmp_path: Path) -> None:
    server, _db, _policy, _spool = _server(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    count = 0

    def block_search(operation, args, actor):
        nonlocal count
        with lock:
            count += 1
            if count == 2:
                entered.set()
        release.wait(timeout=3)
        return {"results": [], "environment": "production"}, "production"

    server._dispatch = block_search
    responses = []
    threads = [threading.Thread(target=lambda pid=pid: responses.append(_request(
        server, "files.search", {"project": "lynewright-production", "query": "x"},
        actor={"client_id": f"client-{pid}", "tenant_id": "tenant"}, peer_pid=pid))) for pid in (1, 2)]
    for thread in threads:
        thread.start()
    assert entered.wait(timeout=2)
    third = _request(server, "files.search", {"project": "lynewright-production", "query": "x"},
                     actor={"client_id": "client-3", "tenant_id": "tenant"}, peer_pid=3)
    release.set()
    for thread in threads:
        thread.join(timeout=3)
    assert third["code"] == "rate_limited"
    assert len(responses) == 2 and all(response["code"] == "ok" for response in responses)


def test_response_is_truncated_under_one_mebibyte(tmp_path: Path) -> None:
    server, _db, _policy, _spool = _server(tmp_path)
    response = {"v": 1, "id": "x", "ok": True, "code": "ok", "data": {"results": ["x" * 500] * 4000}}
    encoded = server._response_bytes(response)
    assert len(encoded) <= MAX_RESPONSE_BYTES
    assert response["data"]["truncated"] is True


def test_audit_retention_rechains_after_pruning(tmp_path: Path) -> None:
    server, db, _policy, _spool = _server(tmp_path)
    audit = server.audit
    start = time.time()
    audit.now = lambda: start
    audit.record(actor="old", tool="old", project_id="*", target="0" * 64, outcome="ok", detail={})
    recent_time = start + 20 * 86400
    audit.now = lambda: recent_time
    audit.record(actor="recent", tool="recent", project_id="*", target="0" * 64, outcome="ok", detail={})
    retention_time = start + 31 * 86400
    audit.now = lambda: retention_time
    server.clock = lambda: retention_time
    server._prune_audit()
    rows = db.execute("SELECT tool, occurred_at FROM vps_audit ORDER BY sequence").fetchall()
    assert [row[0] for row in rows] == ["recent", "audit.prune_checkpoint"]
    assert rows[0][1] == recent_time  # retained rows keep their original time
    assert audit.verify_chain()
    server._prune_audit()  # nothing old left: no-op
    assert db.execute("SELECT COUNT(*) FROM vps_audit").fetchone()[0] == 2
    assert audit.verify_chain()


def test_audit_retention_caps_row_count(tmp_path: Path) -> None:
    server, db, _policy, _spool = _server(tmp_path)
    audit = server.audit
    for index in range(5):
        audit.record(actor="a", tool=f"t{index}", project_id="*", target="0" * 64, outcome="ok", detail={})
    assert audit.prune(older_than=0.0, keep_rows=2) == 3
    tools = [row[0] for row in db.execute("SELECT tool FROM vps_audit ORDER BY sequence")]
    assert tools == ["t3", "t4", "audit.prune_checkpoint"]
    assert audit.verify_chain()
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("DELETE FROM vps_audit")


def test_listener_argument_is_forbidden_when_systemd_activation_is_set(tmp_path: Path, monkeypatch) -> None:
    policy = _server(tmp_path)[2]
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps({"projects": {}}), encoding="utf-8")
    monkeypatch.setenv("LISTEN_FDS", "0")
    import app.services.vps_access.reader_service as reader_service
    with pytest.raises(SystemExit):
        reader_service.main(["--policy", str(policy_path), "--listen-path", str(tmp_path / "sock"), "--test-mode"])
    assert policy is not None


def test_reader_operations_do_not_call_process_or_pty_apis(tmp_path: Path, monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise AssertionError("process execution is forbidden")

    patched = [(subprocess, name) for name in ("run", "Popen", "call", "check_call", "check_output") if hasattr(subprocess, name)]
    patched += [(os, name) for name in ("system", "popen", "execv", "execve", "execl", "execlp", "execle", "execvp", "execvpe") if hasattr(os, name)]
    for module, name in patched:
        monkeypatch.setattr(module, name, fail)
    try:
        import pty
        monkeypatch.setattr(pty, "spawn", fail)
    except ImportError:
        pass

    import app.services.vps_access.reader_service as reader_service
    reader_service = importlib.reload(reader_service)
    server, _db, _policy, _spool = _server(tmp_path)
    operations = [
        ("projects.list", {}),
        ("files.list", {"project": "lynewright-production"}),
        ("files.read", {"project": "validation-fixture", "path": "canary.txt"}),
        ("files.search", {"project": "lynewright-production", "query": "needle"}),
        ("logs.tail", {"project": "lynewright-production", "service": "api"}),
        ("services.inspect", {"project": "lynewright-production", "service": "api"}),
        ("resources.snapshot", {}),
    ]
    for operation, args in operations:
        assert _request(server, operation, args)["code"] == "ok"


def test_socket_stale_spool_response_includes_top_level_freshness(tmp_path: Path) -> None:
    now = time.time()
    old = now - 1000
    server, _db, _policy, spool = _server(tmp_path, spool_time=old)
    old_iso = datetime.fromtimestamp(old, timezone.utc).isoformat().replace("+00:00", "Z")
    start_iso = datetime.fromtimestamp(old - 10, timezone.utc).isoformat().replace("+00:00", "Z")
    write_snapshot(spool, "_collector", {
        "run_started_at": start_iso, "run_finished_at": old_iso, "result": "ok",
        "pid_hash": "must-not-escape",
    }, now=old)

    request = {
        "v": 1, "id": "stale-freshness", "op": "resources.snapshot",
        "actor": ACTOR, "args": {},
    }
    server_side, client_side = socket.socketpair()
    thread = threading.Thread(
        target=server.serve_connection,
        args=(server_side, (next(iter(server.allow_peer_uids)), 5678)),
        daemon=True,
    )
    thread.start()
    client_side.sendall((json.dumps(request, separators=(",", ":")) + "\n").encode())
    with client_side.makefile("rb") as stream:
        response = json.loads(stream.readline())
    thread.join(timeout=5)
    server_side.close()
    client_side.close()

    assert response["v"] == 1
    assert response["code"] == "spool_stale"
    assert response["data"] is None
    assert response["freshness"]["snapshot_age_seconds"] >= 1000
    assert response["freshness"]["collector_state"] == "failing"
    assert "pid_hash" not in json.dumps(response)
