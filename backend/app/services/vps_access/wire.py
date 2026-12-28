"""One JSON line per request and response over Unix sockets, shared by the managed-mode units and their clients."""
from __future__ import annotations

import json
import os
import socket
import struct
import uuid
from typing import Any, Callable

from app.services.vps_access.guard import AccessDenied

# A field with one of these names means the caller tried to send something to run. Every command comes from the
# root-owned policy, so such a request is refused outright instead of being ignored.
COMMAND_FIELDS = frozenset({
    "argv", "args_list", "cmd", "command", "commands", "entrypoint", "env", "environment", "exec", "run", "script",
    "shell", "test_commands", "health_check", "restart_argv", "recreate_argv",
})


class WireError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message
        super().__init__(message or code)


def encode(value: dict[str, Any], maximum: int) -> bytes:
    try:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise WireError("invalid_request") from exc
    if len(payload) > maximum:
        raise WireError("request_too_large")
    return payload + b"\n"


def read_line(connection: socket.socket, maximum: int, *, too_large: str = "response_too_large") -> bytes:
    result = bytearray()
    while len(result) <= maximum:
        block = connection.recv(min(65_536, maximum + 2 - len(result)))
        if not block:
            raise WireError("connection_closed")
        end = block.find(b"\n")
        result.extend(block if end < 0 else block[:end])
        if end >= 0 and len(result) <= maximum:
            return bytes(result)
    raise WireError(too_large)


def call(socket_path: str, request: dict[str, Any], *, max_request: int, max_response: int, timeout: float,
         unavailable: str) -> dict[str, Any]:
    """Send one request and return the matching response, or raise WireError with a stable code."""
    if not hasattr(socket, "AF_UNIX"):
        raise WireError(unavailable)
    value = {"v": 1, "id": str(uuid.uuid4()), **request}
    payload = encode(value, max_request)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        try:
            connection.connect(socket_path)
            connection.sendall(payload)
            response = json.loads(read_line(connection, max_response))
        except TimeoutError as exc:
            raise WireError("no_answer_yet") from exc
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WireError(unavailable) from exc
    if not isinstance(response, dict) or response.get("v") != 1 or response.get("id") != value["id"]:
        raise WireError("invalid_response")
    return response


def peer_credentials(connection: socket.socket) -> tuple[int, int]:
    if not hasattr(socket, "SO_PEERCRED"):
        raise OSError("SO_PEERCRED is unavailable")
    size = struct.calcsize("3i")
    pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    return uid, pid


def activated_socket() -> socket.socket:
    """The socket systemd passed: a listener (Accept=no) or one accepted connection (Accept=yes)."""
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        raise RuntimeError("expected one systemd-activated socket")
    sock = socket.socket(fileno=3)
    if sock.family != socket.AF_UNIX or sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
        sock.close()
        raise RuntimeError("systemd fd 3 is not a Unix stream socket")
    os.set_inheritable(3, False)  # Commands started later must not hold the caller's connection.
    return sock


def parse(raw: bytes, operations: dict[str, tuple[set[str], set[str]]], *, actor: bool) -> dict[str, Any]:
    """Validate the envelope. ``operations`` maps a name to its (required, optional) argument names."""
    try:
        request = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AccessDenied("invalid_request") from exc
    if not isinstance(request, dict) or not isinstance(request.get("id"), str) or not 1 <= len(request["id"]) <= 128:
        raise AccessDenied("invalid_request")
    arguments = request.get("args")
    given = set(request) | (set(arguments) if isinstance(arguments, dict) else set())
    if {str(key).casefold() for key in given} & COMMAND_FIELDS:
        raise AccessDenied("command_not_allowed", "Commands come only from the server's policy file.")
    if set(request) != {"v", "id", "op", "args"} | ({"actor"} if actor else set()) or type(request["v"]) is not int or request["v"] != 1:
        raise AccessDenied("invalid_request")
    if not isinstance(request["op"], str) or request["op"] not in operations:
        raise AccessDenied("unknown_operation")
    required, optional = operations[request["op"]]
    if not isinstance(arguments, dict) or not required <= set(arguments) or set(arguments) - required - optional:
        raise AccessDenied("invalid_request")
    if actor:
        who = request["actor"]
        if (not isinstance(who, dict) or set(who) != {"client_id", "tenant_id"}
                or any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in who.values())):
            raise AccessDenied("invalid_request")
    return request


def public_error(exc: Exception) -> tuple[str, str]:
    """A stable code and, only for this package's own fixed texts, a message."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and isinstance(exc, (AccessDenied, WireError)):
        return code, "" if str(exc) == code else str(exc)
    if isinstance(code, str) and isinstance(exc, ValueError):
        return code, ""
    if type(exc).__name__ == "StaleBaseError":
        return "stale_base", str(exc)
    if type(exc) in {ValueError, PermissionError} and getattr(exc, "errno", None) is None:
        return "refused", str(exc)
    if isinstance(exc, OSError):
        return "file_access_failed", ""
    if isinstance(exc, (TypeError, KeyError, ValueError)):
        return "invalid_request", ""
    return "internal_error", ""


def serve_one(connection: socket.socket, handle: Callable[[bytes, int, int], dict[str, Any]], *,
              allow_peer_uids: set[int], max_request: int, max_response: int,
              peer: tuple[int, int] | None = None) -> bool:
    """Answer one request from an allowed account. Anyone else gets no answer at all."""
    uid, pid = peer if peer is not None else peer_credentials(connection)
    if uid not in allow_peer_uids:
        return False
    connection.settimeout(10)
    try:
        raw = read_line(connection, max_request, too_large="request_too_large")
    except WireError as exc:
        if exc.code != "request_too_large":
            return False
        connection.sendall(encode({"v": 1, "id": "", "ok": False, "code": "request_too_large"}, max_response))
        return True
    response = handle(raw, uid, pid)
    try:
        payload = encode(response, max_response)
    except WireError:
        payload = encode({"v": 1, "id": response.get("id", ""), "ok": False, "code": "response_too_large"}, max_response)
    connection.sendall(payload)
    return True


def request_id(raw: bytes) -> str:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    found = value.get("id") if isinstance(value, dict) else ""
    return found if isinstance(found, str) and len(found) <= 128 else ""
