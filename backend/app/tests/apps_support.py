"""A fake computer for apps: it plays the whole helper protocol over HTTP, without containers."""
from __future__ import annotations

import base64
from collections.abc import Callable
import hashlib
import threading
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.security import require_tenant_context, require_user
from app.services.tenancy import create_tenant, create_tenant_project

PROJECT, OTHER = "apps-one", "apps-two"
PYTHON_SERVICE = {
    "app.py": "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/')\ndef home():\n    return {'ok': True}\n",
    "requirements.txt": "fastapi\nuvicorn\n",
}
READY = {"platform": "linux/amd64", "rootless": True, "limits_enforced": True, "network_closed": True, "allow_list_works": True,
         "max_apps": 10, "memory_mb": 8000, "cpu_millis": 4000, "disk_free_mb": 50_000, "open_base": "apps.localhost:8090"}


def prepare(tmp_path: Any, monkeypatch: Any) -> dict[str, Any]:
    """A server of its own with two projects and the dashboard's own router."""
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "apps.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "confirm")
    monkeypatch.setenv("LYNEWRIGHT_WORK_WATCH_INTERVAL_SECONDS", "0.02")
    from app.database import init_db
    from app.routers.apps import router

    init_db()
    for project in (PROJECT, OTHER):
        create_tenant_project(tenant_id="ten_default", name=project, project_id=project)
    who = {"tenant_id": "ten_default", "user_id": 7, "role": "admin", "server_admin": True}
    application = FastAPI()
    application.include_router(router)
    application.dependency_overrides[require_tenant_context] = lambda: dict(who)
    application.dependency_overrides[require_user] = lambda: {"id": 7, "role": "admin"}
    return {"application": application, "who": who, "client": TestClient(application, headers={"X-Lynewright-Project-ID": PROJECT})}


def another_tenant() -> tuple[str, str]:
    tenant = create_tenant(name="Another", slug="another", creator_user_id=0)
    project = create_tenant_project(tenant_id=str(tenant["id"]), name="Theirs", project_id="theirs")
    return str(tenant["id"]), str(project["project_id"])


class FakeHelper:
    """``program(call, body)`` answers requests with (status, headers, body)."""

    def __init__(self, application: FastAPI, *, token: str, helper_id: str, program: Callable[..., tuple[int, dict, bytes]] | None = None, **capabilities: Any) -> None:
        self.client = TestClient(application)
        self.headers = {"Authorization": f"Bearer {token}"}
        self.helper_id, self.token = helper_id, token
        self.program = program or (lambda call, body: (200, {"content-type": "application/json"}, b'{"ok":true}'))
        self.capabilities = {**READY, **capabilities}
        self.orders: list[dict[str, Any]] = []
        self.sources: list[bytes] = []
        self.secrets: list[dict[str, str]] = []
        self.calls: list[tuple[dict[str, Any], bytes]] = []
        self.results: dict[str, dict[str, Any]] = {}
        self.help_text = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.problem: BaseException | None = None

    @classmethod
    def join(cls, setup: dict[str, Any], name: str = "Computer", **options: Any) -> "FakeHelper":
        code = setup["client"].post("/api/apps/helpers", json={"name": name}).json()["code"]
        joined = setup["client"].post("/api/app-helper/v1/enrol", json={"code": code})
        assert joined.status_code == 200, joined.text
        helper = cls(setup["application"], token=joined.json()["token"], helper_id=joined.json()["helper_id"], **options)
        helper.tell()
        return helper

    def post(self, path: str, value: dict[str, Any], expected: int = 200) -> dict[str, Any]:
        answer = self.client.post("/api/app-helper/v1" + path, json=value, headers=self.headers)
        assert answer.status_code == expected, (path, answer.status_code, answer.text)
        return answer.json()

    def tell(self, **changes: Any) -> None:
        self.capabilities.update(changes)
        assert self.post("/capabilities", {"helper_id": self.helper_id, "observed_at": time.time(), **self.capabilities}) == {"accepted": True}

    def claim(self) -> dict[str, Any] | None:
        found = self.post("/orders/claim", {})
        return found if found["order"] else None

    def report(self, taken: dict[str, Any] | None, state: str, **fields: Any) -> int:
        order = (taken or {}).get("order") or {}
        value = {"observed_at": time.time(), "state": state, "order_id": order.get("order_id", ""), "app_id": order.get("app_id"),
                 "version_id": order.get("version_id"), **fields}
        return self.post("/reports", {"reports": [value], **({"lease_id": taken["lease_id"]} if taken else {})})["recorded"]

    def work_once(self) -> dict[str, Any] | None:
        """Take one order and carry it out as it should be."""
        taken = self.claim()
        if taken is None:
            return None
        order = taken["order"]
        self.orders.append(order)
        wanted = self.results.get(order["action"])
        if wanted is not None:
            self.report(taken, **wanted)
        elif order["action"] == "build":
            self.report(taken, "building", step="fetch")
            source = self.client.get(f"/api/app-helper/v1/orders/{order['order_id']}/source", headers={**self.headers, "X-App-Lease": taken["lease_id"]})
            assert source.status_code == 200, source.text
            assert hashlib.sha256(source.content).hexdigest() == order["source_sha256"] and len(source.content) == order["source_bytes"]
            self.sources.append(source.content)
            image = "sha256:" + hashlib.sha256((order["source_sha256"] + order["plan_sha256"]).encode()).hexdigest()
            self.report(taken, "built", image_id=image, log_tail="built it", help_text=self.help_text)
        elif order["action"] in {"start", "restart"}:
            self.secrets.append(self.post(f"/orders/{order['order_id']}/secrets", {"lease_id": taken["lease_id"]})["values"])
            self.report(taken, "running", log_tail="listening", memory_mb=64, cpu_percent=1.5)
        else:
            self.report(taken, {"stop": "stopped", "remove": "removed"}[order["action"]])
        return order

    def work(self) -> list[str]:
        done = []
        while (order := self.work_once()) is not None:
            done.append(order["action"])
        return done

    def serve_once(self, wait: float = 0) -> bool:
        found = self.post("/calls/claim", {"wait_seconds": wait})
        if not found["call"]:
            return False
        call, lease = found["call"], {**self.headers, "X-App-Lease": found["lease_id"]}
        body = base64.b64decode(call["body_base64"])
        if call["body_bytes"] > len(body):
            answer = self.client.get(f"/api/app-helper/v1/calls/{call['call_id']}/body", headers=lease)
            assert answer.status_code == 200, answer.text
            body = answer.content
        self.calls.append((call, body))
        status, headers, content = self.program(call, body)
        large = len(content) > 256_000
        if large:
            sent = self.client.put(f"/api/app-helper/v1/calls/{call['call_id']}/answer-body", content=content, headers=lease)
            assert sent.status_code == 200, sent.text
        self.post(f"/calls/{call['call_id']}/answer", {"lease_id": found["lease_id"], "answer": {
            "call_id": call["call_id"], "status": status, "headers": headers, "body_bytes": len(content),
            "body_base64": "" if large else base64.b64encode(content).decode()}})
        return True

    def __enter__(self) -> "FakeHelper":
        def loop() -> None:
            try:
                while not self._stop.is_set():
                    self.serve_once(0.2)
            except BaseException as exc:  # Shown by the test, not lost in a thread.
                self.problem = exc

        self._stop.clear()
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        if self.problem is not None:
            raise self.problem


def make_app(setup: dict[str, Any], name: str = "Hello page", files: dict[str, str] | None = None, **headers: str) -> dict[str, Any]:
    answer = setup["client"].post("/api/apps", json={"name": name, "about": "Says hello.", "source": {"kind": "files", "files": files or PYTHON_SERVICE}}, headers=headers)
    assert answer.status_code == 201, answer.text
    return answer.json()


def approve(setup: dict[str, Any], app: dict[str, Any], expected: int = 200, **changes: str) -> dict[str, Any]:
    version = app["versions"][0]
    answer = setup["client"].post(f"/api/apps/{app['id']}/approve", json={
        "version_id": version["id"], "plan_sha256": version["plan_sha256"], "source_sha256": version["source_sha256"],
        "commands_sha256": version["commands_sha256"],
        **({"helper_id": version["runs_on"]["id"]} if version["runs_on"] else {}), **changes})
    assert answer.status_code == expected, answer.text
    return answer.json()


def running_app(setup: dict[str, Any], helper: FakeHelper, name: str = "Hello page", **options: Any) -> dict[str, Any]:
    app = approve(setup, make_app(setup, name, **options))
    assert helper.work() == ["build", "start"]
    return look(setup, app)


def look(setup: dict[str, Any], app: dict[str, Any]) -> dict[str, Any]:
    answer = setup["client"].get(f"/api/apps/{app['id']}")
    assert answer.status_code == 200, answer.text
    return answer.json()
