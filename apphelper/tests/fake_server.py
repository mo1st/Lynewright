# SPDX-License-Identifier: AGPL-3.0-or-later
"""The server side of the helper protocol, in memory. For tests, and to try the helper without Lynewright.

    python -m apphelper.tests.fake_server 8765
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import select
import socket
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from execution_contracts.apps import AppAnswer, AppCall, AppHelperCapabilities, AppOrder, AppPlan, AppReport, plan_sha256

TOKEN = "dwt_" + "t" * 40
HELPER = "dw_" + "a" * 32
BASE = "/api/app-helper/v1"


def new_id(kind: str) -> str:
    return kind + secrets.token_hex(12)


def pack(files: dict[str, str | bytes]) -> bytes:
    """A source archive as the server makes it."""
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            item = tarfile.TarInfo(name)
            item.size, item.mode = len(data), 0o644
            archive.addfile(item, io.BytesIO(data))
    return target.getvalue()


class FakeServer:
    def __init__(self, port: int = 0):
        self.lock = threading.Condition()
        self.orders: list[dict] = []
        self.taken: dict[str, dict] = {}
        self.calls: list[dict] = []
        self.answers: dict[str, dict] = {}
        self.bodies: dict[str, bytes] = {}
        self.sources: dict[str, bytes] = {}
        self.secrets: dict[str, dict[str, str]] = {}
        self.wanted: dict[str, dict] = {}
        self.reports: list[AppReport] = []
        self.capabilities: AppHelperCapabilities | None = None
        self.tickets: dict[str, str] = {}
        self.public: set[str] = set()
        self.modes: dict[str, str] = {}
        self.gone: set[str] = set()
        self.lease_seconds = 30.0
        self.code = "try-me"
        self.away = False
        self.closing = False
        self.http = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self.http.daemon_threads = True
        self.port = self.http.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.closing = True
        with self.lock:
            self.lock.notify_all()
        self.http.shutdown()
        self.http.server_close()

    # --- what a test does

    def app(self, slug: str, files: dict[str, str | bytes], plan: AppPlan, values: dict[str, str] | None = None) -> dict:
        source = pack(files)
        app = {"app_id": new_id("app_"), "slug": slug, "secrets": values or {}}
        self.version(app, files, plan, source=source)
        return app

    def version(self, app: dict, files: dict[str, str | bytes], plan: AppPlan, *, source: bytes | None = None) -> None:
        source = source or pack(files)
        app.update(version_id=new_id("apv_"), plan=plan, source=source, image_id="")

    def order(self, app: dict, action: str, **changes: Any) -> str:
        order = AppOrder(order_id=new_id("apo_"), action=action, app_id=app["app_id"], version_id=app["version_id"], project_id="project",
                         slug=app["slug"], plan=app["plan"], plan_sha256=plan_sha256(app["plan"]), source_sha256=hashlib.sha256(app["source"]).hexdigest(),
                         source_bytes=len(app["source"]), image_id=app["image_id"] if action != "build" else "", **changes)
        with self.lock:
            self.sources[order.order_id], self.secrets[order.order_id] = app["source"], app["secrets"]
            if action in {"start", "restart"}:
                self.wanted[app["app_id"]] = {"app_id": app["app_id"], "version_id": app["version_id"], "image_id": app["image_id"],
                                              "plan_sha256": order.plan_sha256, "desired": "running", "slug": app["slug"]}
            elif action == "stop":
                self.wanted.setdefault(app["app_id"], {"app_id": app["app_id"]})["desired"] = "stopped"
            elif action == "remove":
                self.wanted.pop(app["app_id"], None)
            self.orders.append(order.model_dump(mode="json"))
            self.lock.notify_all()
        return order.order_id

    def until(self, test: Callable[[], Any], seconds: float, what: str = "") -> Any:
        end = time.monotonic() + seconds
        with self.lock:
            while not (found := test()):
                left = end - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"Not seen in {seconds:g} seconds: {what}. Last reports: {[(r.state, r.error_code, r.error[:200]) for r in self.reports[-4:]]}")
                self.lock.wait(min(left, 0.5))
            return found

    def result(self, order_id: str, states: set[str], seconds: float) -> AppReport:
        return self.until(lambda: next((item for item in self.reports if item.order_id == order_id and item.state in states), None), seconds,
                          f"{states} of {order_id}")

    def build(self, app: dict, seconds: float = 240) -> AppReport:
        report = self.result(self.order(app, "build"), {"built", "failed"}, seconds)
        app["image_id"] = report.image_id
        return report

    def start(self, app: dict, seconds: float = 90, action: str = "start") -> AppReport:
        return self.result(self.order(app, action), {"running", "failed", "stopped"}, seconds)

    def call(self, app: dict, path: str = "/", *, seconds: float = 40, body: bytes = b"", **fields: Any) -> tuple[AppAnswer, bytes]:
        inline = len(body) <= 256_000
        call = AppCall(call_id=new_id("apc_"), app_id=app["app_id"], path=path, body_bytes=len(body),
                       body_base64=base64.b64encode(body).decode() if inline else "", **fields)
        with self.lock:
            self.bodies[call.call_id] = body
            self.calls.append(call.model_dump(mode="json"))
            self.lock.notify_all()
        answer = AppAnswer.model_validate(self.until(lambda: self.answers.get(call.call_id), seconds, f"answer of {path}"))
        content = base64.b64decode(answer.body_base64) or self.bodies.get(call.call_id + ":answer", b"")
        assert len(content) == answer.body_bytes
        return answer, content

    # --- the protocol

    def reply(self, method: str, path: str, headers: Any, body: bytes, connection: socket.socket) -> tuple[int, Any]:
        if self.away:
            return 503, {"detail": "The server is away."}
        if path == BASE + "/enrol":
            with self.lock:
                good = json.loads(body).get("code") == self.code
                self.code = ""
            return (200, {"token": TOKEN, "helper_id": HELPER}) if good else (404, {"detail": "This code was used already or is too old."})
        if headers.get("Authorization") != "Bearer " + TOKEN:
            return 401, {"detail": "The sign-in of this computer is not valid."}
        if not path.startswith(BASE):
            return 404, {}
        path = path.removeprefix(BASE)
        value = json.loads(body) if method == "POST" and body else {}
        with self.lock:
            if path == "/capabilities":
                self.capabilities = AppHelperCapabilities.model_validate(value)
                self.lock.notify_all()
                return 200, {"accepted": True}
            if path == "/orders/claim":
                row = self._wait(self.orders, value, connection)
                if row is None:
                    return 200, {"order": None, "lease_id": "", "lease_until": 0}
                lease = secrets.token_hex(8)
                self.taken[row["order_id"]] = {"lease": lease, "order": row}
                return 200, {"order": row, "lease_id": lease, "lease_until": time.time() + self.lease_seconds}
            if path == "/calls/claim":
                row = self._wait(self.calls, value, connection)
                return 200, {"call": row, "lease_id": "lease" if row else ""}
            if path == "/reports":
                for item in value["reports"]:
                    self.reports.append(AppReport.model_validate(item))
                self.lock.notify_all()
                return 200, {"recorded": len(value["reports"])}
            if path == "/wanted":
                return 200, {"apps": [{**item, "open_mode": self.modes.get(item.get("slug", ""), "")} for item in self.wanted.values() if item.get("version_id")],
                             "gone": sorted(self.gone & set(value.get("visitors", [])))}
            if path == "/tickets/check":
                slug, ticket = value["slug"], value["ticket"]
                allowed = slug in self.public or bool(ticket) and self.tickets.pop(ticket, "") == slug
                return 200, {"allowed": allowed, "session_seconds": 600 if allowed else 0, "app_id": "", "person": "user:7" if allowed and ticket else ""}
            if match := re.fullmatch(r"/orders/(\w+)/(lease|source|secrets)", path):
                order, what = self.taken.get(match[1]), match[2]
                lease = headers.get("X-App-Lease") if what == "source" else value.get("lease_id")
                good = order is not None and order["lease"] == lease
                if what == "lease":
                    return 200, {"active": good, "lease_until": time.time() + self.lease_seconds if good else 0}
                if not good:
                    return 409, {"detail": "This work was cancelled or given out again."}
                return 200, self.sources[match[1]] if what == "source" else {"values": self.secrets[match[1]]}
            if match := re.fullmatch(r"/calls/(\w+)/(body|answer-body|answer)", path):
                if match[2] == "body":
                    return 200, self.bodies[match[1]]
                if match[2] == "answer-body":
                    self.bodies[match[1] + ":answer"] = body
                    return 200, {"recorded": True}
                self.answers[match[1]] = value["answer"]
                self.lock.notify_all()
                return 200, {"recorded": True}
        return 404, {}

    def cancel(self, order_id: str) -> None:
        with self.lock:
            self.taken.pop(order_id, None)

    def _wait(self, rows: list[dict], value: dict, connection: socket.socket) -> dict | None:
        until = time.monotonic() + min(int(value.get("wait_seconds", 0)), 25)
        while not rows and not self.closing and not self.away and time.monotonic() < until:
            self.lock.wait(0.5)
        if select.select([connection], [], [], 0)[0]:
            return None  # The helper went away while it waited; work must not go to nobody.
        return rows.pop(0) if rows else None

    def _handler(server) -> type[BaseHTTPRequestHandler]:  # noqa: N805
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _any(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, value = server.reply(self.command, self.path, self.headers, body, self.connection)
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            do_GET = do_POST = do_PUT = _any

            def log_message(self, *_arguments: Any) -> None:
                pass

        return Handler


if __name__ == "__main__":
    fake = FakeServer(int(sys.argv[1]) if len(sys.argv) > 1 else 0)
    print(f"LYNEWRIGHT_APP_HELPER_API_URL={fake.url}\nLYNEWRIGHT_APP_HELPER_TOKEN={TOKEN}\nLYNEWRIGHT_APP_HELPER_ID={HELPER}", flush=True)
    try:
        while True:
            time.sleep(1)
            while fake.reports:
                print(fake.reports.pop(0).model_dump_json(), flush=True)
    except KeyboardInterrupt:
        fake.close()
