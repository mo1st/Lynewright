"""Health watch: one message when something breaks, one when it works again, never a flood."""
from __future__ import annotations

import asyncio
from contextlib import closing
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.database import get_connection, init_db
from app.services import health_watch as hw
from app.services.health_watch import Finding, HealthCheck, Threshold
from app.services.platform_services import PlatformStore, PlatformValidationError
from app.services.tenant_schema import DEFAULT_TENANT_ID as TENANT

_REAL_MESSAGE_PROJECT = hw._message_project
START = 1_800_000_000.0     # 2027-01-15 08:00 UTC


class Watch:
    """Passes one minute apart over a set of made-up things, with every message kept."""

    def __init__(self) -> None:
        self.now, self.messages, self.deliver = START, [], True
        self.state: dict[str, Any] = {}

    def findings(self, prefix: str) -> list[Finding]:
        out = []
        for target, value in self.state.items():
            if not target.startswith(prefix):
                continue
            if isinstance(value, Exception):
                raise value
            status, options = value if isinstance(value, tuple) else (value, {})
            out.append(Finding(target, status, f"Thing {target}", f"{target} is {status}", "It matters", "Do this", **options))
        return out

    def send(self, **message: Any) -> bool:
        self.messages.append(message)
        return self.deliver

    def run(self, passes: int = 1, *, minutes: float = 1) -> list[dict[str, Any]]:
        before = len(self.messages)
        for _ in range(passes):
            hw.run_health_pass(now=self.now, send=self.send)
            self.now += minutes * 60
        return self.messages[before:]

    def settle(self) -> None:
        """Past the first summary, with nothing wrong."""
        assert self.run(2) == []


@pytest.fixture
def watch(monkeypatch, tmp_path) -> Watch:
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "watch.sqlite3"))
    init_db()
    world = Watch()
    monkeypatch.setattr(hw, "_registry", {
        "seen": HealthCheck("seen", "Observed", lambda ctx: world.findings("seen"),
                            thresholds=(Threshold("seen_limit", 5, 1, 10, "things", "Limit"),)),
        "fact": HealthCheck("fact", "Facts", lambda ctx: world.findings("fact"), certain=True),
        "slow": HealthCheck("slow", "Once a day", lambda ctx: world.findings("slow"), every_seconds=86_400, certain=True),
        "list": HealthCheck("list", "Listed", lambda ctx: world.findings("list"), alerts=False),
    })
    monkeypatch.setattr(hw, "registered_checks", lambda: tuple(hw._registry.values()))
    monkeypatch.setattr(hw, "_message_project", lambda *_: "demo-project")
    monkeypatch.setattr(hw, "_now", lambda: world.now)
    return world


def test_one_message_when_it_breaks_and_one_when_it_works_again(watch):
    watch.state = {"seen": "ok"}
    watch.settle()
    watch.state = {"seen": "bad"}
    assert watch.run() == []                    # seen once: it may be a short gap
    told = watch.run()
    assert len(told) == 1 and told[0]["event_class"] == hw.PROBLEM_EVENT
    assert told[0]["title"] == "Needs your attention: Thing seen"
    assert told[0]["body"] == "seen is bad.\nIt matters.\nWhat to do: Do this."
    assert watch.run(30) == []                  # never a repeat
    watch.state = {"seen": "ok"}
    assert watch.run() == []
    solved = watch.run()
    assert [item["event_class"] for item in solved] == [hw.SOLVED_EVENT]
    assert solved[0]["title"] == "Solved: Thing seen"
    assert watch.run(5) == []


def test_a_short_gap_and_a_flapping_thing_do_not_write_all_day(watch):
    watch.state = {"seen": "ok"}
    watch.settle()
    for _ in range(6):                          # one bad look between good ones
        watch.state = {"seen": "bad"}
        assert watch.run() == []
        watch.state = {"seen": "ok"}
        assert watch.run() == []
    watch.state = {"seen": "bad"}
    assert len(watch.run(2)) == 1
    watch.state = {"seen": "ok"}
    assert len(watch.run(2)) == 1
    watch.state = {"seen": "bad"}               # broken again right after it was solved
    assert watch.run(10) == []
    assert len(watch.run(25)) == 1              # still broken after the pause: told once


def test_old_problems_on_the_first_look_are_one_summary(watch):
    watch.state = {f"seen{i}": "bad" for i in range(4)} | {"fact1": "warning", "slow1": "bad"}
    assert watch.run() == []
    told = watch.run()
    assert len(told) == 1
    assert told[0]["title"] == "6 things need your attention"
    assert "on its first look" in told[0]["body"]
    for name in watch.state:
        assert f"{name} is" in told[0]["body"]
    assert watch.run(10) == []


def test_a_long_first_summary_fits_a_chat_message_and_says_how_many_more(watch):
    watch.state = {f"seen{i:02d}-{'long ' * 20}": "bad" for i in range(50)}
    told = watch.run(3)
    assert len(told) == 1 and len(told[0]["body"]) < 3500
    assert "more. Ask your assistant for the health status" in told[0]["body"]
    assert watch.run(5) == []


def test_new_problems_of_one_look_share_a_message(watch):
    watch.settle()
    watch.state = {"seen1": "bad", "seen2": "warning"}
    told = watch.run(2)
    assert len(told) == 1 and told[0]["title"] == "2 things need your attention"
    assert told[0]["body"].startswith("1. seen1 is bad.")     # the worse one first


def test_getting_worse_is_told_getting_better_but_not_well_is_not(watch):
    watch.settle()
    watch.state = {"fact": "warning"}
    assert len(watch.run()) == 1
    watch.state = {"fact": "bad"}
    assert len(watch.run()) == 1
    watch.state = {"fact": "warning"}
    assert watch.run(5) == []


def test_an_undelivered_message_is_tried_again_and_less_often(watch):
    watch.settle()
    watch.deliver, watch.state = False, {"fact": "bad"}
    assert len(watch.run()) == 1
    assert 3 <= len(watch.run(30)) <= 6         # a growing pause, not every minute
    watch.deliver = True
    assert len(watch.run(40)) == 1
    assert watch.run(60) == []


def test_only_a_delivered_message_counts_as_told(watch, monkeypatch):
    from app.services import notification_gateway

    answers = iter([
        {"duplicate": False, "results": [{"channel": "telegram", "status": "failed"}]},
        {"duplicate": False, "results": [{"channel": "telegram", "status": "suppressed"}]},
        {"duplicate": False, "results": [{"channel": "telegram", "status": "silent"}]},      # switched off by the person
        {"duplicate": False, "results": [{"channel": "telegram", "status": "sent"}]},
    ])

    async def send_notification(**_: Any) -> dict[str, Any]:
        return next(answers)

    monkeypatch.setattr(notification_gateway, "send_notification", send_notification)
    message = {"tenant_id": TENANT, "project_id": "p", "event_class": "health_problem", "title": "t", "body": "b"}
    assert [hw._send(**message) for _ in range(4)] == [False, False, True, True]
    assert hw._send(**message) is False         # the gateway itself failed


def test_without_a_chat_nothing_is_lost(watch, monkeypatch):
    monkeypatch.setattr(hw, "_message_project", lambda *_: "")
    watch.state = {"fact1": "bad"}
    assert watch.run(5) == []
    watch.state["fact2"] = "bad"
    watch.run(5)
    monkeypatch.setattr(hw, "_message_project", lambda *_: "demo-project")
    told = watch.run()
    assert len(told) == 1 and "fact1" in told[0]["body"] and "fact2" in told[0]["body"]


def test_quiet_hours_hold_what_can_wait(watch):
    watch.settle()
    hw.save_settings({"quiet_from": "22:00", "quiet_to": "07:00"}, actor="admin")
    watch.now = START + 15 * 3600               # 23:00
    watch.state = {"fact1": "bad", "fact2": "warning"}
    assert watch.run(5) == []
    watch.state["fact3"] = ("bad", {"critical": True})
    urgent = watch.run()
    assert len(urgent) == 1 and "fact3" in urgent[0]["title"]
    watch.state["fact3"] = "ok"
    assert watch.run(5) == []                   # its recovery can wait too
    watch.now = START + 23 * 3600 + 60          # 07:01
    morning = watch.run()
    assert [item["event_class"] for item in morning] == [hw.PROBLEM_EVENT, hw.SOLVED_EVENT]
    assert "fact1" in morning[0]["body"] and "fact2" in morning[0]["body"]


def test_muted_things_stay_silent_and_visible(watch):
    watch.settle()
    hw.mute("seen", "seen1", actor="admin")
    hw.mute("fact", hours=1, actor="admin")
    watch.state = {"seen1": "bad", "seen2": "bad", "fact1": "bad"}
    told = watch.run(3)
    assert len(told) == 1 and "seen2" in told[0]["title"]
    state = hw.health_status(TENANT)
    assert [item["target"] for item in state["needs_you"]] == ["seen2"]
    assert {item["target"] for item in state["muted"]} == {"seen1", "fact1"}
    hw.unmute("seen", "seen1", actor="admin")
    told = watch.run()
    assert len(told) == 1 and "seen1" in told[0]["title"]


def test_a_mute_with_a_time_ends_by_itself(watch):
    watch.settle()
    hw.mute("fact", hours=1, actor="admin")
    watch.state = {"fact": "bad"}
    assert watch.run(50) == []
    assert len(watch.run(15)) == 1
    assert hw.load_settings()["muted"] == []


def test_a_crashing_check_sends_nothing_and_stops_no_other(watch):
    watch.settle()
    watch.state = {"seen": ValueError("boom"), "fact": "bad"}
    told = watch.run(5)
    assert len(told) == 1 and "fact" in told[0]["title"]
    checks = {item["check_id"]: item for item in hw.health_status(TENANT)["checks"]}
    assert checks["seen"]["status"] == "unknown" and checks["seen"]["summary"] == "This could not be checked."
    with closing(get_connection()) as db:       # logged once, not every minute
        assert db.execute("SELECT COUNT(*) FROM application_logs WHERE category='health_watch' AND source='seen'").fetchone()[0] == 1


def test_no_answer_is_not_a_recovery(watch):
    watch.settle()
    watch.state = {"fact": "bad"}
    assert len(watch.run()) == 1
    watch.state = {"fact": "unknown"}
    assert watch.run(3) == []
    assert not hw.health_status(TENANT)["ok"]
    watch.state = {"fact": ValueError("boom")}
    assert watch.run(3) == []
    watch.state = {"fact": "ok"}
    assert [item["event_class"] for item in watch.run()] == [hw.SOLVED_EVENT]


def test_something_switched_off_ends_without_a_message(watch):
    watch.settle()
    watch.state = {"fact": "bad"}
    assert len(watch.run()) == 1
    watch.state = {}
    assert watch.run(5) == []
    assert hw.health_status(TENANT)["ok"]


def test_slow_checks_run_at_their_own_time_and_again_soon_after_no_answer(watch):
    calls = []
    hw._registry["slow"] = HealthCheck(
        "slow", "Once a day", lambda ctx: calls.append(ctx.now) or watch.findings("slow"), every_seconds=86_400, certain=True)
    watch.state = {"slow": "ok"}
    watch.run(20)
    assert len(calls) == 1
    watch.now += 86_400
    watch.state = {"slow": ("unknown", {"retry_soon": True})}
    watch.run(130)                              # two hours
    assert len(calls) == 4


def test_what_another_message_already_said_is_not_repeated(watch):
    watch.settle()
    watch.state = {"fact": ("bad", {"already_told": True})}
    assert watch.run(3) == []
    assert not hw.health_status(TENANT)["ok"]
    watch.state = {"fact": "ok"}
    assert [item["event_class"] for item in watch.run()] == [hw.SOLVED_EVENT]


def test_listed_things_never_write(watch):
    watch.state = {"list1": "info"}
    assert watch.run(5) == []
    state = hw.health_status(TENANT)
    assert state["ok"] and [item["target"] for item in state["notes"]] == ["list1"]


def test_checks_can_read_but_never_write(watch):
    def write(ctx):
        with ctx.read() as db:
            db.execute("DELETE FROM tenants")
        return []

    hw._registry["seen"] = HealthCheck("seen", "Writes", write)
    watch.run()
    with closing(get_connection()) as db:
        assert db.execute("SELECT COUNT(*) FROM tenants").fetchone()[0]
        assert db.execute("SELECT error FROM health_watch_checks WHERE check_id='seen'").fetchone()[0] == "OperationalError"


def test_a_check_that_reads_too_long_is_stopped(watch, monkeypatch):
    monkeypatch.setattr(hw, "QUERY_SECONDS", 0.05)

    def endless(ctx):
        with ctx.read() as db:
            db.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT COUNT(*) FROM n").fetchone()
        return []

    hw._registry["seen"] = HealthCheck("seen", "Endless", endless)
    watch.state = {"fact": "bad"}
    assert len(watch.run(2)) == 1


def test_only_one_process_watches(watch):
    assert hw.run_health_pass(now=START, send=watch.send, holder="a")["workspaces"]
    assert not hw.run_health_pass(now=START + 1, send=watch.send, holder="b")["workspaces"]
    assert hw.run_health_pass(now=START + 60, send=watch.send, holder="a")["workspaces"]
    assert hw.run_health_pass(now=START + 600, send=watch.send, holder="b")["workspaces"]
    hw._give_lease_back(PlatformStore(), "b")
    assert hw.run_health_pass(now=START + 601, send=watch.send, holder="c")["workspaces"]


def test_switched_off_means_no_look_and_the_status_says_so(watch):
    hw.save_settings({"enabled": False}, actor="admin")
    watch.state = {"fact": "bad"}
    assert watch.run(3) == []
    state = hw.health_status(TENANT)
    assert not state["ok"] and state["summary"] == "The health watch is switched off."


def test_status_admits_when_nothing_has_looked(watch):
    assert hw.health_status(TENANT)["summary"] == "The health watch has not looked yet."
    watch.run(2)
    assert hw.health_status(TENANT)["summary"] == "Everything that is watched looks fine."
    late = hw.health_status(TENANT, now=watch.now + 7200)
    assert not late["ok"] and not late["watching"] and "may be out of date" in late["summary"]


def test_status_hides_what_belongs_to_other_projects(watch):
    watch.state = {"fact1": ("bad", {"project_id": "mine"}), "fact2": ("bad", {"project_id": "theirs"}), "fact3": "bad"}
    watch.run(2)
    state = hw.health_status(TENANT, project_ids=["mine"], verbose=True)
    assert {item["target"] for item in state["needs_you"]} == {"fact1", "fact3"}
    assert "fact2" not in str(state)
    assert hw.health_status("ten_other")["needs_you"] == []


def test_settings_are_checked_and_null_restores_a_default(watch):
    for bad in ({"interval_seconds": 5}, {"enabled": "yes"}, {"quiet_from": "25:00", "quiet_to": "07:00"}, {"quiet_from": "22:00"},
                {"timezone": "Mars/Base"}, {"project_id": "nope"}, {"thresholds": {"seen_limit": 11}}, {"thresholds": {"other": 1}},
                {"thresholds": [1]}, {"muted": []}, {"surprise": 1}, {}, None):
        with pytest.raises(PlatformValidationError):
            hw.save_settings(bad, actor="admin")
    view = hw.save_settings({"interval_seconds": 120, "thresholds": {"seen_limit": 7}}, actor="admin")
    assert view["interval_seconds"] == 120
    assert next(item for item in view["checks"] if item["check_id"] == "seen")["thresholds"][0]["value"] == 7
    hw.save_settings({"interval_seconds": None, "thresholds": {"seen_limit": None}}, actor="admin")
    values = hw.load_settings()
    assert values["interval_seconds"] == 60 and values["thresholds"] == {"seen_limit": 5}


def test_the_loop_looks_beats_and_gives_the_watch_back(watch, monkeypatch):
    from app.workers import loop_supervision

    hw.save_settings({"start_delay_seconds": 0}, actor="admin")
    monkeypatch.setattr(hw, "_send", watch.send)
    watch.state = {"fact": "ok"}

    async def scenario() -> None:
        task = asyncio.create_task(hw.run_health_watch())
        for _ in range(200):
            await asyncio.sleep(0.02)
            if hw.health_status(TENANT)["checked_at"]:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(scenario())
        assert loop_supervision.loop_liveness()["loops"][hw.LOOP_NAME]["alive"]
        with closing(get_connection()) as db:
            assert db.execute("SELECT until FROM health_watch_lease").fetchone()[0] == 0
    finally:
        loop_supervision.forget_loop(hw.LOOP_NAME)


def test_messages_go_to_the_chat_used_last_unless_a_project_is_chosen(monkeypatch, tmp_path):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "chat.sqlite3"))
    init_db()
    store = PlatformStore()
    assert hw._message_project(TENANT, hw.load_settings(), store) == ""
    with closing(get_connection()) as db, db:
        for index, (project, enabled) in enumerate((("first", 1), ("second", 1), ("third", 0))):
            db.execute("INSERT INTO tenant_projects(project_id,tenant_id,name) VALUES(?,?,?)", (project, TENANT, project))
            db.execute("INSERT INTO interaction_connections(id,tenant_id,project_id,channel_type,enabled) VALUES(?,?,?,'telegram',?)",
                       (f"c{index}", TENANT, project, enabled))
            db.execute("""INSERT INTO interaction_conversations(id,tenant_id,project_id,connection_id,channel_type,external_chat_id,last_inbound_at)
                          VALUES(?,?,?,?,'telegram','42',?)""", (f"v{index}", TENANT, project, f"c{index}", f"2026-01-0{index + 1}"))
    assert hw._message_project(TENANT, hw.load_settings(), store) == "second"     # the third one's bot is off
    hw.save_settings({"project_id": "first"}, actor="admin")
    assert hw._message_project(TENANT, hw.load_settings(), store) == "first"


# ---- what the dashboard and assistants use


@pytest.fixture
def client(watch):
    from app.routers import health_watch as router

    app = FastAPI()
    app.include_router(router.router)
    return TestClient(app)


def test_dashboard_routes(watch, client):
    watch.state = {"seen1": "bad", "fact1": "ok"}
    watch.run(2)
    state = client.get("/api/health-watch").json()
    assert state["needs_you"][0]["target"] == "seen1" and "items" not in state["checks"][0]
    assert "items" in client.get("/api/health-watch?verbose=true").json()["checks"][0]
    assert client.get("/api/health-watch/settings").json()["numbers"][0]["key"] == "interval_seconds"
    assert client.put("/api/health-watch/settings", json={"confirm_after": 1}).json()["confirm_after"] == 1
    refused = client.put("/api/health-watch/settings", json={"confirm_after": 0})
    assert refused.status_code == 400 and "from 1 to 10" in refused.json()["detail"]
    assert client.post("/api/health-watch/mute", json={"check_id": "seen", "target": "seen1", "hours": 2}).json()["muted"][0]["until"]
    assert client.get("/api/health-watch").json()["muted"][0]["target"] == "seen1"
    assert client.post("/api/health-watch/unmute", json={"check_id": "seen", "target": "seen1"}).json() == {"muted": []}
    assert client.post("/api/health-watch/mute", json={"check_id": "nothing"}).status_code == 404


def test_settings_and_muting_need_an_administrator(watch, client):
    from app.database import create_session, create_user

    viewer = create_user("viewer@example.com", "a-long-password-1", role="viewer")
    with closing(get_connection()) as db, db:
        db.execute("INSERT OR IGNORE INTO tenant_memberships(tenant_id,user_id,role) VALUES(?,?,'viewer')", (TENANT, viewer["id"]))
    headers = {"Authorization": f"Bearer {create_session(viewer['id'])}"}
    assert client.get("/api/health-watch").status_code == 401
    assert client.get("/api/health-watch", headers=headers).status_code == 200
    for method, path, body in (("get", "settings", None), ("put", "settings", {"enabled": False}),
                               ("post", "mute", {"check_id": "seen"}), ("post", "unmute", {"check_id": "seen"})):
        answer = client.request(method, f"/api/health-watch/{path}", headers=headers, json=body)
        assert answer.status_code == 403, path


def test_the_assistant_tool_only_reads_and_the_context_has_one_line(watch):
    from app.mcp_server import _ASSISTANT_TOOL_NAMES, _HUMAN_APPROVAL_TOOL_NAMES
    from app.services.core_tools import CoreToolRuntime
    from app.services.assistant_tools import register_assistant_tools
    from app.services.health_tools import HEALTH_TOOL_NAMES
    from app.services.platform_capabilities import CapabilityActor

    assert HEALTH_TOOL_NAMES <= _ASSISTANT_TOOL_NAMES and not HEALTH_TOOL_NAMES & _HUMAN_APPROVAL_TOOL_NAMES
    runtime = CoreToolRuntime(store=PlatformStore())
    register_assistant_tools(runtime, include_automation=True)
    definition = runtime.get_definition("health.status")
    assert definition.read_only and definition.capability == "system:read"
    actor = CapabilityActor("c", "Assistant", "assistant", "custom", frozenset({"system:read"}),
                            tenant_id=TENANT, project_ids=("demo-project",))
    watch.state = {"fact1": "bad", "fact2": ("bad", {"project_id": "theirs"})}
    watch.run()
    state = runtime.invoke("health.status", actor, {})
    assert [item["target"] for item in state["needs_you"]] == ["fact1"]
    line = runtime.invoke("assistant.context", actor, {})["health"]
    assert line == "1 thing needs attention: Thing fact1. Call health.status for what to do."


def test_the_context_line_never_breaks_the_answer(monkeypatch):
    monkeypatch.setattr(hw, "health_status", lambda *_a, **_k: 1 / 0)
    assert hw.health_line(TENANT) == "The health status could not be read."


def test_a_project_that_switched_health_messages_off_does_not_silence_the_others(watch, monkeypatch):
    from app.services import notification_gateway, tenancy

    store = PlatformStore()
    for name in ("aaa-off", "bbb-on"):
        tenancy.create_tenant_project(tenant_id=TENANT, name=name, project_id=name)
    for name, intent in (("aaa-off", "SILENT"), ("bbb-on", "IMMEDIATE")):
        notification_gateway.set_route(tenant_id=TENANT, project_id=name, event_class=hw.PROBLEM_EVENT,
                                          intent=intent, channels=[{"channel": "telegram"}], enabled=True)
    assert _REAL_MESSAGE_PROJECT(TENANT, {"project_id": ""}, store) == "bbb-on"
