"""gate:review on_reject: redo -- a refusal with a reason re-runs only the producer."""
from __future__ import annotations

import copy

from app.tests.test_review_edits import DEFINITION, OPERATIONS, PROJECT, harness  # noqa: F401


def _redo_line(engine, *, rounds=2):
    definition = copy.deepcopy(DEFINITION)
    gate = definition["stages"][-1]
    gate.update({"on_reject": "redo", "max_redo_rounds": rounds})
    engine.db.put_line("redo", name="Redo", project_id=PROJECT, definition=definition,
                       enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    return engine.db.get_line("redo")


def _to_video_review(engine, sent):
    run = engine.start("redo", variables={"topic": "pencils"}, project_id=PROJECT)
    engine.continue_run(run["id"], value={"choice": sent[-1]["options"][0]["key"]}, decision_source="telegram")
    run = engine.get_run(run["id"])
    assert run["status"] == "waiting" and run["current_stage"] == "approve_result"
    return run


def test_refusal_with_reason_redoes_only_the_producer(harness):  # noqa: F811
    engine, calls, sent, _ = harness
    _redo_line(engine)
    run = _to_video_review(engine, sent)
    calls.clear()
    engine.continue_run(run["id"], value={"approved": False, "reason": "the hook picture is too small"},
                        decision_source="telegram")
    after = engine.get_run(run["id"])
    assert [name for name, _ in calls] == ["render"]
    assert "the hook picture is too small" in calls[0][1]["intent"]
    assert after["status"] == "waiting" and after["current_stage"] == "approve_result"
    assert after["context"]["review_redo_rounds"] == {"approve_result": 1}
    assert "Round 1 of 2" in after["context"]["review_last_change"]["approve_result"]["summary"]


def test_reasonless_refusal_and_round_cap_still_end_the_run(harness):  # noqa: F811
    engine, calls, sent, _ = harness
    _redo_line(engine, rounds=1)
    run = _to_video_review(engine, sent)
    engine.continue_run(run["id"], value={"approved": False, "reason": "darker"}, decision_source="telegram")
    assert engine.get_run(run["id"])["status"] == "waiting"
    engine.continue_run(run["id"], value={"approved": False, "reason": "darker again"}, decision_source="telegram")
    assert engine.get_run(run["id"])["status"] == "rejected"  # past max_redo_rounds

    run = _to_video_review(engine, sent)
    engine.continue_run(run["id"], value={"approved": False}, decision_source="telegram")
    assert engine.get_run(run["id"])["status"] == "rejected"


def test_review_feedback_template_and_field_validation(harness):  # noqa: F811
    import pytest

    from app.services.line_engine import _resolve
    from app.services.platform_services import PlatformValidationError

    engine, *_ = harness
    assert _resolve("fix: {{review.feedback}}", {"vars": {"review_feedback": "louder"}}) == "fix: louder"
    bad = copy.deepcopy(DEFINITION)
    bad["stages"][-1]["max_redo_rounds"] = 9
    with pytest.raises(PlatformValidationError, match="max_redo_rounds"):
        engine.db.put_line("bad", name="Bad", project_id=PROJECT, definition=bad, enabled=True,
                           actor_id="t", operation_directory=OPERATIONS, create_only=True)


def _with_reuse(engine):
    """The harness replaces _schedule_stage; put the real reuse check in front of it."""
    fake = engine._schedule_stage

    def schedule(run_id, stage, **kwargs):
        row = engine._run_row(run_id)
        context = engine.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        if (context.get("review_reruns") or {}).get(str(stage["id"])) and stage.get("reuse_unchanged", True):
            reused = engine._reuse_unchanged(run_id, stage, context)
            if reused is not None:
                return reused
        return fake(run_id, stage, **kwargs)

    engine._schedule_stage = schedule


def _research_takes_requests(definition):
    """A written change request is refused for a stage with no instructions-like text
    argument (it would silently ignore it). Give research a brief so "research: ..." can re-run it."""
    definition["stages"][0]["args_template"]["brief"] = "Collect facts about the topic."
    return definition


def test_unchanged_downstream_stages_are_reused_not_executed(harness):  # noqa: F811
    from app.services import review_edits

    engine, calls, _sent, _ = harness
    definition = _research_takes_requests(copy.deepcopy(DEFINITION))
    engine.db.put_line("reuse", name="Reuse", project_id=PROJECT, definition=definition,
                       enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    _with_reuse(engine)
    run = engine.start("reuse", variables={"topic": "pencils"}, project_id=PROJECT)
    calls.clear()
    review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                text="research: add one more source", actor_id="t")
    after = engine.get_run(run["id"])
    # research re-ran with the note; its document is identical, so nothing downstream ran again.
    assert [name for name, _ in calls] == ["research"]
    assert "add one more source" in calls[0][1]["brief"]
    assert after["status"] == "waiting" and after["current_stage"] == "approve_draft"
    assert after["context"]["stages"]["validate"]["output"]["ok"] is True


def test_reuse_unchanged_false_always_runs(harness):  # noqa: F811
    from app.services import review_edits

    engine, calls, _sent, _ = harness
    definition = _research_takes_requests(copy.deepcopy(DEFINITION))
    definition["stages"][1]["reuse_unchanged"] = False  # draft
    engine.db.put_line("always", name="Always", project_id=PROJECT, definition=definition,
                       enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    _with_reuse(engine)
    run = engine.start("always", variables={"topic": "pencils"}, project_id=PROJECT)
    calls.clear()
    review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                text="research: add one more source", actor_id="t")
    assert [name for name, _ in calls][:2] == ["research", "draft"]


def test_technical_failure_classifier():
    from app.services.run_failure_channel import is_technical_failure as tech

    assert tech("sandbox_creation_failed: podman exited")
    assert tech("AI provider returned HTTP 503 Service Unavailable")
    assert tech("Operation timed out after 280 seconds")
    assert tech("HTTP 429 Too Many Requests")
    assert not tech("AI answer did not match the schema")
    assert not tech("HTTP 401 unauthorized")
    assert not tech("Template reference has no value: stages.x")


def test_auto_retry_once_on_technical_error_never_on_content_error(harness):  # noqa: F811
    engine, calls, _sent, _ = harness
    run = engine.start("main", variables={"topic": "pencils"}, project_id=PROJECT)
    stage = engine._stage(run["id"], "validate")

    def running():
        engine._stage_update(run["id"], "validate", status="running")
        engine._set_run(run["id"], status="running", current_stage="validate")

    running()
    calls.clear()
    assert engine._auto_retry(run["id"], stage, "AI provider returned HTTP 502 Bad Gateway") is True
    assert [name for name, _ in calls] == ["validate"]
    assert engine.get_run(run["id"])["status"] == "waiting"
    running()
    assert engine._auto_retry(run["id"], stage, "HTTP 502 again") is False  # budget of 1 used
    assert engine._auto_retry(run["id"], {**stage, "auto_retry": 2}, "timed out") is True
    running()
    assert engine._auto_retry(run["id"], {**stage, "auto_retry": 2}, "output did not match the schema") is False
    assert engine._auto_retry(run["id"], {**stage, "auto_retry": 0}, "timed out") is False
