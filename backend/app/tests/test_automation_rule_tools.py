"""MCP tools for automation rules: read-only views and approval-bound create/change/delete."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.services.automation_rule_tools import RULE_APPROVAL_TOOL_NAMES, RULE_TOOL_NAMES, register_automation_rule_tools
from app.services.operator_automation import OperatorAutomationService
from app.services.platform_services import PlatformOperationError
from app.tests.test_assistant_mcp_tools import PROJECT, TENANT, _actor, _runtime

CAPS = {"automation:read", "automation:approve", "lines:read"}
OK = {"stages": [{"id": "note", "kind": "notify", "message_template": "hello"}]}
RULE = {
    "name": "Follow after source",
    "trigger_type": "event",
    "trigger_config": {"patterns": ["line.run.done"],
                       "where": [{"path": "payload.line_id", "op": "eq", "value": "source"}]},
    "action": {"line_id": "follow", "payload": {"from": "{{event.payload.run_id}}"}},
    "guard": {"conditions": {"all": [
        {"metric": "line.consecutive_failures", "metric_args": {"line_id": "follow"}, "op": "lt", "value": 3},
    ]}},
}


@pytest.fixture
def env(monkeypatch):
    runtime, store, engine = _runtime(monkeypatch)
    register_automation_rule_tools(runtime)
    actor = replace(_actor(), granted_capabilities=_actor().granted_capabilities | CAPS)
    for line_id, project in (("source", PROJECT), ("follow", PROJECT), ("foreign", "other-project")):
        engine.db.put_line(line_id, name=f"Line {line_id}", project_id=project, definition=OK,
                           enabled=True, actor_id="admin", operation_directory=set())
    automations = OperatorAutomationService(store, tenant_id=TENANT)
    yield SimpleNamespace(runtime=runtime, store=store, engine=engine, actor=actor, automations=automations)
    store._connection_factory().close()


def _registry(env):
    async def invoke(name, args):
        return env.runtime.invoke(name, env.actor, args, policy_context={"approved_action": True})
    return SimpleNamespace(store=env.store, current_actor=lambda: env.actor, consume_actor_call=lambda _: None,
                           get_definition=lambda name: env.runtime.get_definition(name), invoke_current=invoke)


def _context(action="accept", decision="approve", during=None):
    async def elicit(*, message, schema):
        if during is not None:
            during(message)
        return SimpleNamespace(action=action, data=SimpleNamespace(decision=decision, reason=""))
    return SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))), elicit=elicit)


def _call(env, name, args, **context):
    from app.mcp_server import _invoke_with_human_approval
    return asyncio.run(_invoke_with_human_approval(_registry(env), name, {"project_id": PROJECT, **args}, _context(**context)))


def test_tool_names_are_exposed_and_gated():
    from app.mcp_server import _HUMAN_APPROVAL_TOOL_NAMES, _ASSISTANT_TOOL_NAMES

    assert RULE_TOOL_NAMES <= _ASSISTANT_TOOL_NAMES
    assert RULE_APPROVAL_TOOL_NAMES <= _HUMAN_APPROVAL_TOOL_NAMES


def test_create_shows_the_exact_rule_and_saves_it_after_approval(env):
    seen: list[str] = []
    result = _call(env, "automation.save_rule", {"rule": RULE}, during=seen.append)
    assert result["status"] == "saved" and result["mode"] == "create"
    assert "CREATING" in seen[0] and "line.consecutive_failures" in seen[0] and "follow" in seen[0]
    [saved] = env.automations.list(project_id=PROJECT)
    assert saved["action"]["line_id"] == "follow" and saved["guard"]["conditions"]["all"][0]["value"] == 3
    listed = env.runtime.invoke("automation.list_rules", env.actor, {"project_id": PROJECT})
    assert [rule["id"] for rule in listed["rules"]] == [saved["id"]]
    assert listed["rules"][0]["last_firing"] is None and listed["rules"][0]["manageable_here"] is True


def test_declined_or_rejected_approval_saves_nothing(env, monkeypatch):
    # These answers come at once in the test; here they stand for a person's own Decline.
    monkeypatch.setattr("app.services.mcp_human_approval._auto_decline_seconds", lambda: 0)
    assert _call(env, "automation.save_rule", {"rule": RULE}, action="decline")["status"] == "declined"
    assert _call(env, "automation.save_rule", {"rule": RULE}, decision="reject")["status"] == "rejected"
    assert env.automations.list() == []


def test_handler_refuses_without_a_bound_approval(env):
    with pytest.raises(PlatformOperationError, match="human approval"):
        env.runtime.invoke("automation.save_rule", env.actor, {"project_id": PROJECT, "rule": RULE})
    assert env.automations.list() == []


def test_invalid_rule_is_refused_before_anyone_is_asked(env):
    asked: list[str] = []
    for bad in (
        {**RULE, "action": {"line_id": "foreign", "payload": {}}},                 # another project's line
        {**RULE, "action": {"contract": "x", "operation": "y", "payload": {}}},    # not a line action
        {**RULE, "guard": {"conditions": {"all": [{"metric": "nope", "op": "eq", "value": 1}]}}},
        {**RULE, "trigger_config": {"patterns": []}},
        {**RULE, "objective_template": "do things"},
    ):
        with pytest.raises(Exception):
            _call(env, "automation.save_rule", {"rule": bad}, during=asked.append)
    assert asked == [] and env.automations.list() == []


def test_change_and_delete_are_bound_to_the_rule_as_shown(env):
    created = _call(env, "automation.save_rule", {"rule": RULE})["rule"]
    seen: list[str] = []
    changed = _call(env, "automation.save_rule", {"automation_id": created["id"], "rule": {"enabled": False, "guard": None}},
                    during=seen.append)
    assert changed["mode"] == "update" and changed["rule"]["enabled"] is False and changed["rule"]["guard"] is None
    assert "CHANGING" in seen[0] and "enabled, guard" in seen[0]

    # The rule is edited elsewhere while the person is still deciding: nothing is applied.
    def edit_meanwhile(_message: str) -> None:
        env.automations.update(created["id"], {"name": "edited in the dashboard"})

    with pytest.raises(ValueError, match="changed while approval was pending"):
        _call(env, "automation.delete_rule", {"automation_id": created["id"]}, during=edit_meanwhile)
    assert len(env.automations.list()) == 1

    # The rule starts its line while the person is still deciding: its content is the same, so the answer counts.
    def starts_meanwhile(_message: str) -> None:
        with env.store.connection() as db, db:
            db.execute("UPDATE operator_automations SET last_triggered_at=CURRENT_TIMESTAMP,last_triggered_epoch=1,"
                       "next_due_at_epoch=COALESCE(next_due_at_epoch,0)+86400 WHERE id=?", (created["id"],))

    deleted = _call(env, "automation.delete_rule", {"automation_id": created["id"]}, during=starts_meanwhile)
    assert deleted["status"] == "deleted" and env.automations.list() == []


def test_rules_of_other_projects_and_non_line_rules_are_out_of_reach(env):
    foreign = env.automations.create(
        name="Foreign", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        action={"line_id": "foreign", "payload": {}}, project_id="other-project",
    )
    objective = env.automations.create(
        name="Objective", trigger_type="event", trigger_config={"patterns": ["test.ping"]},
        objective_template="Look into it", project_id=PROJECT,
    )
    with pytest.raises(Exception):
        _call(env, "automation.delete_rule", {"automation_id": foreign["id"]})
    with pytest.raises(Exception):
        _call(env, "automation.save_rule", {"automation_id": objective["id"], "rule": {"enabled": False}})
    with pytest.raises(Exception):
        env.runtime.invoke("automation.rule_history", env.actor, {"project_id": PROJECT, "automation_id": foreign["id"]})
    assert len(env.automations.list()) == 2


def test_history_and_options_read_only(env):
    created = _call(env, "automation.save_rule", {"rule": RULE})["rule"]
    env.engine.start("source", variables={}, project_id=PROJECT)
    env.automations.drain_recent_events()
    history = env.runtime.invoke("automation.rule_history", env.actor, {"project_id": PROJECT, "automation_id": created["id"]})
    assert [firing["status"] for firing in history["firings"]] == ["dispatched"]
    assert history["firings"][0]["summary"].startswith("Started line run")
    options = env.runtime.invoke("automation.rule_options", env.actor, {"project_id": PROJECT})
    assert {"source", "follow"} <= {line["line_id"] for line in options["lines"]}
    assert "foreign" not in {line["line_id"] for line in options["lines"]}
    assert "line.last_run_status" in {metric["metric"] for metric in options["metrics"]}
    assert "line.run.failed" in options["triggers"]["event"]["line_events"]


LONG_PROFILE = {"sections": [{"name": f"part {index}", "notes": "n" * 80, "tags": ["a", "b"]} for index in range(30)],
                "tail": "END-A"}
LONG_RULE = {
    "name": "Daily long payload",
    "trigger_type": "schedule",
    "trigger_config": {"kind": "daily", "time": "05:00", "timezone": "UTC"},
    "action": {"line_id": "follow", "payload": {
        "profile": LONG_PROFILE, "topics": [f"topic number {index}" for index in range(40)],
        "item": "it-{{due_date}}", "flag": True, "count": 7,
    }},
    "guard": {"conditions": {"all": [
        {"metric": "line.consecutive_failures", "metric_args": {"line_id": "follow"}, "op": "lt", "value": 3},
    ]}},
    "cooldown_seconds": 600,
    "enabled": False,
}


def _approval(env, args):
    from app.services.automation_rule_tools import approval_request

    return approval_request(env.store, env.actor, "automation.save_rule", {"project_id": PROJECT, **args})


def test_short_rule_is_shown_exactly_as_before(env):
    from app.services.automation_rule_tools import _planned, _short

    _, _, prompt = _approval(env, {"rule": RULE})
    rule = _planned(env.store, env.actor, "automation.save_rule", {"project_id": PROJECT, "rule": RULE})["rule"]
    assert prompt.endswith(f"Rule: {_short(rule, 5000)}") and "bytes)" not in prompt


def test_long_rule_shows_every_key_and_short_value_and_marks_what_is_cut(env):
    _, subject, prompt = _approval(env, {"rule": LONG_RULE})
    assert len(prompt) <= 2000                     # the Telegram reviewer sees summary[:2000]
    for text in ('"follow"', '"kind": "daily"', '"time": "05:00"', '"cooldown_seconds": 600', '"enabled": false',
                 "line.consecutive_failures", '"item": "it-{{due_date}}"', '"flag": true', '"count": 7',
                 '"profile": ', '"topics": '):
        assert text in prompt, text
    profile_bytes = len(json.dumps(LONG_PROFILE, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert f"… ({profile_bytes:,} bytes)" in prompt and "END-A" not in prompt
    topics_bytes = len(json.dumps(LONG_RULE["action"]["payload"]["topics"], ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
    assert re.search(r'"topics": "\[\\"topic number 0\\",.*… \(' + f"{topics_bytes:,}" + r' bytes\)"', prompt)
    assert "topic number 39" not in prompt

    # Only the hidden tail of a long value changes: the text shown is the same, the approval subject is not.
    changed = json.loads(json.dumps(LONG_RULE))
    changed["action"]["payload"]["profile"]["tail"] = "END-B"
    _, changed_subject, changed_prompt = _approval(env, {"rule": changed})
    assert changed_prompt == prompt
    assert changed_subject["rule_hash"] != subject["rule_hash"]


def test_long_rule_change_and_delete_prompts_stay_complete(env):
    seen: list[str] = []
    created = _call(env, "automation.save_rule", {"rule": LONG_RULE}, during=seen.append)["rule"]
    assert len(seen[0]) <= 2000 and "bytes)" in seen[0]
    _, _, update_prompt = _approval(env, {"automation_id": created["id"], "rule": {"enabled": True}})
    assert len(update_prompt) <= 2000 and "Changed fields: enabled" in update_prompt
    assert update_prompt.count('"cooldown_seconds": 600') == 2 and update_prompt.count('"count": 7') == 2
    from app.services.automation_rule_tools import approval_request

    _, _, delete_prompt = approval_request(env.store, env.actor, "automation.delete_rule",
                                           {"project_id": PROJECT, "automation_id": created["id"]})
    assert len(delete_prompt) <= 2000 and '"count": 7' in delete_prompt and "bytes)" in delete_prompt


@pytest.mark.parametrize("tool,args", [
    ("automation.list_rules", {}),
    ("automation.rule_options", {}),
    ("automation.rule_history", {"automation_id": "oam_" + "0" * 24}),
    ("automation.save_rule", {"rule": RULE}),
    ("automation.delete_rule", {"automation_id": "oam_" + "0" * 24}),
])
def test_caller_without_capability_is_refused(env, tool, args):
    plain = replace(_actor(), granted_capabilities=frozenset({"lines:read", "runs:read"}))
    with pytest.raises(PlatformOperationError, match="not authorized"):
        env.runtime.invoke(tool, plain, {"project_id": PROJECT, **args})
