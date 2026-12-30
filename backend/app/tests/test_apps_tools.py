"""apps.* and ideas.* for assistants: what they offer, and that only a person can say yes."""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from app.services.app_tools import APP_APPROVAL_TOOL_NAMES, APP_TOOL_NAMES, register_app_tools
from app.services.core_tools import CoreToolRuntime
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore
from app.tests.apps_support import OTHER, PROJECT, PYTHON_SERVICE, FakeHelper, look, prepare, running_app

CAPABILITIES = frozenset({"integrations:discover", "connections:request-setup", "integrations:deploy", "integrations:approve-deployment"})


def an_assistant(**changes) -> CapabilityActor:
    return CapabilityActor(**{
        "client_id": "client-apps", "name": "Helper", "client_type": "mcp", "permission_mode": "custom", "granted_capabilities": CAPABILITIES,
        "tenant_id": "ten_default", "project_ids": (PROJECT,), "on_behalf_of": "person@example.test", **changes})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    found = prepare(tmp_path, monkeypatch)
    runtime = CoreToolRuntime(store=PlatformStore())
    register_app_tools(runtime)
    return found | {"runtime": runtime, "actor": an_assistant()}


def use(setup, tool, actor=None, /, **arguments):
    return setup["runtime"].invoke(tool, actor or setup["actor"], arguments)


def ask_a_person(setup, name, /, *, decision="approve", during=None, **arguments):
    from app.mcp_server import _invoke_with_human_approval

    async def invoke(tool, args):
        return setup["runtime"].invoke(tool, setup["actor"], args, policy_context={"approved_action": True})

    async def elicit(*, message, schema):
        if during is not None:
            during(message)
        return SimpleNamespace(action="accept", data=SimpleNamespace(decision=decision, reason=""))

    registry = SimpleNamespace(store=setup["runtime"].store, current_actor=lambda: setup["actor"], consume_actor_call=lambda _: None,
                               get_definition=setup["runtime"].get_definition, invoke_current=invoke)
    context = SimpleNamespace(elicit=elicit, session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))))
    return asyncio.run(_invoke_with_human_approval(registry, name, arguments, context))


def binding(app):
    version = app["versions"][0]
    return {"app_id": app["id"], "version_id": version["id"], "plan_sha256": version["plan_sha256"], "source_sha256": version["source_sha256"]}


def test_every_tool_is_offered_with_an_exact_schema(setup):
    from app.mcp_server import _ASSISTANT_TOOL_NAMES, _HUMAN_APPROVAL_TOOL_NAMES
    from app.services.approval_preferences import PROJECT_BOUND_TOOLS

    found = {item.name: item for item in setup["runtime"].definitions()}
    assert set(found) == APP_TOOL_NAMES and APP_TOOL_NAMES <= _ASSISTANT_TOOL_NAMES
    assert {name for name in _HUMAN_APPROVAL_TOOL_NAMES if name.startswith(("apps.", "ideas."))} == APP_APPROVAL_TOOL_NAMES <= PROJECT_BOUND_TOOLS
    for name, item in found.items():
        assert item.input_schema["additionalProperties"] is False and "project_id" in item.input_schema["properties"], name
        assert len(item.description) > 25 and item.capability in CAPABILITIES, name
        assert item.destructive or name not in APP_APPROVAL_TOOL_NAMES
    with pytest.raises(PlatformNotFoundError):
        use(setup, "apps.get", app_id="app_1")


def test_an_assistant_writes_an_app_and_a_person_approves_it(setup):
    assert use(setup, "apps.list")["message"].startswith("Connect a computer")
    helper = FakeHelper.join(setup)
    app = use(setup, "apps.create", name="Menu", about="Shows <b>today's</b> menu.", source={"kind": "files", "files": PYTHON_SERVICE})
    assert "apps.approve" in app["next"] and "log_tail" not in app["versions"][0]
    assert {item["path"] for item in use(setup, "apps.read_files", app_id=app["id"])["list"]} == set(PYTHON_SERVICE)
    assert use(setup, "apps.read_files", app_id=app["id"], paths=["app.py"])["files"] == {"app.py": PYTHON_SERVICE["app.py"]}
    with pytest.raises(PlatformOperationError, match="person"):
        use(setup, "apps.approve", **binding(app))                  # The assistant alone.
    shown = []
    assert ask_a_person(setup, "apps.approve", decision="reject", during=shown.append, **binding(app))["status"] == "rejected"
    assert look(setup, app)["state"] == "waiting_for_approval" and helper.claim() is None
    text = shown[0]
    assert "Menu" in text and "memory" in text.lower() and "Python" in text and "app_" not in text.split("Plan:")[0], text
    done = ask_a_person(setup, "apps.approve", **binding(app))
    assert done["state"] == "queued" and done["versions"][0]["approved_by"] and helper.work() == ["build", "start"]
    assert use(setup, "apps.get", app_id=app["id"])["state"] == "running"


def test_a_change_during_the_question_needs_a_new_question(setup):
    FakeHelper.join(setup)
    app = use(setup, "apps.create", name="Menu", source={"kind": "files", "files": PYTHON_SERVICE})
    with pytest.raises(PlatformConflictError):
        ask_a_person(setup, "apps.approve", during=lambda _: use(setup, "apps.write_files", app_id=app["id"], files={"extra.py": "x = 1\n"}), **binding(app))
    assert look(setup, app)["state"] == "waiting_for_approval" and look(setup, app)["versions"][0]["approved_by"] is None


def test_deleting_asks_with_what_is_lost(setup):
    app = use(setup, "apps.create", name="Menu", source={"kind": "files", "files": PYTHON_SERVICE})
    with pytest.raises(PlatformOperationError, match="person"):
        use(setup, "apps.delete", app_id=app["id"])
    shown = []
    assert ask_a_person(setup, "apps.delete", during=shown.append, app_id=app["id"], remove_data=True)["deleted"] is True
    assert "cannot be restored" in shown[0]
    with pytest.raises(PlatformNotFoundError):
        use(setup, "apps.get", app_id=app["id"])


def test_messages_for_a_person_are_clear(setup):
    from app.services import app_tools, clear_messages

    FakeHelper.join(setup)
    app = use(setup, "apps.create", name="Menu", source={"kind": "files", "files": PYTHON_SERVICE})
    app = use(setup, "apps.change_plan", app_id=app["id"], changes={"hosts": ["api.example.com"]})
    for name, arguments, words in (("apps.approve", binding(app), ("Menu", "api.example.com")), ("apps.delete", {"app_id": app["id"]}, ("Menu", "stays"))):
        project, subject, prompt = app_tools.approval_request(setup["runtime"].store, setup["actor"], name, arguments)
        text = str(clear_messages.approval_text(name, store=setup["runtime"].store, actor=setup["actor"], arguments=arguments, subject=subject,
                                                project_id=project, prompt=prompt))
        assert all(word in text for word in words) and app["id"] not in text and "sha256" not in text, text


def test_an_idea_becomes_an_app_after_the_yes_of_a_person(setup):
    from app.tests.test_app_starters import ANSWERS

    helper = FakeHelper.join(setup)
    starter, answers = ANSWERS["quiz"]
    idea = use(setup, "ideas.start", text="A quiz about planets for my class", starter=starter, answers=answers)
    assert idea["state"] == "proposal", idea
    with pytest.raises(PlatformOperationError, match="person"):
        use(setup, "ideas.accept", idea_id=idea["id"])
    shown = []
    made = ask_a_person(setup, "ideas.accept", during=shown.append, idea_id=idea["id"])
    assert "Accept this idea?" in shown[0] and "Planets" in shown[0]
    assert made["state"] == "building" and helper.work() == ["build", "start"]
    assert use(setup, "ideas.get", idea_id=idea["id"])["makes"][0]["kind"] == "app"
    with pytest.raises(PlatformNotFoundError):
        use(setup, "ideas.get", an_assistant(client_id="other", project_ids=(OTHER,)), idea_id=idea["id"])


def test_projects_and_permissions_stay_apart(setup):
    app = use(setup, "apps.create", name="Menu", source={"kind": "files", "files": PYTHON_SERVICE})
    other = an_assistant(client_id="other", project_ids=(OTHER,))
    for name, more in (("apps.get", {}), ("apps.read_files", {}), ("apps.stop", {}), ("apps.write_files", {"files": {"a": "b"}})):
        with pytest.raises(PlatformNotFoundError):
            use(setup, name, other, app_id=app["id"], **more)
        with pytest.raises(Exception):
            use(setup, name, other, app_id=app["id"], project_id=PROJECT, **more)
    assert use(setup, "apps.list", other)["apps"] == []
    looking = an_assistant(granted_capabilities=frozenset({"integrations:discover"}))
    assert use(setup, "apps.get", looking, app_id=app["id"])["id"] == app["id"]
    for name, more in (("apps.stop", {}), ("apps.write_files", {"files": {"a": "b"}}), ("apps.call", {}), ("apps.logs", {})):
        with pytest.raises(Exception):
            use(setup, name, looking, app_id=app["id"], **more)


def test_a_request_that_does_more_than_read_needs_a_person(setup):
    from app.services import app_tools

    helper = FakeHelper.join(setup, program=lambda call, body: (200, {"content-type": "text/plain"}, call["method"].encode()))
    app = running_app(setup, helper)
    request = {"app_id": app["id"], "method": "POST", "path": "/orders?kind=new", "body": '{"amount": 3}'}
    with helper:
        for method in ("GET", "HEAD", "get"):
            assert app_tools.needs_a_person("apps.call", {"method": method}) is False
        assert app_tools.needs_a_person("apps.call", {}) is False and use(setup, "apps.call", app_id=app["id"], path="/")["status"] == 200
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with pytest.raises(PlatformOperationError, match="person"):
                use(setup, "apps.call", **request | {"method": method})
        assert [call["method"] for call, _ in helper.calls] == ["GET"]
        shown = []
        assert ask_a_person(setup, "apps.call", decision="reject", during=shown.append, **request)["status"] == "rejected"
        assert "POST" in shown[0] and "/orders?kind=new" in shown[0] and '"amount": 3' in shown[0] and app["name"] in shown[0], shown[0]
        assert len(helper.calls) == 1
        assert ask_a_person(setup, "apps.call", **request)["status"] == 200
        assert helper.calls[-1][0]["path"] == "/orders?kind=new" and helper.calls[-1][1] == b'{"amount": 3}'
    _, subject, _ = app_tools.approval_request(setup["runtime"].store, setup["actor"], "apps.call", request)
    assert subject["body_sha256"] == hashlib.sha256(json.dumps('{"amount": 3}').encode()).hexdigest()
    for change in ({"method": "DELETE"}, {"path": "/other"}, {"body": "{}"}):
        assert app_tools.approval_request(setup["runtime"].store, setup["actor"], "apps.call", request | change)[1] != subject


def test_the_connection_of_an_assistant_reads_without_a_question_and_asks_for_the_rest(setup, monkeypatch):
    """The outer door: what the server that talks to assistants does with the same tool."""
    from app import mcp_server

    asked = []

    async def approval(registry, name, arguments, context):
        asked.append(arguments.get("method", "GET"))
        return {"status": "pending"}

    async def directly(name, arguments):
        assert "approval_channel" not in arguments
        return {"status_code": 200}

    monkeypatch.setattr(mcp_server, "_invoke_with_human_approval", approval)
    registry = SimpleNamespace(invoke_current=directly, get_definition=setup["runtime"].get_definition)
    tool = mcp_server._assistant_tool_callable(registry, "apps.call")
    for method, expected in (("GET", 200), ("HEAD", 200), ("POST", None), ("DELETE", None)):
        answer = asyncio.run(tool(None, app_id="app_1", method=method, approval_channel="auto"))
        assert answer.get("status_code") == expected
    assert asked == ["POST", "DELETE"]
