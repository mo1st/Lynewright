# SPDX-License-Identifier: AGPL-3.0-or-later
"""Carries requests from the server to the apps, and the answers back. Each call has its own thread."""
from __future__ import annotations

import base64
import http.client
import json
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from execution_contracts.apps import AppAnswer, AppCall, AppPlan, MAX_CALL_BYTES

from .build import Builder
from .client import Client, ServerAway, ServerRefused
from .command_jobs import CommandJobs
from .door import DoorClosed, DoorConnection, Limit
from .journal import Journal
from .run import ALIVE, Runner

INLINE = 256_000
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade", "content-length"}


class CallFailed(Exception):
    def __init__(self, status: int, code: str, text: str):
        super().__init__(text)
        self.status, self.code = status, code


class Calls:
    def __init__(self, client: Client, journal: Journal, runner: Runner, builder: Builder, jobs: CommandJobs, together: int):
        self.client, self.journal, self.runner, self.builder, self.jobs = client, journal, runner, builder, jobs
        self.slots = threading.BoundedSemaphore(together)
        self.pool = ThreadPoolExecutor(together, thread_name_prefix="call")

    def loop(self, stopping: threading.Event, wait: int, pause: Callable[[Exception | None], None]) -> None:
        """Takes the next call only when there is a free place for it."""
        while not stopping.is_set():
            if not self.slots.acquire(timeout=1):
                continue
            taken = False
            try:
                claimed = self.client.claim_call(wait)
                pause(None)
                if claimed:
                    taken = True
                    self.pool.submit(self._one, *claimed)
            except (ServerAway, ServerRefused, ValueError, RuntimeError) as exc:
                if not stopping.is_set():
                    pause(exc)
            finally:
                if not taken:
                    self.slots.release()

    def _one(self, call: AppCall, lease_id: str) -> None:
        try:
            try:
                status, headers, body = self.carry_out(call, lease_id)
                code = ""
            except CallFailed as exc:
                status, code, headers = exc.status, exc.code, {"content-type": "application/json"}
                body = json.dumps({"detail": str(exc)}).encode()
            if len(body) > MAX_CALL_BYTES:
                status, code, headers = 502, "answer_too_large", {"content-type": "application/json"}
                body = json.dumps({"detail": f"The answer of the app is larger than {MAX_CALL_BYTES // 1_000_000} MB."}).encode()
            if len(body) > INLINE:
                self.client.answer_body(call.call_id, lease_id, body)
            self.client.answer(lease_id, AppAnswer(
                call_id=call.call_id, status=status, headers=headers, body_bytes=len(body), error_code=code,
                body_base64=base64.b64encode(body).decode() if len(body) <= INLINE else ""))
        except (ServerAway, ServerRefused):
            pass  # Nobody waits for the answer any more. The server never sends the call twice.
        except Exception:  # noqa: BLE001 - one call must never stop the others
            traceback.print_exc()
        finally:
            self.slots.release()

    def carry_out(self, call: AppCall, lease_id: str = "") -> tuple[int, dict[str, str], bytes]:
        app = self.journal.app(call.app_id)
        if app is None:
            raise CallFailed(404, "app_unknown", "This computer does not know the app.")
        if call.action == "logs":
            instance = json.loads(app["instance_json"])
            text = self.runner.logs(instance.get("container", ""), call.lines, self.runner.hidden.get(call.app_id, []), 2_000_000)
            return 200, {"content-type": "text/plain; charset=utf-8"}, text.encode()
        plan = AppPlan.model_validate_json(app["plan_json"])
        if call.action == "help":
            text = self.builder.help(plan, app["image_id"].removeprefix("sha256:"), list(call.words),
                                     name=f"{self.runner.settings.name_prefix}-h-{call.call_id[4:16]}")
            return 200, {"content-type": "text/plain; charset=utf-8"}, text.encode()
        if app["desired"] != "running" or app["state"] not in ALIVE:
            raise CallFailed(503, "app_not_running", app["error"] or "The app is not running.")
        body = b""
        if call.body_base64:
            body = base64.b64decode(call.body_base64, validate=True)
        elif call.body_bytes:
            body = self.client.call_body(call.call_id, lease_id)
        if len(body) != call.body_bytes:
            raise CallFailed(502, "body_incomplete", "The request did not arrive completely.")
        if plan.kind == "command":
            return self.jobs.answer(app, call, body)
        if plan.kind != "service":
            raise CallFailed(409, "app_takes_no_requests", "This app runs in the background and takes no requests.")
        return self.ask(app, plan, call, body)

    def ask(self, app: dict, plan: AppPlan, call: AppCall, body: bytes) -> tuple[int, dict[str, str], bytes]:
        """One request to a running service. Streams are read until they end or the time is over."""
        headers = {name: value for name, value in call.headers.items() if name.lower() not in HOP and name.isascii()}
        if not any(name.lower() == "host" for name in headers):
            headers["Host"] = f"localhost:{plan.port}"
        if body or call.method in {"POST", "PUT", "PATCH"}:
            headers["Content-Length"] = str(len(body))
        headers["Connection"] = "close"
        data = bytearray()
        response: http.client.HTTPResponse | None = None
        with Limit(call.timeout_seconds) as limit:  # For everything together; the socket alone only limits each read.
            connection = DoorConnection(self.runner.door(json.loads(app["instance_json"])), call.timeout_seconds, limit)
            try:
                connection.request(call.method, call.path, body=body or None, headers=headers)
                response = connection.getresponse()
                while len(data) <= MAX_CALL_BYTES and (chunk := response.read1(65_536)):
                    data += chunk
                if limit.over:  # Then the end of the answer is ours and not that of the app.
                    raise TimeoutError
            except (OSError, http.client.HTTPException, ValueError) as exc:
                if isinstance(exc, DoorClosed) and not limit.over:
                    self.runner.look_now.set()
                    raise CallFailed(503, "app_not_answering", "The app does not accept connections now.") from None
                if not limit.over and not isinstance(exc, TimeoutError):
                    raise CallFailed(502, "app_answer_broken", f"The app ended the connection without a usable answer ({type(exc).__name__}).") from None
                stream = response is not None and response.headers.get_content_type() == "text/event-stream"
                if not (stream and data):
                    raise CallFailed(504, "app_timeout", f"The app did not answer within {call.timeout_seconds} seconds.") from None
            finally:
                connection.close()
        kept: dict[str, str] = {}
        for name, value in response.headers.items():  # type: ignore[union-attr]
            if name.lower() in HOP or len(kept) >= 32 and name.lower() not in kept or len(value) > 8000:
                continue
            key = name.lower()
            if key not in kept:
                kept[key] = value
            elif key != "set-cookie":
                kept[key] += ", " + value
        return response.status, kept, bytes(data)  # type: ignore[union-attr]

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


__all__ = ["CallFailed", "Calls"]
