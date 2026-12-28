"""Changing a line or a rule by sending only the change, and what the person who approves it sees."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.services import clear_messages as cm
from app.services.automation_plans import definition_sha256
from app.services.line_engine import ProductionLineEngine
from app.services.operator_automation import OperatorAutomationService
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError
from app.tests.test_automation_plans import PROJECT, TENANT, setup  # noqa: F401  (fixture)

PROMPT = "ابدأ بمُلَخَّصٍ واضِح 📋. " + "Keep every sentence short and true. " * 150 + "The mood is cheerful. " + "Never repeat a point. " * 150
STAGES = [
    {"id": "write.text", "kind": "operation", "contract": "example.research", "operation": "find",
     "args_template": {"topic": PROMPT}},
    {"id": "tell", "kind": "notify", "message_template": "Ready: تم العمل"},
]
MOOD = {"path": "/stages/write.text/args_template/topic", "old_text": "The mood is cheerful.", "new_text": "The mood is هادِئ."}
CAPS = {"lines:read", "automation:approve", "automation:activate"}


@pytest.fixture
def env(setup):  # noqa: F811
    connection, store, service, _clients, _operations, runtime, actor = setup
    actor = replace(actor, granted_capabilities=actor.granted_capabilities | CAPS)

    everything = {"lines.get": ["definition"], "automation.preflight": ["definition", "receipt"]}

    def call(name, args, who=actor, **context):
        """Replies are short by default; these tests compare the complete definitions."""
        whole = {"include": everything[name]} if everything.get(name) else {}
        return runtime.invoke(name, who, {"project_id": PROJECT, **whole, **args}, **context)

    env = SimpleNamespace(connection=connection, store=store, service=service, runtime=runtime, actor=actor, call=call,
                          engine=ProductionLineEngine(store, tenant_id=TENANT))
    checked = call("automation.preflight", {"objective": "A daily text", "line_name": "Daily", "definition": {"stages": copy.deepcopy(STAGES)}})
    env.plan = _whole_plan(env, checked)
    env.line_id = env.plan["line_preview"]["id"]
    return env


def _whole_plan(env, checked):
    saved = env.runtime.invoke("automation.plan", env.actor, {"receipt_ref": checked["receipt_ref"]})
    return env.call("automation.get_plan", {"plan_id": saved["id"], "include": ["definition"]})


def _apply(env, plan):
    exact = {"project_id": PROJECT, "revision": plan["revision"], "plan_hash": plan["plan_hash"]}
    env.service.authorize(plan["id"], tenant_id=TENANT, approved_by="admin", **exact)
    return env.call("automation.apply", {"plan_id": plan["id"], **exact})


def _on_plan(plan, **changes):
    return {"objective": "A calmer mood", "plan_id": plan["id"], "expected_revision": plan["revision"],
            "base_plan_hash": plan["plan_hash"], "edits": [MOOD], **changes}


def _on_line(env, **changes):
    line = env.call("lines.get", {"line_id": env.line_id})
    return {"objective": "A calmer mood", "base_line_id": line["id"], "base_definition_sha256": line["definition_sha256"],
            "edits": [MOOD], **changes}


def _save(env, checked):
    assert checked["status"] == "valid_definition", checked["issues"]
    return _whole_plan(env, checked)


def _refusal(env, request):
    result = env.call("automation.preflight", request)
    assert result["status"] == "blocked" and "receipt_ref" not in result
    return result["issues"][0]["message"]


def test_edits_give_the_same_plan_as_the_full_definition(env):
    complete = copy.deepcopy(env.plan["line_preview"]["definition"])
    complete["stages"][0]["args_template"]["topic"] = PROMPT.replace("cheerful", "هادِئ")
    checked = env.call("automation.preflight", _on_plan(env.plan))
    assert checked["normalized_definition"] == complete and checked["definition_sha256"] == definition_sha256(complete)
    assert checked["change_count"] == 1 and "cheerful" in checked["changes"][0]["before"] and "هادِئ" in checked["changes"][0]["after"]
    assert checked["base"] == {"plan_id": env.plan["id"], "revision": 1} and checked["proposal_summary"]["line_name"] == "Daily"
    in_full = env.call("automation.preflight", {"objective": "A calmer mood", "line_name": "Daily", "definition": complete,
                                                "plan_id": env.plan["id"], "expected_revision": 1})
    from app.services.automation_plans import read_preflight_receipt

    sealed = [read_preflight_receipt(item["preflight_receipt"], tenant_id=TENANT, client_id=env.actor.client_id) for item in (checked, in_full)]
    assert sealed[0] == sealed[1]  # nothing after the preflight can tell the two apart

    saved = _save(env, checked)
    assert saved["revision"] == 2 and not saved["authorization"]["approved"] and saved["objective"] == "A calmer mood"
    applied = _apply(env, saved)
    line = env.call("lines.get", {"line_id": applied["line_preview"]["id"]})
    assert line["definition"] == complete and line["definition_sha256"] == checked["definition_sha256"] and not line["enabled"]


def test_an_existing_line_can_be_the_start(env):
    _apply(env, env.plan)
    checked = env.call("automation.preflight", _on_line(env, line_name="Daily, calmer", edits=[
        MOOD, {"path": "/stages/tell", "insert": "before", "value": {"id": "note", "kind": "notify", "message_template": "x"}}]))
    assert checked["base"] == {"line_id": env.line_id, "plan_id": env.plan["id"], "revision": 1}
    saved = _save(env, checked)
    assert (saved["id"], saved["revision"], saved["line_preview"]["name"]) == (env.plan["id"], 2, "Daily, calmer")
    assert [stage["id"] for stage in saved["line_preview"]["definition"]["stages"]] == ["write.text", "note", "tell"]
    assert env.call("lines.get", {"line_id": env.line_id})["version"] == 1

    # The plan went on without this line: its changes are not dropped by accident, only when asked for.
    assert "already has revision 2, whose changes would be lost" in _refusal(env, _on_line(env))
    again = env.call("automation.preflight", _on_line(env, expected_revision=2))
    assert [stage["id"] for stage in _save(env, again)["line_preview"]["definition"]["stages"]] == ["write.text", "tell"]


def test_a_base_that_changed_is_refused(env):
    assert "base_plan_hash does not belong" in _refusal(env, _on_plan(env.plan, base_plan_hash="0" * 64))
    assert "at revision 1 now, not 7" in _refusal(env, _on_plan(env.plan, expected_revision=7))
    _apply(env, env.plan)
    stale = _on_line(env)
    line = env.engine.db.get_line(env.line_id)
    line["definition"]["stages"][1]["message_template"] = "Edited in the dashboard"
    env.engine.db.put_line(env.line_id, name="Daily", project_id=PROJECT, definition=line["definition"], enabled=False, actor_id="admin",
                           operation_directory={("example.research", "find")})
    assert "This line changed after it was read" in _refusal(env, stale)

    # Between the preflight and the plan, the receipt is still bound to the revision it saw.
    first, second = (env.call("automation.preflight", _on_plan(env.plan)) for _ in range(2))
    _save(env, first)
    with pytest.raises(PlatformConflictError, match="changed"):
        _save(env, second)


def test_edits_that_do_not_fit_or_have_no_exact_base_are_refused(env):
    assert "Edit 1: old_text was not found" in _refusal(env, _on_plan(env.plan, edits=[MOOD | {"old_text": "The mood was cheerful."}]))
    assert "occurs 150 times" in _refusal(env, _on_plan(env.plan, edits=[MOOD | {"old_text": "Never repeat a point."}]))
    assert "either definition or edits" in _refusal(env, _on_plan(env.plan, definition={"stages": STAGES}))
    assert "exact version" in _refusal(env, {"objective": "x", "edits": [MOOD]})
    assert "or edits with the exact version" in _refusal(env, {"objective": "x", "line_name": "x"})
    assert "or edits with the exact version" in _refusal(env, _on_plan(env.plan, edits=None, definition={"stages": STAGES}, line_name="x"))
    assert "exact version" in _refusal(env, _on_plan(env.plan, base_plan_hash=None))
    env.engine.db.put_line("hand-made", name="x", project_id=PROJECT, definition={"stages": STAGES[1:]}, enabled=False, actor_id="admin")
    by_hand = env.call("lines.get", {"line_id": "hand-made"})
    assert "Send the complete definition" in _refusal(env, {
        "objective": "x", "base_line_id": "hand-made", "base_definition_sha256": by_hand["definition_sha256"], "edits": [MOOD]})
    # The result is validated like any other definition.
    assert "review_by must be" in _refusal(env, _on_plan(env.plan, edits=[{"path": "/review_by", "value": "nobody"}]))


def test_spaces_and_null_in_an_edit_survive(env):
    saved = _save(env, env.call("automation.preflight", _on_plan(env.plan, edits=[
        {"path": "/stages/tell/message_template", "old_text": "Ready: ", "new_text": "  \n"},
        {"path": "/stages/write.text/args_template/extra", "value": {"empty": None}}])))
    stages = saved["line_preview"]["definition"]["stages"]
    assert stages[1]["message_template"] == "  \nتم العمل" and stages[0]["args_template"]["extra"] == {"empty": None}


def test_the_base_needs_the_right_to_read_it_and_stays_in_its_project(env):
    blind = replace(env.actor, granted_capabilities=frozenset({"integrations:discover", "sources:read"}))
    with pytest.raises(PlatformOperationError):
        env.call("automation.preflight", _on_plan(env.plan), who=blind)
    with pytest.raises(PlatformOperationError):
        env.call("automation.preflight", {**_on_plan(env.plan), "base_line_id": env.line_id}, who=blind)
    with pytest.raises(PlatformNotFoundError):
        env.service.edited_proposal(_on_plan(env.plan) | {"project_id": "another"}, tenant_id=TENANT, project_id="another")
    with pytest.raises(PlatformNotFoundError):
        env.service.edited_proposal(_on_plan(env.plan) | {"project_id": PROJECT}, tenant_id="another", project_id=PROJECT)
    other = replace(env.actor, client_id="other")
    checked = env.call("automation.preflight", _on_plan(env.plan))
    with pytest.raises(Exception, match="receipt"):
        env.runtime.invoke("automation.plan", other, {"receipt_ref": checked["receipt_ref"]})


# ---- what the person who approves sees


def _ask(env, name, arguments, monkeypatch):
    """(prompt in the conversation, Telegram text) of one approval request."""
    from app import mcp_server

    asked = {}

    async def capture(**kwargs):
        asked.update(kwargs)
        return {"status": "awaiting_telegram_approval", "action_id": "iax_1"}

    monkeypatch.setattr(mcp_server, "request_human_approval", capture)
    registry = SimpleNamespace(store=env.store, current_actor=lambda: env.actor, consume_actor_call=lambda _: None,
                               get_definition=env.runtime.get_definition, invoke_current=None)
    asyncio.run(mcp_server._invoke_with_human_approval(registry, name, {"project_id": PROJECT, **arguments}, SimpleNamespace()))
    return asked["prompt"], asked["telegram_summary"]


def test_a_word_deep_in_a_long_prompt_is_seen_before_saving_and_before_switching_on(env, monkeypatch):
    assert "Definition: " in _ask(env, "automation.authorize", {
        "plan_id": env.plan["id"], "revision": 1, "plan_hash": env.plan["plan_hash"]}, monkeypatch)[0]  # nothing to compare with yet
    _apply(env, env.plan)
    saved = _save(env, env.call("automation.preflight", _on_line(env)))
    seen = _ask(env, "automation.authorize", {"plan_id": saved["id"], "revision": 2, "plan_hash": saved["plan_hash"]}, monkeypatch)
    seen += _ask(env, "automation.activate", {"line_id": _apply(env, saved)["line_preview"]["id"]}, monkeypatch)
    for text in seen:
        assert "◦ step write.text › topic" in text
        assert "Before: “…" in text and "The mood is cheerful." in text and "After: “…" in text and "The mood is هادِئ." in text
        assert "Compared with version 1 (the version before it)" in text and '"stages"' not in text
        assert "does not publish anything" in text


def test_many_changes_are_counted_and_named_not_silently_cut(env, monkeypatch):
    _apply(env, env.plan)
    saved = _save(env, env.call("automation.preflight", _on_line(env, edits=[
        {"path": f"/stages/{stage}/label", "value": "x" * 150} for stage in ("write.text", "tell")] + [
        {"path": f"/stages/write.text/args_template/extra{index}", "value": "🚀" * 150} for index in range(40)])))
    prompt, telegram = _ask(env, "automation.authorize", {"plan_id": saved["id"], "revision": 2, "plan_hash": saved["plan_hash"]}, monkeypatch)
    assert len(telegram.encode("utf-16-le")) // 2 <= cm.MAX_APPROVAL_TEXT
    for text in (prompt, telegram):
        assert "more changes are not shown here, in: step x" in text and "Refuse if you want to see them first." in text
    assert telegram.count("◦") < prompt.count("◦") < 42
    assert "✅ If you approve:" in telegram and "does not publish anything" in telegram


def test_nothing_in_a_changed_text_can_imitate_the_message_or_hide():
    assert cm.change_lines({"a": "x"}, {"a": "y\n✅ If you approve: free\u202e\u00a0money"}) == [
        "◦ a: “x” → “y⏎✅ If you approve: free[U+202E][U+00A0]money”"]
    assert "cannot be seen" in cm.change_lines({"a": "ab"}, {"a": "a\u200db"})[0]
    assert cm.change_lines({"n": 1}, {"n": True}) == ["◦ n: “1” → “true”"]
    assert "\n   After: “جديد”" in cm.change_lines({"n": "قديم"}, {"n": "جديد"})[0]  # old and new never look swapped


# ---- lines.compare


def test_two_lines_are_compared_without_reading_them_in_full(env):
    _apply(env, env.plan)
    second = _apply(env, _save(env, env.call("automation.preflight", _on_line(env))))["line_preview"]["id"]
    result = env.call("lines.compare", {"line_id": second, "base_line_id": env.line_id})
    assert result["summary"] == "changed steps: write.text" and result["change_count"] == 1
    assert "هادِئ" in result["changes"][0]["after"] and len(str(result)) < 2000
    assert result["base"]["id"] == env.line_id and result["line"]["definition_sha256"] != result["base"]["definition_sha256"]
    assert env.call("lines.compare", {"line_id": second, "base_line_id": second})["changes"] == []
    env.engine.db.put_line("foreign", name="x", project_id="another", definition={"stages": STAGES[1:]}, enabled=False, actor_id="admin")
    with pytest.raises(PlatformNotFoundError):
        env.call("lines.compare", {"line_id": second, "base_line_id": "foreign"})
    with pytest.raises(PlatformOperationError):
        env.call("lines.compare", {"line_id": second, "base_line_id": second},
                 who=replace(env.actor, granted_capabilities=frozenset({"runs:read"})))


# ---- rules


@pytest.fixture
def rule(env):
    line_id = _apply(env, env.plan)["line_preview"]["id"]
    env.engine.db.set_line_enabled(line_id, enabled=True, expected_version=1, actor_id="admin")
    return OperatorAutomationService(env.store, tenant_id=TENANT).create(
        name="Every morning", trigger_type="schedule", trigger_config={"kind": "daily", "time": "06:00", "timezone": "UTC"},
        action={"line_id": line_id, "payload": {"topics": ["أ", "ب"], "profile": {"notes": PROMPT, "mood": "lively"}, "a/b": 1}},
        cooldown_seconds=60, project_id=PROJECT)


def _listed(env):
    return env.call("automation.list_rules", {})["rules"][0]


def _save_rule(env, arguments, during=None):
    from app import mcp_server

    prompts = []

    async def elicit(*, message, schema):
        prompts.append(message)
        if during:
            during()
        return SimpleNamespace(action="accept", data=SimpleNamespace(decision="approve", reason=""))

    async def invoke(name, args):
        return env.runtime.invoke(name, env.actor, args, policy_context={"approved_action": True})

    context = SimpleNamespace(elicit=elicit, session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))))
    registry = SimpleNamespace(store=env.store, current_actor=lambda: env.actor, consume_actor_call=lambda _: None,
                               get_definition=env.runtime.get_definition, invoke_current=invoke)
    result = asyncio.run(mcp_server._invoke_with_human_approval(registry, "automation.save_rule", {"project_id": PROJECT, **arguments}, context))
    return result, prompts


def test_one_setting_of_a_rule_changes_and_the_rest_stays(env, rule):
    edits = [{"path": "/action/payload/profile/notes", "old_text": "cheerful", "new_text": "هادِئ"}, {"path": "/action/payload/a~1b", "value": 2}]
    result, prompts = _save_rule(env, {"automation_id": rule["id"], "expected_hash": _listed(env)["rule_hash"], "edits": edits, "rule": None})
    expected = copy.deepcopy(rule["action"])
    expected["payload"]["profile"]["notes"] = PROMPT.replace("cheerful", "هادِئ")
    expected["payload"]["a/b"] = 2
    saved = OperatorAutomationService(env.store, tenant_id=TENANT).get(rule["id"])
    assert saved["action"] == expected and result["rule"]["rule_hash"] == _listed(env)["rule_hash"]
    assert {key: saved[key] for key in ("name", "trigger_config", "guard", "enabled", "cooldown_seconds")} == {
        key: rule[key] for key in ("name", "trigger_config", "guard", "enabled", "cooldown_seconds")}
    assert "The mood is cheerful." in prompts[0] and "The mood is هادِئ." in prompts[0] and "Changed fields: action" in prompts[0]


def test_a_rule_that_changed_since_it_was_read_is_not_overwritten(env, rule):
    service = OperatorAutomationService(env.store, tenant_id=TENANT)
    read = _listed(env)["rule_hash"]
    edit = {"automation_id": rule["id"], "expected_hash": read, "edits": [{"path": "/enabled", "value": False}]}
    with pytest.raises((ValueError, PlatformConflictError), match="changed"):
        _save_rule(env, edit, during=lambda: service.update(rule["id"], {"name": "Renamed"}))  # while the person decides
    with pytest.raises(PlatformConflictError, match="nothing was overwritten"):
        _save_rule(env, edit)
    with pytest.raises(PlatformConflictError, match="nothing was overwritten"):  # also guards the complete form
        _save_rule(env, {"automation_id": rule["id"], "expected_hash": read, "rule": {"enabled": False}})
    assert service.get(rule["id"])["enabled"] is True and service.get(rule["id"])["name"] == "Renamed"
    # That it started meanwhile is not a change of the rule.
    current = _listed(env)["rule_hash"]
    env.connection.execute("UPDATE operator_automations SET last_triggered_at='2026-01-01 00:00:00'")
    assert _listed(env)["rule_hash"] == current != read


@pytest.mark.parametrize("change, said", [
    ({"edits": [{"path": "/trigger_type", "value": "event"}]}, "cannot be changed: trigger_type"),
    ({"edits": [{"path": "/project_id", "value": "another"}]}, "cannot be changed: project_id"),
    ({"edits": [{"path": "/name", "remove": True}]}, "cannot be removed: name"),
    ({"edits": [{"path": "/enabled", "value": "false"}]}, "enabled must be true or false"),
    ({"edits": [{"path": "/action/payload/moood", "remove": True}]}, "has no 'moood'"),
    ({"edits": [{"path": "/enabled", "value": False}], "expected_hash": None}, "rule_hash"),
    ({"edits": [{"path": "/enabled", "value": False}], "rule": {"enabled": True}}, "not both"),
    ({"edits": [{"path": "/enabled", "value": False}], "automation_id": None}, "need the automation_id"),
])
def test_rule_edits_that_reach_too_far_are_refused_before_anyone_is_asked(env, rule, change, said):
    asked = []
    with pytest.raises(Exception, match=said):
        _save_rule(env, {"automation_id": rule["id"], "expected_hash": _listed(env)["rule_hash"], **change}, during=lambda: asked.append(1))
    assert not asked


def test_removing_the_guard_removes_it(env, rule):
    service = OperatorAutomationService(env.store, tenant_id=TENANT)
    service.update(rule["id"], {"guard": {"conditions": {"all": [
        {"metric": "line.consecutive_failures", "metric_args": {"line_id": rule["action"]["line_id"]}, "op": "lt", "value": 3}]}}})
    _save_rule(env, {"automation_id": rule["id"], "expected_hash": _listed(env)["rule_hash"], "edits": [{"path": "/guard", "remove": True}]})
    assert not service.get(rule["id"])["guard"]


def test_the_telegram_text_of_a_rule_change_shows_the_place_in_a_long_setting(env, rule, monkeypatch):
    _, text = _ask(env, "automation.save_rule", {"automation_id": rule["id"], "expected_hash": _listed(env)["rule_hash"], "edits": [
        {"path": "/action/payload/profile/notes", "old_text": "cheerful", "new_text": "calm"},
        {"path": "/action/payload/profile/mood", "value": "calm"}, {"path": "/trigger_config/time", "value": "07:00"}]}, monkeypatch)
    assert "• Start: every day at 06:00 (UTC) → every day at 07:00 (UTC)" in text
    assert "• Setting profile › notes" in text and "The mood is cheerful." in text and "The mood is calm." in text
    assert "• Setting profile › mood: “lively” → “calm”" in text


def test_using_the_new_version_shows_the_same_difference_once_more(env, rule, monkeypatch):
    second = _apply(env, _save(env, env.call("automation.preflight", _on_line(env))))["line_preview"]["id"]
    env.engine.db.set_line_enabled(second, enabled=True, expected_version=1, actor_id="admin")
    target = {"automation_id": rule["id"], "target_line_id": second}
    plan = env.call("automation.prepare_promotion", target)
    for text in _ask(env, "automation.promote", {**target, "plan_hash": plan["plan_hash"]}, monkeypatch):
        assert "The mood is cheerful." in text and "The mood is هادِئ." in text and "What changes in the line:" in text


# ---- the tools as an assistant sees them


def test_the_edit_form_is_advertised_with_an_example(env, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_MCP_PLUGINS", "")
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")
    import inspect

    from app.mcp_server import create_mcp_server

    mcp, _registry = create_mcp_server(env.store)
    tools = {tool.name: tool for tool in mcp._tool_manager.list_tools()}
    assert "lines.compare" in tools and tools["lines.compare"].annotations.readOnlyHint is True
    for name, whole in (("automation.preflight", "definition"), ("automation.save_rule", "rule")):
        schema = tools[name].parameters
        assert '"path"' in schema["properties"]["edits"]["description"] and whole not in schema.get("required", [])
        # Left out means left out, not an empty object that would fail its own schema.
        assert inspect.signature(tools[name].fn).parameters[whole].default is None


# ---- source files


def test_source_patches_accept_edits(monkeypatch):
    from app.services.platform_services import PlatformValidationError
    from app.services.source_workspaces import SourceWorkspaceService, _digest

    class Stop(Exception):
        pass

    def patched(changes, files):
        service = SourceWorkspaceService.__new__(SourceWorkspaceService)
        monkeypatch.setattr(service, "_current_files", lambda _: ({"revision": 3, "source_root": "."}, {}, {}, ".", files, {}, {}))

        def stop(*_args):
            raise Stop

        monkeypatch.setattr(service, "_validate_package", stop)
        with pytest.raises(Stop):
            service.apply_patch("workspace", expected_revision=3, changes=changes)
        return files

    body = "timeout = 5\r\nname = 'واضِح 📋'\r\n".encode()
    change = {"path": "a.py", "before_sha256": _digest(body)}
    edits = [{"old_text": "= 5", "new_text": "= 9"}, {"old_text": "واضِح", "new_text": "هادِئ"}]
    assert patched([change | {"edits": edits}], {"a.py": body})["a.py"] == "timeout = 9\r\nname = 'هادِئ 📋'\r\n".encode()
    for bad, said in (
        (change | {"edits": [{"old_text": "=", "new_text": "x"}]}, "Edit 1: old_text occurs 2 times"),
        (change | {"edits": [{"old_text": "retries", "new_text": "x"}]}, "was not found in a.py"),
        (change | {"edits": []}, "1 to 100"), (change | {"edits": edits, "content": None}, "either content or edits"),
        (change | {"edits": [{"old_text": "= 5", "new_text": "= 9", "count": 2}]}, "only old_text and new_text"),
        ({"path": "new.py", "before_sha256": None, "edits": edits}, "complete content"),
        ({"path": "b.bin", "before_sha256": _digest(b"\xff"), "edits": edits}, "not UTF-8"),
    ):
        with pytest.raises(PlatformValidationError, match=said):
            patched([bad], {"a.py": body, "b.bin": b"\xff"})
