from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from app.services import managed_uploads as uploads_module
from app.services.managed_uploads import ManagedUploads
from app.services.media_links import MediaLinksService
from app.services.platform_services import PlatformStore


BACKEND = Path(__file__).resolve().parents[2]
REPO = BACKEND.parent
TEXT_PATTERN = b"Lynewright direct HTTPS smoke\n"
pytestmark = pytest.mark.live_socket


def _free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _rss_bytes(pid: int) -> int | None:
    status = Path(f"/proc/{pid}/status")
    if not status.exists():
        return None
    for line in status.read_text(encoding="ascii").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None


def _capture_lines(stream, output: list[str]) -> None:
    for line in iter(stream.readline, b""):
        output.append(line.decode("utf-8", errors="replace"))


def _write_pattern(path: Path, size: int, pattern: bytes = b"Lynewright live upload 0123456789\n") -> str:
    block = pattern * max(1, 1024 * 1024 // len(pattern))
    digest = hashlib.sha256()
    remaining = size
    with path.open("wb") as stream:
        while remaining:
            chunk = block[:min(len(block), remaining)]
            stream.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _http_connection(port: int, timeout: float = 120) -> http.client.HTTPConnection:
    return http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)


def _start_put(server, grant: str, size: int | None, *, port: int | None = None, chunked: bool = False, timeout: float = 120):
    connection = _http_connection(port or server.port, timeout=timeout)
    connection.putrequest("PUT", f"/api/media/u/{grant}")
    connection.putheader("Content-Type", "text/plain")
    if chunked:
        connection.putheader("Transfer-Encoding", "chunked")
    else:
        connection.putheader("Content-Length", str(size))
    connection.endheaders()
    return connection


def _read_response(connection: http.client.HTTPConnection) -> tuple[int, dict]:
    response = connection.getresponse()
    body = response.read()
    try:
        payload = json.loads(body) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    return response.status, payload


def _put_file(server, grant: str, path: Path, size: int, *, port: int | None = None, sample=None):
    connection = _start_put(server, grant, size, port=port)
    try:
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                connection.send(chunk)
                if sample is not None:
                    sample()
        result = _read_response(connection)
        if sample is not None:
            sample()
        return result
    finally:
        connection.close()


def _put_chunked(server, grant: str, chunks, *, port: int | None = None):
    connection = _start_put(server, grant, None, port=port, chunked=True)
    try:
        for chunk in chunks:
            if chunk:
                connection.send(f"{len(chunk):X}\r\n".encode("ascii"))
                connection.send(chunk)
                connection.send(b"\r\n")
        connection.send(b"0\r\n\r\n")
        return _read_response(connection)
    finally:
        connection.close()


def _file_chunks(path: Path, chunk_size: int = 1024 * 1024):
    with path.open("rb") as stream:
        while chunk := stream.read(chunk_size):
            yield chunk


def _new_upload(server, *, name: str, size: int, sha256: str):
    session = server.service.begin(
        name=name, size=size, sha256=sha256, content_type="text/plain",
        idempotency_key="live-" + secrets.token_hex(12), transport="https",
    )
    grant, _ttl = server.service.issue_grant(session["id"])
    server.grants.append(grant)
    return session, grant


def _upload_state(server, upload_id: str) -> dict:
    with server.store.connection() as db:
        row = db.execute(
            "SELECT s.state,s.received,s.reservation_active,s.media_id,g.state AS grant_state "
            "FROM managed_upload_sessions s JOIN managed_upload_grants g ON g.upload_id=s.id "
            "WHERE s.id=? ORDER BY g.created_at DESC,g.id DESC LIMIT 1",
            (upload_id,),
        ).fetchone()
    return dict(row)


def _wait_for_upload(server, upload_id: str, predicate, timeout: float = 10) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _upload_state(server, upload_id)
        if predicate(state):
            return state
        time.sleep(0.05)
    return _upload_state(server, upload_id)


def _abort(connection: http.client.HTTPConnection) -> None:
    if connection.sock is not None:
        connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


def _media_download_url(server, media_id: str) -> str:
    links = MediaLinksService(server.store, tenant_id="tenant-live")
    token = links.issue(
        media_id, purpose="live-socket-check", actor={"user_id": "live-test"}, project_id="project-live",
    )
    url = links.public_url(token, tenant_id="tenant-live")
    server.download_urls.append(url)
    return url


def _sensitive_values(server) -> list[str]:
    values = list(server.grants)
    for url in server.download_urls:
        parts = urlsplit(url)
        values.extend(value for value in (url, parts.path, parts.query) if value)
    return values


def _assert_download_matches(server, url: str, source: Path, size: int, expected_digest: str) -> None:
    parts = urlsplit(url)
    connection = _http_connection(server.port)
    connection.request("GET", parts.path + ("?" + parts.query if parts.query else ""))
    response = connection.getresponse()
    assert response.status == 200
    digest = hashlib.sha256()
    received = 0
    with source.open("rb") as stream:
        while expected := stream.read(1024 * 1024):
            actual = response.read(len(expected))
            assert actual == expected
            digest.update(actual)
            received += len(actual)
    assert response.read(1) == b""
    connection.close()
    assert received == size and digest.hexdigest() == expected_digest


@pytest.fixture(scope="module")
def live_api(request, tmp_path_factory):
    if "live_socket" not in request.config.getoption("-m"):
        pytest.skip("select real-socket tests with -m live_socket")

    temp_root = tmp_path_factory.mktemp("direct-upload-live")
    media_root = temp_root / "media"
    (media_root / ".mcp-uploads").mkdir(parents=True)
    database = temp_root / "live.sqlite3"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    environment = os.environ.copy()
    environment.update({
        "LYNEWRIGHT_ENV": "development",
        "LYNEWRIGHT_SECRET_KEY": secrets.token_urlsafe(48),
        "LYNEWRIGHT_DB_PATH": str(database),
        "LYNEWRIGHT_MANAGED_MEDIA_DIR": str(media_root),
        "LYNEWRIGHT_PACKAGES_DIR": str(temp_root / "packages"),
        "LYNEWRIGHT_PUBLIC_URL": base_url,
        "LYNEWRIGHT_BOOTSTRAP_EMAIL": "live-test@example.test",
        "LYNEWRIGHT_BOOTSTRAP_PASSWORD": "live-test-placeholder-password",
        "LYNEWRIGHT_PLUGINS": "",
        "LYNEWRIGHT_RUNTIME_WORKER_ENABLED": "0",
        "LYNEWRIGHT_RUNTIME_WORKER_MODE": "disabled",
        "LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS": "1",
        "LYNEWRIGHT_TELEGRAM_ENABLED": "0",
        "LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED": "0",
        "LYNEWRIGHT_DEMO": "0",
        "LYNEWRIGHT_MCP_OAUTH_ENABLED": "0",
        ("LYNEWRIGHT_" + "CATA" + "LOGUE_URL"): "",
        "LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_MAX_BYTES": "100000000",
        "LYNEWRIGHT_MEDIA_UPLOAD_PROJECT_QUOTA_BYTES": "800000000",
        "LYNEWRIGHT_MEDIA_UPLOAD_TENANT_QUOTA_BYTES": "1000000000",
        "LYNEWRIGHT_MEDIA_UPLOAD_MIN_FREE_BYTES": "0",
    })
    pythonpath = [str(BACKEND), str(REPO / "packages" / "execution-contracts")]
    if environment.get("PYTHONPATH"):
        pythonpath.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(pythonpath)

    patch = pytest.MonkeyPatch()
    for key in ("LYNEWRIGHT_DB_PATH", "LYNEWRIGHT_MANAGED_MEDIA_DIR", "LYNEWRIGHT_PUBLIC_URL"):
        patch.setenv(key, environment[key])
    patch.setattr(uploads_module, "HTTPS_MAX_UPLOAD_BYTES", 100_000_000)
    patch.setattr(uploads_module, "PROJECT_QUOTA_BYTES", 800_000_000)
    patch.setattr(uploads_module, "TENANT_QUOTA_BYTES", 1_000_000_000)
    patch.setattr(uploads_module, "MIN_FREE_DISK_BYTES", 0)

    stdout_lines, stderr_lines, readers = [], [], []
    process = None
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "info"],
            cwd=BACKEND, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for pipe, captured in ((process.stdout, stdout_lines), (process.stderr, stderr_lines)):
            reader = threading.Thread(target=_capture_lines, args=(pipe, captured), daemon=True)
            reader.start()
            readers.append(reader)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("local API process exited before readiness")
            try:
                connection = _http_connection(port, timeout=1)
                connection.request("GET", "/health")
                response = connection.getresponse()
                response.read()
                connection.close()
                if response.status == 200:
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("local API did not become ready")

        def connect():
            db = sqlite3.connect(database, timeout=30, check_same_thread=False)
            db.row_factory = sqlite3.Row
            return db

        store = PlatformStore(connect)
        service = ManagedUploads(store, "tenant-live", "project-live", "live-client")
        yield SimpleNamespace(
            root=temp_root, media_root=media_root, database=database, port=port, base_url=base_url,
            process=process, store=store, service=service, grants=[], download_urls=[], stdout_lines=stdout_lines,
            stderr_lines=stderr_lines, log_readers=readers,
        )
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=2)
        patch.undo()


@pytest.mark.parametrize("size", [25_000_000, 100_000_000], ids=["25mb", "100mb"])
def test_live_a_content_length_upload_and_media_link_download(live_api, tmp_path, size):
    source = tmp_path / f"live-{size}.txt"
    expected = _write_pattern(source, size)
    _session, grant = _new_upload(live_api, name=source.name, size=size, sha256=expected)
    before = peak = None

    def sample_rss():
        nonlocal peak
        current = _rss_bytes(live_api.process.pid)
        if current is not None and peak is not None:
            peak = max(peak, current)

    if size == 100_000_000:
        before = _rss_bytes(live_api.process.pid)
        assert before is not None, "uvicorn RSS is unavailable on this Linux test host"
        peak = before
    status, result = _put_file(live_api, grant, source, size, sample=sample_rss if peak is not None else None)
    assert status == 200
    assert result.get("state") == "completed" and result.get("size") == size
    assert result.get("sha256") == expected and result.get("media_id")
    _assert_download_matches(live_api, _media_download_url(live_api, result["media_id"]), source, size, expected)
    print(f"case a: {size} bytes uploaded and downloaded with matching SHA-256")
    if before is not None:
        delta = peak - before
        assert delta < 64 * 1024 * 1024
        print(f"case g: uvicorn peak RSS growth {delta / (1024 * 1024):.2f} MiB")


def test_live_b_chunked_put_without_content_length(live_api, tmp_path):
    source = tmp_path / "chunked.txt"
    expected = _write_pattern(source, 1_250_000)
    session, grant = _new_upload(live_api, name=source.name, size=1_250_000, sha256=expected)
    status, result = _put_chunked(live_api, grant, _file_chunks(source, 128 * 1024))
    assert status == 200 and result.get("state") == "completed" and result.get("sha256") == expected
    assert live_api.service._final(session["id"]).stat().st_size == 1_250_000
    print("case b: chunked PUT without Content-Length committed with the declared hash")


def test_live_c_disconnect_resets_attempt_and_fresh_grant_can_retry(live_api, tmp_path):
    size = 4_000_000
    source = tmp_path / "disconnect.txt"
    expected = _write_pattern(source, size)
    session, grant = _new_upload(live_api, name=source.name, size=size, sha256=expected)
    connection = _start_put(live_api, grant, size)
    with source.open("rb") as stream:
        connection.send(stream.read(size // 2))
    _abort(connection)

    state = _wait_for_upload(
        live_api, session["id"],
        lambda row: row["state"] == "prepared" and row["received"] == 0 and row["grant_state"] == "revoked",
    )
    assert (state["state"], state["received"], state["reservation_active"], state["grant_state"]) == ("prepared", 0, 1, "revoked")
    assert not live_api.service._final(session["id"]).exists()
    fresh, _ttl = live_api.service.issue_grant(session["id"])
    live_api.grants.append(fresh)
    status, result = _put_file(live_api, fresh, source, size)
    assert status == 200 and result.get("sha256") == expected
    print("case c: abrupt disconnect reset the attempt; a fresh grant committed the retry")


def test_live_d_stalled_client_has_no_short_application_timeout(live_api, tmp_path):
    size = 4_000_000
    source = tmp_path / "stalled.txt"
    expected = _write_pattern(source, size)
    session, grant = _new_upload(live_api, name=source.name, size=size, sha256=expected)
    connection = _start_put(live_api, grant, size, timeout=10)
    with source.open("rb") as stream:
        connection.send(stream.read(size // 4))
    _wait_for_upload(live_api, session["id"], lambda row: row["grant_state"] == "in_progress")
    started = time.monotonic()
    time.sleep(2.5)
    elapsed = time.monotonic() - started
    state = _upload_state(live_api, session["id"])
    staged = live_api.service._stage(session["id"]).stat().st_size
    assert state["state"] == "prepared" and state["grant_state"] == "in_progress"
    print(f"case d: still in_progress after {elapsed:.2f}s; received={state['received']} staged={staged} bytes")
    _abort(connection)
    recovered = _wait_for_upload(
        live_api, session["id"], lambda row: row["state"] == "prepared" and row["grant_state"] == "revoked" and row["received"] == 0,
    )
    assert recovered["reservation_active"] == 1


def test_live_e_concurrent_puts_with_same_grant_have_one_winner(live_api, tmp_path):
    size = 1_000_000
    source = tmp_path / "concurrent.txt"
    expected = _write_pattern(source, size)
    session, grant = _new_upload(live_api, name=source.name, size=size, sha256=expected)
    first = _start_put(live_api, grant, size)
    with source.open("rb") as stream:
        first.send(stream.read(64 * 1024))
    _wait_for_upload(live_api, session["id"], lambda row: row["grant_state"] == "in_progress")

    second = _start_put(live_api, grant, size)
    second_status, _second_result = _read_response(second)
    second.close()
    assert second_status == 409

    with source.open("rb") as stream:
        stream.seek(64 * 1024)
        while chunk := stream.read(1024 * 1024):
            first.send(chunk)
    first_status, first_result = _read_response(first)
    first.close()
    assert first_status == 200 and first_result.get("sha256") == expected
    assert live_api.service._final(session["id"]).stat().st_size == size
    print("case e: exactly one PUT proceeded; the concurrent request received 409")


def test_live_f_chunked_body_over_declared_size_is_terminal(live_api):
    declared = 300_000
    session, grant = _new_upload(
        live_api, name="overrun.txt", size=declared, sha256=hashlib.sha256(b"x" * declared).hexdigest(),
    )
    status, _result = _put_chunked(live_api, grant, [b"x" * (declared + 1)])
    state = _upload_state(live_api, session["id"])
    assert status == 413
    assert (state["state"], state["reservation_active"], state["grant_state"], state["media_id"]) == ("failed", 0, "revoked", None)
    assert not live_api.service._final(session["id"]).exists()
    print("case f: oversized chunked body returned 413 and committed no media")


def test_live_item2_nginx_proxy_locations_when_installed(live_api, tmp_path):
    nginx = shutil.which("nginx")
    if nginx is None:
        pytest.skip("nginx is not installed; proxy check is not applicable")

    nginx_root = tmp_path / "nginx"
    logs = nginx_root / "logs"
    html = nginx_root / "html"
    client_body = nginx_root / "client-body"
    proxy_temp = nginx_root / "proxy-temp"
    for directory in (logs, html, client_body, proxy_temp):
        directory.mkdir(parents=True, exist_ok=True)
    proxy_port = _free_port()
    access_log = logs / "access.log"
    config = nginx_root / "nginx.conf"
    config.write_text(f'''worker_processes 1;
pid {nginx_root / "nginx.pid"};
error_log stderr notice;
lock_file {nginx_root / "nginx.lock"};
events {{ worker_connections 128; }}
http {{
    map $request_uri $request_class {{ ~^/api/media/u/ UPLOAD; default API; }}
    log_format safe '$status $request_class';
    access_log {access_log} safe;
    client_body_temp_path {client_body};
    proxy_temp_path {proxy_temp};
    server {{
        listen 127.0.0.1:{proxy_port};
        root {html};
        location ^~ /api/media/u/ {{
            client_max_body_size 250m;
            client_body_timeout 600s;
            proxy_request_buffering off;
            proxy_send_timeout 600s;
            proxy_read_timeout 600s;
            error_log stderr crit;
            proxy_pass http://127.0.0.1:{live_api.port};
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
        }}
        location /api/ {{
            proxy_pass http://127.0.0.1:{live_api.port};
            proxy_read_timeout 150s;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
        }}
    }}
}}
''', encoding="utf-8")
    checked = subprocess.run([nginx, "-t", "-p", str(nginx_root) + "/", "-c", str(config)], capture_output=True, timeout=15)
    assert checked.returncode == 0, "nginx configuration validation failed"

    stdout_lines, stderr_lines, readers = [], [], []
    process = subprocess.Popen(
        [nginx, "-p", str(nginx_root) + "/", "-c", str(config), "-g", "daemon off;"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    for pipe, captured in ((process.stdout, stdout_lines), (process.stderr, stderr_lines)):
        reader = threading.Thread(target=_capture_lines, args=(pipe, captured), daemon=True)
        reader.start()
        readers.append(reader)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("temporary nginx exited before readiness")
            try:
                with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("temporary nginx did not become ready")

        normal = _http_connection(proxy_port)
        normal.putrequest("POST", "/api/large-body-check")
        normal.putheader("Content-Length", str(2 * 1024 * 1024))
        normal.endheaders()
        normal_response = normal.getresponse()
        normal_response.read()
        normal.close()
        assert normal_response.status == 413

        size = 100_000_000
        source = tmp_path / "nginx-100mb.txt"
        expected = _write_pattern(source, size)
        session, grant = _new_upload(live_api, name=source.name, size=size, sha256=expected)
        status, result = _put_file(live_api, grant, source, size, port=proxy_port)
        assert status == 200 and result.get("sha256") == expected and result.get("size") == size
        time.sleep(0.05)
        access = access_log.read_text(encoding="utf-8", errors="replace") if access_log.exists() else ""
        if "/api/media/u/" in access or any(token in access for token in live_api.grants):
            pytest.fail("nginx access log contained an upload request path or grant token")
        assert "UPLOAD" in access
        assert live_api.service._final(session["id"]).stat().st_size == size
        print("case nginx: /api/ body limit returned 413; 100 MB upload passed; access log omitted the URI")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=2)
        captured = "".join(stdout_lines + stderr_lines)
        if any(value in captured for value in _sensitive_values(live_api)):
            pytest.fail("nginx process output contained an upload grant token")




def test_live_item3_smoke_tool_interrupt_retry_and_download(live_api, tmp_path):
    size = 2_000_000
    source = tmp_path / "expected-smoke.txt"
    expected = _write_pattern(source, size, TEXT_PATTERN)
    session, first_grant = _new_upload(live_api, name=source.name, size=size, sha256=expected)
    tool = REPO / "scripts" / "direct_upload_smoke.py"

    def run_tool(grant, *, interrupt=None, download_url=None):
        environment = os.environ.copy()
        environment["LYNEWRIGHT_PUT_URL"] = f"{live_api.base_url}/api/media/u/{grant}"
        if download_url:
            environment["LYNEWRIGHT_DOWNLOAD_URL"] = download_url
        else:
            environment.pop("LYNEWRIGHT_DOWNLOAD_URL", None)
        command = [sys.executable, str(tool), "--generate-bytes", str(size), "--content-type", "text/plain", "--timeout", "60"]
        if interrupt is not None:
            command.extend(("--interrupt-at-percent", str(interrupt)))
        result = subprocess.run(command, cwd=REPO, env=environment, capture_output=True, text=True, timeout=90, check=False)
        if grant in result.stdout + result.stderr:
            pytest.fail("smoke tool output contained a grant token")
        return result

    interrupted = run_tool(first_grant, interrupt=50)
    if interrupted.returncode != 0 or "PASS: intentional interrupted upload" not in interrupted.stdout:
        pytest.fail("smoke tool did not complete its requested interrupt check")
    state = _wait_for_upload(
        live_api, session["id"],
        lambda row: row["state"] == "prepared" and row["received"] == 0 and row["grant_state"] == "revoked",
    )
    assert state["reservation_active"] == 1 and not live_api.service._final(session["id"]).exists()

    retry_grant, _ttl = live_api.service.issue_grant(session["id"])
    live_api.grants.append(retry_grant)
    uploaded = run_tool(retry_grant)
    if uploaded.returncode != 0:
        pytest.fail("smoke tool retry upload failed")
    with live_api.store.connection() as db:
        row = db.execute("SELECT media_id FROM managed_upload_sessions WHERE id=?", (session["id"],)).fetchone()
    media_id = row["media_id"]
    if not media_id or f"media_id: {media_id}" not in uploaded.stdout or f"sha256: {expected}" not in uploaded.stdout or f"size: {size}" not in uploaded.stdout:
        pytest.fail("smoke tool omitted the committed upload result fields")

    download_url = _media_download_url(live_api, media_id)
    replay = run_tool(retry_grant, download_url=download_url)
    if replay.returncode != 0 or "PASS: full download bytes match the source" not in replay.stdout:
        pytest.fail("smoke tool download verification failed")
    print("case item 3: generated upload, deliberate interrupt, fresh-grant retry, full download, and three ranges passed")
def test_live_h_grant_tokens_are_absent_from_server_logs(live_api):
    time.sleep(0.05)
    captured = "".join(live_api.stdout_lines + live_api.stderr_lines)
    if any(value in captured for value in _sensitive_values(live_api)):
        pytest.fail("an upload or download credential appeared in captured server output")
    assert live_api.grants
    print(f"case h: checked {len(live_api.grants)} grants and {len(live_api.download_urls)} media links; none appeared in server output")


@pytest.mark.large_upload
def test_live_slow_nginx_timeout_and_stale_grant_recovery(live_api, request, tmp_path):
    if "large_upload" not in request.config.getoption("-m"):
        pytest.skip("select the five-second nginx check with -m 'live_socket and large_upload'")
    nginx = shutil.which("nginx")
    if nginx is None:
        pytest.skip("nginx is not installed; slow proxy timeout check is not applicable")

    nginx_root = tmp_path / "nginx-slow"
    logs = nginx_root / "logs"
    client_body = nginx_root / "client-body"
    proxy_temp = nginx_root / "proxy-temp"
    for directory in (logs, client_body, proxy_temp):
        directory.mkdir(parents=True, exist_ok=True)
    proxy_port = _free_port()
    config = nginx_root / "nginx.conf"
    config.write_text(f'''worker_processes 1;
pid {nginx_root / "nginx.pid"};
error_log stderr notice;
lock_file {nginx_root / "nginx.lock"};
events {{ worker_connections 128; }}
http {{
    access_log off;
    client_body_temp_path {client_body};
    proxy_temp_path {proxy_temp};
    server {{
        listen 127.0.0.1:{proxy_port};
        client_max_body_size 250m;
        location ^~ /api/media/u/ {{
            client_body_timeout 5s;
            proxy_request_buffering off;
            proxy_send_timeout 30s;
            proxy_read_timeout 30s;
            proxy_pass http://127.0.0.1:{live_api.port};
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
        }}
    }}
}}
''', encoding="utf-8")
    checked = subprocess.run([nginx, "-t", "-p", str(nginx_root) + "/", "-c", str(config)], capture_output=True, timeout=15)
    assert checked.returncode == 0, "temporary nginx configuration validation failed"

    size = 25_000_000
    session, grant = _new_upload(live_api, name="nginx-stall.txt", size=size, sha256="0" * 64)
    upload_url = f"http://127.0.0.1:{proxy_port}/api/media/u/{grant}"
    stdout_lines, stderr_lines, readers = [], [], []
    process = subprocess.Popen(
        [nginx, "-p", str(nginx_root) + "/", "-c", str(config), "-g", "daemon off;"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    for pipe, captured in ((process.stdout, stdout_lines), (process.stderr, stderr_lines)):
        reader = threading.Thread(target=_capture_lines, args=(pipe, captured), daemon=True)
        reader.start()
        readers.append(reader)
    status, error_type, elapsed = None, None, None
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("temporary nginx exited before readiness")
            try:
                with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("temporary nginx did not become ready")

        connection = _start_put(live_api, grant, size, port=proxy_port, timeout=20)
        connection.send(b"x" * 64 * 1024)
        _wait_for_upload(live_api, session["id"], lambda row: row["grant_state"] == "in_progress")
        started = time.monotonic()
        try:
            response = connection.getresponse()
            status = response.status
            response.read()
        except (OSError, http.client.HTTPException) as exc:
            error_type = type(exc).__name__
        finally:
            connection.close()
        elapsed = time.monotonic() - started
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=2)
        captured = "".join(stdout_lines + stderr_lines)
        if grant in captured or upload_url in captured:
            pytest.fail("temporary proxy output contained an upload credential")

    elapsed_text = f"{elapsed:.2f}s" if elapsed is not None else "unmeasured"
    client_result = str(status) if status is not None else f"{error_type} (no HTTP status)"
    print(f"case slow: nginx cut the stalled PUT after {elapsed_text}; client_result={client_result}")
    if elapsed is None or not 4 <= elapsed < 15:
        pytest.fail("nginx did not cut the stalled request at its five-second client-body timeout")
    if status != 408 and (status is not None or error_type not in {"RemoteDisconnected", "ConnectionResetError"}):
        pytest.fail("the client did not receive an expected nginx timeout result")
    retryable = _wait_for_upload(
        live_api, session["id"],
        lambda row: row["state"] == "prepared" and row["received"] == 0 and row["grant_state"] == "revoked",
    )
    assert (retryable["state"], retryable["received"], retryable["reservation_active"], retryable["grant_state"]) == ("prepared", 0, 1, "revoked")
    if grant in "".join(live_api.stdout_lines + live_api.stderr_lines):
        pytest.fail("API process output contained an upload grant token")

    now = [time.time()]
    stale_service = ManagedUploads(live_api.store, "tenant-live", "project-live", "live-client", now=lambda: now[0])
    stale = stale_service.begin(name="stale-attempt.txt", size=1, sha256=hashlib.sha256(b"x").hexdigest(),
                                content_type="text/plain", idempotency_key="slow-stale-grant-001", transport="https")
    stale_grant, _ttl = stale_service.issue_grant(stale["id"])
    stale_hash = hashlib.sha256(stale_grant.encode()).hexdigest()
    stale_service.claim_grant(stale_hash)
    now[0] += uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 1
    ManagedUploads.recover(live_api.store, now=lambda: now[0], grace_seconds=0, verify_completed_https=False)
    with live_api.store.connection() as db:
        stale_row = db.execute("SELECT state,reservation_active FROM managed_upload_sessions WHERE id=?", (stale["id"],)).fetchone()
        stale_state = db.execute("SELECT state FROM managed_upload_grants WHERE upload_id=?", (stale["id"],)).fetchone()[0]
    assert (stale_row["state"], stale_row["reservation_active"], stale_state) == ("prepared", 1, "issued")
    print(f"case slow: recover released a stale in-progress grant at +{uploads_module.STALE_HTTPS_ATTEMPT_SECONDS + 1}s")
