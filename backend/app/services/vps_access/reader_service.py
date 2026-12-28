from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import socket
import sqlite3
import struct
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from app.services.vps_access.audit import AuditLog
from app.services.vps_access.guard import AccessDenied, PathGuard
from app.services.vps_access.policy import AccessPolicy, ProjectPolicy, load_policy
from app.services.vps_access.read_tools import VpsReadTools
from app.services.vps_access.spool import load_snapshot, spool_freshness


MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
OPERATIONS = {
    "projects.list": set(),
    "files.list": {"project", "prefix", "offset", "limit"},
    "files.read": {"project", "path", "offset", "length"},
    "files.search": {"project", "query", "prefix", "limit"},
    "logs.tail": {"project", "service", "lines"},
    "services.inspect": {"project", "service"},
    "resources.snapshot": set(),
}
REQUIRED_ARGS = {
    "files.list": {"project"}, "files.read": {"project", "path"},
    "files.search": {"project", "query"}, "logs.tail": {"project", "service"},
    "services.inspect": {"project", "service"},
}
EXPECTED_COMPOSE = {"production": "lynewright", "staging": "lynewright-staging", "test": "lynewright-test"}
_ZERO_HASH = "0" * 64


class _NoAudit:
    def record(self, **_kwargs: Any) -> None:
        return None


class VpsReaderServer:
    def __init__(
        self, policy: AccessPolicy, audit: AuditLog, *, spool_dir: str = "/srv/lw-ro/spool",
        allow_peer_uids: set[int] | None = None, clock=time.time,
    ) -> None:
        if any(project.log_source != "spool" for project in policy.projects.values()):
            raise ValueError("reader policies must use log_source=spool")
        self.policy = policy
        self.audit = audit
        self.guard = PathGuard(policy)
        self.spool_dir = spool_dir
        self.allow_peer_uids = set(allow_peer_uids or ())
        self.clock = clock
        self.read_tools = VpsReadTools(self.guard, _NoAudit(), runner=self._no_subprocess, now=clock, spool_dir=spool_dir)
        self._rate_lock = threading.Lock()
        self._audit_lock = threading.RLock()
        self._rate: dict[str, deque[float]] = defaultdict(deque)
        self._search_slots = threading.BoundedSemaphore(2)

    @staticmethod
    def _no_subprocess(_argv: Any) -> str:
        raise RuntimeError("subprocess access is disabled in the reader")

    @staticmethod
    def peer_credentials(connection: socket.socket) -> tuple[int, int]:
        if not hasattr(socket, "SO_PEERCRED"):
            raise OSError("SO_PEERCRED is unavailable")
        pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        return uid, pid

    @staticmethod
    def _request_id(request: Any) -> str:
        value = request.get("id") if isinstance(request, dict) else ""
        return value if isinstance(value, str) and len(value) <= 128 else ""

    @staticmethod
    def _project_id(request: Any) -> str:
        args = request.get("args") if isinstance(request, dict) else None
        value = args.get("project") if isinstance(args, dict) else None
        return value if isinstance(value, str) and len(value) <= 128 else "*"

    @staticmethod
    def _relative_path(request: dict[str, Any]) -> str:
        args = request.get("args", {})
        value = args.get("path", args.get("prefix", "")) if isinstance(args, dict) else ""
        return value if isinstance(value, str) else ""

    def _rate_limit(self, peer_pid: int, client_id: str) -> bool:
        current = float(self.clock())
        with self._rate_lock:
            for key in (f"pid:{peer_pid}", f"client:{client_id}"):
                values = self._rate[key]
                while values and current - values[0] >= 60:
                    values.popleft()
                if len(values) >= 30:
                    return False
            self._rate[f"pid:{peer_pid}"].append(current)
            self._rate[f"client:{client_id}"].append(current)
        return True

    def _check_environment(self, project: ProjectPolicy) -> None:
        # Test fixtures and systemd-only worker records have no compose label to compare.
        services = [name for name in project.log_services if not name.endswith(".service")]
        if project.environment == "test" or not services:
            return
        records = []
        for service in services:
            try:
                record = load_snapshot(self.spool_dir, service, now=float(self.clock()))
            except FileNotFoundError:
                continue
            except TimeoutError as exc:
                freshness = getattr(exc, "detail", None) or spool_freshness(
                    self.spool_dir, float(self.clock()),
                )
                raise AccessDenied("spool_stale", detail=freshness) from exc
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise AccessDenied("spool_invalid") from exc
            inspect = record.get("inspect")
            labels = inspect.get("Labels") if isinstance(inspect, dict) else None
            if isinstance(labels, dict) and isinstance(labels.get("com.docker.compose.project"), str):
                records.append((record.get("generated_at", ""), labels["com.docker.compose.project"]))
        if not records:
            raise AccessDenied(
                "spool_unavailable",
                detail=spool_freshness(self.spool_dir, float(self.clock())),
            )
        _generated_at, actual = max(records, key=lambda item: item[0])
        if actual != EXPECTED_COMPOSE[project.environment]:
            raise AccessDenied("environment_mismatch")

    @staticmethod
    def _validate_request(request: Any) -> tuple[str, str, dict[str, Any], dict[str, str]]:
        if not isinstance(request, dict) or set(request) != {"v", "id", "op", "actor", "args"}:
            raise AccessDenied("invalid_request")
        if type(request.get("v")) is not int or request.get("v") != 1 or not isinstance(request.get("id"), str) or not request["id"] or len(request["id"]) > 128:
            raise AccessDenied("invalid_request")
        operation = request.get("op")
        if not isinstance(operation, str) or len(operation) > 80:
            raise AccessDenied("invalid_request")
        if operation not in OPERATIONS:
            raise AccessDenied("unknown_operation")
        actor = request.get("actor")
        if (not isinstance(actor, dict) or set(actor) != {"client_id", "tenant_id"}
                or any(not isinstance(actor[key], str) or not actor[key] or len(actor[key]) > 128 for key in actor)):
            raise AccessDenied("invalid_request")
        args = request.get("args")
        if not isinstance(args, dict) or set(args) - OPERATIONS[operation] or not REQUIRED_ARGS.get(operation, set()) <= set(args):
            raise AccessDenied("invalid_request")
        return request["id"], operation, args, actor

    def _dispatch(self, operation: str, args: dict[str, Any], actor: dict[str, str]) -> tuple[dict[str, Any], str | None]:
        if operation == "projects.list":
            data = {"projects": [
                {"project_id": project.project_id, "environment": project.environment}
                for project in sorted(self.policy.projects.values(), key=lambda item: item.project_id)
            ]}
            return data, None
        if operation == "resources.snapshot":
            production = next((item for item in self.policy.projects.values()
                               if item.environment == "production"), None)
            if production is None:
                raise AccessDenied("unknown_project")
            self._check_environment(production)
            return self.read_tools.resources_snapshot(actor["client_id"]), production.environment
        project = self.guard.project(args["project"])
        self._check_environment(project)
        if operation == "files.list":
            data = self.read_tools.files_list(actor["client_id"], project.project_id,
                                              args.get("prefix", ""), args.get("offset", 0), args.get("limit", 200))
            data["files"] = [{key: item[key] for key in ("name", "type", "size_bytes")} for item in data["files"]]
        elif operation == "files.read":
            data = self.read_tools.files_read(actor["client_id"], project.project_id, args["path"],
                                              args.get("offset", 0), args.get("length"))
            if data.get("binary"):
                raise AccessDenied("binary_withheld")
        elif operation == "files.search":
            data = self.read_tools.files_search(actor["client_id"], project.project_id, args["query"],
                                                args.get("prefix", ""), args.get("limit", 100))
            for item in data.get("results", []):
                item["snippet"] = item.get("snippet", "")[:200]
        elif operation == "logs.tail":
            data = self.read_tools.logs_tail(actor["client_id"], project.project_id, args["service"], args.get("lines", 200))
        else:
            data = self.read_tools.services_inspect(actor["client_id"], project.project_id, args["service"])
        data["environment"] = project.environment
        return data, project.environment

    def _audit(self, request: Any, peer_uid: int, peer_pid: int, code: str, byte_count: int, duration_ms: int) -> None:
        request_id = self._request_id(request)
        project = self._project_id(request)
        if project not in self.policy.projects:
            project = "*"
        actor = request.get("actor", {}) if isinstance(request, dict) else {}
        client = actor.get("client_id", "") if isinstance(actor, dict) else ""
        tenant = actor.get("tenant_id", "") if isinstance(actor, dict) else ""
        operation = request.get("op", "invalid") if isinstance(request, dict) else "invalid"
        operation = operation if isinstance(operation, str) else "invalid"
        path = self._relative_path(request) if isinstance(request, dict) else ""
        path_hash = hashlib.sha256(path.encode("utf-8", errors="replace")).hexdigest()
        with self._audit_lock:
            self.audit.record(
                actor=f"client_id:{client};tenant_id:{tenant}", tool=operation, project_id=project,
                target=path_hash, outcome=code,
                detail={"request_id": request_id, "peer_uid": peer_uid, "peer_pid": peer_pid,
                        "byte_count": byte_count, "duration_ms": duration_ms},
            )
            self._prune_audit()

    def _prune_audit(self) -> None:
        self.audit.prune(older_than=float(self.clock()) - 30 * 86400, keep_rows=99_999)

    @staticmethod
    def _encoded(response: dict[str, Any]) -> bytes:
        return (json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")

    def _response_bytes(self, response: dict[str, Any]) -> bytes:
        result = self._encoded(response)
        if len(result) <= MAX_RESPONSE_BYTES:
            return result
        data = response.get("data")
        if isinstance(data, dict):
            data["truncated"] = True
            for key in ("lines", "results", "files", "disks"):
                values = data.get(key)
                while isinstance(values, list) and values and len(result) > MAX_RESPONSE_BYTES:
                    values.pop()
                    result = self._encoded(response)
            if len(result) > MAX_RESPONSE_BYTES:
                response["data"] = {"truncated": True}
        return self._encoded(response)

    def _handle_raw(self, raw: bytes, peer_uid: int, peer_pid: int) -> bytes:
        started = time.monotonic()
        request: Any = None
        request_id = ""
        environment: str | None = None
        data: dict[str, Any] | None = None
        code = "internal_error"
        byte_count = 0
        freshness: dict[str, Any] | None = None
        if len(raw) > MAX_REQUEST_BYTES:
            code = "request_too_large"
        else:
            try:
                request = json.loads(raw.decode("utf-8"))
                request_id = self._request_id(request)
                _rid, operation, args, actor = self._validate_request(request)
                if not self._rate_limit(peer_pid, actor["client_id"]):
                    raise AccessDenied("rate_limited")
                if operation == "files.search" and not self._search_slots.acquire(blocking=False):
                    raise AccessDenied("rate_limited")
                search_slot = operation == "files.search"
                try:
                    data, environment = self._dispatch(operation, args, actor)
                finally:
                    if search_slot:
                        self._search_slots.release()
                code = "ok"
                byte_count = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except AccessDenied as exc:
                code = exc.code
                if code in {"spool_stale", "spool_unavailable"}:
                    freshness = exc.detail
                candidate = self._project_id(request)
                if candidate in self.policy.projects:
                    environment = self.policy.projects[candidate].environment
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, KeyError):
                code = "invalid_request"
            except Exception:
                code = "internal_error"
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        try:
            self._audit(request, peer_uid, peer_pid, code, byte_count, duration_ms)
        except Exception:
            logging.exception("reader audit write failed")
            code, data, byte_count, freshness = "internal_error", None, 0, None
        response = {"v": 1, "id": request_id, "ok": code == "ok", "code": code,
                    "environment": environment, "data": data if code == "ok" else None,
                    "bytes": byte_count, "duration_ms": duration_ms}
        if freshness is not None:
            response["freshness"] = freshness
        return self._response_bytes(response)

    def serve_connection(self, connection: socket.socket, peer: tuple[int, int] | None = None) -> None:
        try:
            uid, pid = peer if peer is not None else self.peer_credentials(connection)
        except OSError:
            logging.warning("reader peer credentials unavailable")
            return
        logging.info("reader peer pid=%s uid=%s", pid, uid)
        if uid not in self.allow_peer_uids:
            return
        try:
            with connection.makefile("rb") as stream:
                raw = stream.readline(MAX_REQUEST_BYTES + 2)
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            if not raw:
                return
            connection.sendall(self._handle_raw(raw, uid, pid))
        except (OSError, TimeoutError):
            return

    def serve_forever(self, listening: socket.socket) -> None:
        listening.listen(8)
        while True:
            connection, _address = listening.accept()
            connection.settimeout(10)
            threading.Thread(target=self._serve_and_close, args=(connection,), daemon=True).start()

    def _serve_and_close(self, connection: socket.socket) -> None:
        try:
            self.serve_connection(connection)
        finally:
            connection.close()


def _activated_socket() -> socket.socket:
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        raise RuntimeError("expected one systemd-activated listening socket")
    sock = socket.socket(fileno=3)
    if sock.family != socket.AF_UNIX or sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
        sock.close()
        raise RuntimeError("systemd fd 3 is not a Unix stream socket")
    return sock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", required=True)
    parser.add_argument("--allow-peer-uid", type=int, action="append", default=[])
    parser.add_argument("--listen-path")
    parser.add_argument("--spool-dir", default="/srv/lw-ro/spool")
    parser.add_argument("--test-mode", action="store_true")
    args = parser.parse_args(argv)
    if args.listen_path and (not args.test_mode or "LISTEN_FDS" in os.environ):
        parser.error("--listen-path requires --test-mode and cannot be used with LISTEN_FDS")
    if args.test_mode and not args.listen_path:
        parser.error("--test-mode requires --listen-path")
    policy = load_policy(args.policy)
    state_dir = os.environ.get("STATE_DIRECTORY")
    if not state_dir:
        raise RuntimeError("STATE_DIRECTORY is required")
    db_path = Path(state_dir) / "audit.sqlite3"
    db = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
    os.chmod(db_path, 0o600)
    audit = AuditLog(db)
    server = VpsReaderServer(policy, audit, spool_dir=args.spool_dir, allow_peer_uids=set(args.allow_peer_uid))
    if args.listen_path:
        path = Path(args.listen_path)
        if path.exists():
            raise RuntimeError("test socket path already exists")
        listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listening.bind(str(path))
        os.chmod(path, 0o600)
    else:
        listening = _activated_socket()
    try:
        server.serve_forever(listening)
    finally:
        listening.close()
        if args.listen_path:
            path.unlink(missing_ok=True)
        db.close()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
