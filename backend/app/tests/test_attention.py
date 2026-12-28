"""The overview answers three questions across all projects, and never by loading full runs."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.routers import attention as attention_router
from app.security import require_tenant_context
from app.services import attention, choice_channel
from app.services.attention import AttentionService
from app.services.line_engine import ProductionLineEngine
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformStore

TENANT, FIRST, SECOND = "ten_attention", "project-one", "project-two"
NOW = 1_800_000_000.0
REVIEW = {"id": "approve", "kind": "gate:review", "label": "Check the draft", "items_template": [{"id": "a", "title": "A"}]}
CHOICE = {"id": "pick", "kind": "gate:choice", "label": "Pick a topic", "options_template": [{"label": "one"}, {"label": "two"}]}
WORK = {"id": "render", "kind": "operation", "label": "Make the video", "contract": "demo", "operation": "work", "args_template": {}}
FAMILY = "preview-" + "a" * 32


class Desk:
    """A small workspace: lines and finished runs written the way the engine stores them."""

    def __init__(self, store: PlatformStore, connection: sqlite3.Connection) -> None:
        self.store, self.db, self.service = store, connection, AttentionService(store, tenant_id=TENANT, user_id="7", now=lambda: NOW)
        connection.executescript(
            "CREATE TABLE tenant_projects(project_id TEXT PRIMARY KEY,tenant_id TEXT,name TEXT,status TEXT DEFAULT 'active',created_at TEXT DEFAULT '');"
            "CREATE TABLE users(id INTEGER PRIMARY KEY,email TEXT);"
            "CREATE TABLE operator_automations(id TEXT,tenant_id TEXT,project_id TEXT,name TEXT);")
        connection.executemany("INSERT INTO tenant_projects(project_id,tenant_id,name) VALUES(?,?,?)",
                               [(FIRST, TENANT, "First"), (SECOND, TENANT, "Second"), ("other", "ten_other", "Not mine")])
        connection.execute("INSERT INTO users VALUES(7,'owner@example.test'),(8,'editor@example.test')")
        connection.execute("INSERT INTO operator_automations VALUES('rule-1',?,?,'Every morning')", (TENANT, FIRST))
        connection.commit()
        self.count = 0

    def line(self, line_id: str, *, project: str = FIRST, stages: list[dict[str, Any]] | None = None, enabled: bool = True,
             name: str = "", **policy: Any) -> str:
        self.db.execute(
            "INSERT INTO production_lines(tenant_id,id,project_id,name,version,definition_json,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,1,?,?,?,?)", (TENANT, line_id, project, name or line_id.title(),
                                         json.dumps({"stages": stages or [WORK], **policy}), int(enabled), NOW - 9000, NOW - 9000))
        self.db.commit()
        return line_id

    def run(self, line_id: str, status: str, *, ago: float = 60.0, project: str = FIRST, stage: str = "render", error: str = "",
            output: Any = None, variables: dict[str, Any] | None = None, actor: str = "", origin: dict[str, Any] | None = None,
            name: str = "") -> str:
        self.count += 1
        run_id, at = f"run-{self.count}", NOW - ago
        self.db.execute(
            "INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,current_stage,vars_json,actor_json,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", (TENANT, run_id, line_id, project, status, stage,
                                           json.dumps({"vars": variables or {}, "stages": {}}), json.dumps({"name": name}), at, at))
        self.db.execute(
            "INSERT INTO line_stage_runs(tenant_id,run_id,stage_id,status,output_json,error,duration_s) VALUES(?,?,?,?,?,?,5)",
            (TENANT, run_id, stage, status, json.dumps(output or {}), error))
        self.db.execute(
            "INSERT INTO line_run_events(tenant_id,run_id,line_id,event_type,stage_id,detail_json,actor_id,created_at) VALUES(?,?,?,'run.started','',?,?,?)",
            (TENANT, run_id, line_id, json.dumps({"origin": origin} if origin else {}), actor, at))
        self.db.commit()
        return run_id


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    connection = sqlite3.connect(tmp_path / "attention.sqlite3", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    monkeypatch.setattr(attention, "_memo", attention._Memo(attention._MEMO_LIMIT))
    monkeypatch.setattr(choice_channel, "latest_session", lambda **_kwargs: None)
    yield Desk(PlatformStore(lambda: connection), connection)
    connection.close()


def test_a_failure_in_another_project_is_shown_with_its_reason_and_next_step(desk: Desk) -> None:
    desk.line("fine")
    desk.run("fine", "done")
    desk.line("broken", project=SECOND, name="Evening report")
    run_id = desk.run("broken", "failed", project=SECOND, error="HTTP 503 service unavailable", variables={"title": "Invoice"})
    view = desk.service.summary()
    assert view["totals"]["failed"] == 1
    assert {item["project_id"]: item["failed"] for item in view["projects"]} == {FIRST: 0, SECOND: 1}
    item = view["failed"][0]
    assert (item["run_id"], item["line_name"], item["project_name"], item["about"]) == (run_id, "Evening report", "Second", "Invoice")
    assert item["step"] == "Make the video (step 1 of 1)"
    assert item["reason"] and "503" not in item["reason"]
    assert item["next_step"][0].isupper() and "tap" not in item["next_step"] and "dashboard" not in item["next_step"]


def test_a_later_success_clears_the_failure_and_a_newer_version_counts_as_the_same_line(desk: Desk) -> None:
    desk.line("one")
    desk.run("one", "failed", ago=500)
    desk.line(f"{FAMILY}-1", name="Planned")
    desk.line(f"{FAMILY}-2", name="Planned")
    desk.run(f"{FAMILY}-1", "failed", ago=400)
    assert desk.service.summary()["totals"]["failed"] == 2
    desk.run("one", "done", ago=300)
    desk.run(f"{FAMILY}-2", "done", ago=200)
    assert desk.service.summary()["failed"] == []


def test_a_running_run_does_not_hide_the_last_failure(desk: Desk) -> None:
    desk.line("one")
    desk.run("one", "failed", ago=500)
    desk.run("one", "running", ago=10)
    view = desk.service.summary()
    assert [item["running_again"] for item in view["failed"]] == [True]
    assert view["totals"]["running"] == 1


def test_counts_are_complete_when_there_are_more_runs_than_one_page(desk: Desk) -> None:
    for number in range(60):
        desk.line(f"line-{number}")
        desk.run(f"line-{number}", "failed", ago=100 + number)
    view = desk.service.summary()
    assert view["totals"]["failed"] == 60 and view["totals"]["runs_today"] == 60
    assert len(view["failed"]) == attention.MAX_ITEMS
    assert desk.service.runs(status="failed", limit=10)["total"] == 60


def test_dismissing_hides_a_failure_until_it_fails_again(desk: Desk) -> None:
    desk.line("one")
    run_id = desk.run("one", "failed", ago=500)
    desk.service.dismiss(run_id)
    view = desk.service.summary()
    assert view["failed"] == [] and view["totals"]["failed"] == 0 and view["hidden"]["dismissed"] == 1
    desk.db.execute("UPDATE line_runs SET updated_at=? WHERE id=?", (NOW - 5, run_id))
    desk.db.commit()
    assert [item["run_id"] for item in desk.service.summary()["failed"]] == [run_id]
    with pytest.raises(PlatformConflictError):
        desk.service.dismiss(desk.run("one", "done", ago=1))


def test_switched_off_and_old_failures_are_counted_but_not_listed(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.line("off", enabled=False)
    desk.run("off", "failed")
    desk.line("old")
    desk.run("old", "failed", ago=40 * 86400)
    view = desk.service.summary()
    assert view["failed"] == [] and view["hidden"] == {"dismissed": 0, "older": 1, "off": 1, "failure_days": 30}
    monkeypatch.setenv("LYNEWRIGHT_OVERVIEW_FAILURE_DAYS", "0")
    assert [item["line_id"] for item in desk.service.summary()["failed"]] == ["old"]


def test_a_telegram_review_is_listed_with_where_to_answer_and_never_as_answerable_here(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def session(**kwargs: Any) -> dict[str, Any]:
        asked.append(kwargs["set_key"])
        return {"id": "s1", "status": "open", "created_at": "2027-01-15 07:00:00"}

    monkeypatch.setattr(choice_channel, "latest_session", session)
    desk.line("chat", stages=[{**REVIEW, "expires_after_seconds": 3600}], review_by="telegram")
    run_id = desk.run("chat", "waiting", stage="approve", ago=600)
    desk.line("here", stages=[REVIEW], project=SECOND)
    desk.run("here", "waiting", stage="approve", project=SECOND, ago=30)
    view = desk.service.summary()
    chat, here = view["waiting"]
    assert (chat["kind"], chat["answer_in"], chat["title"], chat["chat_state"]) == ("review", "telegram", "Check the draft", "sent")
    assert chat["expires_at"] == NOW - 600 + 3600 and chat["can_remind"] and chat["sent_at"]
    assert (here["answer_in"], here["chat_state"], here["can_remind"]) == ("dashboard", "", False)
    assert asked == [f"production-line-review:{run_id}:approve"]
    assert view["totals"]["waiting"] == 2 and view["totals"]["waiting_here"] == 1


def test_a_choice_can_be_answered_here_and_a_run_that_waits_for_software_is_not_a_question(desk: Desk) -> None:
    desk.line("choice", stages=[CHOICE])
    desk.run("choice", "waiting", stage="pick", ago=20)
    desk.line("outside", stages=[{"id": "call", "kind": "external", "label": "Wait for the desk"}])
    desk.run("outside", "waiting", stage="call", ago=10)
    view = desk.service.summary()
    assert [(item["kind"], item["answer_in"]) for item in view["waiting"]] == [("choice", "dashboard"), ("input", "run")]
    assert view["totals"]["waiting"] == 1


def test_questions_from_the_operator_and_from_assistants_are_listed(desk: Desk) -> None:
    desk.db.executescript(
        "CREATE TABLE operator_approvals(id TEXT,tenant_id TEXT,project_id TEXT,action TEXT,summary TEXT,status TEXT,created_at TEXT);"
        "CREATE TABLE interaction_actions(id TEXT,tenant_id TEXT,project_id TEXT,payload_ref TEXT,summary TEXT,status TEXT,created_at TEXT,expires_at_epoch REAL);")
    desk.db.execute("INSERT INTO operator_approvals VALUES('a1',?,?,'send_mail','Send the weekly mail','pending','2027-01-15 07:00:00')", (TENANT, FIRST))
    for number, expires in enumerate((NOW + 300, NOW - 1)):
        desk.db.execute("INSERT INTO interaction_actions VALUES(?,?,?,?,?,'pending','2027-01-15 07:55:00',?)", (
            f"q{number}", TENANT, SECOND, json.dumps({"kind": "mcp_human_approval", "tool": "lines.delete"}),
            "❓ Delete this line?\nAsked by: Helper\nLine: Evening report", expires))
    desk.db.commit()
    waiting = desk.service.summary()["waiting"]
    assert [(item["kind"], item["answer_in"], item["title"], item["about"]) for item in waiting] == [
        ("assistant", "dashboard", "Delete this line?", "Line: Evening report"),
        ("operator", "dashboard", "The Operator asks for your OK", "Send the weekly mail")]


def test_an_assistant_question_that_only_chat_may_answer_says_so(desk: Desk) -> None:
    desk.db.executescript("CREATE TABLE interaction_actions(id TEXT,tenant_id TEXT,project_id TEXT,payload_ref TEXT,summary TEXT,"
                          "status TEXT,created_at TEXT,expires_at_epoch REAL,telegram_only INTEGER);")
    for number, (tool, only) in enumerate((("vps.patch.promote", 0), ("lines.delete", 1))):
        desk.db.execute("INSERT INTO interaction_actions VALUES(?,?,?,?,'Do it?','pending',?,?,?)", (
            f"q{number}", TENANT, FIRST, json.dumps({"kind": "mcp_human_approval", "tool": tool}),
            f"2027-01-15 07:5{number}:00", NOW + 300, only))
    desk.db.commit()
    view = desk.service.summary()
    assert [item["answer_in"] for item in view["waiting"]] == ["telegram", "telegram"]
    assert view["totals"]["waiting_here"] == 0


def test_held_lines_and_runs_are_listed_with_who_and_why(desk: Desk) -> None:
    desk.line("one")
    desk.line("two", project=SECOND)
    run_id = desk.run("two", "running", project=SECOND)
    engine = ProductionLineEngine(desk.store, tenant_id=TENANT)
    engine.hold_line("one", reason="Wait for the new voice", actor_id="8")
    engine.hold_run(run_id, reason="Check the text", actor_id="7")
    held = {item["kind"]: item for item in desk.service.summary()["held"]}
    assert (held["line"]["held_by"], held["line"]["reason"]) == ("editor@example.test", "Wait for the new voice")
    assert (held["run"]["held_by"], held["run"]["project_name"]) == ("You", "Second")
    assert desk.service.runs(status="held")["total"] == 1


def test_people_see_names_and_never_internal_ids(desk: Desk) -> None:
    desk.line("one")
    desk.run("one", "done", ago=40, actor="7")
    desk.run("one", "done", ago=30, actor="8")
    desk.run("one", "done", ago=20, origin={"automation_id": "rule-1"})
    desk.run("one", "done", ago=10, actor="mcp-client-1", name="My assistant")
    desk.run("gone", "done", ago=5)
    items = desk.service.runs(project_id=FIRST)["items"]
    assert [item["started_by"] for item in items] == [
        {"kind": "system", "name": ""}, {"kind": "assistant", "name": "My assistant"},
        {"kind": "automation", "name": "Every morning"}, {"kind": "person", "name": "editor@example.test"},
        {"kind": "person", "name": "You"}]
    assert items[0]["line_name"] == "Removed line"
    assert items[1]["stage_label"] == "Make the video"


def test_lines_say_what_needs_a_person(desk: Desk) -> None:
    for name in ("bad", "waits", "held", "good", "off"):
        desk.line(name, stages=[REVIEW, WORK], enabled=name != "off")
    desk.line("elsewhere", project=SECOND)
    desk.run("bad", "failed", error="HTTP 503")
    desk.run("waits", "waiting", stage="approve")
    desk.run("good", "done")
    ProductionLineEngine(desk.store, tenant_id=TENANT).hold_line("held", reason="Later", actor_id="7")
    items = {item["id"]: item for item in desk.service.lines(project_id=FIRST)["items"]}
    assert {key: item["state"] for key, item in items.items()} == {
        "bad": "failed", "waits": "waiting", "held": "held", "good": "", "off": "off"}
    assert items["held"]["reason"] == "Later"
    assert items["bad"]["reason"] and items["good"]["stages"] == ["Check the draft", "Make the video"]
    assert items["good"]["runs_this_week"] == 1 and items["off"]["last_run"] is None


def test_one_run_says_what_failed_and_whether_it_may_start_again(desk: Desk) -> None:
    publish = {"id": "publish", "kind": "operation", "label": "Publish", "contract": "social", "operation": "publish_video",
               "args_template": {"services": ["one", "two"]}}
    desk.line("one", stages=[WORK, publish])
    before = desk.service.run(desk.run("one", "failed", error="HTTP 503"))["failure"]
    assert before["can_retry"] and before["can_restart"] and before["published"] == "No, nothing went public."
    during = desk.service.run(desk.run("one", "failed", stage="publish", error="HTTP 503"))["failure"]
    assert not during["can_restart"] and during["published"].startswith("Not certain")
    assert during["check_first"] and during["next_step"].startswith("Look at the account first") and not before["check_first"]
    expired = desk.service.run(desk.run("one", "failed", error="No decision was made within 2 h (expires_after_seconds)."))["failure"]
    assert expired["expired"] and expired["retry_label"] == "Ask me again" and "Telegram" not in expired["next_step"]
    assert desk.service.run(desk.run("one", "done"))["failure"] is None
    with pytest.raises(PlatformNotFoundError):
        desk.service.run("nothing")


def test_a_partly_failed_run_says_how_many_items_failed(desk: Desk) -> None:
    desk.line("one")
    run_id = desk.run("one", "done_with_errors", output={"total": 5, "failed": 2})
    view = desk.service.summary()
    assert view["totals"]["partial"] == 1 and view["totals"]["failed"] == 0
    assert view["failed"][0]["run_id"] == run_id and "2 of 5 items failed" in view["failed"][0]["reason"]


def test_a_reminder_points_to_the_open_question_and_decides_nothing(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str]] = []

    async def send(session_id: str, *, text: str) -> dict[str, str]:
        sent.append((session_id, text))
        return {"status": "sent"}

    monkeypatch.setattr(choice_channel, "send_reminder", send)
    desk.line("chat", stages=[REVIEW], review_by="telegram", name="Evening report")
    run_id = desk.run("chat", "waiting", stage="approve")
    with pytest.raises(PlatformConflictError, match="no open question"):
        desk.service.remind(run_id)
    monkeypatch.setattr(choice_channel, "latest_session", lambda **_kwargs: {"id": "s1", "status": "open", "created_at": ""})
    desk.service.now = time.time
    assert desk.service.remind(run_id) == {"status": "sent"}
    assert sent[0][0] == "s1" and "Evening report" in sent[0][1] and run_id not in sent[0][1]
    with pytest.raises(PlatformConflictError, match="a moment ago"):
        desk.service.remind(run_id)
    assert len(sent) == 1
    row = desk.db.execute("SELECT status FROM line_runs WHERE id=?", (run_id,)).fetchone()
    assert row["status"] == "waiting"
    # The engine's own limit of automatic reminders is not used up by a manual one.
    assert ProductionLineEngine(desk.store, tenant_id=TENANT)._gate_wait_facts(run_id, "approve")["reminders"] == []


def test_restart_is_refused_when_something_may_be_public_already(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(ProductionLineEngine, "start", lambda _self, line_id, **kwargs: started.append({"line_id": line_id, **kwargs}) or {"id": "new", "held": False})
    desk.line("one", stages=[WORK, {**WORK, "id": "publish", "operation": "publish_video", "args_template": {"services": ["x", "y"]}}])
    run_id = desk.run("one", "failed", variables={"title": "Invoice", "invocation_key": "old"})
    assert desk.service.restart(run_id) == {"id": "new", "held": False}
    assert started[0]["variables"]["title"] == "Invoice" and started[0]["variables"]["invocation_key"] != "old"
    with pytest.raises(PlatformConflictError):
        desk.service.restart(desk.run("one", "failed", stage="publish"))
    assert len(started) == 1


def test_a_failed_run_is_started_again_only_once(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import run_failure_channel

    monkeypatch.setattr(ProductionLineEngine, "_advance", lambda *_args, **_kwargs: None)
    desk.line("one")
    run_id = desk.run("one", "failed")
    question = run_failure_channel.request_failure_prompt(
        tenant_id=TENANT, project_id="demo", run_id=run_id, stage_id="work", failure_key=f"{run_id}:{time.time_ns()}", text="x")
    assert question is not None
    run_failure_channel._finish(question["id"], "open", {})
    new = desk.service.restart(run_id)["id"]
    with pytest.raises(PlatformConflictError):
        desk.service.restart(run_id)
    # Two taps at the same moment both pass the first look; the transaction still lets only one through.
    engine = ProductionLineEngine(desk.store, tenant_id=TENANT)
    with pytest.raises(PlatformConflictError, match="already started again"):
        engine.start("one", variables={}, project_id=str(desk.db.execute(
            "SELECT project_id FROM line_runs WHERE id=?", (run_id,)).fetchone()[0]), restart_of=run_id)
    assert engine.restarted_as(run_id) == new and engine.restarted_as(new) == ""
    assert desk.db.execute("SELECT COUNT(*) FROM line_runs").fetchone()[0] == 2
    # The message in chat about the old run is closed, and the run page offers no second start.
    assert run_failure_channel.get_session(question["id"])["status"] == "resolved"
    why = desk.service.run(run_id)["failure"]
    assert not why["can_retry"] and not why["can_restart"] and new[:12] in why["next_step"]


def test_the_reads_use_covering_indexes_so_stored_outputs_are_never_loaded(desk: Desk) -> None:
    queries: list[str] = []
    desk.line("one")
    desk.run("one", "failed")
    desk.run("one", "done", ago=5)
    desk.db.set_trace_callback(queries.append)
    desk.service.summary()
    desk.service.lines(project_id=FIRST)
    desk.db.set_trace_callback(None)
    whole_table = [query for query in queries if query.startswith("SELECT") and "FROM line_runs" in query
                   and " AND id=" not in query and " AND id IN" not in query and "rowid IN" not in query]
    assert len(whole_table) >= 4
    for query in whole_table:
        plan = " ".join(str(row["detail"]) for row in desk.db.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert "COVERING INDEX" in plan, query
        assert "vars_json" not in query
    lines = next(query for query in queries if "held_reason" in query or "FROM production_lines WHERE tenant_id" in query and "definition_json" not in query)
    assert "COVERING INDEX" in " ".join(str(row["detail"]) for row in desk.db.execute(f"EXPLAIN QUERY PLAN {lines}"))


def test_the_routes_keep_to_the_workspace_and_need_an_editor_for_changes(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.line("one")
    run_id = desk.run("one", "failed")
    app, role = FastAPI(), {"value": "viewer"}
    app.include_router(attention_router.router)
    monkeypatch.setattr(attention_router, "_service", lambda context: AttentionService(
        desk.store, tenant_id=context["tenant_id"], user_id=str(context["user_id"]), now=lambda: NOW))
    monkeypatch.setattr(attention_router, "require_project_in_tenant", _only(FIRST))
    app.dependency_overrides[require_tenant_context] = lambda: {"tenant_id": TENANT, "user_id": 7, "role": role["value"]}
    with TestClient(app) as client:
        assert client.get("/api/attention").json()["totals"]["failed"] == 1
        assert client.get("/api/attention?since=0").status_code == 200
        assert client.get("/api/attention/runs?status=failed").json()["total"] == 1
        assert client.get("/api/attention/runs?status=anything").status_code == 422
        assert client.get("/api/attention/lines?project_id=other").status_code == 404
        assert client.get(f"/api/attention/lines?project_id={FIRST}").json()["items"][0]["state"] == "failed"
        assert client.get("/api/attention/runs/nothing").status_code == 404
        assert client.post(f"/api/attention/runs/{run_id}/dismiss").status_code == 403
        role["value"] = "editor"
        assert client.post(f"/api/attention/runs/{run_id}/dismiss").status_code == 204
        assert client.get("/api/attention").json()["totals"]["failed"] == 0
        assert client.post(f"/api/attention/runs/{run_id}/remind").status_code == 409


def test_one_line_can_be_read_without_loading_them_all(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.routers import production_lines as lines_router

    desk.line("one", stages=[REVIEW])
    ProductionLineEngine(desk.store, tenant_id=TENANT).hold_line("one", reason="Later", actor_id="8")
    app = FastAPI()
    app.include_router(lines_router.router)
    monkeypatch.setattr(lines_router, "_engine", lambda context: ProductionLineEngine(desk.store, tenant_id=context["tenant_id"]))
    app.dependency_overrides[require_tenant_context] = lambda: {"tenant_id": TENANT, "user_id": 7, "role": "viewer"}
    with TestClient(app) as client:
        line = client.get("/api/production-lines/one").json()
        assert line["definition"]["stages"][0]["id"] == "approve" and line["held_by"] == "editor@example.test"
        assert client.get("/api/production-lines/nothing").status_code == 404
        # The fixed addresses still reach their own route.
        assert client.get("/api/production-lines/runs").json()["items"] == []


def _only(allowed: str):
    def check(*, tenant_id: str, project_id: str) -> dict[str, str]:
        if project_id != allowed:
            raise ValueError("Project not found in the active tenant.")
        return {"project_id": project_id, "tenant_id": tenant_id}
    return check
