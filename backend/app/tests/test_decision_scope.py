"""An approval holds only for what the person was asked about.

Continuing a run, or running a step again, must ask again when the inputs or the steps the
approval set free are different, and must not ask when nothing changed.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import choice_channel, decision_scope, integration_operations, line_engine, line_runner, review_media
from app.services import run_failure_channel
from app.services.line_engine import ProductionLineEngine, handle_runner_update
from app.services.platform_services import PlatformConflictError, PlatformStore

TENANT, PROJECT, LINE = "ten_scope", "scope-project", "line"
OPERATIONS = {("demo", name): {"schema": {"type": "object"}}
              for name in ("make", "pictures", "render", "publish_video", "send")}
GATE = {"id": "approve", "kind": "gate:review", "items_template": [{"label": "Video"}]}


def _op(stage_id: str, operation: str = "", **args: Any) -> dict[str, Any]:
    return {"id": stage_id, "kind": "operation", "contract": "demo", "operation": operation or stage_id, "args_template": args}


def _publish(**args: Any) -> dict[str, Any]:
    return _op("publish", "publish_video", **{"caption": "{{run.vars.caption}}", **args})


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(tmp_path / "scope.sqlite3", timeout=10, check_same_thread=False)
        db.row_factory = sqlite3.Row
        opened.append(db)
        return db

    store = PlatformStore(connect)
    started: list[tuple[str, dict[str, Any]]] = []
    asked: list[dict[str, Any]] = []
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change", lambda *_a, **_k: None)
    monkeypatch.setattr(ProductionLineEngine, "_operation_actor", lambda *_a, **_k: object())
    monkeypatch.setattr(line_engine, "_wire_media_arguments", lambda args, *_a, **_k: args)
    monkeypatch.setattr(line_engine, "_operation_directory", lambda: {
        key: {"risk_class": "SAFE_OPERATION"} for key in OPERATIONS if key[1] not in {"send"}})
    monkeypatch.setattr(review_media, "attach_review_media", lambda items, **_k: items)
    directory = next(name for name in dir(integration_operations) if name.startswith("build_tenant_operation_"))
    monkeypatch.setattr(integration_operations, directory, lambda _t: SimpleNamespace(
        resolve_operation=lambda *_a, **_k: {"operation_id": "op", "entry": {}, "descriptor": {"read_only": False}}))
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_k: True)
    monkeypatch.setattr(choice_channel, "request_choice",
                        lambda **k: asked.append(k) or {"session_id": f"s{len(asked)}", "status": "open"})

    def schedule(contract: str, operation: str, args: dict[str, Any], **k: Any) -> dict[str, Any]:
        started.append((k["metadata"]["stage_id"], args))
        return {"run_key": k["run_key"]}

    monkeypatch.setattr(line_runner, "schedule_step", schedule)
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)

    class World:
        def __init__(self) -> None:
            self.engine, self.started, self.asked, self.store = engine, started, asked, store

        def line(self, *stages: dict[str, Any], line_id: str = LINE, review_by: str = "dashboard", enabled: bool = True) -> None:
            engine.db.put_line(line_id, name="Daily video", project_id=PROJECT, enabled=enabled, actor_id="t",
                               definition={"review_by": review_by, "stages": list(stages)}, operation_directory=OPERATIONS)

        def start(self, **variables: Any) -> str:
            return engine.start(LINE, variables=variables, project_id=PROJECT)["id"]

        def again(self, run_id: str, *, line_id: str = LINE, stage_id: str = "", **variables: Any) -> dict[str, Any]:
            return engine.start(line_id, variables=variables, project_id=PROJECT,
                                continue_from={"run_id": run_id, "stage_id": stage_id})

        def finish(self, run_id: str, stage_id: str, *, status: str = "succeeded", result: dict[str, Any] | None = None,
                   index: int | None = None) -> None:
            key = (engine._stage_runner(run_id, stage_id)["runner_key"] if index is None else
                   engine._stage_item_rows(run_id, stage_id)[index]["runner_key"])
            handle_runner_update({
                "tenant_id": TENANT, "run_key": key, "status": status, "result": result or {}, "error": "Bad input.",
                "metadata": {"line_run_id": run_id, "stage_id": stage_id, "phase": "start",
                             **({"item_index": index} if index is not None else {})}}, store=store)

        def approve(self, run_id: str, **value: Any) -> None:
            source = "telegram" if engine.db.get_line(engine.get_run(run_id)["line_id"])["definition"]["review_by"] == "telegram" else "dashboard"
            engine.continue_run(run_id, value={"approved": True, **value}, decision_source=source)

        def names(self) -> list[str]:
            return [name for name, _args in started]

        def at(self, run_id: str) -> tuple[str, str]:
            run = engine.get_run(run_id)
            return run["status"], run["current_stage"]

    yield World()
    for db in opened:
        db.close()


def _failed_publish(world, **variables: Any) -> str:
    """A run that was approved with caption A and then failed while publishing."""
    run_id = world.start(caption="A", **variables)
    if world.engine.get_run(run_id)["current_stage"] == "make":
        world.finish(run_id, "make", result={"video": "v1"})
    assert world.at(run_id) == ("waiting", "approve")
    world.approve(run_id)
    world.finish(run_id, "publish", status="failed")
    assert world.at(run_id) == ("failed", "publish")
    world.started.clear()
    return run_id


# ------------------------------------------------- runs.start with continue_from_run_id

def test_an_unchanged_continuation_needs_no_new_approval(world) -> None:
    world.line(_op("make"), GATE, _publish())
    first = _failed_publish(world)
    second = world.again(first)
    assert (second["status"], second["current_stage"]) == ("running", "publish") and "approval_note" not in second
    assert world.started == [("publish", {"caption": "A"})]
    # The same values given again are no change, and the approval still holds for the run after that.
    world.finish(second["id"], "publish", status="failed")
    third = world.again(second["id"], caption="A")
    assert (third["status"], third["current_stage"]) == ("running", "publish")


def test_changed_inputs_are_not_released_by_the_old_approval(world) -> None:
    world.line(_op("make"), GATE, _publish())
    first = _failed_publish(world)
    second = world.again(first, caption="B")
    assert (second["status"], second["current_stage"]) == ("waiting", "approve")
    assert world.started == []  # neither published nor made again
    assert second["approval_note"] == (
        'The earlier decision at "approve" was not reused, because the inputs changed (caption). '
        "The run asks for it again before it goes on.")
    world.approve(second["id"])
    assert world.started == [("publish", {"caption": "B"})]


def test_the_new_question_shows_what_changed(world) -> None:
    world.line(_op("make"), GATE, _publish(), review_by="telegram")
    second = world.again(_failed_publish(world), caption="A new caption")
    assert world.at(second["id"]) == ("waiting", "approve") and len(world.asked) == 2
    assert "Changed since last review:\n• caption: A new caption" in world.asked[-1]["text"]
    assert "Changed since" not in world.asked[0]["text"]


def test_an_input_nothing_after_the_approval_reads_changes_nothing(world) -> None:
    world.line(_op("make"), GATE, _publish(idempotency_key="{{run.vars.key}}"))
    first = _failed_publish(world, key="one-one-one", note="x")
    # A new key names a new attempt to publish the same content; "note" is not used at all.
    second = world.again(first, key="two-two-two", note="y")
    assert world.at(second["id"]) == ("running", "publish")
    assert world.started == [("publish", {"caption": "A", "idempotency_key": "two-two-two"})]


def test_a_rehearsal_approval_does_not_release_the_real_thing(world) -> None:
    stop = {"id": "stop", "kind": "condition", "when": {"action": "skip", "path": "run.vars.rehearsal?", "truthy": False}}
    world.line(GATE, _op("make"), stop, _publish())
    run_id = world.start(caption="A", rehearsal=True)
    world.approve(run_id)
    world.finish(run_id, "make", status="failed")
    second = world.again(run_id, rehearsal=False)
    assert world.at(second["id"]) == ("waiting", "approve")


def test_a_newer_revision_with_other_steps_after_the_approval_asks_again(world) -> None:
    world.line(_op("make"), GATE, _publish())
    first = _failed_publish(world)
    world.line(_op("make"), GATE, _publish(channel="other"), line_id="line-2")
    second = world.again(first, line_id="line-2")
    assert (second["status"], second["current_stage"]) == ("waiting", "approve") and world.started == []
    assert "because the steps after it changed" in second["approval_note"]
    # A copy of the line with the same steps goes straight on.
    world.line(_op("make"), GATE, _publish(), line_id="line-3")
    third = world.again(first, line_id="line-3")
    assert (third["status"], third["current_stage"]) == ("running", "publish")


def test_the_line_itself_changed_after_the_approval(world) -> None:
    world.line(_op("make"), GATE, _publish())
    first = _failed_publish(world)
    world.line(_op("make"), GATE, _publish(channel="other"))
    assert world.at(world.again(first)["id"]) == ("waiting", "approve")
    # Only switched off and on again: the content is the same.
    world.line(_op("make"), GATE, _publish(), enabled=False)
    world.line(_op("make"), GATE, _publish())
    assert world.at(world.again(first)["id"]) == ("running", "publish")


def test_a_run_from_before_this_check_asks_again_only_when_unsure(world) -> None:
    world.line(_op("make"), GATE, _publish())
    first = _failed_publish(world)
    context = world.engine.get_run(first)["context"]
    context.pop(decision_scope.KEY)
    world.engine._set_run(first, context=context)
    second = world.again(first)
    assert world.at(second["id"]) == ("running", "publish")
    assert decision_scope.recorded(second["context"], "approve")  # known from now on
    world.line(_op("make"), GATE, _publish())  # saved again: what the old run was approved on is not known
    assert world.at(world.again(first)["id"]) == ("waiting", "approve")


def test_an_approval_given_under_a_weaker_policy_is_not_enough(world) -> None:
    world.line(_op("make"), GATE, _publish(), review_by="dashboard_or_assistant")
    first = _failed_publish(world)
    world.line(_op("make"), GATE, _publish(), line_id="line-2", review_by="telegram")
    assert world.at(world.again(first, line_id="line-2")["id"]) == ("waiting", "approve")
    assert len(world.asked) == 1


def test_a_named_later_stage_does_not_jump_over_the_question(world) -> None:
    world.line(_op("make"), GATE, _op("render", caption="{{run.vars.caption}}"), _publish())
    run_id = world.start(caption="A")
    world.finish(run_id, "make")
    world.approve(run_id)
    world.finish(run_id, "render")
    world.finish(run_id, "publish", status="failed")
    world.started.clear()
    second = world.again(run_id, stage_id="publish", caption="B")
    assert world.at(second["id"]) == ("waiting", "approve") and world.started == []
    world.approve(second["id"])
    assert world.started == [("render", {"caption": "B"})]


def test_finished_work_between_is_kept_when_its_inputs_did_not_change(world) -> None:
    world.line(_op("make"), GATE, _op("render", scene="{{stages.make.output.scene}}"), _publish())
    run_id = world.start(caption="A")
    world.finish(run_id, "make", result={"scene": "s1"})
    world.approve(run_id)
    world.finish(run_id, "render", result={"video": "v1"})
    world.finish(run_id, "publish", status="failed")
    world.started.clear()
    second = world.again(run_id, caption="B")
    world.approve(second["id"])
    assert world.started == [("publish", {"caption": "B"})]  # the video was not rendered again
    assert world.engine.get_run(second["id"])["context"]["stages"]["render"]["output"] == {"video": "v1"}


def test_what_was_already_published_is_not_published_twice(world) -> None:
    def post(stage_id: str, service: str) -> dict[str, Any]:
        return _op(stage_id, "publish_video", caption="{{run.vars.caption}}", services=[service])

    world.line(GATE, post("first", "youtube"), post("second", "tiktok"))
    run_id = world.start(caption="A")
    world.approve(run_id)
    world.finish(run_id, "first")
    world.finish(run_id, "second", status="failed")
    world.started.clear()
    second = world.again(run_id, caption="B")
    assert world.at(second["id"]) == ("waiting", "approve")
    assert world.engine.publish_question(second["id"]) == []  # one platform is left, so there is nothing to choose
    world.approve(second["id"])
    assert world.started == [("second", {"caption": "B", "services": ["tiktok"]})]


# ------------------------------------------------- other decisions, and reviews still to come

def test_a_choice_is_asked_again_when_what_it_released_changed(world) -> None:
    choice = {"id": "topic", "kind": "gate:choice", "options_template": [{"label": "One"}, {"label": "Two"}]}
    world.line(choice, _publish())
    run_id = world.start(caption="A")
    world.engine.continue_run(run_id, value={"choice": {"label": "One"}})
    world.finish(run_id, "publish", status="failed")
    assert world.at(world.again(run_id)["id"]) == ("running", "publish")
    second = world.again(run_id, caption="B")
    assert world.at(second["id"]) == ("waiting", "topic")
    assert "Asked again, because this changed:\n• caption: B" in world.asked[-1]["text"]


def test_a_review_still_to_come_shows_the_change_so_nothing_is_asked_twice(world) -> None:
    script = {"id": "script_review", "kind": "gate:review", "items_template": [{"label": "Script"}]}
    world.line(script, _op("render", look="old"), GATE, _publish())
    run_id = world.start(caption="A")
    world.approve(run_id)
    world.finish(run_id, "render", status="failed")
    world.line(script, _op("render", look="fixed"), GATE, _publish(), line_id="line-2")
    second = world.again(run_id, line_id="line-2", caption="B")
    assert world.at(second["id"]) == ("running", "render") and "approval_note" not in second
    world.finish(second["id"], "render")
    assert world.at(second["id"]) == ("waiting", "approve")
    # Without the second review nobody would see the change.
    world.line(script, _op("render", look="fixed"), _publish(), line_id="line-3")
    assert world.at(world.again(run_id, line_id="line-3")["id"]) == ("waiting", "script_review")


def test_a_review_to_come_does_not_excuse_something_sent_before_it(world) -> None:
    script = {"id": "script_review", "kind": "gate:review", "items_template": [{"label": "Script"}]}
    world.line(script, _op("send", text="{{run.vars.caption}}"), GATE, _publish())
    run_id = world.start(caption="A")
    world.approve(run_id)
    world.finish(run_id, "send", status="failed")
    assert world.at(world.again(run_id, caption="B")["id"]) == ("waiting", "script_review")


def test_an_image_review_counts_as_a_decision(world) -> None:
    world.line(_op("pictures"), _op("send", text="{{run.vars.caption}}"))
    run_id = world.start(caption="A")
    world.finish(run_id, "pictures", status="waiting", result={"waiting": {"kind": "review", "ref": "r1"}})
    world.finish(run_id, "pictures", result={"approved": 3})
    world.finish(run_id, "send", status="failed")
    world.started.clear()
    assert world.at(world.again(run_id)["id"]) == ("running", "send")
    world.started.clear()
    second = world.again(run_id, caption="B")
    assert world.at(second["id"]) == ("running", "pictures") and world.names() == ["pictures"]
    # Waiting for a machine is not a decision.
    assert decision_scope.waits_for_a_person({"waiting": {"kind": "external"}}) is False


# ------------------------------------------------- running a step again in the same run

def test_a_retry_on_a_changed_line_is_refused_before_anything_starts(world) -> None:
    world.line(_op("make"), GATE, _publish(idempotency_key="publish-1"))
    first = _failed_publish(world)
    world.engine.retry_stage(first, "publish")
    world.finish(first, "publish", status="failed")
    assert world.names() == ["publish"]
    world.line(_op("make"), GATE, _publish(idempotency_key="publish-1", channel="other"))
    for options in ({}, {"new_attempt": True}):
        with pytest.raises(PlatformConflictError, match="the approval is asked again first"):
            world.engine.retry_stage(first, "publish", **options)
    assert world.at(first) == ("failed", "publish") and world.names() == ["publish"]


def test_the_telegram_retry_button_says_why_nothing_started(world, monkeypatch) -> None:
    world.line(_op("make"), GATE, _publish())
    first = _failed_publish(world)
    world.line(_op("make"), GATE, _publish(channel="other"))
    session = {"id": "s", "tenant_id": TENANT, "project_id": PROJECT, "run_id": first, "stage_id": "publish", "text": ""}
    monkeypatch.setattr(run_failure_channel, "get_session", lambda _id: session)
    monkeypatch.setattr(run_failure_channel, "_authorize", lambda value, _link: value)
    monkeypatch.setattr(run_failure_channel, "_reopen", lambda _id: None)
    monkeypatch.setattr(run_failure_channel, "log_event", lambda **_k: None)
    monkeypatch.setattr(run_failure_channel, "_db", _OneRow)
    with pytest.raises(run_failure_channel.RunFailureError, match="does not cover this step any more. Nothing was started"):
        run_failure_channel.act(session_id="s", action="retry", link={"id": "l"}, engine=world.engine)
    assert world.started == []


class _OneRow:
    """A database where the button is still open."""

    def __enter__(self) -> "_OneRow":
        return self

    def __exit__(self, *_a: Any) -> None:
        return None

    def close(self) -> None:
        return None

    def execute(self, *_a: Any) -> SimpleNamespace:
        return SimpleNamespace(rowcount=1)


def test_results_made_again_before_an_approval_are_shown_before_they_are_published(world) -> None:
    batch = {"id": "batch", "kind": "for_each", "items": "{{run.vars.values}}", "contract": "demo", "operation": "make",
             "input": {"value": "{{item}}"}, "on_item_error": "continue", "concurrency": 2}
    world.line(batch, {**GATE, "items_template": "{{stages.batch.items}}"},
               _op("publish", "publish_video", results="{{stages.batch.items}}"))
    run_id = world.start(values=["a", "b"])
    world.finish(run_id, "batch", index=0, result={"label": "A"})
    world.finish(run_id, "batch", index=1, status="failed")
    assert world.at(run_id) == ("waiting", "approve")
    world.approve(run_id)
    world.finish(run_id, "publish", status="failed")
    world.started.clear()

    world.engine.retry_failed_items(run_id, "batch")
    world.finish(run_id, "batch", index=1, result={"label": "B"})
    assert world.at(run_id) == ("waiting", "approve") and world.names() == ["batch"]
    waiting = next(item for item in world.engine.get_run(run_id)["stages"] if item["stage_id"] == "approve")
    assert [item["label"] for item in waiting["output"]["items"]] == ["A", "B"]
    world.approve(run_id)
    assert [item["label"] for item in world.started[-1][1]["results"]] == ["A", "B"]
