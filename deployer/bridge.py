"""Per-runtime Unix socket relay, restricted to the runner protocol and token."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import hmac
import http.client
import os
from pathlib import Path
import re
import socket
import socketserver
import stat
import threading
import urllib.error
import urllib.request


_ROUTE = re.compile(r"^/api/runner/v1/(?:claim|heartbeat|ready|[A-Za-z0-9_-]+/(?:complete|fail)|invocations/[A-Za-z0-9_-]+/(?:sdk|artifacts|media/[A-Za-z0-9_-]+/link(?:\?ttl_seconds=[0-9]+)?))$")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs): return None


class LocalOriginHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        if self._tunnel_host:
            raise OSError("The local control-plane route cannot use a tunnel.")
        sock=socket.create_connection(("127.0.0.1",self.port),self.timeout,self.source_address)
        try:
            self.sock=self._context.wrap_socket(sock,server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class LocalOriginHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(LocalOriginHTTPSConnection,request,context=self._context)


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    max_children = 8
    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)
    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try: super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise
    def process_request_thread(self, request, client_address):
        try: super().process_request_thread(request, client_address)
        finally: self.slots.release()


class RunnerBridge:
    def __init__(self, path: Path, *, api_url: str, runner_token: str, local_origin: bool = False):
        self.path = path
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise RuntimeError("Runner relay path is not an owned socket.")
            path.unlink()
        outer = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def log_message(self, *_args): pass
            def setup(self):
                super().setup()
                self.connection.settimeout(155)
            def send_error(self, code, *_args, **_kwargs):
                try:
                    self.send_response(code); self.send_header("Content-Length", "0"); self.end_headers()
                except OSError:
                    pass  # A disconnected runtime needs no second response.
            def do_GET(self): self.forward()
            def do_POST(self): self.forward()
            def forward(self):
                if not _ROUTE.fullmatch(self.path) or not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + runner_token):
                    self.send_error(403); return
                if self.headers.get("Transfer-Encoding"):
                    self.send_error(400); return
                lengths = self.headers.get_all("Content-Length") or ["0"]
                if len(lengths) != 1 or not lengths[0].isdigit() or int(lengths[0]) > 8_000_000:
                    self.send_error(413); return
                length = int(lengths[0])
                body = self.rfile.read(length) if length else None
                if body is not None and len(body) != length:
                    self.send_error(400); return
                headers = {"Authorization": "Bearer " + runner_token}
                for key in ("Content-Type", "X-Filename"):
                    if value := self.headers.get(key): headers[key] = value
                req = urllib.request.Request(api_url.rstrip("/") + self.path, data=body, headers=headers, method=self.command)
                try:
                    handlers=[NoRedirect(), urllib.request.ProxyHandler({})]
                    if local_origin:
                        handlers.append(LocalOriginHTTPSHandler())
                    opener = urllib.request.build_opener(*handlers)
                    with opener.open(req, timeout=145) as response:
                        data = response.read(8_000_001)
                        if len(data) > 8_000_000: self.send_error(502); return
                        self.send_response(response.status)
                        self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers(); self.wfile.write(data)
                except urllib.error.HTTPError as exc: self.send_error(exc.code if 400 <= exc.code <= 599 else 502)
                except (OSError, ValueError): self.send_error(502)
        self.server = UnixServer(str(path), Handler)
        path.chmod(0o666)  # Only this socket is mounted, inside a private 0700 host directory.
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown(); self.server.server_close()
