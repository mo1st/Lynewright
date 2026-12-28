from __future__ import annotations

import json
import socket
import uuid
from typing import Any


MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024


class ReaderClientError(RuntimeError):
    def __init__(self, code: str = "reader_unavailable") -> None:
        self.code = code
        super().__init__(code)


def encode_request(operation: str, actor: dict[str, str], args: dict[str, Any], *, request_id: str | None = None) -> bytes:
    value = {"v": 1, "id": request_id or str(uuid.uuid4()), "op": operation, "actor": actor, "args": args}
    try:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ReaderClientError("invalid_request") from exc
    if len(payload) > MAX_REQUEST_BYTES:
        raise ReaderClientError("request_too_large")
    return payload + b"\n"


def _read_line(connection: socket.socket, maximum: int) -> bytes:
    result = bytearray()
    while len(result) <= maximum:
        block = connection.recv(min(4096, maximum + 1 - len(result)))
        if not block:
            raise ReaderClientError("reader_closed")
        newline = block.find(b"\n")
        if newline >= 0:
            result.extend(block[:newline])
            if len(result) > maximum:
                raise ReaderClientError("response_too_large")
            return bytes(result)
        result.extend(block)
    raise ReaderClientError("response_too_large")


def exchange(connection: socket.socket, operation: str, actor: dict[str, str], args: dict[str, Any]) -> dict[str, Any]:
    request_id = str(uuid.uuid4())
    payload = encode_request(operation, actor, args, request_id=request_id)
    try:
        connection.sendall(payload)
        raw = _read_line(connection, MAX_RESPONSE_BYTES)
        response = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReaderClientError() from exc
    if not isinstance(response, dict) or response.get("v") != 1 or response.get("id") != request_id:
        raise ReaderClientError("invalid_response")
    return response


def request(
    socket_path: str,
    operation: str,
    actor: dict[str, str],
    args: dict[str, Any],
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    if not hasattr(socket, "AF_UNIX"):
        raise ReaderClientError()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        try:
            connection.connect(socket_path)
        except OSError as exc:
            raise ReaderClientError() from exc
        return exchange(connection, operation, actor, args)


__all__ = ["MAX_REQUEST_BYTES", "MAX_RESPONSE_BYTES", "ReaderClientError", "encode_request", "exchange", "request"]
