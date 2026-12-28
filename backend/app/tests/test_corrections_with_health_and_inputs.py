"""Corrections and planned retries beside the overview, the health checks, the approvals and the input checks."""
from __future__ import annotations

import time

import pytest

from app.services import choice_channel, decision_scope, run_diagnostics
from app.services.attention import AttentionService
from app.services.line_inputs import check_inputs, line_inputs
from app.services.platform_services import PlatformValidationError
from app.services.run_failure_channel import never_arrived, waited_in_line
from app.services.tool_arguments import check_arguments
from app.tests.test_line_corrections import (  # noqa: F401 - world is a fixture
    LINE, OPERATIONS, PROJECT, REFUSED, TECHNICAL, TENANT, World, _definition, world,
)


def _failed(world: World) -> list[str]:  # noqa: F811
    with pytest.MonkeyPatch.context() as patch:  # the made-up chat of this world has no dates
        patch.setattr(choice_channel, "latest_session", lambda **_: None)
        return [item["run_id"] for item in AttentionService(world.store, tenant_id=TENANT).summary()["failed"]]


def test_a_preview_or_a_refused_change_is_no_failure_and_hides_none(world: World) -> None:  # noqa: F811
    good = world.day()
    refused = world.correct(good)
    assert world.fail(refused, REFUSED) == "failed" and _failed(world) == []
    broken = world.engine.start(LINE, project_id=PROJECT, variables={"today": "2026-12-26", "invocation_key": "next"})["id"]
    assert world.fail(broken, TECHNICAL) == "failed" and _failed(world) == [broken]
    preview = world.correct(good, preview=True)
    assert world.plan(preview) == "done"
    assert _failed(world) == [broken]  # a preview of another result says nothing about the line


def test_a_correction_that_fails_for_good_is_shown_and_a_better_one_clears_it(world: World) -> None:  # noqa: F811
    first = world.day()
    correction = world.correct(first)
    world.plan(correction)
    assert world.fail(correction, TECHNICAL) == "failed" and _failed(world) == [correction]
    second = world.correct(first)
    world.plan(second)
    assert world.rest(second) == "waiting"
    world.decide(second)
    assert world.finish(second) == "done" and _failed(world) == []


def test_a_correction_keeps_what_the_earlier_decision_covered(world: World) -> None:  # noqa: F811
    first = world.day()
    context = world.engine._run_context(first)
    assert decision_scope.recorded(context, "approve_result")
    correction = world.correct(first)
    carried = world.engine._run_context(correction)
    # The approval of the first version is not taken over: the corrected one asks its own question.
    assert decision_scope.recorded(carried, "approve_result") == ""
    world.plan(correction)
    assert world.rest(correction) == "waiting"
    assert decision_scope.recorded(world.engine._run_context(correction), "approve_result")


def test_an_approval_does_not_cover_a_line_that_was_changed_under_a_correction(world: World) -> None:  # noqa: F811
    correction = world.correct(world.day())
    world.plan(correction)
    assert world.rest(correction) == "waiting"
    changed = _definition()
    changed["stages"][-1]["args_template"]["services"] = ["youtube"]
    world.engine.db.put_line(LINE, name="Daily reports", project_id=PROJECT, definition=changed, enabled=True,
                             actor_id="test", operation_directory=OPERATIONS)
    with pytest.raises(decision_scope.DecisionOutdated):
        world.engine._require_current_decision(world.engine._run_row(correction), "publish_direct")


def test_files_of_a_correction_are_no_input_of_the_line() -> None:
    definition = _definition()
    found = line_inputs(definition)
    names = {item["name"] for group in ("required", "conditional", "optional") for item in found.get(group, [])}
    assert not any(name.startswith("correction") for name in names)
    assert {item["name"] for item in found["required"]} == {"invocation_key"}
    assert check_inputs(definition, {"invocation_key": "a"})[0] == []
    entry = {"$when": "{{run.vars.extra?}}", "path": "{{run.vars.extra.path}}"}
    assert line_inputs({"stages": [{"id": "job", "kind": "operation", "args_template": {"files": [entry, "{{run.vars.name}}"]}}]}) == {
        "required": [{"name": "name", "stages": ["job"]}],
        "optional": [{"name": "extra", "stages": ["job"]}, {"name": "extra.path", "stages": ["job"]}]}


def test_the_correction_tools_ignore_a_project_and_refuse_other_unknown_names() -> None:
    schema = {"type": "object", "additionalProperties": False, "required": ["run_id"], "properties": {"run_id": {"type": "string"}}}
    assert check_arguments("corrections.look", schema, {"run_id": "r", "project_id": "guessed"}) == {"run_id": "r"}
    for name, extra in (("corrections.look", "runid"), ("runs.cancel", "project_id")):
        with pytest.raises(PlatformValidationError):
            check_arguments(name, schema, {"run_id": "r", extra: "x"})


def test_a_planned_try_and_a_wait_for_room_are_explained_as_such() -> None:
    now = time.time()
    stage = {"stage_id": "render", "status": "running", "runner_phase": "start", "error": ""}
    step = {"status": "queued", "updated_at": now, "available_at": now + 600, "retry_count": 0, "error": "HTTP 503"}
    ask = dict(last_event_age=5, stall_seconds=900)
    assert "starts again by itself" in run_diagnostics.why_stuck(stage, {**step, "retry_at": now + 600, "busy_since": 0}, **ask)
    assert "Waiting in line" in run_diagnostics.why_stuck(stage, {**step, "retry_at": 0, "busy_since": now - 60}, **ask)


def test_a_refused_job_never_arrived() -> None:
    assert never_arrived(waited_in_line(7200, "admission_rejected: not enough memory"))
