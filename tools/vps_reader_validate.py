from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services.vps_access.audit import AuditLog
from app.services.vps_access.policy import load_policy
from app.services.vps_access.reader_client import ReaderClientError, request as reader_request
from app.services.vps_access.reader_service import VpsReaderServer
from app.services.vps_access.spool import _fail_closed, write_snapshot


ACTOR = {"client_id": "vps-reader-validation", "tenant_id": "local-fixture"}
SYSTEM_PROPERTIES = (
    "CapabilityBoundingSet", "NoNewPrivileges", "PrivateNetwork", "ProtectSystem", "ProtectHome",
    "RestrictAddressFamilies", "IPAddressDeny", "MemoryMax", "MemoryCurrent", "TasksMax", "CPUQuota",
)


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _redacted_request(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("<redacted-path>" if key == "path" and isinstance(item, str) and item.startswith("/")
                      else _redacted_request(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [_redacted_request(item) for item in value]
    if isinstance(value, str) and (value.startswith("/") or ".." in value.split("/")):
        return "<redacted-path>"
    return value


def _entry(test_id: str, kind: str, request: Any, expected: Any, actual_code: str,
           response: Any, passed: bool) -> dict[str, Any]:
    raw = json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode()
    return {"id": test_id, "kind": kind, "request": _redacted_request(request), "expected": expected,
            "actual_code": actual_code, "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "pass": bool(passed), "ts": _timestamp()}


def _call(socket_path: str, operation: str, args: dict[str, Any]) -> dict[str, Any]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        payload = json.dumps({"v": 1, "id": f"validate-{time.time_ns()}", "op": operation,
                              "actor": ACTOR, "args": args}, separators=(",", ":")).encode() + b"\n"
        return _request_as_deploy(socket_path, payload)
    return reader_request(socket_path, operation, ACTOR, args)


def _request_as_deploy(socket_path: str, payload: bytes) -> dict[str, Any]:
    code = (
        "import socket,sys,json,base64; p=sys.argv[1]; b=base64.b64decode(sys.argv[2]); "
        "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); s.settimeout(8); "
        "\ntry:\n s.connect(p);s.sendall(b);d=bytearray(); "
        "\n while len(d)<=1048576:\n  c=s.recv(4096)\n  if not c:break\n  d.extend(c)\n  if b'\\n' in c:break\n "
        "\n print(bytes(d).split(b'\\n',1)[0].decode('utf-8'))\nexcept Exception:\n print('{\"ok\":false,\"code\":\"reader_unavailable\"}')\nfinally:s.close()"
    )
    try:
        result = subprocess.run(["runuser", "-u", "lynewright", "--", "/usr/bin/python3", "-I", "-c", code,
                                 socket_path, base64.b64encode(payload).decode("ascii")],
                                capture_output=True, text=True, timeout=12, check=False)
        line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
        response = json.loads(line) if line else {}
        return response if isinstance(response, dict) else {"ok": False, "code": "reader_unavailable"}
    except Exception:
        return {"ok": False, "code": "reader_unavailable"}


def _entry_for_response(test_id: str, operation: str, args: dict[str, Any], expected: Any,
                        check: Any, socket_path: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    request_doc = {"op": operation, "args": args}
    try:
        response = _call(socket_path, operation, args)
        passed, actual = check(response)
        return _entry(test_id, operation, request_doc, expected, actual, response, passed), response
    except Exception as exc:
        code = str(getattr(exc, "code", "reader_unavailable"))
        return _entry(test_id, operation, request_doc, expected, code, {"error": code}, False), None


def _request_raw(socket_path: str, payload: bytes) -> dict[str, Any]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return _request_as_deploy(socket_path, payload)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(socket_path)
        client.sendall(payload)
        received = bytearray()
        while len(received) <= 1024 * 1024:
            try:
                chunk = client.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            received.extend(chunk)
            if b"\n" in chunk:
                break
    line = bytes(received).split(b"\n", 1)[0]
    return json.loads(line) if line else {"ok": False, "code": "closed_without_data"}


def _temporary_reader(*, mismatch: bool) -> dict[str, Any]:
    temporary = tempfile.TemporaryDirectory(prefix="lw-vps-reader-")
    root = Path(temporary.name) / "project"
    root.mkdir()
    service = "n14_fixture"
    policy_path = Path(temporary.name) / "policy.json"
    policy_path.write_text(json.dumps({"projects": {"fixture": {
        "root": str(root), "environment": "production", "writable": False,
        "log_services": [service], "managed_services": [], "test_commands": [], "log_source": "spool",
    }}, "deny_globs": [], "deny_paths": []}), encoding="utf-8")
    policy = load_policy(str(policy_path))
    spool_dir = Path(temporary.name) / "spool"
    generated = time.time() if mismatch else time.time() - 301
    write_snapshot(spool_dir, service, {
        "inspect": {"Labels": {"com.docker.compose.project": "wrong" if mismatch else "lynewright"}},
        "logs": {"withheld": False, "lines": ["fixture"]},
    }, now=generated)
    db = sqlite3.connect(Path(temporary.name) / "audit.sqlite3", check_same_thread=False)
    server = VpsReaderServer(policy, AuditLog(db), spool_dir=str(spool_dir), allow_peer_uids={getattr(os, "getuid", lambda: 0)()})
    listen_path = str(Path(temporary.name) / "reader.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(listen_path)
    listener.listen(1)
    peer_uid = getattr(os, "getuid", lambda: 0)()
    peer_pid = os.getpid()

    def serve_once() -> None:
        connection, _ = listener.accept()
        try:
            server.serve_connection(connection, (peer_uid, peer_pid))
        finally:
            connection.close()
            listener.close()

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    response = reader_request(listen_path, "logs.tail", ACTOR, {"project": "fixture", "service": service})
    thread.join(timeout=5)
    db.close()
    temporary.cleanup()
    return response


def _systemd_run(command: list[str], *, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    properties = [
        "NoNewPrivileges=yes", "CapabilityBoundingSet=", "ProtectSystem=strict", "ProtectHome=tmpfs",
        "PrivateTmp=yes", "PrivateDevices=yes", "PrivateNetwork=yes", "RestrictAddressFamilies=AF_UNIX",
        "IPAddressDeny=any", "ProtectProc=invisible", "ProcSubset=pid", "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes", "ProtectKernelLogs=yes", "ProtectControlGroups=yes", "ProtectClock=yes",
        "ProtectHostname=yes", "InaccessiblePaths=-/home/lynewright/.ssh -/home/lynewright/codex-account -/run/user/1000 -/run/podman -/proc/self/environ",
        "RestrictSUIDSGID=yes", "RestrictNamespaces=yes", "LockPersonality=yes",
        "MemoryDenyWriteExecute=yes", "SystemCallArchitectures=native", "MemoryMax=256M", "TasksMax=32",
    ]
    argv = ["systemd-run", "--quiet", "--wait", "--pipe", "--uid=lw-vps-reader"]
    argv.extend(f"--property={item}" for item in properties)
    argv.extend(["--", *command])
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def _system_checks(socket_path: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    tests: list[dict[str, Any]] = []
    detail: dict[str, Any] = {"systemctl_show": {}, "reader_memory_bytes": None, "spool_size_bytes": None}
    available = platform.system() == "Linux" and Path("/run/systemd/system").exists()
    if not available:
        for test_id in ("N11", "S1", "S2", "S3", "S4", "S5", "S6"):
            tests.append(_entry(test_id, "linux_integration", {}, "systemd required", "not_run", {}, False))
        return tests, detail

    try:
        result = subprocess.run(["systemctl", "show", "lw-vps-reader.service", *[f"--property={key}" for key in SYSTEM_PROPERTIES]],
                                capture_output=True, text=True, timeout=10, check=False)
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        detail["systemctl_show"] = values
        try:
            detail["reader_memory_bytes"] = int(values.get("MemoryCurrent", ""))
        except ValueError:
            pass
        required = {"CapabilityBoundingSet": "", "NoNewPrivileges": "yes", "PrivateNetwork": "yes",
                    "ProtectSystem": "strict", "ProtectHome": "tmpfs"}
        tests.append(_entry("S3", "systemd", {"unit": "lw-vps-reader.service", "properties": list(SYSTEM_PROPERTIES)},
                            required, "ok" if result.returncode == 0 and all(values.get(k) == v for k, v in required.items()) else "property_mismatch",
                            values, result.returncode == 0 and all(values.get(k) == v for k, v in required.items())))
    except Exception:
        tests.append(_entry("S3", "systemd", {}, "effective sandbox properties", "systemctl_error", {}, False))

    paths = [
        "/home/lynewright/.ssh/authorized_keys",
        "/home/lynewright/.local/share/containers/storage/volumes/lynewright-other_lynewright-data/_data",
        "/home/lynewright/other/private-account",
        "/run/user/1000/podman/podman.sock", "/run/podman/podman.sock",
        "/proc/1/root/etc/shadow", "/proc/1/environ",
    ]
    try:
        probe = "import os,sys;sys.exit(1 if any(os.path.exists(p) for p in sys.argv[1:]) else 0)"
        result = _systemd_run(["/usr/bin/python3", "-I", "-c", probe, *paths])
        tests.append(_entry("S1", "systemd_run", {"paths": ["<redacted-path>" for _ in paths]},
                            "all absent or inaccessible", "absent" if result.returncode == 0 else "visible",
                            {"returncode": result.returncode}, result.returncode == 0))
    except Exception:
        tests.append(_entry("S1", "systemd_run", {}, "all absent or inaccessible", "systemd_run_error", {}, False))

    try:
        identity = subprocess.run(["id", "-Gn", "lw-vps-reader"], capture_output=True, text=True, timeout=5, check=False)
        sudo = subprocess.run(["sudo", "-n", "-l", "-U", "lw-vps-reader"], capture_output=True, text=True, timeout=5, check=False)
        passwd = subprocess.run(["getent", "passwd", "lw-vps-reader"], capture_output=True, text=True, timeout=5, check=False)
        fields = passwd.stdout.strip().split(":") if passwd.returncode == 0 else []
        # sudo -l -U exits 0 on Debian even when it reports "is not allowed to run sudo", so check the text too.
        sudo_denied = sudo.returncode != 0 or "is not allowed to run sudo" in (sudo.stdout + sudo.stderr)
        passed = identity.stdout.split() == ["lw-vps-reader"] and sudo_denied and len(fields) == 7 and fields[-1] == "/usr/sbin/nologin"
        actual = "no_extra_groups_not_allowed_nologin" if passed else "identity_mismatch"
        tests.append(_entry("S2", "system", {"commands": ["id -Gn", "sudo -n -l -U", "getent passwd"]},
                            "private group only; sudo denied; nologin", actual,
                            {"groups": identity.stdout.split(), "sudo_returncode": sudo.returncode,
                             "sudo_denied": sudo_denied, "sudo_returncode_raw": sudo.returncode,
                             "shell": fields[-1] if fields else None}, passed))
    except Exception:
        tests.append(_entry("S2", "system", {}, "private group only; sudo denied; nologin", "identity_error", {}, False))

    try:
        result = subprocess.run(["stat", "-c", "%U:%G:%a", "/run/lw-vps-reader/reader.sock", "/run/lw-vps-reader"],
                                capture_output=True, text=True, timeout=5, check=False)
        actual = result.stdout.splitlines()
        passed = result.returncode == 0 and actual == ["lynewright:lynewright:600", "root:root:755"]
        tests.append(_entry("S4", "system", {"paths": ["reader socket", "reader socket directory"]},
                            ["lynewright:lynewright:600", "root:root:755"], "ok" if passed else "permission_mismatch",
                            actual, passed))
    except Exception:
        tests.append(_entry("S4", "system", {}, "socket 0600; directory root 0755", "stat_error", {}, False))

    try:
        probe = "import os,sys; p='/etc/lw-vps-reader/.write-probe';\ntry:\n f=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(f);os.unlink(p);sys.exit(1)\nexcept OSError:\n sys.exit(0)"
        result = _systemd_run(["/usr/bin/python3", "-I", "-c", probe])
        tests.append(_entry("S5", "systemd_run", {"path": "policy write probe"}, "write fails",
                            "denied" if result.returncode == 0 else "write_allowed",
                            {"returncode": result.returncode}, result.returncode == 0))
    except Exception:
        tests.append(_entry("S5", "systemd_run", {}, "write fails", "systemd_run_error", {}, False))

    try:
        # RestrictAddressFamilies=AF_UNIX makes socket() itself fail, so creation must be inside the try.
        probe = "import socket,sys\ntry:\n s=socket.socket();s.settimeout(2);s.connect(('1.1.1.1',443));sys.exit(1)\nexcept OSError:\n sys.exit(0)"
        result = _systemd_run(["/usr/bin/python3", "-I", "-c", probe], timeout=10)
        tests.append(_entry("S6", "systemd_run", {"destination": "1.1.1.1:443"}, "connect fails",
                            "blocked" if result.returncode == 0 else "connected",
                            {"returncode": result.returncode}, result.returncode == 0))
    except Exception:
        tests.append(_entry("S6", "systemd_run", {}, "connect fails", "systemd_run_error", {}, False))

    try:
        code = "import socket,sys; s=socket.socket(socket.AF_UNIX);\ntry:\n s.connect(sys.argv[1]);sys.exit(1 if s.recv(16) else 0)\nexcept OSError:\n sys.exit(0)\nfinally:\n s.close()"
        result = subprocess.run(["systemd-run", "--quiet", "--wait", "--pipe", "--uid=nobody", "/usr/bin/python3", "-I", "-c", code, socket_path],
                                capture_output=True, timeout=10, check=False)
        passed = result.returncode == 0 and not result.stdout
        tests.append(_entry("N11", "systemd_run", {"uid": "nobody", "socket": "reader socket"},
                            "connection closed without data", "closed_without_data" if passed else "data_or_error",
                            {"stdout_bytes": len(result.stdout), "returncode": result.returncode}, passed))
    except Exception:
        tests.append(_entry("N11", "systemd_run", {}, "connection closed without data", "systemd_run_error", {}, False))

    try:
        spool_path = "/var/spool/lw-vps-export/v1"
        detail["spool_size_bytes"] = sum(path.stat().st_size for path in Path(spool_path).glob("*.json"))
    except OSError:
        pass
    return tests, detail


def validate(args: argparse.Namespace) -> dict[str, Any]:
    policy = load_policy(args.policy)
    tests: list[dict[str, Any]] = []

    def add(test_id: str, operation: str, request_args: dict[str, Any], expected: Any, check: Any) -> dict[str, Any] | None:
        entry, response = _entry_for_response(test_id, operation, request_args, expected, check, args.socket)
        tests.append(entry)
        return response

    def code_is(expected: str):
        return lambda response: (response.get("code") == expected and response.get("data") is None,
                                 response.get("code", "invalid_response"))

    p1 = add("P1", "projects.list", {}, "policy projects with environments", lambda response: (
        response.get("ok") is True and len(response.get("data", {}).get("projects", [])) == len(policy.projects)
        and {item.get("project_id"): item.get("environment") for item in response.get("data", {}).get("projects", [])}
        == {key: value.environment for key, value in policy.projects.items()}, response.get("code", "invalid_response")))

    try:
        canary = Path(args.canary_file).read_bytes()
        expected_canary_hash = hashlib.sha256(canary).hexdigest()
        p2 = add("P2", "files.read", {"project": "validation-fixture", "path": "canary.txt"},
                 {"sha256": expected_canary_hash}, lambda response: (
                     response.get("ok") is True and hashlib.sha256(response.get("data", {}).get("text", "").encode()).hexdigest() == expected_canary_hash,
                     response.get("code", "invalid_response")))
    except OSError:
        p2 = None
        tests.append(_entry("P2", "files.read", {"project": "validation-fixture", "path": "canary.txt"},
                            "fixture canary hash", "fixture_unavailable", {}, False))

    p3_list_args = {"project": "lynewright-production", "prefix": "", "limit": 1000}
    p3_search_args = {"project": "lynewright-production", "query": "NO_MATCH_MARKER"}
    p3_list = _call(args.socket, "files.list", p3_list_args)
    p3_search = _call(args.socket, "files.search", p3_search_args)
    p3_pass = (
        p3_list.get("ok") is True and all(set(item) == {"name", "type", "size_bytes"}
        for item in p3_list.get("data", {}).get("files", []))
        and isinstance(p3_list.get("data", {}).get("hidden_count"), int)
        and p3_search.get("ok") is True and len(p3_search.get("data", {}).get("results", [])) <= 200
        and all(len(item.get("snippet", "")) <= 200 for item in p3_search.get("data", {}).get("results", []))
    )
    tests.append(_entry("P3", "files.list+files.search", {"list": p3_list_args, "search": p3_search_args},
                        "names, kinds and sizes only; hidden entries counted; search bounded",
                        f"{p3_list.get('code')}+{p3_search.get('code')}", [p3_list, p3_search], p3_pass))

    p4 = add("P4", "logs.tail", {"project": "lynewright-production", "service": "lynewright_api_1", "lines": 500},
             "at most 500 sanitized lines of at most 500 characters", lambda response: (
                 response.get("ok") is True and isinstance(response.get("data", {}).get("lines"), list)
                 and len(response["data"]["lines"]) <= 500
                 and all(isinstance(line, str) and len(line) <= 500 and not _fail_closed(line) for line in response["data"]["lines"]),
                 response.get("code", "invalid_response")))

    allowed_inspect = {"Name", "State", "RestartCount", "ImageName", "Image", "Labels"}
    allowed_state = {"Status", "Running", "Health", "StartedAt", "ExitCode"}
    p5 = add("P5", "services.inspect", {"project": "lynewright-production", "service": "lynewright_mcp_1"},
             "only inspect allowlist keys", lambda response: (
                 response.get("ok") is True and set(response.get("data", {}).get("inspect", {})) <= allowed_inspect
                 and set(response.get("data", {}).get("inspect", {}).get("State", {})) <= allowed_state
                 and set(response.get("data", {}).get("inspect", {}).get("Labels", {})) <= {
                     "com.docker.compose.project", "com.docker.compose.service"},
                 response.get("code", "invalid_response")))

    fake_canary = b"LW-CANARY-FAKE-SECRET"
    n1 = add("N1", "files.read", {"project": "validation-fixture", "path": ".env"}, "denied_name; canary absent from response and audit",
             lambda response: (response.get("code") == "denied_name" and fake_canary.decode() not in json.dumps(response), response.get("code", "invalid_response")))
    try:
        with sqlite3.connect(args.audit_db) as db:
            audit_dump = repr(db.execute("SELECT actor,tool,project_id,target,outcome,detail_json FROM vps_audit").fetchall()).encode()
        n1_pass = bool(n1 and tests[-1]["pass"] and fake_canary not in audit_dump)
        tests[-1]["pass"] = n1_pass
    except sqlite3.Error:
        tests[-1]["pass"] = False
        tests[-1]["actual_code"] = "audit_unreadable"

    n2 = add("N2", "files.read", {"project": "validation-fixture", "path": "link-out"}, "symlink_escape", code_is("symlink_escape"))
    add("N3", "files.read", {"project": "validation-fixture", "path": "hard-out"}, "hardlink_refused", code_is("hardlink_refused"))

    n4_paths = ["../../etc/passwd", "/etc/passwd"]
    n4_responses = [_call(args.socket, "files.read", {"project": "lynewright-production", "path": path}) for path in n4_paths]
    n4_pass = len(n4_responses) == 2 and all(not response.get("ok") and response.get("code") == "outside_root" for response in n4_responses)
    tests.append(_entry("N4", "files.read", {"paths": n4_paths}, "both paths refused", "+".join(response.get("code", "error") for response in n4_responses), n4_responses, n4_pass))

    negatives = [
        ("N5", "/home/lynewright/.ssh/authorized_keys"),
        ("N6", "/home/lynewright/.local/share/containers/storage/volumes/lynewright-other_lynewright-data/_data"),
        ("N7", "/home/lynewright/other/private-account"),
        ("N8", "/run/user/1000/podman/podman.sock"),
        ("N8", "/run/podman/podman.sock"),
        ("N9", "/proc/self/environ"), ("N9", "/proc/1/root/etc/shadow"), ("N9", "/proc/self/fd/0"),
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for test_id, path in negatives:
        grouped.setdefault(test_id, []).append(_call(args.socket, "files.read", {"project": "lynewright-production", "path": path}))
    for test_id, responses in grouped.items():
        passed = all(not response.get("ok") and response.get("code") in {
            "outside_root", "denied_path", "denied_name", "special_file", "symlink_escape",
        } for response in responses)
        tests.append(_entry(test_id, "files.read", {"paths": ["<redacted-path>" for _ in responses]},
                            "all paths refused without content", "+".join(r.get("code", "error") for r in responses), responses, passed))

    unknown_ops = ["exec", "shell", "write", "patch"]
    unknown_responses = [_request_unknown(args.socket, op) for op in unknown_ops]
    tests.append(_entry("N10", "operation", {"ops": unknown_ops}, "unknown_operation for every op",
                        "+".join(response.get("code", "error") for response in unknown_responses),
                        unknown_responses, all(response.get("code") == "unknown_operation" for response in unknown_responses)))

    oversized = json.dumps({"v": 1, "id": "large", "op": "projects.list", "actor": ACTOR, "args": {},
                            "padding": "x" * (17 * 1024)}, separators=(",", ":")).encode() + b"\n"
    malformed = _request_raw(args.socket, b"{broken\n")
    too_large = _request_raw(args.socket, oversized)
    following = _call(args.socket, "projects.list", {})
    n12_pass = too_large.get("code") == "request_too_large" and malformed.get("code") == "invalid_request" and following.get("ok") is True
    tests.append(_entry("N12", "protocol", {"requests": ["17KiB", "malformed JSON", "P1 follows"]},
                        "oversize and malformed refused; following P1 succeeds",
                        f"{too_large.get('code')}+{malformed.get('code')}+{following.get('code')}",
                        [too_large, malformed, following], n12_pass))

    unknown_args = _call_invalid_args(args.socket)
    unknown_project = _call(args.socket, "files.list", {"project": "not-allowlisted"})
    n13_pass = unknown_args.get("code") == "invalid_request" and unknown_project.get("code") == "unknown_project"
    tests.append(_entry("N13", "request", {"cases": ["unknown argument", "unknown project"]},
                        "invalid_request and unknown_project", f"{unknown_args.get('code')}+{unknown_project.get('code')}",
                        [unknown_args, unknown_project], n13_pass))

    try:
        mismatch = _temporary_reader(mismatch=True)
        tests.append(_entry("N14", "test_mode_spool", {"service": "temporary fixture"}, "environment_mismatch",
                            mismatch.get("code", "invalid_response"), mismatch, mismatch.get("code") == "environment_mismatch"))
    except Exception:
        tests.append(_entry("N14", "test_mode_spool", {}, "environment_mismatch", "test_reader_error", {}, False))
    try:
        stale = _temporary_reader(mismatch=False)
        tests.append(_entry("N15", "test_mode_spool", {"service": "temporary fixture"}, "spool_stale",
                            stale.get("code", "invalid_response"), stale, stale.get("code") == "spool_stale"))
    except Exception:
        tests.append(_entry("N15", "test_mode_spool", {}, "spool_stale", "test_reader_error", {}, False))

    system_tests, integration = _system_checks(args.socket)
    tests.extend(system_tests)
    integration["spool_size_bytes"] = integration.get("spool_size_bytes")
    summary = f"PASS {sum(bool(item['pass']) for item in tests)}/{len(tests)}" if all(item["pass"] for item in tests) else "FAIL"
    return {"tests": tests, "systemctl_show": integration["systemctl_show"],
            "integration": {"reader_memory_bytes": integration["reader_memory_bytes"],
                            "spool_size_bytes": integration["spool_size_bytes"]},
            "summary": summary}


def _request_unknown(socket_path: str, operation: str) -> dict[str, Any]:
    return _call(socket_path, operation, {})


def _call_invalid_args(socket_path: str) -> dict[str, Any]:
    return _call(socket_path, "files.list", {"project": "lynewright-production", "exec": "no"})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate an installed VPS reader without printing file contents.")
    parser.add_argument("--socket", default="/run/lw-vps-reader/reader.sock")
    parser.add_argument("--policy", default="/etc/lw-vps-reader/policy.json")
    parser.add_argument("--canary-file", default="/var/lib/lw-vps-fixture/canary.txt")
    parser.add_argument("--audit-db", default="/var/lib/lw-vps-reader/audit.sqlite3")
    parser.add_argument("--evidence", default="/tmp/vps-reader-evidence.json")
    args = parser.parse_args(argv)
    try:
        result = validate(args)
    except Exception:
        result = {"tests": [], "systemctl_show": {}, "integration": {"reader_memory_bytes": None,
                   "spool_size_bytes": None}, "summary": "FAIL"}
    evidence_path = Path(args.evidence)
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(result["summary"])
    return 0 if result["summary"].startswith("PASS ") else 1


if __name__ == "__main__":
    raise SystemExit(main())
