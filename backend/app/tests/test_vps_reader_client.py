from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading

import pytest

from app.services.vps_access.reader_client import (
    MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, ReaderClientError, encode_request, exchange, request,
)


ACTOR = {"client_id": "client", "tenant_id": "tenant"}


def test_request_encoding_is_one_bounded_json_line() -> None:
    payload = encode_request("projects.list", ACTOR, {}, request_id="request-1")
    value = json.loads(payload)
    assert payload.endswith(b"\n")
    assert len(payload) <= MAX_REQUEST_BYTES + 1
    assert value == {"v": 1, "id": "request-1", "op": "projects.list", "actor": ACTOR, "args": {}}

    with pytest.raises(ReaderClientError) as error:
        encode_request("files.search", ACTOR, {"query": "x" * MAX_REQUEST_BYTES})
    assert error.value.code == "request_too_large"


def test_exchange_correlates_response_id_and_decodes_result() -> None:
    client, server = socket.socketpair()

    def respond() -> None:
        with server:
            value = json.loads(server.makefile("rb").readline())
            server.sendall(json.dumps({"v": 1, "id": value["id"], "ok": True, "code": "ok",
                                       "data": {"environment": "production"}}).encode() + b"\n")

    thread = threading.Thread(target=respond)
    thread.start()
    try:
        response = exchange(client, "projects.list", ACTOR, {})
    finally:
        client.close()
        thread.join(timeout=2)
    assert response["code"] == "ok"
    assert response["data"]["environment"] == "production"


def test_exchange_rejects_mismatched_response_and_oversize() -> None:
    client, server = socket.socketpair()

    def wrong_id() -> None:
        with server:
            server.makefile("rb").readline()
            server.sendall(b'{"v":1,"id":"wrong"}\n')

    thread = threading.Thread(target=wrong_id)
    thread.start()
    with pytest.raises(ReaderClientError) as error:
        exchange(client, "projects.list", ACTOR, {})
    client.close()
    thread.join(timeout=2)
    assert error.value.code == "invalid_response"

    client, server = socket.socketpair()

    def too_large() -> None:
        with server:
            server.makefile("rb").readline()
            server.sendall(b"x" * (MAX_RESPONSE_BYTES + 1) + b"\n")

    thread = threading.Thread(target=too_large)
    thread.start()
    with pytest.raises(ReaderClientError) as error:
        exchange(client, "projects.list", ACTOR, {})
    client.close()
    thread.join(timeout=2)
    assert error.value.code == "response_too_large"


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets are unavailable")
def test_request_connects_to_only_the_unix_socket() -> None:
    # AF_UNIX paths are limited to ~107 bytes; pytest's tmp_path under a long TMPDIR (GitHub runner
    # temp) exceeds that, so bind in a short private directory instead.
    short_dir = tempfile.mkdtemp(prefix="lw-sock-", dir="/tmp" if os.path.isdir("/tmp") else None)
    try:
        _request_over_unix_socket(os.path.join(short_dir, "reader.sock"))
    finally:
        shutil.rmtree(short_dir, ignore_errors=True)


def _request_over_unix_socket(path: str) -> None:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(1)

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:
            value = json.loads(connection.makefile("rb").readline())
            connection.sendall(json.dumps({"v": 1, "id": value["id"], "ok": False, "code": "unknown_project"}).encode() + b"\n")
        listener.close()

    thread = threading.Thread(target=serve)
    thread.start()
    response = request(path, "files.list", ACTOR, {"project": "missing"})
    thread.join(timeout=2)
    assert response["code"] == "unknown_project"
