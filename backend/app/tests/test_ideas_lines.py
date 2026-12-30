"""The ready-made lines: they pass the check of every line, they run, and an idea saves them with their times."""
from __future__ import annotations

import json
from typing import Any

import jsonschema
import pytest

from app.integrations.ai_writer.provider import AiWriter
from app.integrations.json_feed.provider import JsonFeed
from app.services import ideas_starters
from app.services.ideas import Ideas
from app.services.ideas_ai import IdeaAi
from app.services.ideas_lines import IdeaLines
from app.services.ideas_proposals import checked_rule, rule_words
from app.services.line_engine import ProductionLineEngine, _resolve
from app.services.operator_automation import OperatorAutomationService
from app.services.platform_services import PlatformConflictError, PlatformStore, PlatformValidationError
from app.tests.apps_support import PROJECT, prepare
from app.tests.test_ideas import WHERE, WHO, NoAi, PlayedAi, said

PAGE = "https://www.example.com/news"
ANSWERS: dict[str, dict[str, Any]] = {
    "watch-page": {"name": "News of the club", "url": PAGE, "about": "Is a new course announced?"},
    "watch-numbers": {"name": "Low stock", "url": "https://www.example.com/stock.json", "list": "items", "label": "name", "number": "left", "sign": "<", "limit": 5},
    "daily-summary": {"name": "Morning news", "urls": [PAGE, "https://www.example.org/"], "about": "Local events"},
    "check-list": {"name": "Closing time", "points": ["Lights are off", "Doors are locked"]},
}


class Directory(dict):
    """The operations of a server where everything that the starters need is connected."""

    def __init__(self) -> None:
        pages = {"type": "object", "properties": {"urls": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string", "format": "uri"}}},
                 "required": ["urls"], "additionalProperties": False}
        super().__init__({("lynewright.tools.workspace", "fetch_pages"): {"schema": pages}, ("lynewright.ai.writer", "generate_json"): {"schema": AiWriter.operation_schemas["generate_json"]},
                          ("lynewright.tools.json_feed", "fetch_json"): {"schema": JsonFeed.operation_schemas["fetch_json"]}})

    def operations_for_lines(self, actor: Any, *, project_id: str) -> list[dict[str, Any]]:
        return [{"contract": contract, "operation": operation, "schema": entry["schema"], "description": "", "purpose": "general"} for (contract, operation), entry in self.items()]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return prepare(tmp_path, monkeypatch)


@pytest.fixture
def steps(monkeypatch):
    """Operations wait here until the test answers them."""
    waiting: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(ProductionLineEngine, "_schedule_stage", lambda self, run_id, stage, item_index=None, **_: waiting.append((run_id, stage)) or {"status": "queued"})
    return waiting


def service(ai: IdeaAi | None = None, directory: Any = None) -> Ideas:
    store = PlatformStore()
    return Ideas(store, ai=ai or NoAi(), lines=IdeaLines(store, tenant_id="ten_default", directory=Directory() if directory is None else directory),
                 background=lambda work: None, pause=lambda seconds: None)


def play(waiting: list[tuple[str, dict[str, Any]]], answers: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    engine, calls = ProductionLineEngine(PlatformStore(), tenant_id="ten_default"), []
    while waiting:
        run_id, stage = waiting.pop(0)
        context = engine.db._object(engine._run_row(run_id)["vars_json"], {})
        arguments = _resolve(stage["args_template"], engine._template_context(run_id, context, stage["args_template"]))
        jsonschema.validate(arguments, Directory()[(stage["contract"], stage["operation"])]["schema"])
        calls.append((stage["operation"], arguments))
        engine._stage_update(run_id, stage["id"], status="done", output=answers[stage["operation"]])
        engine._merge_stage_output(run_id, stage["id"], answers[stage["operation"]])
        engine._advance(run_id)
    return calls


def messages(run_id: str) -> list[str]:
    run = ProductionLineEngine(PlatformStore(), tenant_id="ten_default").get_run(run_id)
    return [event["detail"]["message"] for event in run["timeline"] if event["type"] == "notification"]


@pytest.mark.parametrize("starter", ANSWERS)
def test_every_ready_made_line_passes_the_check_before_saving(setup, starter):
    made = ideas_starters.starter_line(starter, ANSWERS[starter])
    service().lines.check(made["definition"], made["rule"], PROJECT)
    assert "{{answer" not in json.dumps(made) and made["plan"] and rule_words(made["rule"]).startswith("It starts ")


def test_a_check_list_is_saved_and_waits_for_its_person(setup):
    ideas = service()
    idea = ideas.start(text="a list to check and approve", starter="check-list", answers=ANSWERS["check-list"], actor=WHO, **WHERE)
    assert idea["state"] == "proposal" and idea["can_accept"] and "It waits for your decision before it goes on." in idea["reach"], idea
    done = ideas.accept(idea["id"], actor=WHO, proposal_sha256=idea["proposal_sha256"], **WHERE)
    assert done["state"] == "building" and "first run" in done["progress"]
    assert ideas._step(idea["id"], PROJECT) is False
    ready = ideas.get(idea["id"], **WHERE)
    assert ready["state"] == "ready" and [item["passed"] for item in ready["checks"]] == [True] * 3 and ready["makes"][0]["kind"] == "line"
    line_id = ready["makes"][0]["id"]
    rule, = OperatorAutomationService(PlatformStore(), tenant_id="ten_default").list(project_id=PROJECT)
    assert rule["action"]["line_id"] == line_id and rule["trigger_config"]["time"] == "08:00"

    # A change goes to the same line, with new times and only one rule.
    changed = ideas.answer(idea["id"], answers={"time": "18:30"}, actor=WHO, **WHERE)
    ideas.accept(changed["id"], actor=WHO, **WHERE)
    rule, = OperatorAutomationService(PlatformStore(), tenant_id="ten_default").list(project_id=PROJECT)
    assert rule["trigger_config"]["time"] == "18:30" and ideas._load(idea["id"], PROJECT)["line_id"] == line_id
    with pytest.raises(PlatformConflictError):
        ideas.answer(idea["id"], answers={"starter": "website", "name": "A"}, actor=WHO, **WHERE)


def test_a_watched_page_tells_only_what_changed(setup, steps):
    ideas = service()
    idea = ideas.start(text="tell me when the page changes", starter="watch-page", answers=ANSWERS["watch-page"], actor=WHO, **WHERE)
    ideas.accept(idea["id"], actor=WHO, **WHERE)
    assert ideas._step(idea["id"], PROJECT) is True      # The first run is still working.
    page = {"sources": [{"url": PAGE, "text": "Courses"}]}
    calls = play(steps, {"fetch_pages": page, "generate_json": {"document": {"changed": False, "note": "No new course.", "message": ""}}})
    assert calls[0] == ("fetch_pages", {"urls": [PAGE]}) and calls[1][1]["context"]["last_note"] == []
    stored = ideas._load(idea["id"], PROJECT)
    assert ideas._step(idea["id"], PROJECT) is False and ideas.get(idea["id"], **WHERE)["state"] == "ready" and messages(stored["run_id"]) == []

    second = ideas.lines.first_run(stored["line_id"], stored["rule_id"], project_id=PROJECT, actor=WHO)
    calls = play(steps, {"fetch_pages": page, "generate_json": {"document": {"changed": True, "note": "A course in May.", "message": "There is a new course in May."}}})
    assert calls[1][1]["context"]["last_note"] == [{"note": "No new course."}] and messages(second) == ["There is a new course in May."]


def test_watched_numbers_and_the_daily_summary(setup, steps):
    ideas = service()
    idea = ideas.start(text="watch my stock", starter="watch-numbers", answers=ANSWERS["watch-numbers"], actor=WHO, **WHERE)
    ready = ideas.accept(idea["id"], actor=WHO, **WHERE)
    assert ready["state"] == "ready" and steps == [], ready      # Its schedule starts it at once.
    stored = ideas._load(idea["id"], PROJECT)
    for left, expected in ((2, 1), (9, 0)):
        run_id = ideas.lines.first_run(stored["line_id"], stored["rule_id"], project_id=PROJECT, actor=WHO)
        play(steps, {"fetch_json": {"items": [{"name": "Screws", "number": left}]}})
        assert len(messages(run_id)) == expected, (left, messages(run_id))

    idea = ideas.start(text="a summary each day", starter="daily-summary", answers=ANSWERS["daily-summary"], actor=WHO, **WHERE)
    ideas.accept(idea["id"], actor=WHO, **WHERE)
    calls = play(steps, {"fetch_pages": {"sources": [{"url": PAGE, "text": "Fair"}]}, "generate_json": {"document": {"title": "Today", "summary": "A fair.", "points": [], "message": "A fair."}}})
    assert [name for name, _ in calls] == ["fetch_pages", "generate_json"] and len(messages(ideas._load(idea["id"], PROJECT)["run_id"])) == 1


def test_a_line_says_what_must_be_connected_first(setup):
    class Nothing(Directory):
        def __init__(self) -> None:
            dict.__init__(self)

    ideas = service(directory=Nothing())
    idea = ideas.start(text="tell me when the page changes", starter="watch-page", answers=ANSWERS["watch-page"], actor=WHO, **WHERE)
    assert idea["state"] == "proposal" and not idea["can_accept"] and [item["where"] for item in idea["needs"]] == ["/integrations", "/integrations"]
    with pytest.raises(PlatformConflictError, match="Workspace tools"):
        ideas.accept(idea["id"], actor=WHO, **WHERE)


def test_the_real_catalogue_is_understood(setup):
    from app.services.integration_operations import build_tenant_operation_catalog

    ideas = service(directory=build_tenant_operation_catalog("ten_default"))
    assert isinstance(ideas.lines.operations(PROJECT), list)
    assert ideas.start(text="list", starter="check-list", answers=ANSWERS["check-list"], actor=WHO, **WHERE)["can_accept"]


def test_steps_of_the_ai_are_checked_and_repaired(setup, steps):
    good = {"stages": [{"id": "read", "kind": "operation", "contract": "lynewright.tools.json_feed", "operation": "fetch_json", "args_template": {"urls": ["https://www.example.com/a.json"], "fields": {"name": "name"}}},
                       {"id": "tell", "kind": "notify", "message_template": "Read."}]}
    bad = {"stages": [{"id": "send", "kind": "operation", "contract": "made.up", "operation": "send", "args_template": {}}]}
    rule = json.dumps({"trigger_config": {"kind": "weekly", "days": ["monday"], "time": "07:00", "timezone": "UTC"}, "payload": {}})
    ai = PlayedAi(said("line", name="Feed", summary=["It reads the feed."], definition_json=json.dumps(bad), rule_json=rule),
                  said("line", name="Feed", summary=["It reads the feed."], definition_json=json.dumps(good), rule_json=rule))
    ideas = service(ai)
    idea = ideas.start(text="xyz every monday", actor=WHO, **WHERE)
    assert idea["state"] == "proposal" and len(ai.asked) == 2 and "The steps do not fit together" in ai.asked[1], idea
    assert "It uses lynewright.tools.json_feed: fetch json." in idea["reach"] and "It starts on Monday at 07:00 (UTC)." in idea["reach"]
    ideas.accept(idea["id"], actor=WHO, **WHERE)
    run_id = ideas._load(idea["id"], PROJECT)["run_id"]
    engine = ProductionLineEngine(PlatformStore(), tenant_id="ten_default")
    engine._fail_stage(run_id, "read", RuntimeError("The address does not answer."))
    assert ideas._step(idea["id"], PROJECT) is False
    failed = ideas.get(idea["id"], **WHERE)
    assert failed["state"] == "failed" and "first run did not work" in failed["error"] and failed["makes"][0]["id"]


def test_an_ai_cannot_let_assistants_decide_or_use_other_starts(setup):
    line = {"review_by": "dashboard_or_assistant", "stages": [{"id": "ask", "kind": "gate:review", "items_template": []}]}
    idea = service(PlayedAi(*[said("line", name="A", definition_json=json.dumps(line))] * 3)).start(text="xyz", actor=WHO, **WHERE)
    assert idea["state"] == "questions" and "Only a person may decide" in idea["summary"][0]
    for value in ({"trigger_type": "event", "trigger_config": {}}, {"trigger_config": {"kind": "hourly"}}, {"trigger_config": {"kind": "daily", "time": "7"}}):
        with pytest.raises(PlatformValidationError):
            checked_rule(value)
    assert checked_rule({}) is None
