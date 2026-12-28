"""Correcting a finished result: change its file, look at a preview, make it again, decide."""
from __future__ import annotations

import base64
import copy
import io
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient  # loaded here, before a test puts its own class in place of Thread

from app.database import get_connection, init_db
from app.services import (
    choice_channel,
    correction_edits,
    correction_tools,
    line_corrections,
    line_engine,
    review_media,
    runtime_limits,
    tenancy,
)
from app.services.core_tools import CoreToolRuntime
from app.services.integration_artifacts import materialize_artifact_bytes
from app.services.line_engine import ProductionLineEngine, handle_runner_update, validate_definition
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformStore,
    PlatformValidationError,
)

TENANT = "ten_corrections"
PROJECT = "docs"
FAMILY = "preview-" + "c" * 32
LINE = f"{FAMILY}-1"
OPERATIONS = {
    ("demo", "work"): {"schema": {"type": "object"}},
    ("demo", "publish_video"): {"schema": {"type": "object"}},
}
REFUSED = ("Integration execution did not succeed: failed (execution exec_" + "b" * 32
           + "; job ej_1; task_nonzero_exit [category=nonzero_exit; exit=1; job=ej_1])")
TECHNICAL = "HTTP 503 service unavailable"
SOURCE = {
    "title": "The weekly report", "meta": {"tags": ["office", "report"]},
    "sections": [
        {"kind": "say", "by": "editor_a", "text": "التَّقْرِيرُ جَاهِز", "tone": "calm"},
        {"kind": "show", "steps": [{"layout": "chart"}, {"layout": "table"}]},
        {"kind": "say", "by": "editor_b", "text": "Where is my report?"},
    ],
}
REAL_THREAD = threading.Thread
TIMES = {"sections.0": [0.0, 2.4], "sections.1": [2.4, 5.1], "sections.2": [65.0, 67.9]}


def _file_entry(name: str, reference: str) -> dict[str, Any]:
    path = f"run.vars.correction.{reference}"
    return {"$when": f"{{{{{path}?}}}}", "path": name, "artifact_id": f"{{{{{path}.media_id?}}}}",
            "bytes": f"{{{{{path}.bytes?}}}}", "sha256": f"{{{{{path}.sha256?}}}}"}


def _operation(stage_id: str, *inputs: dict[str, Any], **options: Any) -> dict[str, Any]:
    return {"id": stage_id, "kind": "operation", "contract": "demo", "operation": "work", "auto_retry": 0,
            "args_template": {"idempotency_key": f"{{{{run.vars.invocation_key}}}}-{stage_id}",
                              "intent": {"input_artifacts": [{"path": "tools.zip", "artifact_id": "med_tools"}, *inputs]}},
            **options}


def _definition(**changes: Any) -> dict[str, Any]:
    return {
        "review_by": "telegram",
        "stages": [
            _operation("choice"),
            _operation("plan", _file_entry("changed.json", "file")),
            {"id": "preview_stop", "kind": "condition",
             "when": {"action": "stop", "path": "run.vars.correction.preview?", "truthy": False}},
            _operation("charts", _file_entry("old-charts.zip", "kept.charts")),
            _operation("render"),
            {"id": "approve_result", "kind": "gate:review",
             "items_template": [{"label": "Report | {{run.vars.today}} | {{stages.choice.output.title}}"}]},
            {"id": "publish_direct", "kind": "operation", "contract": "demo", "operation": "publish_video", "auto_retry": 0,
             "args_template": {"services": ["youtube", "tiktok"], "idempotency_key": "{{run.vars.invocation_key}}-publish"}},
        ],
        "corrections": {
            "file": {"stage": "plan", "path": "out/source.json"}, "rerun_from": "plan", "preview_until": "preview_stop",
            "keep": {"charts": {"stage": "charts", "path": "out/charts.zip"}},
            "pictures": [{"stage": "render", "path": "out/sheet-1.jpg"}, {"stage": "plan", "path": "out/sheet-1.jpg"},
                         {"stage": "plan", "path": "out/sheet-2.jpg"}],
            "times": [{"stage": "render", "path": "out/times.json"}, {"stage": "plan", "path": "out/times.json"}],
            "minutes": 12,
        },
        **changes,
    }


class World:
    """A made-up line whose steps are played by hand: ``finish`` and ``fail`` answer the step in flight."""

    def __init__(self, store: PlatformStore, monkeypatch: pytest.MonkeyPatch) -> None:
        self.store = store
        self.engine = ProductionLineEngine(store, tenant_id=TENANT)
        self.calls: list[dict[str, Any]] = []
        self.failures: list[str] = []
        self.notices: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.closed: list[tuple[str, str]] = []
        self.deliver = True
        world = self

        def schedule(engine: ProductionLineEngine, run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
            stage_id = str(stage["id"])
            context = engine._run_context(run_id)
            world.calls.append({"run": run_id, "stage": stage_id,
                                "args": kwargs.get("payload") or line_engine._resolve(stage["args_template"], context)})
            engine._stage_update(run_id, stage_id, status="running", runner_key=f"rk-{stage_id}", increment=True)
            engine._set_run(run_id, status="running", current_stage=stage_id)
            return {"status": "queued"}

        monkeypatch.setattr(ProductionLineEngine, "_schedule_stage", schedule)
        monkeypatch.setattr("app.services.run_failure_channel.notify_line_failure",
                            lambda **facts: world.failures.append(facts["run_id"]) or "open")

        async def notice(**facts: Any) -> None:
            world.notices.append(facts["title"])

        monkeypatch.setattr("app.services.notification_gateway.send_notification", notice)
        monkeypatch.setattr(line_engine.threading, "Thread", _Now)
        monkeypatch.setattr(line_corrections.threading, "Thread", _Now)
        monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_: True)
        monkeypatch.setattr(choice_channel, "request_choice", self._ask)
        monkeypatch.setattr(choice_channel, "latest_session", self._latest)
        monkeypatch.setattr(choice_channel, "get_session", lambda session_id: next(
            (item for item in world.sent if item["id"] == session_id), None))
        monkeypatch.setattr(choice_channel, "supersede_live", self._supersede)
        monkeypatch.setattr(choice_channel, "show_closed", lambda session_id, reason: world.closed.append((session_id, reason)))
        monkeypatch.setattr(review_media, "attach_review_media", lambda items, **_: items)

    # the chat

    def _ask(self, **question: Any) -> dict[str, Any]:
        session = {**question, "id": f"chc_{len(self.sent)}", "status": "sending", "message_id": ""}
        self.sent.append(session)
        if self.deliver:
            self.arrive(session)
        return {"session_id": session["id"], "status": "sending"}

    def arrive(self, session: dict[str, Any]) -> None:
        session.update(status="open", message_id=f"m-{session['id']}")

    def _latest(self, *, tenant_id: str, project_id: str, set_key: str) -> dict[str, Any] | None:
        found = [item for item in self.sent if item["set_key"] == set_key]
        return {"id": found[-1]["id"], "status": found[-1]["status"], "detail": "",
                "live": found[-1]["status"] in {"sending", "open"}} if found else None

    def _supersede(self, *, tenant_id: str, project_id: str, set_key: str) -> int:
        for item in self.sent:
            if item["set_key"] == set_key:
                item["status"] = "superseded"
        return 1

    # the steps

    def media(self, body: bytes, name: str = "file", content_type: str = "application/octet-stream") -> dict[str, Any]:
        record = materialize_artifact_bytes(
            tenant_id=TENANT, project_id=PROJECT, origin_url=f"test://{uuid.uuid4().hex}", body=body, name=name,
            content_type=content_type, store=self.store)
        return {"media_id": record["id"], "bytes": len(body), "sha256": record["metadata"]["sha256"]}

    def status(self, run_id: str) -> str:
        return str(self.engine._run_row(run_id)["status"])

    def stage(self, run_id: str) -> str:
        return str(self.engine._run_row(run_id)["current_stage"])

    def finish(self, run_id: str, files: dict[str, bytes] | None = None, **output: Any) -> str:
        artifacts = [{"path": path, **self.media(body, path)} for path, body in (files or {}).items()]
        return self._answer(run_id, status="succeeded", result={**output, "artifacts": artifacts})

    def fail(self, run_id: str, error: str = REFUSED) -> str:
        return self._answer(run_id, status="failed", error=error)

    def _answer(self, run_id: str, **update: Any) -> str:
        stage_id = self.stage(run_id)
        handle_runner_update({
            "tenant_id": TENANT, "run_key": f"rk-{stage_id}", "result": {}, "error": "", **update,
            "metadata": {"line_run_id": run_id, "stage_id": stage_id, "phase": "start"}}, store=self.store)
        return self.status(run_id)

    def args(self, run_id: str, stage_id: str) -> dict[str, Any]:
        return [item["args"] for item in self.calls if item["run"] == run_id and item["stage"] == stage_id][-1]

    def inputs(self, run_id: str, stage_id: str) -> dict[str, str]:
        return {item["path"]: item["artifact_id"] for item in self.args(run_id, stage_id)["intent"]["input_artifacts"]}

    def plan(self, run_id: str, source: Any = None) -> str:
        return self.finish(run_id, {
            "out/source.json": json.dumps(SOURCE if source is None else source, ensure_ascii=False).encode(),
            "out/times.json": json.dumps(TIMES).encode(), "out/sheet-1.jpg": b"plan sheet 1", "out/sheet-2.jpg": b"plan sheet 2"})

    def rest(self, run_id: str, charts: bytes = b"styles") -> str:
        """The charts and render steps; the run then waits for approval."""
        self.finish(run_id, {"out/charts.zip": charts})
        return self.finish(run_id, {"out/sheet-1.jpg": b"render sheet", "out/times.json": json.dumps(TIMES).encode()})

    def day(self, **variables: Any) -> str:
        """An ordinary run that waits for approval."""
        run = self.engine.start(LINE, project_id=PROJECT, variables={
            "today": "2026-12-25", "invocation_key": "day-key", **variables})
        self.finish(run["id"], title="The weekly report")
        self.plan(run["id"])
        assert self.rest(run["id"]) == "waiting"
        return str(run["id"])

    def correct(self, run_id: str, source: Any = None, *, preview: bool = False, summary: str = "sections.2.text", **options: Any) -> str:
        file = self.media(json.dumps(source or SOURCE, ensure_ascii=False).encode(), "source.json", "application/json")
        return str(self.engine.start_correction(run_id, file=file, preview=preview, summary=summary, **options)["id"])

    def decide(self, run_id: str, approved: bool = True) -> str:
        self.engine.continue_run(run_id, value={"choice": {"approved": approved}}, decision_source="telegram")
        return self.status(run_id)

    def rule_events(self, run_id: str) -> list[str]:
        with self.store.connection() as db:
            return [str(row[0]) for row in db.execute(
                "SELECT event_type FROM platform_events WHERE instr(payload_json,?)>0 ORDER BY rowid", (run_id,))]


class _Now:
    """A thread that runs at once, so a test sees what the background work did."""

    def __init__(self, target: Any = None, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None, **_: Any) -> None:
        self._work = lambda: target(*args, **(kwargs or {}))

    def start(self) -> None:
        self._work()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "corrections.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "app.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setenv("LYNEWRIGHT_TELEGRAM_ENABLED", "1")
    made = World(PlatformStore(connect), monkeypatch)
    made.engine.db.put_line(LINE, name="Daily reports", project_id=PROJECT, definition=_definition(), enabled=True,
                            actor_id="test", operation_directory=OPERATIONS, create_only=True)
    yield made
    for connection in opened:
        connection.close()


# ---- "$when" entries


def test_an_entry_with_when_exists_only_when_its_value_is_there() -> None:
    template = {"files": ["a", _file_entry("changed.json", "file"), {"path": "b"}], "note": "{{run.vars.note}}"}
    normal = {"vars": {"note": "n"}, "stages": {}}
    assert line_engine._resolve(template, normal) == {"files": ["a", {"path": "b"}], "note": "n"}
    corrected = {"vars": {"note": "n", "correction": {"of_run": "r", "file": {"media_id": "m", "bytes": 3, "sha256": "s"}}}}
    entry = {"path": "changed.json", "artifact_id": "m", "bytes": 3, "sha256": "s"}
    assert line_engine._resolve(template, corrected) == {"files": ["a", entry, {"path": "b"}], "note": "n"}
    for empty in (None, "", {}, [], False):
        assert line_engine._resolve(template, {"vars": {"note": "n", "correction": {"file": empty}}})["files"] == ["a", {"path": "b"}]
    assert line_engine._resolve([{"$when": "{{run.vars.zero}}", "x": 1}], {"vars": {"zero": 0}}) == [{"x": 1}]
    assert "$when" in template["files"][1]  # the definition itself is never changed


def test_the_template_keeps_its_positions_beside_the_resolved_arguments() -> None:
    template = {"files": [_file_entry("changed.json", "file"), {"path": "{{run.vars.name}}"}]}
    context = {"vars": {"name": "b"}, "stages": {}}
    used = line_corrections.template_in_use(template, lambda part: line_engine._resolve(part, context))
    assert used == {"files": [{"path": "{{run.vars.name}}"}]}
    assert len(used["files"]) == len(line_engine._resolve(template, context)["files"])


@pytest.mark.parametrize("stage, message", [
    ({"args_template": {"$when": "{{run.vars.a?}}", "x": 1}}, "entry of a list"),
    ({"args_template": {"files": [{"inner": {"$when": "{{run.vars.a?}}"}}]}}, "entry of a list"),
    ({"args_template": {"files": [{"$when": True, "path": "a"}]}}, "one reference"),
    ({"args_template": {"files": [{"$when": "x {{run.vars.a?}}", "path": "a"}]}}, "one reference"),
])
def test_when_in_a_wrong_place_is_refused(stage: dict[str, Any], message: str) -> None:
    with pytest.raises(PlatformValidationError, match=message):
        validate_definition({"stages": [{**_operation("plan"), **stage}]}, operation_directory=OPERATIONS)
    with pytest.raises(PlatformValidationError, match="entry of a list"):
        validate_definition({"stages": [{"id": "ok", "kind": "gate:review", "items_template": [
            {"$when": "{{run.vars.a?}}", "label": "A"}]}]}, operation_directory=OPERATIONS)


def test_a_for_each_stage_may_use_when_in_its_input() -> None:
    validate_definition({"stages": [{
        "id": "batch", "kind": "for_each", "items": "{{run.vars.values}}", "operation": "demo.work",
        "input": {"files": [{"$when": "{{item.file?}}", "path": "{{item.file}}"}]}}]}, operation_directory=OPERATIONS)


# ---- the "corrections" block


def test_the_block_is_optional_and_a_good_one_passes() -> None:
    plain = _definition()
    del plain["corrections"]
    assert "corrections" not in validate_definition(copy.deepcopy(plain), operation_directory=OPERATIONS)
    good = validate_definition(_definition(), operation_directory=OPERATIONS)
    assert good["corrections"]["rerun_from"] == "plan"
    assert validate_definition(good, operation_directory=OPERATIONS)["corrections"] == good["corrections"]


def _changed(**changes: Any) -> dict[str, Any]:
    block = {**_definition()["corrections"], **changes}
    return _definition(corrections={key: value for key, value in block.items() if value is not None})


@pytest.mark.parametrize("changes, message", [
    ({"extra": 1}, "unsupported fields: extra"),
    ({"file": None}, "file must be given"),
    ({"rerun_from": "nowhere"}, "does not exist: nowhere"),
    ({"rerun_from": "approve_result"}, "gate:review stage"),
    ({"file": {"stage": "choice", "path": "out/source.json"}}, "runs before plan"),
    ({"file": {"stage": "plan"}}, 'file must be {"stage"'),
    ({"keep": {"charts": {"stage": "chart", "path": "a"}}}, "keep.charts names a stage that does not exist"),
    ({"keep": {}}, "kept file charts, which is not in keep"),
    ({"keep": {"a b": {"stage": "charts", "path": "a"}}}, "letters, digits"),
    ({"pictures": [{"stage": "choice", "path": "a.jpg"}]}, "pictures.0 names the stage choice"),
    ({"times": {"stage": "plan", "path": "a"}}, "times must be a list"),
    ({"preview_until": "charts"}, "condition stage after plan"),
    ({"preview_until": "choice"}, "condition stage after plan"),
    ({"guide": {"media_id": "med_1"}}, "guide must name an uploaded text file"),
    ({"guide": {"media_id": "med_1", "sha256": "...", "bytes": 0}}, "guide must name an uploaded text file"),
    ({"minutes": 0}, "minutes must be a number"),
    ({"minutes": True}, "minutes must be a number"),
])
def test_a_wrong_block_is_refused_with_the_reason(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(PlatformValidationError, match=message.replace("{", r"\{").replace("(", r"\(")):
        validate_definition(_changed(**changes), operation_directory=OPERATIONS)


def test_the_block_is_checked_against_the_stages_it_names() -> None:
    wrong_stop = _definition()
    wrong_stop["stages"][2]["when"] = {"action": "stop", "path": "run.vars.correction.preview?", "truthy": True}
    with pytest.raises(PlatformValidationError, match="must end a preview and nothing else"):
        validate_definition(wrong_stop, operation_directory=OPERATIONS)
    required = _definition()
    required["stages"][4]["args_template"]["note"] = "{{run.vars.correction.summary}}"
    with pytest.raises(PlatformValidationError, match=r"Write \{\{run.vars.correction.summary\?\}\}"):
        validate_definition(required, operation_directory=OPERATIONS)
    declared = _definition()
    declared["stages"][1]["args_template"]["intent"]["outputs"] = {"paths": ["out/plan.json"]}
    with pytest.raises(PlatformValidationError, match="does not list out/source.json in its outputs"):
        validate_definition(declared, operation_directory=OPERATIONS)


# ---- a corrected run


def test_a_normal_day_gets_no_correction_files(world: World) -> None:
    run_id = world.day()
    assert world.inputs(run_id, "plan") == {"tools.zip": "med_tools"} == world.inputs(run_id, "charts")
    assert world.args(run_id, "plan")["idempotency_key"] == "day-key-plan"


def test_a_correction_goes_on_from_a_waiting_run_with_the_changed_file(world: World) -> None:
    first = world.day(rehearsal=False, store={"id": "s1"})
    changed = {**SOURCE, "title": "Another title"}
    second = world.correct(first, changed)
    context = world.engine._run_context(second)
    correction = context["vars"]["correction"]
    assert correction["of_run"] == first and correction["number"] == 1 and correction["preview"] is False
    assert context["vars"]["store"] == {"id": "s1"} and context["vars"]["today"] == "2026-12-25"
    assert context["vars"]["invocation_key"] not in {"", "day-key"}
    assert world.stage(second) == "plan" and context["stages"]["choice"]["output"]["title"] == "The weekly report"
    assert world.inputs(second, "plan") == {"tools.zip": "med_tools", "changed.json": correction["file"]["media_id"]}
    assert world.plan(second, changed) == "running" and world.stage(second) == "charts"
    old_charts = world.engine.run_file(first, {"stage": "charts", "path": "out/charts.zip"})
    assert world.inputs(second, "charts")["old-charts.zip"] == old_charts["media_id"]
    assert world.args(second, "charts")["idempotency_key"] == context["vars"]["invocation_key"] + "-charts"
    assert world.status(first) == "waiting"  # the old video stays until the new one asks


def test_kept_files_come_from_the_newest_version_that_has_them(world: World) -> None:
    first = world.day()
    preview = world.correct(first, preview=True)
    assert world.plan(preview) == "done"  # a preview has no voices of its own
    second = world.correct(preview)
    world.plan(second)
    old = world.engine.run_file(first, {"stage": "charts", "path": "out/charts.zip"})["media_id"]
    assert world.inputs(second, "charts")["old-charts.zip"] == old
    world.finish(second, {"out/charts.zip": b"new voices"})
    world.fail(second)
    third = world.correct(second)
    world.plan(third)
    assert world.inputs(third, "charts")["old-charts.zip"] == world.engine.run_file(
        second, {"stage": "charts", "path": "out/charts.zip"})["media_id"] != old
    assert [item["correction"].get("number") for item in world.engine.correction_family(third)] == [None, 1, 2, 3]


def test_a_correction_needs_a_run_that_is_not_working(world: World) -> None:
    run = world.engine.start(LINE, project_id=PROJECT, variables={"today": "x", "invocation_key": "k"})
    with pytest.raises(PlatformConflictError, match="still working"):
        world.correct(run["id"])
    world.finish(run["id"], title="t")
    world.fail(run["id"])
    assert world.engine.correction_file(run["id"], _definition()["corrections"]) is None
    for status in ("done", "done_with_errors", "rejected", "failed", "cancelled"):
        world.engine._set_run(run["id"], status=status)
        assert world.stage(world.correct(run["id"])) == "plan"


def test_the_public_rules_for_continuing_a_run_stay(world: World) -> None:
    first = world.day()
    with pytest.raises(PlatformConflictError, match="Only a failed or cancelled run"):
        world.engine.start(LINE, project_id=PROJECT, variables={}, continue_from={"run_id": first, "stage_id": "plan"})


def test_a_run_of_a_removed_line_is_corrected_by_its_newest_revision(world: World) -> None:
    first, second = world.day(), world.day(today="2026-12-26")
    world.decide(first)
    world.finish(first)
    newer = _definition()
    newer["stages"][0]["args_template"]["note"] = "the first step changed, but its result is kept"
    world.engine.db.put_line(f"{FAMILY}-2", name="Daily reports", project_id=PROJECT, definition=newer, enabled=True,
                             actor_id="test", operation_directory=OPERATIONS, create_only=True)
    assert world.engine.get_run(world.correct(first))["line_id"] == LINE

    def change_lines(statement: str) -> None:
        with world.store.connection() as db, db:
            db.execute(statement)

    change_lines(f"UPDATE production_lines SET enabled=0 WHERE id='{LINE}'")
    assert world.engine.get_run(world.correct(second))["line_id"] == f"{FAMILY}-2"
    change_lines(f"DELETE FROM production_lines WHERE id='{LINE}'")
    corrected = world.correct(first)
    assert world.engine.get_run(corrected)["line_id"] == f"{FAMILY}-2"
    assert world.engine._run_context(corrected)["stages"]["choice"]["output"]["title"] == "The weekly report"
    change_lines(f"DELETE FROM production_lines WHERE id='{FAMILY}-2'")
    with pytest.raises(PlatformConflictError, match="was removed"):
        world.correct(first)


def test_only_variables_of_idempotency_keys_are_renewed() -> None:
    stages = [{"id": "a", "args_template": {"idempotency_key": "{{run.vars.key}}-{{run.vars.day}}", "title": "{{run.vars.day}}"}},
              {"id": "b", "args_template": {"intent": {"execution_reference": "x-{{run.vars.calm.ref}}"}}},
              {"id": "c", "args_template": {"idempotency_key": "{{run.vars.name}}", "label": "{{run.vars.name}}"}}]
    old = {"key": "k", "day": "Monday", "calm": {"ref": "r", "other": 1}, "name": "report", "free": "f"}
    fresh = line_corrections.fresh_variables(stages, old)
    assert set(fresh) == {"key", "calm", "name"} and fresh["key"] != "k"
    assert fresh["calm"]["other"] == 1 and fresh["calm"]["ref"] != "r" and old["calm"]["ref"] == "r"
    assert fresh["name"].startswith("report-") and len(fresh["name"]) > 8


# ---- the question about a corrected version replaces the old one


def test_the_old_question_is_closed_when_the_new_one_has_arrived(world: World) -> None:
    first = world.day()
    second = world.correct(first, summary="sections.2.text: report → summary")
    world.plan(second)
    assert world.status(first) == "waiting" and world.closed == []
    assert world.rest(second) == "waiting"
    assert world.status(first) == "cancelled" and world.closed == [("chc_0", "Replaced by a corrected version.")]
    assert world.engine._stage_statuses(first)["approve_result"] == "cancelled"
    assert [item["status"] for item in world.sent] == ["superseded", "open"]
    text = world.sent[-1]["text"].splitlines()
    assert "✏️ This is a corrected version. Changed: sections.2.text: report → summary" in text[:4]
    assert not any("already published" in line for line in text)
    assert world.failures == [] and world.notices == []
    with pytest.raises(PlatformConflictError):
        world.engine.continue_run(first, value={"choice": {"approved": True}}, decision_source="telegram")
    assert world.decide(second) == "running" and world.stage(second) == "publish_direct"


def test_the_old_question_stays_until_the_new_one_is_really_delivered(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    first = world.day()
    world.deliver = False
    second = world.correct(first)
    world.plan(second)
    world.rest(second)
    assert world.status(first) == "waiting"  # the chat has not taken the new question yet
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_: world.engine)
    world.arrive(world.sent[-1])
    choice_channel._question_sent(world.sent[-1])
    assert world.status(first) == "cancelled" and world.status(second) == "waiting"


def test_the_watch_over_waiting_runs_closes_a_replaced_question(world: World) -> None:
    first = world.day()
    other = world.day(today="2026-12-26")
    world.deliver = False
    second = world.correct(first)
    world.plan(second)
    world.rest(second)
    assert (world.engine.supervise_gate(first, "approve_result") or {}).get("action") != "replaced"
    world.arrive(world.sent[-1])
    assert world.engine.supervise_gate(first, "approve_result") == {"action": "replaced"}
    assert world.status(first) == "cancelled" and world.status(other) == "waiting"


def test_a_line_that_asks_in_the_dashboard_replaces_as_well(world: World) -> None:
    world.engine.db.put_line("board", name="Board reports", project_id=PROJECT, definition=_definition(review_by="dashboard"),
                             enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    run = world.engine.start("board", project_id=PROJECT, variables={"today": "x", "invocation_key": "k"})["id"]
    world.finish(run, title="t")
    world.plan(run)
    world.rest(run)
    second = world.correct(run)
    world.plan(second)
    assert world.status(run) == "waiting"
    world.rest(second)
    assert world.status(run) == "cancelled" and world.status(second) == "waiting"


def test_when_the_correction_fails_the_old_version_can_still_be_approved(world: World) -> None:
    first = world.day()
    second = world.correct(first)
    world.plan(second)
    assert world.fail(second) == "failed"
    assert world.failures == [second]  # a later failure is reported as usual
    assert world.status(first) == "waiting" and world.closed == []
    assert world.decide(first) == "running"
    third = world.correct(second)
    world.plan(third)
    world.finish(first)
    world.rest(third)
    assert world.status(first) == "done"
    assert any("goes out as a new post" in line for line in world.sent[-1]["text"].splitlines()[:5])


def test_a_decision_that_came_first_is_never_taken_back(world: World) -> None:
    first = world.day()
    second = world.correct(first)
    world.decide(first)
    assert world.engine._close_as_replaced(first, "approve_result", by=second) is False
    assert world.status(first) == "running" and world.closed == []


def test_the_old_message_is_shown_without_its_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.interaction_channels import SendResult

    sent: list[Any] = []

    class Chat:
        async def send_message(self, *, connection: Any, chat_ref: str, message: Any) -> SendResult:
            sent.append((connection["id"], chat_ref, message))
            return SendResult(ok=True)

    session = {"id": "chc_1", "tenant_id": TENANT, "project_id": PROJECT, "connection_id": "con_1", "chat_ref": "42",
               "message_id": "7", "title": "Daily reports", "submit": {"_about": "Report | The weekly report"}}
    monkeypatch.setattr(choice_channel, "get_session", lambda session_id: session)
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_: ({"id": "con_1"}, "42"))
    monkeypatch.setattr("app.services.interaction_channels.default_registry", lambda: {"telegram": Chat()})
    assert choice_channel.show_closed("chc_1", line_corrections.REPLACED)
    (connection, chat, message), = sent
    assert (connection, chat, message.edit_external_message_id, message.buttons) == ("con_1", "42", "7", ())
    assert message.text.startswith("Replaced by a corrected version.\nAbout: Report | The weekly report")
    session["connection_id"] = "con_2"  # another chat is linked now
    assert not choice_channel.show_closed("chc_1", line_corrections.REPLACED) and len(sent) == 1


# ---- what the rest of the platform does not hear of


def test_a_refused_change_is_silent_and_a_technical_fault_is_not(world: World) -> None:
    first = world.day()
    events = len(world.rule_events(first))
    refused = world.correct(first)
    assert world.fail(refused) == "failed" and world.engine.refused_change(refused)
    assert world.failures == [] and world.notices == [] and "line.run.failed" not in world.rule_events(refused)
    broken = world.correct(first)
    world.fail(broken, TECHNICAL)
    assert not world.engine.refused_change(broken)
    assert world.failures == [broken] and "line.run.failed" in world.rule_events(broken)
    assert len(world.rule_events(first)) == events


def test_a_preview_ends_quietly_and_is_no_made_topic(world: World) -> None:
    first = world.day()
    preview = world.correct(first, preview=True)
    assert world.plan(preview) == "done" and world.stage(preview) == "preview_stop"
    assert "charts" not in {item["stage"] for item in world.calls if item["run"] == preview}
    assert world.notices == [] and world.rule_events(preview) == []
    made = [item["vars"].get("correction", {}).get("preview") for item in world.engine.finished_run_contexts(LINE, any_status=True)]
    assert True not in made and world.status(first) == "waiting" and world.closed == []
    second = world.correct(preview)
    world.plan(second)
    world.rest(second)
    world.decide(second)
    assert world.finish(second) == "done" and world.notices
    assert "line.run.done" in world.rule_events(second)
    assert len(world.engine.finished_run_contexts(LINE)) == 1


def test_corrections_do_not_count_as_failed_runs_of_the_line(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_limits, "get_limit",
                        lambda key: 2 if key == runtime_limits.HOLD_AFTER_FAILED_RUNS else runtime_limits.defaults()[key])
    first = world.day()
    for _ in range(3):
        broken = world.correct(first)
        world.plan(broken)
        world.fail(broken)
    assert not world.engine.db.get_line(LINE)["held"]
    for index in range(2):
        assert not world.engine.db.get_line(LINE)["held"]
        run = world.engine.start(LINE, project_id=PROJECT, variables={"today": str(index), "invocation_key": f"f{index}"})
        world.fail(run["id"])
    assert world.engine.db.get_line(LINE)["held"]


def test_a_correction_never_delays_the_next_daily_start(world: World) -> None:
    from app.services.operator_automation import OperatorAutomationService

    rules = OperatorAutomationService(world.store, tenant_id=TENANT, metric_resolvers={})
    first = world.day()
    second = world.correct(first)
    assert world.status(second) == "running" and rules.busy_reason() is None
    world.engine.start(LINE, project_id=PROJECT, variables={"today": "x", "invocation_key": "k"})
    assert "line run" in rules.busy_reason()


def test_corrections_do_not_change_the_numbers_a_rule_reads(world: World) -> None:
    from app.services.operator_conditions import register_default_resolvers

    registry: dict[str, Any] = {}
    register_default_resolvers(registry, world.store, tenant_id=TENANT)
    counts = [name for name in registry if name.startswith("line.") and "count" in name]
    first = world.day()
    before = {name: registry[name]({"line_id": LINE}) for name in registry if name.startswith("line.")}
    world.fail(world.correct(first))
    after = {name: registry[name]({"line_id": LINE}) for name in before}
    assert counts and {name: after[name] for name in counts} == {name: before[name] for name in counts}


def test_restarting_a_failed_correction_goes_on_from_the_run_it_corrects(world: World) -> None:
    first = world.day()
    second = world.correct(first)
    world.plan(second)
    world.fail(second)
    again = world.engine.start(LINE, project_id=PROJECT, variables=world.engine._run_context(second)["vars"])
    assert world.stage(again["id"]) == "plan"
    assert world.inputs(again["id"], "plan")["changed.json"] == world.inputs(second, "plan")["changed.json"]


# ---- showing and changing a file


def _apply(*changes: dict[str, Any], source: Any = None) -> tuple[Any, str]:
    changed, said = correction_edits.apply_changes(copy.deepcopy(SOURCE if source is None else source), list(changes))
    return changed, "; ".join(said)


def test_the_file_is_shown_whole_with_addresses_and_times() -> None:
    lines = correction_edits.file_lines(SOURCE, TIMES)
    assert lines == [
        "title: The weekly report", 'meta: {"tags":["office","report"]}',
        'sections.0 [0:00-0:02] {"kind":"say","by":"editor_a","text":"التَّقْرِيرُ جَاهِز","tone":"calm"}',
        'sections.1 [0:02-0:05] {"kind":"show"} + steps (2) below', 'sections.1.steps.0 {"layout":"chart"}', 'sections.1.steps.1 {"layout":"table"}',
        'sections.2 [1:05-1:07] {"kind":"say","by":"editor_b","text":"Where is my report?"}']
    inner = correction_edits.file_lines(
        {"views": [{"place": "hall", "sections": [{"say": "a"}, {"say": "b", "during": [{"do": "nod"}]}], "path": [[1, 2], [3, 4]]},
                   {"scene": {"wall": "blue", "items": [{"part": "lamp"}, {"part": "desk"}]}}]},
        {"views.0": [0, 9], "views.0.sections.1": [4, 9], "views.0.sections.1.during.0": [5, 6]})
    assert inner == ['views.0 [0:00-0:09] {"place":"hall","path":[[1,2],[3,4]]} + sections (2) below', 'views.0.sections.0 {"say":"a"}',
                     'views.0.sections.1 [0:04-0:09] {"say":"b","during":[{"do":"nod"}]}', "  times in views.0.sections.1: during.0 [0:05-0:06]",
                     'views.1 {"scene":{"wall":"blue"}} + scene.items (2) below', 'views.1.scene.items.0 {"part":"lamp"}',
                     'views.1.scene.items.1 {"part":"desk"}']
    parts = correction_edits.in_parts([*lines, "z" * 900], 400)
    assert len(parts) >= 3 and all(len(part) <= 400 for part in parts)
    assert "".join(parts).count("z") == 900 and parts[0].startswith("title: The weekly report")


def test_all_addresses_mean_the_file_as_it_was_shown() -> None:
    changed, said = _apply(
        {"at": "sections.0", "remove": True}, {"at": "sections.2.text", "set": "Here it is!"}, {"at": "sections.2.tone", "set": "happy"},
        {"at": "sections.1", "insert_after": [{"kind": "new", "n": 1}, {"kind": "new", "n": 2}]},
        {"at": "sections[1].steps[0].layout", "set": "list"})
    assert [item["kind"] for item in changed["sections"]] == ["show", "new", "new", "say"]
    assert changed["sections"][3]["text"] == "Here it is!" and changed["sections"][3]["tone"] == "happy"
    assert changed["sections"][0]["steps"][0]["layout"] == "list"
    assert "sections.0: removed" in said and "sections.2.text: Where is my report? → Here it is!" in said
    first, _ = _apply({"at": "sections.0", "insert_before": {"kind": "new"}})
    assert [item["kind"] for item in first["sections"]] == ["new", "say", "show", "say"]


def test_a_new_value_does_not_lose_the_lists_shown_below_it() -> None:
    with pytest.raises(PlatformValidationError, match=r"Change 1: sections.1 also has steps \(2\), shown on the lines below it"):
        _apply({"at": "sections.1", "set": {"kind": "show", "by": "editor_b"}})
    assert _apply({"at": "sections.1", "set": {"kind": "show", "steps": []}})[0]["sections"][1] == {"kind": "show", "steps": []}
    assert _apply({"at": "sections.1.steps", "remove": True})[0]["sections"][1] == {"kind": "show"}
    views = {"cover": {"items": [{"a": 1}, {"a": 2}]}, "views": [{"scene": {"items": [{"a": 1}, {"a": 2}]}}]}
    with pytest.raises(PlatformValidationError, match=r"views.0.scene also has items \(2\)"):
        _apply({"at": "views.0.scene", "set": {"wall": "blue"}}, source=views)
    assert _apply({"at": "cover", "set": {"text": "new"}}, source=views)[0]["cover"] == {"text": "new"}


def test_words_are_found_with_and_without_vowel_marks() -> None:
    changed, said = _apply({"find": "التقرير جاهز", "replace": "الاجتماع يبدأ غدا"})
    assert changed["sections"][0]["text"] == "الاجتماع يبدأ غدا" and said.startswith("sections.0.text")
    everywhere, _ = _apply({"find": "report", "replace": "summary", "all": True})
    assert everywhere["title"] == "The weekly summary" and everywhere["meta"]["tags"] == ["office", "summary"]
    one, _ = _apply({"at": "sections.2", "find": "report", "replace": "summary"})
    assert one["title"] == "The weekly report" and one["sections"][2]["text"] == "Where is my summary?"


@pytest.mark.parametrize("changes, message", [
    ([{"at": "sections.7.text", "set": "x"}], r"Change 1: sections.7 does not exist; sections has 3 elements, sections.0 to sections.2."),
    ([{"at": "title", "set": "ok"}, {"at": "sections.0.by.x", "set": "y"}], r"Change 2: sections.0.by.x does not exist; sections.0.by is editor_a."),
    ([{"find": "report", "replace": "x"}], r"Change 1: “report” is in 3 places \(title, meta.tags.1, sections.2.text\)"),
    ([{"find": "Where is my repord?", "replace": "x"}], r"The nearest text is sections.2.text: Where is my report\?"),
    ([{"at": "title", "set": "a"}, {"at": "title", "set": "b"}], r"Change 2: title is already set by change 1."),
    ([{"at": "sections.0", "remove": True}, {"at": "sections.0.text", "set": "b"}], r"Change 2: it sets sections.0.text, but change 1 already removes sections.0"),
    ([{"at": "title", "insert_after": [1]}], r"title is not an element of a list"),
    ([{"at": "title"}], r"give at and exactly one of set, remove"),
    ([{"at": "title", "put": 1}], r"put is not known"),
    (["title"], r"it must be an object"),
])
def test_a_mistake_is_one_plain_sentence_and_changes_nothing(changes: list[Any], message: str) -> None:
    source = copy.deepcopy(SOURCE)
    with pytest.raises(PlatformValidationError, match=message) as caught:
        correction_edits.apply_changes(source, changes)
    assert str(caught.value).startswith("Nothing was changed.") and source == SOURCE


# ---- the four tools


def _picture(width: int = 60, height: int = 40, noise: bool = False) -> bytes:
    from PIL import Image

    picture = Image.effect_noise((width, height), 90) if noise else Image.new("RGB", (width, height), "navy")
    out = io.BytesIO()
    picture.convert("RGB").save(out, "JPEG", quality=95 if noise else 80)
    return out.getvalue()


class Assistant:
    """A connected assistant that has only the two permissions the correction tools need."""

    def __init__(self, world: World, *projects: str, granted: tuple[str, ...] = ("runs:read", "runs:start")) -> None:
        self.runtime = CoreToolRuntime(store=world.store)
        correction_tools.register_correction_tools(self.runtime)
        self.actor = CapabilityActor(
            client_id="client-1", name="Small assistant", client_type="mcp", permission_mode="custom",
            granted_capabilities=frozenset(granted), tenant_id=TENANT, project_ids=projects or (PROJECT,), on_behalf_of="Owner")

    def call(self, name: str, **arguments: Any) -> Any:
        return self.runtime.invoke(f"corrections.{name}", self.actor, arguments)

    def change(self, run_id: str, *changes: dict[str, Any], **options: Any) -> str:
        """The run_id a change started."""
        return self.started(self.call("change", run_id=run_id, changes=list(changes), **options))

    @staticmethod
    def started(answer: str) -> str:
        return re.search(r"run_id ([0-9a-f]{32})", answer).group(1)


@pytest.fixture
def assistant(world: World, monkeypatch: pytest.MonkeyPatch) -> Assistant:
    projects = ("default-project", PROJECT)
    monkeypatch.setattr(tenancy, "list_tenant_projects",
                        lambda tenant_id: [{"project_id": item, "name": item} for item in projects if tenant_id == TENANT])
    return Assistant(world, *projects)


def _with_texts(world: World, guide: str = "Keep it short.", words: str = "") -> None:
    """The made-up line with a guide and a word list."""
    definition = _definition()
    for field, body in (("guide", guide), ("words", words)):
        if body:
            definition["corrections"][field] = world.media(body.encode(), f"{field}.txt", "text/plain")
    world.engine.db.put_line(LINE, name="Daily reports", project_id=PROJECT, definition=definition, enabled=True,
                             actor_id="test", operation_directory=OPERATIONS)


def test_the_tools_need_two_permissions_and_few_words(world: World, assistant: Assistant) -> None:
    tools = {item.name: item for item in assistant.runtime.definitions()}
    assert {name: item.capability for name, item in tools.items()} == {
        "corrections.open": "runs:read", "corrections.words": "runs:read", "corrections.change": "runs:start",
        "corrections.look": "runs:read"}
    assert [name for name, item in tools.items() if not item.read_only] == ["corrections.change"]
    size = sum(len(item.name) + len(item.description) + len(json.dumps(item.input_schema)) for item in tools.values())
    assert size <= 4500
    assert not any("project_id" in item.input_schema["properties"] for item in tools.values())
    with pytest.raises(PlatformOperationError, match="not authorized"):
        Assistant(world, granted=("runs:read",)).call("change", run_id="x", changes=[])


def test_open_without_a_run_lists_the_newest_results_of_all_projects(world: World, assistant: Assistant) -> None:
    assert "Nothing can be corrected" in assistant.call("open")
    first = world.day()
    second = world.day(today="2026-12-26")
    world.engine.start(LINE, project_id=PROJECT, variables={"today": "2026-12-27", "invocation_key": "k"})
    world.decide(first)
    world.finish(first)
    corrected = world.correct(second)
    lines = assistant.call("open").splitlines()
    assert lines[1].startswith("1. Report | 2026-12-26 | The weekly report | Daily reports | made ")
    assert "being made; the version before it waits for approval" in lines[1] and lines[1].endswith(corrected)
    assert " | Daily reports | made " in lines[2] and " | being made | " in lines[2] and second not in "".join(lines)
    assert " | published | " in lines[3] and lines[3].endswith(first) and not lines[4]
    assert "Nothing can be corrected" in Assistant(world, "default-project").call("open")
    with pytest.raises(PlatformNotFoundError, match="Call corrections.open without run_id"):
        Assistant(world, "default-project").call("open", run_id=first)


def test_the_list_has_at_most_ten_results(world: World, assistant: Assistant) -> None:
    with world.store.connection() as db:
        first = world.day()
        row = dict(db.execute("SELECT * FROM line_runs WHERE id=?", (first,)).fetchone())
        for index in range(14):
            row.update(id=f"{index:032x}", created_at=row["created_at"] + 1)
            db.execute(f"INSERT INTO line_runs ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
        db.commit()
    assert [line.split(".")[0] for line in assistant.call("open").splitlines()[1:-2]] == [str(item) for item in range(1, 11)]


def test_open_shows_the_guide_the_file_and_the_next_call(world: World, assistant: Assistant) -> None:
    _with_texts(world, "Change sections.N.text to change what is said.", "layout | chart | a wide chart")
    first = world.day()
    answer = assistant.call("open", run_id=first[:8])
    assert "State: waits for approval." in answer and first in answer
    assert "GUIDE\nChange sections.N.text to change what is said.\n" in answer
    assert 'sections.0 [0:00-0:02] {"kind":"say","by":"editor_a","text":"التَّقْرِيرُ جَاهِز","tone":"calm"}' in answer
    assert "corrections.words finds the names" in answer.splitlines()[-1]
    assert "GUIDE" not in assistant.call("open", run_id=first, guide=False)
    with pytest.raises(PlatformNotFoundError, match="without run_id"):
        assistant.call("open", run_id="ffffffff")
    working = world.engine.start(LINE, project_id=PROJECT, variables={"today": "x", "invocation_key": "k"})["id"]
    with pytest.raises(PlatformConflictError, match="still being made"):
        assistant.call("open", run_id=working)


def test_a_long_file_comes_in_parts(world: World, assistant: Assistant) -> None:
    long = {"sections": [{"text": f"{index} " + "كلام " * 120} for index in range(60)]}
    run = world.engine.start(LINE, project_id=PROJECT, variables={"today": "x", "invocation_key": "k"})["id"]
    world.finish(run, title="t")
    world.plan(run, long)
    world.rest(run)
    answers = [assistant.call("open", run_id=run)]
    parts = int(re.search(r"FILE, part 1 of (\d+)", answers[0]).group(1))
    assert parts >= 2 and f"part {2}." in answers[0].splitlines()[-1] and "PICTURES" not in answers[0]
    answers += [assistant.call("open", run_id=run, part=part) for part in range(2, parts + 1)]
    assert all(len(answer) <= 25_000 for answer in answers) and "PICTURES" in answers[-1]
    assert [address for answer in answers for address in re.findall(r"^(sections\.\d+) ", answer, re.M)] == [
        f"sections.{index}" for index in range(60)]
    with pytest.raises(PlatformValidationError, match=f"The file has {parts} parts"):
        assistant.call("open", run_id=run, part=parts + 1)


def test_one_picture_sheet_is_attached_and_every_sheet_has_a_link(world: World, assistant: Assistant) -> None:
    from app.services.media_links import MediaLinksService

    first = world.day()
    preview = world.correct(first, preview=True)
    sheets = [_picture(), _picture(80)]
    world.finish(preview, {"out/source.json": json.dumps(SOURCE).encode(), "out/sheet-1.jpg": sheets[0], "out/sheet-2.jpg": sheets[1]})
    answer = assistant.call("look", run_id=preview)
    links = re.findall(r"Sheet (\d): (\S+)", answer)
    assert [number for number, _ in links] == ["1", "2"] and "Give the person these links" in answer
    assert answer.pictures == (("jpeg", sheets[0]),) and "Call again with picture: 2" in answer
    assert assistant.call("look", run_id=preview, picture=2).pictures == (("jpeg", sheets[1]),)
    assert assistant.call("look", run_id=preview, picture=0).pictures == ()
    with pytest.raises(PlatformValidationError, match="picture is a number from 1 to 2"):
        assistant.call("open", run_id=preview, picture=3)
    token = links[1][1].split("/l/")[1].split("?")[0]
    opened = MediaLinksService(world.store, tenant_id=TENANT).lookup(token)  # what a browser without a login gets
    assert opened["path"].read_bytes() == sheets[1] and float(opened["expires_at"]) - time.time() > 3000


def test_a_sheet_is_never_listed_twice(world: World, assistant: Assistant) -> None:
    first = world.day()
    preview = world.correct(first, preview=True)
    same = _picture()
    world.finish(preview, {"out/source.json": json.dumps(SOURCE).encode(), "out/sheet-1.jpg": same, "out/sheet-2.jpg": same})
    assert "PICTURES: 1 sheet\n" in assistant.call("look", run_id=preview)


def test_an_answer_with_a_picture_stays_below_the_limit(world: World, assistant: Assistant) -> None:
    first = world.day()
    preview = world.correct(first, preview=True)
    large, huge = _picture(560, 420, noise=True), _picture(1500, 1100, noise=True)
    assert 100_000 < len(large) < 400_000 < len(huge)
    world.finish(preview, {"out/source.json": json.dumps(SOURCE).encode(), "out/sheet-1.jpg": large, "out/sheet-2.jpg": huge})
    answer = assistant.call("open", run_id=preview)
    (kind, body), = answer.pictures
    assert kind == "jpeg" and len(answer) + 4 * -(-len(body) // 3) <= 140_000
    other = assistant.call("open", run_id=preview, picture=2)
    assert other.pictures == () and "Sheet 2 cannot be attached; use its link." in other and "Sheet 2: http" in other


def test_words_searches_the_word_list(world: World, assistant: Assistant) -> None:
    words = "\n".join(["# made by the line", "layout | chart_wide | a wide chart / رسم عريض", "layout | table_small | a small table", "style | table | tables",
                       *[f"page | sheet_{index} | a sheet" for index in range(50)]])
    _with_texts(world, words=words)
    first = world.day()
    assert assistant.call("words", run_id=first, search="chart") == "layout | chart_wide | a wide chart / رسم عريض"
    assert assistant.call("words", run_id=first, search="رَسْم عريض").startswith("layout | chart_wide")
    assert assistant.call("words", run_id=first, search="small table layout") == "layout | table_small | a small table"
    assert assistant.call("words", run_id=first, search="table").splitlines()[0] == "style | table | tables"
    many = assistant.call("words", run_id=first, search="sheet").splitlines()
    assert len(many) == 41 and many[-1].startswith("50 lines fit, 40 are shown")
    missing = assistant.call("words", run_id=first, search="charr")
    assert "Nothing fits “charr”" in missing and "layout | chart_wide" in missing and "page (50)" in missing
    assert "written in other letters" not in missing
    foreign = assistant.call("words", run_id=first, search="сидеть")
    assert "written in other letters" in foreign and "one of its lines: layout | chart_wide" in foreign


def test_change_starts_one_run_and_says_what_it_does(world: World, assistant: Assistant) -> None:
    first = world.day()
    answer = assistant.call("change", run_id=first, changes=[{"at": "sections.2.text", "set": "Here it is!"}])
    second = assistant.started(answer)
    assert "Started correction 1, run_id" in answer and "Changed: sections.2.text: Where is my report? → Here it is!" in answer
    assert "about 12 minutes" in answer and f"corrections.look with run_id {second}" in answer
    given = world.engine._run_context(second)["vars"]["correction"]["file"]
    assert json.loads(world.engine.read_file(given["media_id"], PROJECT, 10_000))["sections"][2]["text"] == "Here it is!"
    # The reply was lost: the same request again returns the same run.
    again = assistant.call("change", run_id=first, changes=[{"at": "sections.2.text", "set": "Here it is!"}])
    assert "This was already asked" in again and second in again and "Nothing new was started" in again
    with pytest.raises(PlatformConflictError, match="Another change to this result is being made"):
        assistant.call("change", run_id=first, changes=[{"at": "title", "set": "Other"}])
    assert len(world.engine.correction_family(first)) == 2
    third = assistant.change(first, {"at": "sections.2.text", "set": "Here it is!"}, again=True)
    assert third != second and len(world.engine.correction_family(first)) == 3
    with pytest.raises(PlatformConflictError, match="still working"):
        assistant.call("change", run_id=second, changes=[{"at": "title", "set": "Other"}], again=True)


def test_a_change_with_a_mistake_starts_nothing(world: World, assistant: Assistant) -> None:
    first = world.day()
    with pytest.raises(PlatformValidationError, match="Nothing was changed. Change 1: sections.9 does not exist"):
        assistant.call("change", run_id=first, changes=[{"at": "sections.9.text", "set": "x"}])
    with pytest.raises(PlatformValidationError, match="There is nothing to change"):
        assistant.call("change", run_id=first, changes=[])
    assert len(world.engine.correction_family(first)) == 1


def test_an_older_version_is_not_changed_by_accident(world: World, assistant: Assistant) -> None:
    first = world.day()
    second = assistant.change(first, {"at": "title", "set": "Second"})
    world.plan(second, {**SOURCE, "title": "Second"})
    world.rest(second)
    with pytest.raises(PlatformConflictError, match="There is a newer version with other changes"):
        assistant.call("change", run_id=first, changes=[{"at": "title", "set": "Third"}])
    assert f"corrections.look with run_id {second}" in assistant.call("look", run_id=first)
    assert f"Note: there is a newer version, run {second}" in assistant.call("open", run_id=first)
    third = assistant.change(second, {"at": "sections.2.text", "set": "Here!"})
    correction = world.engine._run_context(third)["vars"]["correction"]
    assert correction["summary"] == "sections.2.text: Where is my report? → Here!"  # the person has seen the earlier change


def test_a_published_result_goes_out_as_a_new_post(world: World, assistant: Assistant) -> None:
    first = world.day()
    world.decide(first)
    world.finish(first)
    assert "Published: yes, already on YouTube, TikTok." in assistant.call("look", run_id=first)
    answer = assistant.call("change", run_id=first, changes=[{"at": "title", "set": "Second"}])
    assert "goes out as a new post" in answer
    second = assistant.started(answer)
    world.plan(second)
    world.rest(second)
    assert "⚠️ An earlier version is already published and stays there. If you approve, this one goes out as a new post." in \
        world.sent[-1]["text"].splitlines()[:5]
    assert world.status(first) == "done"


def test_a_version_that_stopped_after_its_approval_is_not_made_twice(world: World, assistant: Assistant) -> None:
    second = assistant.change(world.day(), {"at": "title", "set": "Second"})
    world.plan(second)
    world.rest(second)
    world.decide(second)
    world.fail(second, TECHNICAL)
    look = assistant.call("look", run_id=second)
    assert "It stopped at the step" in look and "Published: not certain" in look and "in Telegram offers a retry" in look
    with pytest.raises(PlatformConflictError, match="already approved and stopped after that"):
        assistant.call("change", run_id=second, changes=[])
    assert assistant.change(second, again=True) != second


def test_a_correction_that_stopped_on_the_way_is_made_again_with_an_empty_list(world: World, assistant: Assistant) -> None:
    second = assistant.change(world.day(), {"at": "title", "set": "Second"})
    world.plan(second)
    world.fail(second, TECHNICAL)
    assert "an empty list of changes tries it again" in assistant.call("look", run_id=second)
    third = assistant.change(second)
    correction = world.engine._run_context(third)["vars"]["correction"]
    assert correction["of_run"] == second and correction["summary"] == "title: The weekly report → Second"
    assert "This was already asked" in assistant.call("change", run_id=second, changes=[])


def test_changes_that_come_as_text_are_understood(world: World, assistant: Assistant) -> None:
    first = world.day()
    answer = assistant.call("change", run_id=first, changes=['{"at": "sections.1", "remove": true}'])
    assert "Changed: sections.1: removed." in answer and "addresses have moved" in answer
    with pytest.raises(PlatformValidationError, match="changes must be a JSON list"):
        assistant.call("change", run_id=first, changes="make it nicer", again=True)


def _said_by_job(world: World, text: str) -> None:
    from app.services.integration_operations import IntegrationOperationExecutionStore

    with world.store.connection() as db, db:
        IntegrationOperationExecutionStore(world.store, tenant_id=TENANT)._ensure_schema(db)
        db.execute(
            "INSERT INTO platform_integration_executions (tenant_id,id,prepared_invocation_id,operation_id,status,result_json) "
            "VALUES (?,?,'prep','op','failed',?)", (TENANT, "exec_" + "b" * 32, json.dumps({"stderr_tail": text})))


def test_the_whole_way(world: World, assistant: Assistant) -> None:
    """Open, a refused change, a small repair, a preview, make it, approve; the old question is closed."""
    _with_texts(world, words="tone | glad | happy")
    first = world.day()
    listed = assistant.call("open")
    assert first in listed and "sections.0" in assistant.call("open", run_id=first)
    refused = assistant.change(first, {"at": "sections.2.text", "set": "Here it is!"}, {"at": "sections.0.tone", "set": "happi"}, preview=True)
    _said_by_job(world, "sections.0.tone: happi is not known. Allowed: calm, glad.")
    world.fail(refused)
    look = assistant.call("look", run_id=refused)
    assert "The change was refused, nothing was made." in look and "sections.0.tone: happi is not known. Allowed: calm, glad." in look
    assert "exec_" not in look and f"corrections.change with run_id {refused}" in look
    shown = assistant.call("open", run_id=refused)
    assert "State: the change was refused." in shown and "Allowed: calm, glad." in shown and '"tone":"happi"' in shown
    with pytest.raises(PlatformConflictError, match="happi is not known"):
        assistant.call("change", run_id=refused, changes=[])
    # Only the repair is sent: the other change of the refused request is kept.
    preview = assistant.change(refused, {"at": "sections.0.tone", "set": "glad"}, preview=True)
    asked = world.engine._run_context(preview)["vars"]["correction"]
    changed = json.loads(world.engine.read_file(asked["file"]["media_id"], PROJECT, 10_000))
    assert changed["sections"][2]["text"] == "Here it is!" and changed["sections"][0]["tone"] == "glad"
    assert "step 1 of 1, plan" in assistant.call("look", run_id=preview)
    assert world.plan(preview, changed) == "done"
    look = assistant.call("look", run_id=preview)
    assert "The preview is ready" in look and "Times: sections.0 0:00-0:02" in look and "empty list of changes" in look
    assert world.status(first) == "waiting" and world.failures == [] and world.notices == []
    with pytest.raises(PlatformValidationError, match=f"use its run_id {preview}"):
        assistant.call("change", run_id=first, changes=[])
    final = assistant.change(preview)
    correction = world.engine._run_context(final)["vars"]["correction"]
    assert correction["number"] == 3 and correction["preview"] is False and correction["kept"]["charts"]
    assert "Here it is!" in correction["summary"] and "glad" in correction["summary"]
    world.plan(final, changed)
    assert "step 2 of 3, charts" in assistant.call("look", run_id=final)
    world.rest(final)
    assert "It is ready, is in Telegram and waits for Approve." in assistant.call("look", run_id=final)
    assert world.status(first) == "cancelled" and world.closed == [("chc_0", line_corrections.REPLACED)]
    assert f"It was replaced by a corrected version, run {final}." in assistant.call("look", run_id=first)
    assert "✏️ This is a corrected version. Changed: sections.2.text" in world.sent[-1]["text"]
    world.decide(final)
    assert world.finish(final) == "done"
    assert "Published: yes" in assistant.call("look", run_id=final)
    assert [line.split(" | ")[-1] for line in assistant.call("open").splitlines()[1:-2]] == [f"run_id {final}"]


def test_the_mcp_server_offers_the_tools_and_sends_real_pictures(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.mcp_server import create_mcp_server
    from app.tests.test_mcp_oauth_transport import _rpc_response

    for name in ("LYNEWRIGHT_PLUGINS", "LYNEWRIGHT_MCP_PLUGINS"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("LYNEWRIGHT_MCP_OAUTH_ENABLED", "0")
    init_db()
    with closing(get_connection()) as db, db:
        db.execute("INSERT INTO tenants (id,slug,name) VALUES (?,?,?)", (TENANT, "docs", "Docs"))
    tenancy.create_tenant_project(tenant_id=TENANT, name="Docs", project_id=PROJECT)
    first = world.day()
    preview = world.correct(first, preview=True)
    sheet = _picture()
    world.finish(preview, {"out/source.json": json.dumps(SOURCE, ensure_ascii=False).encode(), "out/sheet-1.jpg": sheet})
    monkeypatch.setattr(threading, "Thread", REAL_THREAD)
    mcp, registry = create_mcp_server(world.store)
    made = registry.clients.create_client(
        {"name": "Small assistant", "permission_mode": "custom", "granted_capabilities": ["runs:read", "runs:start"]},
        actor=CapabilityActor.platform_manager(), tenant_id=TENANT, project_ids=[PROJECT])
    headers = {"Authorization": f"Bearer {made['access_token']}", "Accept": "application/json, text/event-stream"}
    with TestClient(mcp.streamable_http_app(), base_url="http://127.0.0.1:8000") as http:
        def ask(method: str, **params: Any) -> Any:
            response = http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            assert response.status_code == 200, response.text
            headers.setdefault("Mcp-Session-Id", response.headers.get("mcp-session-id", ""))
            return _rpc_response(response)["result"]

        instructions = ask("initialize", protocolVersion="2025-06-18", capabilities={},
                           clientInfo={"name": "test", "version": "1"})["instructions"]
        assert 0 <= instructions.index("call corrections.open first, then corrections.change") < 400
        names = {item["name"] for item in ask("tools/list")["tools"]}
        assert {"corrections.open", "corrections.words", "corrections.change", "corrections.look", "creations.open", "creations.make"} <= names
        text, image = ask("tools/call", name="corrections.open", arguments={"run_id": preview, "project_id": "guessed"})["content"]
        assert text["type"] == "text" and "التَّقْرِيرُ جَاهِز" in text["text"]
        assert image["type"] == "image" and image["mimeType"] == "image/jpeg" and base64.b64decode(image["data"]) == sheet
        listed = ask("tools/call", name="corrections.open", arguments={})
        assert len(listed["content"]) == 1 and preview in listed["content"][0]["text"] and not listed.get("structuredContent")
        wrong = ask("tools/call", name="corrections.change", arguments={"run_id": preview, "changes": '[{"at": "nowhere.x", "set": 1}]'})
        assert wrong["isError"] and "Change 1: nowhere does not exist" in wrong["content"][0]["text"]
