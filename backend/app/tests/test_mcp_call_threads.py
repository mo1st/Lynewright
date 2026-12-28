"""A slow MCP tool must not hold up the others, and an MCP call must not lose a line's message."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from app.mcp_server import MCPToolRegistry
from app.services.assistant_tools import _run_started, register_assistant_tools
from app.services.line_engine import ProductionLineEngine
from app.services.mcp_human_approval import bind_human_approval, current_human_approval
from app.services.tool_models import CoreToolDefinition
from app.tests.test_assistant_mcp_tools import PROJECT, TENANT, _actor, _runtime


def _registry(monkeypatch, store) -> MCPToolRegistry:
    registry = MCPToolRegistry(store)
    actor = _actor()
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    return registry


def _add(registry, name, handler, *, read_only) -> None:
    registry.register_tool(CoreToolDefinition(
        name=name, capability="runs:read", handler=handler, description="Test tool.", read_only=read_only,
        risk_class="READ_ONLY" if read_only else "SAFE_OPERATION",
        input_schema={"type": "object", "properties": {}}))


def test_a_slow_read_does_not_hold_up_the_server(monkeypatch) -> None:
    _, store, _ = _runtime(monkeypatch)
    registry = _registry(monkeypatch, store)
    release = threading.Event()
    _add(registry, "test.slow", lambda _a, _b: release.wait(10), read_only=True)
    _add(registry, "test.quick", lambda _a, _b: "quick", read_only=True)

    async def scenario() -> None:
        slow = asyncio.create_task(registry.invoke_current("test.slow"))
        await asyncio.sleep(0.05)
        # Fails with a timeout if the slow handler runs on, or blocks, the event loop.
        assert await asyncio.wait_for(registry.invoke_current("test.quick"), 5) == "quick"
        assert not slow.done()
        release.set()
        assert await slow is True

    asyncio.run(scenario())


def test_changes_run_one_at_a_time_and_keep_their_approval(monkeypatch) -> None:
    _, store, _ = _runtime(monkeypatch)
    registry = _registry(monkeypatch, store)
    running, most, seen, lock = 0, 0, [], threading.Lock()

    def change(_actor, arguments):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.03)
        seen.append((arguments["n"], (current_human_approval() or {}).get("n")))
        with lock:
            running -= 1

    _add(registry, "test.change", change, read_only=False)

    async def approved(number: int) -> None:
        with bind_human_approval({"decision": "approve", "n": number}):
            await registry.invoke_current("test.change", {"n": number})

    async def scenario() -> None:
        await asyncio.gather(*(approved(number) for number in range(5)))

    asyncio.run(scenario())
    assert most == 1
    assert seen == [(number, number) for number in range(5)]


def test_a_message_sent_during_an_mcp_call_is_delivered(monkeypatch) -> None:
    _, store, engine = _runtime(monkeypatch)
    registry = _registry(monkeypatch, store)
    register_assistant_tools(registry)
    engine.db.put_line(
        "message-line", name="Message", project_id=PROJECT,
        definition={"stages": [{"id": "note", "kind": "notify", "message_template": "hello"}]},
        enabled=True, actor_id="admin", operation_directory=set())
    sent = []

    async def send(**message):
        sent.append(message["body"])

    monkeypatch.setattr("app.services.notification_gateway.send_notification", send)
    started = asyncio.run(registry.invoke_current("runs.start", {"line_id": "message-line", "project_id": PROJECT}))

    assert started["status"] == "done"
    assert "hello" in sent


@pytest.mark.parametrize(("status", "held", "accepted", "hint"), [
    ("running", False, True, "do not start it again"),
    ("queued", True, True, "runs.release"),
    ("waiting", False, True, "reviews.get"),
    ("failed", False, False, "runs.diagnose"),
    ("done", False, True, "runs.artifacts"),
])
def test_run_start_reply_names_the_job_and_the_next_step(monkeypatch, status, held, accepted, hint) -> None:
    _, _, engine = _runtime(monkeypatch)
    run = {**engine.start("assistant-review-line", variables={}, project_id=PROJECT), "status": status, "held": held}
    reply = _run_started(run, {})
    assert reply["job_id"] == reply["id"] == run["id"]
    assert reply["status"] == status and reply["accepted"] is accepted and hint in reply["next_step"]
    assert "output" not in reply["stages"][0] and "timeline" not in reply
    assert "output" in _run_started(run, {"verbose": True})["stages"][0]


def test_run_heads_keep_the_filters_and_order(monkeypatch) -> None:
    _, store, engine = _runtime(monkeypatch)
    ids = [engine.start("assistant-review-line", variables={}, project_id=PROJECT)["id"] for _ in range(3)]
    engine.cancel(ids[1], actor_id="admin")
    same = ProductionLineEngine(store, tenant_id=TENANT)
    assert [head["id"] for head in same.list_run_heads(project_id=PROJECT)] == ids[::-1]
    assert [head["id"] for head in same.list_run_heads(status="waiting", limit=1)] == [ids[2]]
    assert same.list_run_heads(status="cancelled")[0]["line_id"] == "assistant-review-line"
    assert same.db.line_names() == {"assistant-review-line": "Assistant review"}
