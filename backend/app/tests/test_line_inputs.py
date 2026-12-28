"""Which inputs a line needs, and a start that refuses before anything runs."""
from __future__ import annotations

import pytest

from app.services.line_inputs import check_inputs, line_inputs
from app.services.operator_automation import OperatorAutomationService
from app.tests.test_tool_arguments import PROJECT, TENANT, connected

# "write" and "check" run every time; what comes after the stopping condition may never run.
STAGES = [
    {"id": "check", "kind": "gate:review", "items_template": [{"id": "one", "title": "{{run.vars.topic}} {{run.vars.style?}}"}]},
    {"id": "tell", "kind": "notify", "message_template": "{{run.vars.topic}} {{run.vars.recovery}} {{stages.check.output}}"},
    {"id": "enough", "kind": "condition", "when": {"path": "run.vars.force", "equals": True, "action": "stop"}},
    {"id": "last", "kind": "notify", "message_template": "{{run.vars.closing.text}}"},
]


def test_required_optional_and_conditional_inputs_are_told_apart() -> None:
    assert line_inputs({"stages": STAGES}) == {
        "required": [{"name": "topic", "stages": ["check", "tell"]}],
        "conditional": [{"name": "closing.text", "stages": ["last"]}],
        "optional": [{"name": "force", "stages": ["enough"]}, {"name": "style", "stages": ["check"]}],
    }
    assert line_inputs({"stages": []}) == {"required": []}


def test_only_a_certain_problem_counts_as_missing() -> None:
    missing, warnings = check_inputs({"stages": STAGES}, {})
    assert missing == [("topic", ["check", "tell"])]
    assert warnings == ["Not given, and needed if their stages run: closing.text."]
    assert check_inputs({"stages": STAGES}, {"topic": "", "closing": {"text": None}}) == ([], [])  # given, even if empty
    assert check_inputs({"stages": STAGES}, {}, skip=["check", "tell"])[0] == []  # finished stages are not run again
    assert check_inputs({"stages": STAGES}, {"topic": "x", "topik": "y", "closing": {"text": "z"}})[1] == [
        "This line does not use: 'topik'."]


@pytest.mark.parametrize("stage", [
    {"id": "each", "kind": "for_each", "items": "{{run.vars.list?}}", "args_template": {"a": "{{run.vars.only_with_items}}"}},
    {"id": "job", "kind": "async_operation", "args_template": {}, "status_args_template": {"id": "{{run.vars.only_for_status}}"}},
    {"id": "publish", "kind": "stepped_operation", "operation": "publish_video",  # the reviewer can switch it off
     "args_template": {"services": ["one-platform"], "title": "{{run.vars.only_if_published}}"}},
])
def test_values_that_some_runs_never_read_are_not_required(stage) -> None:
    result = line_inputs({"stages": [stage]})
    assert result["required"] == [] and len(result["conditional"]) == 1


@pytest.fixture()
def wire(monkeypatch):
    with connected(monkeypatch) as opened:
        opened.engine.db.put_line("line", name="Line", project_id=PROJECT, enabled=True, actor_id="admin",
                                  operation_directory=set(), definition={"stages": STAGES})
        yield opened


def test_a_start_without_a_required_input_is_refused_before_a_run_exists(wire) -> None:
    text = wire.refused("runs.start", line_id="line", vars={"topik": "x"})
    assert "'topic' (read by check, tell)" in text and "allow_missing=true" in text and "Nothing was started." in text
    assert wire.engine.list_run_ids(project_id=PROJECT) == []
    started = wire.call("runs.start", line_id="line", allow_missing=True)
    assert started["warnings"][0].startswith("Started without: topic.")
    complete = wire.call("runs.start", line_id="line", vars={"topic": "x", "extra": 1})
    assert complete["warnings"] == ["Not given, and needed if their stages run: closing.text.", "This line does not use: 'extra'."]
    silent = wire.call("runs.start", line_id="line", vars={"topic": "x", "closing": {"text": "bye"}})
    assert "warnings" not in silent
    assert wire.call("lines.get", line_id="line")["inputs"]["required"] == [{"name": "topic", "stages": ["check", "tell"]}]


def _rule(wire, payload, **changes):
    service = OperatorAutomationService(wire.store, tenant_id=TENANT)
    values = {"name": "Daily", "trigger_type": "schedule", "trigger_config": {"kind": "daily", "time": "05:00", "timezone": "UTC"},
              "action": {"line_id": "line", "payload": payload}, "enabled": False, "project_id": PROJECT}
    return service.create(**{**values, **changes})["id"]


def test_a_start_can_take_the_inputs_of_a_rule(wire) -> None:
    rule = _rule(wire, {"topic": "From the rule {{due_date}}", "closing": {"text": "Bye"}})
    started = wire.call("runs.start", line_id="line", automation_id=rule)
    variables = wire.engine.get_run(started["job_id"])["context"]["vars"]
    assert variables["topic"].startswith("From the rule 20") and variables["closing"] == {"text": "Bye"}
    assert started["inputs_from_rule"] == {"automation_id": rule, "name": "Daily", "vars": ["closing", "topic"]}
    own = wire.call("runs.start", line_id="line", automation_id=rule, vars={"topic": "Mine"})
    assert wire.engine.get_run(own["job_id"])["context"]["vars"]["topic"] == "Mine"
    assert OperatorAutomationService(wire.store, tenant_id=TENANT).list_firings(rule) == []  # the rule itself did not fire


def test_values_that_only_an_event_can_give_are_named(wire) -> None:
    rule = _rule(wire, {"topic": "{{event.payload.title}}"}, trigger_type="event", trigger_config={"patterns": ["line.run.done"]})
    text = wire.refused("runs.start", line_id="line", automation_id=rule)
    assert "'topic'" in text and "Pass them in vars" in text and "Nothing was started." in text
    wire.call("runs.start", line_id="line", automation_id=rule, vars={"topic": "By hand"})
    other = _rule(wire, {"topic": "x"}, project_id="another-project")
    assert "not found" in wire.refused("runs.start", line_id="line", automation_id=other)
    assert len(wire.engine.list_run_ids(project_id=PROJECT)) == 1


def test_a_continued_run_counts_the_inputs_it_already_has(wire) -> None:
    first = wire.call("runs.start", line_id="line", vars={"topic": "Kept"})["job_id"]
    wire.call("runs.cancel", run_id=first)
    again = wire.call("runs.start", line_id="line", continue_from_run_id=first)
    assert wire.engine.get_run(again["job_id"])["context"]["vars"]["topic"] == "Kept"
