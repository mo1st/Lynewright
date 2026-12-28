"""Making a new result on request: from a written file, from a prepared topic, from chosen values."""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

from app.services import creation_tools, line_creations
from app.services.operator_automation import OperatorAutomationService
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformValidationError,
)
from app.tests.test_line_corrections import (  # noqa: F401  (world and assistant are fixtures)
    LINE,
    OPERATIONS,
    PROJECT,
    REFUSED,
    SOURCE,
    TENANT,
    TIMES,
    Assistant,
    World,
    _definition,
    _file_entry,
    _operation,
    assistant,
    world,
)

QUIZ = "preview-" + "d" * 32 + "-4"
NEW = {"title": "Notes  on\npaper", "meta": {"tags": ["office", "new report"]}, "sections": SOURCE["sections"]}


def _store() -> dict[str, bytes]:
    files = {f"reports/{number}.json": json.dumps({**SOURCE, "id": f"report-{number}", "title": title}, ensure_ascii=False).encode()
             for number, title in (("007", "The weekly report"), ("012", "The office budget"), ("120", "A tidy desk"))}
    return {**files, "index.json": json.dumps({"order": [7, 12, 120], "topics": {"007": {"title": "The weekly report", "labels": []}}}).encode()}


def _zip(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as made:
        for name, body in files.items():
            made.writestr(name, body)
    return out.getvalue()


def _kinds(rule_id: str, **changes: Any) -> dict[str, Any]:
    report = {
        "id": "report", "name": "Weekly report", "about": "A short report with a clear summary", "project_id": PROJECT, "rule": rule_id,
        "without": ["start_day"],
        "vars": {"topic": "{{number}}", "invocation_key": "report-{{number}}-{{key}}", "note.title": "{{title}}"},
        "file": {
            "store": "store", "entry": "reports/{{number}}.json", "numbers": [901, 903], "set": {"id": "report-{{number}}"},
            "title": "title", "texts": {"labels": "meta.tags"}, "examples": ["007", "012"],
            "index": {"path": "index.json", "append": {"order": "{{n}}"},
                      "set": {"topics.{{number}}": {"title": "{{title}}", "labels": "{{labels}}"}}}},
        "topics": {"done_var": "already_made", "mark": {"stage": "choice", "items": "items", "field": "t"}},
        "guide": "Write it short.", **changes}
    quiz = {
        "id": "quiz", "name": "Quiz", "about": "A set of questions", "project_id": PROJECT, "line": QUIZ,
        "vars": {"key": "{{key}}", "invocation_key": "quiz-{{key}}"},
        "fields": {"options": {"var": "names", "about": "The options", "one_of": ["Alpha", "Beta", "Gamma"], "join": "|", "count": [2, 3], "count_var": "option_count",
                             "required": True},
                   "level": {"var": "look.level", "default": "easy", "one_of": ["easy", "hard"]},
                   "seed": {"var": "seed", "max": 6}}}
    return {"kinds": [report, quiz]}


@pytest.fixture
def desk(world: World, assistant: Assistant) -> Assistant:  # noqa: F811
    """The made-up line is started by a rule every day; a second line publishes without asking."""
    definition = _definition()
    definition["corrections"]["words"] = world.media("layout | chart\nmove | table".encode(), "words.txt", "text/plain")
    world.engine.db.put_line(LINE, name="Daily reports", project_id=PROJECT, definition=definition, enabled=True,
                             actor_id="test", operation_directory=OPERATIONS)
    questions = [_operation("ask"), {
        "id": "publish_direct", "kind": "operation", "contract": "demo", "operation": "publish_video", "auto_retry": 0,
        "args_template": {"services": ["youtube"], "idempotency_key": "{{run.vars.key}}-publish"}}]
    world.engine.db.put_line(QUIZ, name="Quizzes", project_id=PROJECT, definition={"stages": questions[:1]}, enabled=True,
                             actor_id="test", operation_directory=OPERATIONS, create_only=True)
    with world.store.connection() as db:  # a line that publishes by itself was accepted as such long ago
        db.execute("UPDATE production_lines SET definition_json=? WHERE id=?", (json.dumps({"stages": questions}), QUIZ))
        db.commit()
    rule = OperatorAutomationService(world.store, tenant_id=TENANT).create(
        name="Daily report", project_id=PROJECT, enabled=False, trigger_type="schedule", trigger_config={"kind": "daily", "time": "02:00", "timezone": "UTC"},
        action={"type": "start_line", "line_id": LINE, "payload": {
            "store": world.media(_zip(_store()), "store.zip"), "today": "{{due_date}}", "start_day": "2026-12-01",
            "styles": {"editor_a": "calm"}, "already_made": "012"}})
    line_creations.save(world.store, _kinds(rule["id"]))
    creation_tools.register_creation_tools(assistant.runtime)
    assistant.make = lambda **args: assistant.runtime.invoke("creations.make", assistant.actor, args)
    assistant.show = lambda **args: assistant.runtime.invoke("creations.open", assistant.actor, args)
    return assistant


def _files(world: World, reference: dict[str, Any]) -> dict[str, bytes]:  # noqa: F811
    with zipfile.ZipFile(io.BytesIO(world.engine.read_file(reference["media_id"], PROJECT, 10**7))) as opened:
        return {name: opened.read(name) for name in opened.namelist()}


def _json(world: World, reference: dict[str, Any]) -> Any:  # noqa: F811
    return json.loads(world.engine.read_file(reference["media_id"], PROJECT, 10**7))


# ---- the setting


@pytest.mark.parametrize("change, message", [
    ({"rule": ""}, "either rule or line"), ({"line": "x"}, "either rule or line"), ({"color": 1}, "unsupported fields: color"),
    ({"id": "Weekly Report"}, "short name"), ({"file": {"store": "s"}}, "file.entry"), ({"file": None, "topics": {}}, "needs file, topics or fields"),
    ({"fields": {"a": {}}}, "fields.a needs var"), ({"about": ""}, "about must be a text"),
])
def test_a_wrong_setting_is_refused_with_the_reason(change: dict[str, Any], message: str) -> None:
    with pytest.raises(PlatformValidationError, match=re.escape(message)):
        line_creations.validate(_kinds("rule-1", **change))


def test_two_kinds_cannot_have_the_same_name() -> None:
    kinds = _kinds("rule-1")
    kinds["kinds"][1]["id"] = "report"
    with pytest.raises(PlatformValidationError, match="must be a new short name"):
        line_creations.validate(kinds)


def test_values_only_the_rule_can_give_are_left_out() -> None:
    assert line_creations._settled({"a": "{{history}}", "b": {"c": 1, "d": "x {{y}}"}, "e": ["{{z}}", "f"]}) == {"b": {"c": 1}, "e": ["f"]}


def test_a_setting_with_a_name_that_is_hidden_is_not_stored(world: World) -> None:  # noqa: F811
    line_creations.save(world.store, _kinds("rule-1"))
    with pytest.raises(PlatformValidationError, match="kept secret"):
        line_creations.save(world.store, _kinds("rule-2", vars={"password": "x"}))
    assert line_creations.load(world.store)[0]["rule"] == "rule-1"


# ---- what an assistant is told


def test_the_tools_need_two_permissions_and_few_words(desk: Assistant) -> None:
    tools = {item.name: item for item in desk.runtime.definitions() if item.name.startswith("creations.")}
    assert {name: item.capability for name, item in tools.items()} == {"creations.open": "runs:read", "creations.make": "runs:start"}
    assert sum(len(item.name) + len(item.description) + len(json.dumps(item.input_schema)) for item in tools.values()) <= 3000


def test_the_list_says_what_each_kind_needs_and_whether_it_asks(desk: Assistant) -> None:
    said = desk.show().splitlines()
    assert said[1].startswith("1. report | Weekly report | A short report with a clear summary. You can write a new file or take a prepared topic. It asks for your OK")
    assert said[2].startswith("2. quiz | Quiz") and "by itself, without asking" in said[2] and "You can choose values" in said[2]


def test_a_kind_of_another_project_is_not_shown(world: World, desk: Assistant) -> None:  # noqa: F811
    stranger = Assistant(world, "default-project")
    creation_tools.register_creation_tools(stranger.runtime)
    assert "No kind of result" in stranger.runtime.invoke("creations.open", stranger.actor, {})
    with pytest.raises(PlatformNotFoundError):
        stranger.runtime.invoke("creations.make", stranger.actor, {"kind": "report", "topic": "007"})


def test_a_kind_shows_guide_example_and_next_call(desk: Assistant) -> None:
    said = desk.show(kind="report")
    for part in ("GUIDE\nWrite it short.", "EXAMPLE FILE, a finished one (topic 007)", "التَّقْرِيرُ جَاهِز", "example 012",
                 "3 prepared topics, 2 of them not made yet", "corrections.words with kind report", "creations.make with kind report and file"):
        assert part in said
    example = said.split("same form.\n")[1].split("\nMore examples")[0]
    assert json.loads(example)["title"] == "The weekly report"
    assert '"id": "report-120"' in desk.show(kind="report", example="120")
    assert "options: The options. One of: Alpha, Beta, Gamma. A list of 2 or 3. Needed." in desk.show(kind="quiz")


def test_a_kind_can_show_an_example_of_its_own(world: World, desk: Assistant) -> None:  # noqa: F811
    kinds = json.loads(json.dumps(line_creations.load(world.store)))
    kinds[0]["file"]["sample"] = {**SOURCE, "title": "How paper is made"}
    line_creations.save(world.store, {"kinds": kinds})
    said = desk.show(kind="report")
    assert "a finished one. Write yours" in said and "How paper is made" in said and "example 007 or 012" in said
    kinds[0]["file"]["sample"] = {"sections": []}
    with pytest.raises(PlatformValidationError, match="file.sample must be a complete file"):
        line_creations.validate({"kinds": kinds})


def test_prepared_topics_are_searched(desk: Assistant) -> None:
    assert desk.show(kind="report", search="").splitlines()[:3] == ["007 | The weekly report", "120 | A tidy desk", "012 | The office budget | already made"]
    assert desk.show(kind="report", search="desk").startswith("120 | A tidy desk\n\nNext: creations.make")
    assert "No prepared topic fits" in desk.show(kind="report", search="zzzz")


def test_names_are_found_before_there_is_a_run(desk: Assistant) -> None:
    assert desk.call("words", kind="report", search="chart") == "layout | chart"


# ---- a written file


def test_a_written_file_is_checked_and_drawn_first(world: World, desk: Assistant) -> None:  # noqa: F811
    answer = desk.make(kind="report", file=NEW)
    run_id = desk.started(answer)
    assert "preview 1 of a new result: Weekly report, Notes on paper" in answer and "nothing is published" in answer
    variables = world.engine._run_context(run_id)["vars"]
    assert variables["topic"] == "901" and variables["styles"] == {"editor_a": "calm"} and variables["note"] == {"title": "Notes on paper"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", variables["today"]) and re.fullmatch(r"report-901-[0-9a-f]{8}", variables["invocation_key"])
    assert "start_day" not in variables

    files = _files(world, variables["store"])
    assert set(files) == {*_store(), "reports/901.json"} and files["reports/120.json"] == _store()["reports/120.json"]
    # The place of the topic holds a known good file; the written one is the changed file.
    assert json.loads(files["reports/901.json"]) == {**SOURCE, "id": "report-901"}
    daily = json.loads(files["index.json"])
    assert daily["order"] == [7, 12, 120, 901]
    assert daily["topics"]["901"] == {"title": "Notes on paper", "labels": ["office", "new report"]}
    assert _json(world, variables["correction"]["file"]) == {**NEW, "id": "report-901"}

    assert world.stage(run_id) == "choice"
    world.finish(run_id, title="The old report")
    assert world.inputs(run_id, "plan") == {"tools.zip": "med_tools", "changed.json": variables["correction"]["file"]["media_id"]}
    world.finish(run_id, {"out/source.json": json.dumps(NEW, ensure_ascii=False).encode(), "out/times.json": json.dumps(TIMES).encode()})
    assert world.status(run_id) == "done" and not world.sent and not world.notices and not world.rule_events(run_id)
    said = desk.call("look", run_id=run_id)
    assert "Preview 1 of a new result. Content: Notes on paper" in said and "The full version is not made yet" in said


def test_the_whole_way_from_a_refused_file_to_the_question(world: World, desk: Assistant) -> None:  # noqa: F811
    first = desk.started(desk.make(kind="report", file=json.dumps(NEW, ensure_ascii=False)))
    world.finish(first, title="The old report")
    assert world.fail(first) == "failed" and not world.failures and not world.notices
    assert "The change was refused" in desk.call("look", run_id=first)
    assert "Preview 1 of a new result" in _open(desk, first) or "preview 1 of a new result" in _open(desk, first)

    second = desk.change(first, {"at": "sections.2.text", "set": "Where is the file?"}, preview=True)
    context = world.engine._run_context(second)
    assert context["vars"]["correction"]["created"] and context["vars"]["topic"] == "901" and world.stage(second) == "plan"
    repaired = _json(world, context["vars"]["correction"]["file"])
    assert repaired["sections"][2]["text"] == "Where is the file?" and repaired["title"] == NEW["title"]
    world.plan(second, repaired)
    assert world.status(second) == "done"

    full = desk.change(second)
    world.plan(full, repaired)
    assert world.rest(full) == "waiting" and len(world.sent) == 1
    question = json.dumps(world.sent[0], ensure_ascii=False, default=str)
    assert "This is a new result that was asked for: Notes on paper" in question and "corrected version" not in question
    assert "waits for Approve" in desk.call("look", run_id=full)

    # From now on the person knows it, so a change is a change.
    third = desk.change(full, {"at": "sections.2.text", "set": "Here is the file."})
    correction = world.engine._run_context(third)["vars"]["correction"]
    assert "created" not in correction and correction["summary"].startswith("sections.2.text")
    world.decide(full)
    assert world.stage(full) == "publish_direct"


def _open(desk: Assistant, run_id: str) -> str:
    return str(desk.call("open", run_id=run_id))


def test_numbers_go_on_and_the_same_file_is_not_made_twice(world: World, desk: Assistant) -> None:  # noqa: F811
    first = desk.started(desk.make(kind="report", file=NEW))
    repeated = desk.make(kind="report", file=NEW)
    assert repeated.startswith("This was already asked") and desk.started(repeated) == first
    numbers = [world.engine._run_context(desk.started(desk.make(kind="report", file={**NEW, "title": f"Report {index}"})))["vars"]["topic"]
               for index in range(3)]
    assert numbers == ["902", "903", "901"]
    assert desk.started(desk.make(kind="report", file=NEW, again=True)) != first


def test_a_correction_does_not_bring_an_old_number_back(world: World, desk: Assistant) -> None:  # noqa: F811
    first = desk.started(desk.make(kind="report", file=NEW))
    world.finish(first, title="The old report")
    world.plan(first, NEW)
    desk.make(kind="report", file={**NEW, "title": "Second"})
    desk.make(kind="report", topic="120")
    desk.change(first)
    third = desk.started(desk.make(kind="report", file={**NEW, "title": "Third"}))
    assert world.engine._run_context(third)["vars"]["topic"] == "903"


def test_the_full_version_can_be_made_at_once(world: World, desk: Assistant) -> None:  # noqa: F811
    answer = desk.make(kind="report", file=NEW, preview=False)
    run_id = desk.started(answer)
    assert "Started a new result" in answer and "about 12 minutes. Then it asks for approval." in answer
    world.finish(run_id, title="The old report")
    world.plan(run_id, NEW)
    assert world.inputs(run_id, "charts") == {"tools.zip": "med_tools"}
    assert world.rest(run_id) == "waiting"


def test_a_title_like_a_prepared_one_is_mentioned(desk: Assistant) -> None:
    assert "topic 012 has nearly this title: The office budget (already made)" in desk.make(kind="report", file={**NEW, "title": "The office budgets"})


@pytest.mark.parametrize("args, message", [
    ({}, "needs file or topic"), ({"file": NEW, "topic": "007"}, "not both"), ({"file": {"sections": []}}, "has no title"),
    ({"file": "{oops"}, "not valid JSON"), ({"topic": "444"}, "no prepared topic 444"), ({"fields": {"x": 1}, "topic": "007"}, "no field x"),
    ({"topic": "012"}, "was already made"),
])
def test_a_mistake_starts_nothing(world: World, desk: Assistant, args: dict[str, Any], message: str) -> None:  # noqa: F811
    with pytest.raises((PlatformValidationError, PlatformConflictError, PlatformNotFoundError), match=message):
        desk.make(kind="report", **args)
    assert not world.calls


# ---- a prepared topic and chosen values


def test_a_prepared_topic_is_an_ordinary_run(world: World, desk: Assistant) -> None:  # noqa: F811
    run_id = desk.started(desk.make(kind="report", topic="7"))
    context = world.engine._run_context(run_id)
    assert context["vars"]["topic"] == "007" and "correction" not in context["vars"]
    assert context["vars"]["store"]["media_id"] and context["vars"]["creation"]["title"] == "The weekly report"
    world.finish(run_id, items=[{"t": hashlib.sha256(b"007").hexdigest()}])
    with pytest.raises(PlatformConflictError, match="already made"):
        desk.make(kind="report", topic="007")
    assert desk.started(desk.make(kind="report", topic="007", again=True)) != run_id


def test_a_kind_that_publishes_by_itself_needs_a_clear_yes(world: World, desk: Assistant) -> None:  # noqa: F811
    chosen = {"options": ["alpha", "Gamma"], "seed": 77}
    with pytest.raises(PlatformConflictError, match="publishes by itself"):
        desk.make(kind="quiz", fields=chosen)
    answer = desk.make(kind="quiz", fields=chosen, publish_without_approval=True)
    assert "Then it publishes by itself" in answer
    variables = world.engine._run_context(desk.started(answer))["vars"]
    assert variables["names"] == "Alpha|Gamma" and variables["option_count"] == 2 and variables["look"] == {"level": "easy"} and variables["seed"] == "77"
    assert "Quiz" not in desk.call("open")
    assert "being made" in desk.call("look", run_id=desk.started(answer))


@pytest.mark.parametrize("fields, message", [
    ({}, "fields.options is needed"), ({"options": ["Alpha"]}, "needs 2 or 3 values"), ({"options": ["Alpha", "Gama"]}, "“Gama” is not possible"),
    ({"options": ["Alpha", "alpha"]}, "same value twice"), ({"options": ["Alpha", "Gamma"], "seed": "12345678"}, "too long"),
    ({"options": ["Alpha", "Gamma"], "level": ["easy"]}, "must be one value"),
])
def test_wrong_values_are_named(desk: Assistant, fields: dict[str, Any], message: str) -> None:
    with pytest.raises(PlatformValidationError, match=message):
        desk.make(kind="quiz", fields=fields, publish_without_approval=True)


def test_a_removed_rule_is_said_and_does_not_break_the_list(world: World, desk: Assistant) -> None:  # noqa: F811
    line_creations.save(world.store, _kinds("oam_gone"))
    assert "1. report | Weekly report | A short report with a clear summary. Not available now: Weekly report: the rule it is made from was removed." in desk.show()
    with pytest.raises(PlatformConflictError):
        desk.make(kind="report", topic="007")


def test_a_reader_cannot_start_anything(world: World, desk: Assistant) -> None:  # noqa: F811
    reader = Assistant(world, PROJECT, granted=("runs:read",))
    creation_tools.register_creation_tools(reader.runtime)
    with pytest.raises(PlatformOperationError, match="not authorized"):
        reader.runtime.invoke("creations.make", reader.actor, {"kind": "report", "topic": "007"})


def test_the_setting_can_be_loaded_from_a_file(world: World, desk: Assistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:  # noqa: F811
    path = tmp_path / "kinds.json"
    path.write_text(json.dumps(_kinds("rule-2")), encoding="utf-8")
    monkeypatch.setattr(line_creations, "PlatformStore", lambda: world.store)
    assert line_creations._main([str(path)]) == 0 and line_creations._main(["show"]) == 0
    assert "saved: report, quiz" in capsys.readouterr().out and line_creations.load(world.store)[0]["rule"] == "rule-2"
