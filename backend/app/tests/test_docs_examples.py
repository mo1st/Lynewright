"""The complete lines in docs/examples.md are valid and really run from the first stage to the last."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from app.integrations.ai_writer.provider import AiWriter
from app.integrations.json_feed.provider import JsonFeed
from app.integrations.packager.provider import Packager
from app.services import line_runner, runner_runtime_config, runtime_limits
from app.services.line_engine import ProductionLineEngine, _resolve, validate_definition
from app.tests.test_line_foreach import engine  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
PROJECT = "examples"
SHA = "a" * 64


def _object(**fields: str) -> dict[str, Any]:
    return {"schema": {"type": "object", "properties": {name: {"type": kind} for name, kind in fields.items()},
                       "required": list(fields), "additionalProperties": False}}


OPERATIONS = {
    ("lynewright.tools.json_feed", "fetch_json"): {"schema": JsonFeed.operation_schemas["fetch_json"]},
    ("lynewright.ai.writer", "generate_json"): {"schema": AiWriter.operation_schemas["generate_json"]},
    ("lynewright.media.package", "package_artifacts"): {"schema": Packager.operation_schemas["package_artifacts"]},
    ("example.website", "check_page"): _object(url="string"),
    ("example.website", "save_table"): _object(name="string", rows="array"),
    ("example.documents", "extract_fields"): _object(media_id="string"),
    ("example.accounting", "create_entry"): _object(supplier="string", total="number"),
    ("example.market", "search"): _object(topic="string"),
    ("example.pictures", "make_ad"): _object(headline="string", text="string", picture="string"),
    ("example.ads", "start_ad"): _object(headline="string", text="string", media_id="string"),
    ("example.ads", "read_results"): _object(days="integer"),
    ("example.ads", "show_ad"): _object(ad="string"),
    ("example.ads", "stop_ad"): _object(ad="string"),
}


def _lines() -> dict[str, dict[str, Any]]:
    text = (ROOT / "docs" / "examples.md").read_text(encoding="utf-8")
    found = re.findall(r"^## ([^\n]+)\n.*?```json\n(.*?)\n```", text, re.MULTILINE | re.DOTALL)
    return {title: json.loads(body) for title, body in found}


LINES = _lines()
FEED = {"items": [{"name": "Slow pages", "state": "open", "level": 1, "value": 3, "change": 1},
                  {"name": "No sign-in", "state": "open", "level": 3, "value": 5, "change": 2}],
        "artifacts": [{"artifact_id": "med_feed", "sha256": SHA, "bytes": 10}]}
ANSWERS = {
    "fetch_json": lambda args: FEED,
    "generate_json": lambda args: {"document": {"title": "Week 1", "summary": "Two facts.", "points": []},
                                   "artifacts": [{"artifact_id": "med_text", "sha256": SHA, "bytes": 20}]},
    "package_artifacts": lambda args: {"artifacts": [{"artifact_id": "med_zip", "sha256": SHA, "bytes": 30}]},
    "check_page": lambda args: {"url": args["url"], "score": 95 if args["url"].endswith("/good") else 40},
    "save_table": lambda args: {"rows": len(args["rows"])},
    "extract_fields": lambda args: {"supplier": args["media_id"], "total": 12.5},
    "create_entry": lambda args: {"ok": True},
    "search": lambda args: {"items": [{"title": f"Others who sell {args['topic']}"}]},
    "make_ad": lambda args: {"headline": args["headline"], "text": args["text"], "media_id": f"med_{args['picture']}"},
    "start_ad": lambda args: {"ad": args["media_id"]},
    "read_results": lambda args: {"items": [{"ad": "a1", "headline": "Good", "cost_per_sale": 4},
                                            {"ad": "a2", "headline": "Weak", "cost_per_sale": 31},
                                            {"ad": "a3", "headline": "Weaker", "cost_per_sale": 58}]},
    "show_ad": lambda args: {"ad": args["ad"], "headline": f"Ad {args['ad']}"},
    "stop_ad": lambda args: {"stopped": args["ad"]},
}


def _run(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch, title: str,  # noqa: F811
         variables: dict[str, Any], decision: Any = None) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    waiting: list[tuple[dict[str, Any], int | None]] = []
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(engine, "_schedule_stage",
                        lambda run_id, stage, item_index=None, **_: waiting.append((stage, item_index)) or {"status": "queued"})
    engine.db.put_line("example", name=title, project_id=PROJECT, definition=LINES[title], enabled=True,
                       actor_id="test", operation_directory=OPERATIONS, create_only=True)
    run_id = engine.start("example", variables=variables, project_id=PROJECT, actor={"user_id": "test"})["id"]
    for _ in range(50):
        while waiting:
            stage, index = waiting.pop(0)
            operation = str(stage["operation"])
            row = engine._run_row(run_id)
            context = (engine._item_context(run_id, stage["id"], index) if index is not None
                       else engine.db._object(row["vars_json"], {}))
            template = stage["args_template"]
            args = _resolve(template, engine._template_context(run_id, context, template))
            jsonschema.validate(args, OPERATIONS[(stage["contract"], operation)]["schema"])
            calls.append((operation, args))
            output = ANSWERS[operation](args)
            if index is not None:
                engine._handle_for_each_update(run_id, engine._stage(run_id, stage["id"]), {
                    "status": "succeeded", "result": output, "error": "", "metadata": {"item_index": index, "phase": "start"}})
            else:
                engine._stage_update(run_id, stage["id"], status="done", output=output)
                engine._merge_stage_output(run_id, stage["id"], output)
                engine._advance(run_id)
        run = engine.get_run(run_id)
        if run["status"] != "waiting":
            return run, calls
        engine.continue_run(run_id, value=decision)
    raise AssertionError("The example did not finish.")


def test_the_page_has_every_example() -> None:
    assert list(LINES) == ["Watch a public feed", "Write a report and let a person approve it",
                           "Check every page of a website", "Read documents and send only the approved ones",
                           "Launch a product with several projects", "Watch the ads and stop the weak ones"]


def test_watching_a_feed_tells_only_when_something_is_serious(engine, monkeypatch) -> None:  # noqa: F811
    run, _ = _run(engine, monkeypatch, "Watch a public feed", {})
    stages = {stage["stage_id"]: stage for stage in run["stages"]}
    assert run["status"] == "done" and stages["serious"]["output"]["items"] == [{"name": "No sign-in", "level": 3}]
    assert stages["tell"]["status"] == "done"


def test_watching_a_quiet_feed_ends_without_a_message(engine, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setitem(ANSWERS, "fetch_json", lambda args: {**FEED, "items": []})
    run, _ = _run(engine, monkeypatch, "Watch a public feed", {})
    assert run["status"] == "done" and "tell" not in {stage["stage_id"] for stage in run["stages"]}


def test_a_report_is_packed_only_after_its_review(engine, monkeypatch) -> None:  # noqa: F811
    run, calls = _run(engine, monkeypatch, "Write a report and let a person approve it", {"topic": "Growth"}, {"approved": True})
    assert run["status"] == "done"
    assert [name for name, _ in calls] == ["fetch_json", "generate_json", "package_artifacts"]
    assert calls[1][1]["context"]["topic"] == "Growth" and len(calls[2][1]["artifacts"]) == 2


def test_every_page_is_checked_and_only_weak_ones_are_saved(engine, monkeypatch) -> None:  # noqa: F811
    pages = [{"url": f"https://www.example.com/{name}"} for name in ("good", "a", "b", "c")]
    run, calls = _run(engine, monkeypatch, "Check every page of a website", {"pages": pages})
    assert run["status"] == "done" and [name for name, _ in calls].count("check_page") == 4
    assert [row["url"] for row in calls[-1][1]["rows"]] == [page["url"] for page in pages[1:]]


def test_only_accepted_documents_are_sent(engine, monkeypatch) -> None:  # noqa: F811
    decision = {"items": [{"id": "0", "decision": "approved"}, {"id": "1", "decision": "refused"}]}
    run, calls = _run(engine, monkeypatch, "Read documents and send only the approved ones",
                      {"documents": [{"media_id": "med_1"}, {"media_id": "med_2"}]}, decision)
    assert run["status"] == "done"
    assert [args for name, args in calls if name == "create_entry"] == [{"supplier": "med_1", "total": 12.5}]


def test_several_projects_launch_only_the_accepted_ads(engine, monkeypatch) -> None:  # noqa: F811
    ads = [{"headline": f"Ad {number}", "text": "Text", "picture": str(number)} for number in (1, 2, 3)]
    monkeypatch.setitem(ANSWERS, "generate_json", lambda args: {"document": {"ads": ads}})
    decision = {"items": [{"id": "0", "decision": "approved"}, {"id": "1", "decision": "refused"},
                          {"id": "2", "decision": "approved"}]}
    run, calls = _run(engine, monkeypatch, "Launch a product with several projects",
                      {"product": "a tea pot", "pages": [{"url": "https://www.example.com/"}]}, decision)
    assert run["status"] == "done"
    facts = next(args for name, args in calls if name == "generate_json")["context"]
    assert facts["market"] == [{"title": "Others who sell a tea pot"}] and facts["pages"][0]["score"] == 40
    assert [args["media_id"] for name, args in calls if name == "start_ad"] == ["med_1", "med_3"]


def test_only_the_chosen_weak_ads_are_stopped(engine, monkeypatch) -> None:  # noqa: F811
    decision = {"items": [{"id": "0", "decision": "approved"}, {"id": "1", "decision": "refused"}]}
    run, calls = _run(engine, monkeypatch, "Watch the ads and stop the weak ones", {}, decision)
    assert run["status"] == "done"
    assert [args for name, args in calls if name == "stop_ad"] == [{"ad": "a3"}]


def test_good_ads_are_left_alone(engine, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setitem(ANSWERS, "read_results", lambda args: {"items": [{"ad": "a1", "headline": "Good", "cost_per_sale": 4}]})
    run, calls = _run(engine, monkeypatch, "Watch the ads and stop the weak ones", {})
    assert run["status"] == "done" and [name for name, _ in calls] == ["read_results"]


def test_the_first_line_of_the_start_guide_runs(engine, monkeypatch) -> None:  # noqa: F811
    guide = (ROOT / "docs" / "getting-started.md").read_text(encoding="utf-8")
    monkeypatch.setitem(LINES, "first", json.loads(re.search(r"```json\n(.*?)\n```", guide, re.DOTALL).group(1)))
    run, _ = _run(engine, monkeypatch, "first", {"task": "the new price list"}, {"approved": True})
    assert run["status"] == "done"
    assert [stage["stage_id"] for stage in run["stages"]] == ["ask", "tell"]


def test_the_line_on_the_front_page_runs(engine, monkeypatch) -> None:  # noqa: F811
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    monkeypatch.setitem(LINES, "readme", json.loads(re.search(r"```json\n(.*?)\n```", readme, re.DOTALL).group(1)))
    assert _run(engine, monkeypatch, "readme", {"task": "it"}, {"approved": True})[0]["status"] == "done"


def test_the_guide_on_isolation_and_errors_matches_the_code() -> None:
    text = (ROOT / "docs/isolation-resources-errors.md").read_text(encoding="utf-8")
    definition = json.loads(re.search(r"```json\n(.*?)```", text, re.DOTALL).group(1))
    directory = {("example.checker", "check_page"): _object(url="string"),
                 ("example.reporter", "make_report"): _object(pages="array")}
    stages = validate_definition(definition, operation_directory=directory)["stages"]
    assert [stage["id"] for stage in stages] == ["check", "report"]
    assert runner_runtime_config.DEFAULT_LIMITS == {"cpus": 1.0, "memory": "512m", "pids": 128}
    limits = runtime_limits.defaults()
    assert (limits[runtime_limits.AI_WRITER_BUDGET], limits[runtime_limits.CODEX_DAILY_TEXT_CALLS],
            limits[runtime_limits.STAGE_STALL_ALERT], limits[runtime_limits.HOLD_AFTER_FAILED_RUNS]) == (300, 400, 15, 0)
    assert line_runner.MAX_RETRIES == 3


def _anchors(text: str) -> set[str]:
    headings = re.findall(r"^#{1,6} (.+)$", re.sub(r"```.*?```", "", text, flags=re.DOTALL), re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", re.sub(r"[`*]", "", item).lower()).replace(" ", "-") for item in headings}


@pytest.mark.parametrize("name", ["README.md", "SUPPORT.md", "llms.txt", "docs/README.md", "docs/assistants.md", "docs/combine-projects.md", "docs/demos.md", "docs/examples.md",
                                  "docs/faq.md", "docs/getting-started.md", "docs/isolation-resources-errors.md", "docs/make-it-yours.md"])
def test_links_and_pictures_of_the_guides_exist(name: str) -> None:
    text = (ROOT / name).read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'(?:src|srcset)="([^"]+)"', text)
    for link in links:
        target, _, anchor = link.partition("#")
        if "://" in link or target.startswith("templates/starters/"):  # The starters join the tree when it is exported.
            continue
        file = (ROOT / name).parent / target if target else ROOT / name
        assert file.exists(), f"{name}: {link}"
        if anchor:
            assert anchor in _anchors(file.read_text(encoding="utf-8")), f"{name}: {link}"
    assert not re.search(r"!\[\]\(", text), f"{name}: a picture has no description"
