from __future__ import annotations

import io
import urllib.error
import threading
import urllib.request
from email.message import Message
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from app.services.social.adapters import base
from app.services.social.adapters.meta_common import step_result
from app.services.social.adapters.youtube import YouTubeAdapter


class TrackingStream(io.BytesIO):
    def __init__(self, data: bytes):
        super().__init__(data)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class FakeResponse:
    def __init__(self, status=200, headers=None, body=b"ok"):
        self.status = status
        self.headers = headers or {}
        self.body = body

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]

    def close(self):
        pass


def test_step_result_defaults():
    result = base.StepResult("processing")
    assert result.remote_upload_id is None
    assert result.remote_post_id is None
    assert result.verified is False
    assert result.detail == {}


def test_urllib_client_refuses_http_urls(monkeypatch):
    monkeypatch.setattr(base, "_open", lambda *args, **kwargs: pytest.fail("opener must not be called"))
    with pytest.raises(ValueError, match="HTTPS URL required"):
        base.UrllibHttpClient().request("GET", "http://example.test")


def test_urllib_client_streams_body_in_bounded_chunks(monkeypatch):
    payload = b"x" * (1024 * 1024 + 17)
    stream = TrackingStream(payload)
    received = []

    def opener(request, *, timeout):
        assert request.get_header("Content-length") == str(len(payload))
        received.extend(request.data)
        return FakeResponse()

    monkeypatch.setattr(base, "_open", opener)
    result = base.UrllibHttpClient().request(
        "PUT", "https://example.test/upload", headers={"Content-Length": str(len(payload))}, data=stream,
    )

    assert result.status == 200
    assert b"".join(received) == payload
    assert stream.read_sizes and max(stream.read_sizes) <= 1024 * 1024


def test_urllib_client_returns_http_404_response(monkeypatch):
    def opener(request, *, timeout):
        headers = Message()
        headers["Content-Type"] = "text/plain"
        raise urllib.error.HTTPError(
            request.full_url, 404, "Not Found", headers, io.BytesIO(b"missing"),
        )

    monkeypatch.setattr(base, "_open", opener)
    result = base.UrllibHttpClient().request("GET", "https://example.test/missing")

    assert isinstance(result, base.HttpResponse)
    assert (result.status, result.body) == (404, b"missing")


def test_meta_and_youtube_steps_use_real_step_result():
    class Http:
        def request(self, *args, **kwargs):
            return base.HttpResponse(
                200, {},
                b'{"items":[{"status":{"uploadStatus":"uploaded"},"processingDetails":{"processingStatus":"processing"}}]}',
            )

    class Credentials:
        def get(self, ref):
            return {"access_token": "token", "refresh_token": "refresh", "expires_at": 10_000}

    meta = step_result(state="processing")
    youtube = YouTubeAdapter(Http(), Credentials(), client_id_ref="client", now=lambda: 0)
    youtube_step = youtube.advance(
        SimpleNamespace(remote_post_id="video-id", remote_upload_id=None),
        SimpleNamespace(credential_ref="account"),
    )

    assert type(meta) is base.StepResult
    assert type(youtube_step) is base.StepResult
    assert (meta.state, youtube_step.state) == ("processing", "processing")


@pytest.fixture()
def platform():
    """A loopback server standing in for a platform; it notes every path and token it receives."""
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/unfinished":
                self.send_response(308)
                self.send_header("Range", "bytes=0-99")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/cut-off":
                self.send_response(200)
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b"{")
                self.close_connection = True
            else:
                body = b"x" * 70_000
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str) -> base.HttpResponse:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}", headers={"Authorization": "Bearer secret"},
        )
        try:
            return base._http_response(base._open(request, timeout=10))
        except urllib.error.HTTPError as response:
            return base._http_response(response)

    yield get, seen
    server.shutdown()
    server.server_close()
    thread.join(5)


def test_a_redirect_is_never_followed(platform):
    get, seen = platform
    with pytest.raises(base.RedirectRefused):
        get("/moved")
    assert seen == [("/moved", "Bearer secret")]


def test_an_unfinished_upload_is_still_an_answer(platform):
    get, _seen = platform
    answer = get("/unfinished")
    assert (answer.status, answer.headers["Range"]) == (308, "bytes=0-99")


def test_an_answer_over_the_limit_is_refused(platform, monkeypatch):
    get, _seen = platform
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_RESPONSE_MAX_BYTES", "70000")
    assert len(get("/large").body) == 70_000
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_RESPONSE_MAX_BYTES", "69999")
    with pytest.raises(base.ResponseTooLarge):
        get("/large")


def test_an_answer_that_breaks_off_is_a_lost_connection_not_an_empty_answer(platform):
    get, _seen = platform
    with pytest.raises(IncompleteRead):
        get("/cut-off")
