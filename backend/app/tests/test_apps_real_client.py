"""The client of the real app helper against the real routes, over a real connection."""
from __future__ import annotations

import hashlib
from pathlib import Path
import socket
import threading
import time

import pytest
import uvicorn

from execution_contracts.apps import AppAnswer, AppHelperCapabilities, AppReport

from app.services.apps_calls import AppCalls
from app.services.platform_services import CredentialService
from app.tests.apps_support import PROJECT, READY, approve, look, make_app, prepare

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    found = prepare(tmp_path, monkeypatch)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(found["application"], log_level="warning", lifespan="off"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield found | {"url": f"http://127.0.0.1:{listener.getsockname()[1]}"}
    server.should_exit = True
    thread.join(timeout=10)


def test_the_real_client_speaks_the_whole_protocol(setup, tmp_path):
    client_module = pytest.importorskip("apphelper.client")
    web = setup["client"]
    CredentialService().set({"name": "service-key", "secret": "value-from-the-store"})
    code = web.post("/api/apps/helpers", json={"name": "Computer"}).json()["code"]
    joined = web.post("/api/app-helper/v1/enrol", json={"code": code}).json()
    client, helper = client_module.Client(setup["url"], joined["token"]), joined["helper_id"]
    client.capabilities(AppHelperCapabilities(helper_id=helper, observed_at=time.time(), **READY))
    assert client.claim_order(0) is None
    app = make_app(setup)
    app = web.put(f"/api/apps/{app['id']}/plan", json={"changes": {"secrets": [{"name": "KEY", "credential_ref": "service-key"}]}}).json()
    approve(setup, app)

    def report(order, lease, state, **more):
        client.report([AppReport(order_id=order.order_id, app_id=order.app_id, version_id=order.version_id, state=state, observed_at=time.time(), **more)], lease)

    order, lease, until = client.claim_order(5)
    assert order.action == "build" and until > time.time()
    report(order, lease, "building", step="fetch")
    assert client.renew(order.order_id, lease)[0] is True
    client.source(order, lease, tmp_path / "source.tar.gz")
    assert hashlib.sha256((tmp_path / "source.tar.gz").read_bytes()).hexdigest() == order.source_sha256
    report(order, lease, "built", image_id="sha256:" + "d" * 64)
    order, lease, _ = client.claim_order(5)
    assert order.action == "start" and client.secrets(order.order_id, lease) == {"KEY": "value-from-the-store"}
    report(order, lease, "running")
    assert client.renew(order.order_id, lease)[0] is False
    assert [(item["app_id"], item["desired"], item["keep_images"]) for item in client.wanted(["user:7"])[0]] == [(app["id"], "running", ["sha256:" + "d" * 64])]

    assert client.wanted(["user:7"])[1] == ["user:7"] and client.wanted()[1] == [] and client.wanted()[0][0]["open_mode"] == "private"

    result = {}
    sent = bytes(range(256)) * 4000
    ask = threading.Thread(target=lambda: result.update(AppCalls().http(
        tenant_id="ten_default", project_id=PROJECT, app_id=app["id"], method="POST", path="/x", body=sent)))
    ask.start()
    call, lease = client.claim_call(10)
    body = client.call_body(call.call_id, lease)
    assert body == sent and call.body_bytes == len(sent)
    client.answer_body(call.call_id, lease, body[::-1])
    client.answer(lease, AppAnswer(call_id=call.call_id, status=200, headers={"content-type": "application/octet-stream"}, body_bytes=len(body)))
    ask.join(timeout=20)
    assert result["status_code"] == 200 and result["body"] == sent[::-1]

    url = web.post(f"/api/apps/{app['id']}/open").json()["url"]
    ticket = url.partition("lynewright_ticket=")[2]
    assert url.startswith(f"http://{app['slug']}.") and client.ticket(app["slug"], ticket) == (True, 28_800, "user:7")
    assert client.ticket(app["slug"], ticket)[0] is False and client.ticket(app["slug"], "")[0] is False
    assert look(setup, app)["state"] == "running"
    web.delete(f"/api/apps/helpers/{helper}")
    with pytest.raises(client_module.ServerRefused, match="401"):
        client.wanted()
