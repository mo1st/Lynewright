# SPDX-License-Identifier: AGPL-3.0-or-later
"""The helper calls the server; the server never calls the helper. See "Helper protocol" in docs/architecture/apps.md."""
from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from execution_contracts.apps import AppAnswer, AppCall, AppHelperCapabilities, AppOrder, AppReport, MAX_CALL_BYTES

BASE = "/api/app-helper/v1"
VISITORS = 1000  # The most the server takes in one question.
MAX_JSON = 4_000_000


class ServerRefused(RuntimeError):
    """The server answered with an error that waiting does not repair."""

    def __init__(self, status: int, text: str):
        super().__init__(f"The server answered {status}. {text[:300]}")
        self.status = status


class ServerAway(RuntimeError):
    """No useful answer: no connection, a timeout, or the server is busy."""

    def __init__(self, text: str, pause: float = 0):
        super().__init__(text)
        self.pause = pause


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_arguments):
        return None  # The token is never sent to another address.


class Client:
    def __init__(self, api_url: str, token: str, *, timeout: float = 30):
        self.base, self._token, self.timeout = api_url.rstrip("/") + BASE, token, timeout
        self.opener = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}))
        self.reachable = threading.Event()

    def _send(self, method: str, path: str, body: bytes | None = None, *, headers: dict[str, str] | None = None,
              timeout: float | None = None):
        request = urllib.request.Request(self.base + path, data=body, method=method, headers={
            "Authorization": "Bearer " + self._token, "User-Agent": "lynewright-app-helper", **(headers or {})})
        try:
            response = self.opener.open(request, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            with exc:
                text = exc.read(2000).decode("utf-8", "replace")
                wait = exc.headers.get("Retry-After", "")
            if exc.code in {408, 425, 429} or exc.code >= 500:
                raise ServerAway(f"The server answered {exc.code}.", float(wait) if wait.isdigit() else 0) from None
            self.reachable.set()
            raise ServerRefused(exc.code, text) from None
        except (OSError, ValueError) as exc:
            self.reachable.clear()
            raise ServerAway(f"The server cannot be reached: {getattr(exc, 'reason', exc)}") from None
        self.reachable.set()
        return response

    def post(self, path: str, value: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        with self._send("POST", path, json.dumps(value).encode(), headers={"Content-Type": "application/json"}, timeout=timeout) as response:
            try:
                raw = response.read(MAX_JSON + 1)
            except OSError as exc:
                raise ServerAway(f"The connection ended: {exc}") from None
        if len(raw) > MAX_JSON:
            raise ServerRefused(200, "The answer is too large.")
        try:
            answer = json.loads(raw or b"{}")
        except ValueError:
            raise ServerRefused(200, "The answer is not JSON.") from None
        return answer if isinstance(answer, dict) else {}

    # --- the requests of the protocol, in the order of the table

    def capabilities(self, value: AppHelperCapabilities) -> None:
        self.post("/capabilities", value.model_dump(mode="json"))

    def claim_order(self, wait: int) -> tuple[AppOrder, str, float] | None:
        answer = self.post("/orders/claim", {"wait_seconds": wait}, timeout=wait + 20)
        if not answer.get("order"):
            return None
        return AppOrder.model_validate(answer["order"]), str(answer.get("lease_id", "")), float(answer.get("lease_until") or 0)

    def renew(self, order_id: str, lease_id: str) -> tuple[bool, float]:
        answer = self.post(f"/orders/{order_id}/lease", {"lease_id": lease_id})
        return bool(answer.get("active")), float(answer.get("lease_until") or 0)

    def source(self, order: AppOrder, lease_id: str, target: Path, watch: Callable[[], None] = lambda: None) -> None:
        """Saves the source only when it is exactly what the person approved."""
        digest, size = hashlib.sha256(), 0
        with self._send("GET", f"/orders/{order.order_id}/source", headers={"X-App-Lease": lease_id}, timeout=60) as response:
            with target.open("xb") as output:
                while True:
                    try:
                        chunk = response.read(1_048_576)
                    except OSError as exc:
                        raise ServerAway(f"The download of the source ended early: {exc}") from None
                    if not chunk:
                        break
                    watch()
                    size += len(chunk)
                    if size > order.source_bytes:
                        break
                    digest.update(chunk)
                    output.write(chunk)
        if size != order.source_bytes or digest.hexdigest() != order.source_sha256:
            raise ServerRefused(200, "The source is not the one that was approved.")

    def secrets(self, order_id: str, lease_id: str) -> dict[str, str]:
        values = self.post(f"/orders/{order_id}/secrets", {"lease_id": lease_id}).get("values") or {}
        return {str(name): str(value) for name, value in values.items()}

    def report(self, reports: list[AppReport | dict], lease_id: str = "") -> None:
        body: dict[str, Any] = {"reports": [item if isinstance(item, dict) else item.model_dump(mode="json") for item in reports]}
        if lease_id:
            body["lease_id"] = lease_id
        self.post("/reports", body)

    def wanted(self, visitors: list[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
        """What should run here, and which of these visitors may not open private apps any more."""
        rows: list[dict[str, Any]] = []
        gone: list[str] = []
        for start in range(0, max(1, len(visitors or [])), VISITORS):  # The server takes only so many at once.
            some = (visitors or [])[start:start + VISITORS]
            answer = self.post("/wanted", {"visitors": some} if some else {})
            rows = [item for item in answer.get("apps", []) if isinstance(item, dict)]
            gone += [str(item) for item in answer.get("gone") or []]
        return rows, gone

    def claim_call(self, wait: int) -> tuple[AppCall, str] | None:
        answer = self.post("/calls/claim", {"wait_seconds": wait}, timeout=wait + 20)
        if not answer.get("call"):
            return None
        return AppCall.model_validate(answer["call"]), str(answer.get("lease_id", ""))

    def call_body(self, call_id: str, lease_id: str) -> bytes:
        with self._send("GET", f"/calls/{call_id}/body", headers={"X-App-Lease": lease_id}, timeout=120) as response:
            body = response.read(MAX_CALL_BYTES + 1)
        if len(body) > MAX_CALL_BYTES:
            raise ServerRefused(200, "The request is too large.")
        return body

    def answer_body(self, call_id: str, lease_id: str, body: bytes) -> None:
        with self._send("PUT", f"/calls/{call_id}/answer-body", body, timeout=120,
                        headers={"X-App-Lease": lease_id, "Content-Type": "application/octet-stream"}):
            pass

    def answer(self, lease_id: str, value: AppAnswer) -> None:
        self.post(f"/calls/{value.call_id}/answer", {"lease_id": lease_id, "answer": value.model_dump(mode="json")})

    def ticket(self, slug: str, ticket: str) -> tuple[bool, int, str | None]:
        """Whether the app opens, for how many seconds, and for whom: empty for everybody, None when an older server does not say it."""
        answer = self.post("/tickets/check", {"slug": slug, "ticket": ticket}, timeout=10)
        return bool(answer.get("allowed")), int(answer.get("session_seconds") or 0), str(answer["person"] or "")[:200] if "person" in answer else None
