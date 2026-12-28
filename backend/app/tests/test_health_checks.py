"""The built-in checks of the health watch: what counts as a problem, and what must stay silent."""
from __future__ import annotations

import json
import shutil
import time
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.database import get_connection, init_db
from app.services import health_checks as checks, health_watch as hw
from app.services.platform_services import PlatformStore
from app.services.tenant_schema import DEFAULT_TENANT_ID as TENANT

DAY = 86400.0


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "checks.sqlite3"))
    init_db()


def _text(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _insert(table: str, **values: Any) -> None:
    with closing(get_connection()) as db, db:
        db.execute(f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' * len(values))})", tuple(values.values()))


def _sql(statement: str, *values: Any) -> None:
    with closing(get_connection()) as db, db:
        db.execute(statement, values)


def _ctx(now: float | None = None, **limits: int) -> hw.HealthContext:
    settings = hw.load_settings()
    settings["thresholds"].update(limits)
    return hw.HealthContext(tenant_id=TENANT, now=time.time() if now is None else now, settings=settings, store=PlatformStore())


def _by_target(found: list[hw.Finding]) -> dict[str, hw.Finding]:
    return {item.target: item for item in found}


def _readable(item: hw.Finding) -> None:
    text = f"{item.name} {item.summary} {item.meaning} {item.action}"
    assert item.summary and "_" not in text and "{" not in text and "None" not in text, text
    if item.status in ("warning", "bad"):
        assert item.action, text


# ---- tools in containers


def _tool(tool_id: str, seen: float | None, *, revoked: bool = False, enabled: int = 1) -> None:
    now = time.time()
    _insert("platform_extensions", tenant_id=TENANT, id=tool_id, name=f"Tool {tool_id}", version="1", type="mcp",
            status="active", enabled=enabled, manifest_json="{}")
    _insert("integration_runner_tokens", id=f"t-{tool_id}", token_hash=f"h-{tool_id}", tenant_id=TENANT, integration_id=tool_id,
            created_at=datetime.fromtimestamp(now - 9 * DAY, tz=timezone.utc).isoformat(),
            revoked_at=datetime.fromtimestamp(now, tz=timezone.utc).isoformat() if revoked else None,
            last_seen_at=None if seen is None else datetime.fromtimestamp(now - seen, tz=timezone.utc).isoformat())


def _line(line_id: str, definition: dict[str, Any] | None = None, **values: Any) -> None:
    now = time.time()
    _insert("production_lines", **{
        "tenant_id": TENANT, "id": line_id, "project_id": "demo", "name": f"Line {line_id}",
        "definition_json": json.dumps(definition or {"stages": []}), "enabled": 1, "created_at": now, "updated_at": now, **values})


def _rule(rule_id: str, line_id: str = "daily", **values: Any) -> None:
    _insert("operator_automations", **{
        "id": rule_id, "tenant_id": TENANT, "project_id": "demo", "name": f"Morning {rule_id}", "enabled": 1,
        "trigger_type": "schedule", "trigger_config_json": "{}", "objective_template": "", "action_json": json.dumps({"line_id": line_id}),
        "guard_json": "{}", "next_due_at_epoch": time.time() + 3600, **values})


def test_a_silent_tool_matters_only_when_something_needs_it():
    _tool("render", 600)
    _tool("spare", 600)
    _tool("fine", 5)
    _tool("off", 600, enabled=0)
    _line("daily", {"stages": [{"id": "a", "kind": "async_operation", "operation": "render"}]})
    _rule("rule1")
    found = _by_target(checks.check_runners(_ctx()))
    assert {key: item.status for key, item in found.items()} == {"render": "bad", "spare": "ok", "fine": "ok"}
    assert found["render"].critical
    assert _by_target(checks.check_runners(_ctx(watch_unused_runners=1)))["spare"].status == "warning"
    for item in found.values():
        _readable(item)


def test_a_tool_whose_login_was_taken_away_is_down_even_if_it_was_seen_just_now():
    _tool("render", 1, revoked=True)
    _line("daily", {"stages": [{"id": "a", "operation": "render"}]})
    _rule("rule1")
    assert checks.check_runners(_ctx())[0].status == "bad"


def test_without_rules_the_lines_of_the_last_week_decide():
    _tool("render", 600)
    _line("manual", {"stages": [{"id": "a", "operation": "render"}]})
    assert checks.check_runners(_ctx())[0].status == "ok"
    now = time.time()
    _insert("line_runs", tenant_id=TENANT, id="r1", line_id="manual", project_id="demo", status="done", created_at=now, updated_at=now)
    assert checks.check_runners(_ctx())[0].status == "bad"


def _deployment(tool_id: str, state: str, *, approved: float = 60, error: str | None = None, seen: float = 5) -> None:
    from app.services.integration_deployments import IntegrationDeployments

    now = time.time()
    with closing(get_connection()) as db, db:
        IntegrationDeployments.schema(db)
        db.execute("INSERT OR REPLACE INTO deployment_workers VALUES('w1',?,'server-a','x','image',1,?,?)", (TENANT, now, now - seen))
        db.execute(
            """INSERT INTO integration_deployments(id,tenant_id,project_id,client_id,installation_id,integration_id,worker_id,
               intent_json,intent_hash,snapshot_json,state,created_by,created_at,expires_at,approved_at,error_code)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"d-{tool_id}", TENANT, "demo", "c", "i", tool_id, "w1", "{}", "h", "{}", state, "admin", now, now + 60, now - approved, error))
        db.execute("INSERT INTO deployment_targets VALUES(?,?,?)", (TENANT, tool_id, f"d-{tool_id}"))


def test_installations_are_stuck_or_need_attention_and_a_lost_connection_is_told_once():
    for tool_id, seen in (("stuck", 5), ("fresh", 5), ("odd", 5), ("gone", 600), ("ready", 5)):
        _tool(tool_id, seen)
    _deployment("stuck", "deploying", approved=3600)
    _deployment("fresh", "deploying", approved=60)
    _deployment("odd", "needs_attention", error="container_identity_mismatch")
    _deployment("gone", "needs_attention", error="container_missing")
    _deployment("ready", "ready", approved=90 * DAY)
    _line("daily", {"stages": [{"id": "a", "operation": "gone"}]})
    _rule("rule1")
    found = _by_target(checks.check_deployments(_ctx()))
    assert {key: item.status for key, item in found.items()} == {
        "stuck": "warning", "fresh": "ok", "odd": "warning", "gone": "ok", "ready": "ok"}
    lost = _by_target(checks.check_runners(_ctx()))["gone"]
    assert lost.status == "bad" and "Its container is gone from the server." in lost.summary
    for item in (*found.values(), lost):
        _readable(item)


def test_the_server_helper_is_watched_only_when_a_tool_depends_on_it():
    assert checks.check_host_workers(_ctx()) == []          # tables of a feature nobody uses do not exist
    _tool("render", 5)
    _deployment("render", "ready", seen=5)
    assert [item.status for item in checks.check_host_workers(_ctx())] == ["ok"]
    _sql("UPDATE deployment_workers SET last_seen=?", time.time() - 1200)
    found = checks.check_host_workers(_ctx())
    assert [item.status for item in found] == ["warning"]
    _readable(found[0])
    _sql("UPDATE platform_extensions SET enabled=0")
    assert checks.check_host_workers(_ctx()) == []


# ---- Lynewright itself


@pytest.mark.parametrize("state,expected", [("online", "ok"), ("starting", "ok"), ("degraded", "ok"), ("restarting", "warning"),
                                            ("failed", "bad"), ("offline", "bad")])
def test_job_worker(monkeypatch, state, expected):
    from app.services import job_queue

    monkeypatch.setattr(checks, "get_settings", lambda: SimpleNamespace(runtime_worker_enabled=True, runtime_worker_mode="database"))
    monkeypatch.setattr(job_queue.DatabaseRuntimeJobQueue, "health", lambda self: {"overall_status": state})
    found = checks.check_job_worker(_ctx())
    assert [item.status for item in found] == [expected]
    _readable(found[0])


def test_a_worker_that_is_switched_off_is_no_problem(monkeypatch):
    monkeypatch.setattr(checks, "get_settings", lambda: SimpleNamespace(runtime_worker_enabled=False, runtime_worker_mode="database"))
    assert checks.check_job_worker(_ctx()) == []


def test_a_stopped_background_part_is_named_in_plain_words(monkeypatch):
    from app.workers import loop_supervision

    monkeypatch.setattr(loop_supervision, "loop_liveness", lambda: {"alive": False, "loops": {
        "telegram_poller": {"alive": False}, "operator_automation_scheduler": {"alive": True}, "health_watch": {"alive": False}}})
    found = _by_target(checks.check_loops(_ctx()))
    assert {key: item.status for key, item in found.items()} == {"telegram_poller": "bad", "operator_automation_scheduler": "ok"}
    for item in found.values():
        _readable(item)


# ---- rules


@pytest.fixture
def scheduler(monkeypatch):
    from app.workers import loop_supervision

    monkeypatch.setattr(checks, "get_settings", lambda: SimpleNamespace(
        operator_automation_enabled=True, disable_background_schedulers=False))
    state = {"alive": True}
    monkeypatch.setattr(loop_supervision, "loop_liveness", lambda: {"alive": True, "loops": {"operator_automation_scheduler": state}})
    return state


def _firing(rule_id: str, identity: str, status: str, reason: str = "", ago: float = 60) -> None:
    _insert("operator_automation_firings", id=f"{rule_id}-{identity}", tenant_id=TENANT, automation_id=rule_id,
            trigger_identity=identity, status=status, reason=reason, triggered_at=_text(time.time() - ago))


def test_a_rule_is_late_only_after_its_patience(scheduler):
    now = time.time()
    _rule("soon", next_due_at_epoch=now + 60)
    _rule("waits", next_due_at_epoch=now - 1800)
    _rule("late", next_due_at_epoch=now - 7200)
    _rule("paused", next_due_at_epoch=now - 7200, enabled=0)
    found = _by_target(checks.check_rules(_ctx()))
    assert {key: item.status for key, item in found.items()} == {"soon": "ok", "waits": "ok", "late": "warning"}
    _readable(found["late"])
    _line("daily")
    _insert("line_runs", tenant_id=TENANT, id="run-0123", line_id="daily", project_id="demo", status="running", created_at=now, updated_at=now)
    late = _by_target(checks.check_rules(_ctx()))["late"]
    assert "Another job is still running" in late.summary and "run-0123" not in late.summary
    scheduler["alive"] = False          # one problem, told by the check of the scheduler
    assert _by_target(checks.check_rules(_ctx()))["late"].status == "unknown"


def test_failed_starts_are_told_and_runs_that_failed_later_are_not(scheduler):
    for rule_id in ("broken", "fine", "again", "later", "old", "busy", "trying"):
        _rule(rule_id)
    _firing("broken", "1", "failed", "decider_error")
    _firing("fine", "1", "dispatched", "line_action")
    _firing("again", "1", "failed", "line_action_error", ago=900)
    _firing("again", "2", "dispatched", "line_action", ago=60)
    _firing("later", "1", "dispatched", "line_action", ago=900)                    # started, and its run failed afterwards
    _firing("later", "1:error", "failed", "contract_action_error: x", ago=60)
    _firing("old", "1", "failed", "decider_error", ago=10 * DAY)
    _firing("busy", "1", "skipped_busy")
    _firing("trying", "1", "failed", "decider_error", ago=900)
    _firing("trying", "2", "waiting_busy", ago=60)                                 # not decided yet: the last result stands
    found = _by_target(checks.check_rules(_ctx()))
    assert {key for key, item in found.items() if item.status == "warning"} == {"broken", "busy", "trying"}
    assert all(item.status in {"ok", "warning"} and not item.already_told for item in found.values())
    assert found["old"].quiet_recovery and not found["again"].quiet_recovery
    for item in found.values():
        _readable(item)


def test_a_failed_start_the_rule_already_wrote_about_is_marked(scheduler):
    _rule("broken")
    _firing("broken", "schedule:7", "failed", "decider_error")
    told = {}
    for state in ("", "pending", "sent", "gave_up"):
        _sql("UPDATE operator_automation_firings SET notice_state=?", state)
        told[state] = checks.check_rules(_ctx())[0].already_told
    # A message that is on its way counts; one that never arrived does not.
    assert told == {"": False, "pending": True, "sent": True, "gave_up": False}


def test_a_start_that_is_tried_again_is_not_called_failed_too_early(scheduler):
    for rule_id in ("retrying", "started", "stuck", "lost"):
        _rule(rule_id)
    _firing("retrying", "schedule:7", "reserved", ago=100)
    _firing("retrying", "schedule:7:rule-error", "failed", "rule_error: OperationalError: database is locked", ago=90)
    _firing("started", "schedule:7", "dispatched", "line_action", ago=1000)
    _firing("started", "schedule:7:rule-error", "failed", "rule_error: OperationalError: database is locked", ago=990)
    _firing("stuck", "schedule:7", "reserved", ago=1000)
    _firing("stuck", "schedule:7:rule-error", "failed", "rule_error: OperationalError: database is locked", ago=990)
    _firing("lost", "schedule:7:rule-error", "failed", "rule_error: OperationalError: database is locked", ago=990)
    found = _by_target(checks.check_rules(_ctx()))
    assert {key: item.status for key, item in found.items()} == {
        "retrying": "ok", "started": "ok", "stuck": "warning", "lost": "warning"}
    # A start by hand while the rule still tries could publish the same thing twice.
    assert "Do not start its line by hand" in found["stuck"].action
    for item in found.values():
        _readable(item)


def test_an_old_failure_that_runs_out_of_time_is_not_called_solved(scheduler, monkeypatch):
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(hw, "registered_checks", lambda: (hw.HealthCheck(
        "rule", "Rules", checks.check_rules, certain=True, thresholds=hw._registry["rule"].thresholds),))
    monkeypatch.setattr(hw, "_message_project", lambda *_: "demo")
    _rule("weekly", next_due_at_epoch=time.time() + 6 * DAY)
    _firing("weekly", "1", "failed", "decider_error")
    now = time.time()
    for at in (0, 60, 3 * DAY + 60, 3 * DAY + 120):
        hw.run_health_pass(now=now + at, send=lambda **message: sent.append(message) or True)
    assert [item["event_class"] for item in sent] == [hw.PROBLEM_EVENT]


# ---- what runs out


def test_ai_limits(monkeypatch):
    from app.services import codex_usage

    usage = {"codex": {"text_calls": 10, "text_cap": 100, "images": 0, "image_cap": 5, "quota_until": ""},
             "gemini_cli": {"text_calls": 0, "text_cap": 0, "images": 0, "image_cap": 0, "quota_until": ""}}
    monkeypatch.setattr(codex_usage, "usage_status", lambda provider: usage[provider])
    found = _by_target(checks.check_ai_budget(_ctx()))
    assert {key: item.status for key, item in found.items()} == {"codex:text": "ok", "codex:images": "ok"}
    usage["codex"].update(text_calls=80, images=5)
    found = _by_target(checks.check_ai_budget(_ctx()))
    assert found["codex:text"].status == "warning" and found["codex:text"].quiet_recovery
    assert found["codex:images"].status == "bad"
    usage["codex"]["text_calls"] = 100
    assert _by_target(checks.check_ai_budget(_ctx()))["codex:text"].status == "bad"
    usage["codex"].update(text_calls=1, quota_until=datetime.fromtimestamp(time.time() + 3600, tz=timezone.utc).isoformat())
    found = _by_target(checks.check_ai_budget(_ctx()))
    assert found["codex:text"].status == "bad" and "its own limit until" in found["codex:text"].summary
    usage["codex"]["quota_until"] = datetime.fromtimestamp(time.time() - 3600, tz=timezone.utc).isoformat()
    found = _by_target(checks.check_ai_budget(_ctx()))
    assert found["codex:text"].status == "ok"
    for item in found.values():
        _readable(item)


@pytest.mark.parametrize("free,expected,critical", [(50, "ok", False), (8, "warning", False), (2, "bad", True)])
def test_disk(monkeypatch, free, expected, critical):
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=free * 10**9, total=100 * 10**9, used=0))
    found = checks.check_disk(_ctx())
    assert (found[0].target, found[0].status, found[0].critical) == ("disk", expected, critical)
    _readable(found[0])


def _sampled(now: float, value: float) -> None:
    with closing(get_connection()) as db, db:
        hw.ensure_schema(db)
        db.execute("INSERT OR REPLACE INTO health_watch_samples VALUES('database_bytes',?,?)", (now, value))


def test_database_size_and_growth(monkeypatch):
    now = time.time()
    found = checks.check_database(_ctx())
    assert [item.status for item in found] == ["ok"] and "week" not in found[0].summary
    monkeypatch.setattr(checks, "_MB", 1000)                # 1500 "MB" is now less than an empty database
    found = checks.check_database(_ctx(database_warning_mb=100))
    assert found[0].status == "warning"
    _readable(found[0])
    monkeypatch.setattr(checks, "_MB", 1_000_000)
    with closing(get_connection()) as db:
        used = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
    _sampled(now - DAY, used - 400_000_000)                 # one busy day is not a trend
    assert checks.check_database(_ctx())[0].status == "ok"
    _sampled(now - 4 * DAY, used - 400_000_000)
    found = checks.check_database(_ctx())
    assert found[0].status == "warning" and "grew by about 700 MB a week" in found[0].summary
    _readable(found[0])


def test_the_watch_keeps_its_own_size_history(monkeypatch):
    monkeypatch.setattr(hw, "registered_checks", lambda: (hw.HealthCheck(
        "database", "Database size", checks.check_database, scope="platform", thresholds=hw._registry["database"].thresholds),))
    now = time.time()
    for hours in range(0, 24):
        hw.run_health_pass(now=now + hours * 3600, send=lambda **_: True)
    with closing(get_connection()) as db:
        assert db.execute("SELECT COUNT(*) FROM health_watch_samples").fetchone()[0] == 4       # every six hours, not every look


def test_waiting_work():
    def step(key: str, **values: Any) -> None:
        now = time.time()
        _insert("contract_step_runs", **{"tenant_id": TENANT, "run_key": key, "contract": "c", "operation": "o", "payload_json": "{}",
                                         "status": "queued", "available_at": now, "created_at": now, "updated_at": now, **values})

    now = time.time()
    step("new")
    step("old", updated_at=now - 30 * DAY, available_at=now - 30 * DAY)
    step("done", status="succeeded", available_at=now - DAY)
    assert checks.check_waiting_work(_ctx())[0].status == "ok"
    step("full", busy_since=now - 7200, available_at=now + 30)
    found = checks.check_waiting_work(_ctx())
    assert found[0].status == "warning" and "1 step waits for a free place on the server, the longest for 2 hours." == found[0].summary
    _readable(found[0])
    step("ignored", available_at=now - 7200)
    found = checks.check_waiting_work(_ctx())
    assert "nothing has picked it up" in found[0].summary
    _readable(found[0])


# ---- sign-ins and messages


class _Adapter:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers, self.asked = answers, []

    def health(self, account: Any) -> dict[str, Any]:
        self.asked.append(account.account_key)
        answer = self.answers[account.brand_id]
        if callable(answer):
            return answer(self, account)
        return answer


def _accounts(*brands: str, status: str = "connected", payload: dict[str, Any] | None = None) -> None:
    from app.services.social.accounts import AccountRegistry, CredentialStore, SocialAccount

    with closing(get_connection()) as db:
        AccountRegistry.ensure_schema(db)
        for brand in brands:
            ref = CredentialStore(db).put(payload or {"access_token": "test", "refresh_token": "test"})
            AccountRegistry(db).upsert(SocialAccount(
                f"{brand}:en:youtube", "youtube", brand, "en", "remote", ref, (), None, status, None))


def test_social_sign_ins(monkeypatch):
    from app.services.social import tools

    assert checks.check_social_logins(_ctx()) == []
    _accounts("good", "dead", "scope", "quota", "crash", "strange")
    _accounts("known", status="needs_reconnect")
    _accounts("left", status="disconnected")

    def crash(*_: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    adapter = _Adapter({
        "good": {"state": "ok"}, "dead": {"state": "needs_reconnect", "error": "auth_expired"},
        "scope": {"state": "needs_reconnect", "missing_scopes": ["x"]}, "quota": {"state": "needs_reconnect", "error": "quota_exceeded"},
        "crash": crash, "strange": {"state": "later"}})
    monkeypatch.setattr(tools, "_adapters", lambda db: {"youtube": adapter})
    found = {key.split(":")[0]: item for key, item in _by_target(checks.check_social_logins(_ctx())).items()}
    assert {key: item.status for key, item in found.items()} == {
        "good": "ok", "dead": "bad", "scope": "bad", "quota": "unknown", "crash": "unknown", "strange": "unknown", "known": "bad"}
    assert "known:en:youtube" not in adapter.asked and "left:en:youtube" not in adapter.asked
    for item in found.values():
        _readable(item)
    adapter.asked.clear()
    assert len(checks.check_social_logins(_ctx(social_check_hours=0))) == 7 and adapter.asked == []


class _Http:
    def __init__(self, answer: Any) -> None:
        self.answer, self.timeouts = answer, []

    def request(self, method: str, url: str, *, timeout: float = 60.0, **_: Any) -> Any:
        self.timeouts.append(timeout)
        if isinstance(self.answer, Exception):
            raise self.answer
        return SimpleNamespace(status=self.answer[0], body=json.dumps(self.answer[1]).encode(), headers={},
                               json=lambda: self.answer[1])


@pytest.mark.parametrize("answer,expected", [(OSError("no network"), "unknown"), ((503, {}), "unknown"), ((429, {}), "unknown"),
                                             ((400, {"error": "invalid_grant"}), "bad")])
def test_no_network_is_not_a_lost_sign_in_and_nothing_is_stored(monkeypatch, answer, expected):
    """With the real YouTube adapter, which calls every failed renewal an expired sign-in."""
    from app.services.social import tools
    from app.services.social.accounts import CredentialStore
    from app.services.social.adapters import base
    from app.services.social.adapters.youtube import YouTubeAdapter

    _accounts("brand", payload={"access_token": "old", "refresh_token": "test", "expires_at": 1})
    with closing(get_connection()) as db:
        client = CredentialStore(db).put({"client_id": "test", "client_secret": "test"})
        before = [tuple(row) for row in db.execute("SELECT * FROM social_credentials ORDER BY 1")]
    http = _Http(answer)
    monkeypatch.setattr(base, "UrllibHttpClient", lambda: http)
    monkeypatch.setattr(tools, "_adapters", lambda db: {"youtube": YouTubeAdapter(None, CredentialStore(db), client_id_ref=client)})
    found = checks.check_social_logins(_ctx())
    assert http.timeouts and max(http.timeouts) <= 15
    assert [item.status for item in found] == [expected]
    with closing(get_connection()) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM social_credentials ORDER BY 1")] == before


def test_the_social_check_keeps_its_time_limit():
    http = checks._LimitedHttp(_Http((200, {})), 0)
    with pytest.raises(TimeoutError):
        http.request("GET", "https://example.test")
    assert http.trouble


def test_a_login_that_renews_itself_never_ends(monkeypatch):
    from app.services.social import tools

    now = time.time()
    monkeypatch.setattr(tools, "_adapters", lambda db: {"youtube": _Adapter({name: {"state": "ok"} for name in ("renews", "ends", "far")})})
    _accounts("renews", payload={"refresh_token": "test", "expires_at": now + 60})
    _accounts("ends", payload={"access_token": "test", "expires_at": now + 2 * DAY})
    _accounts("far", payload={"access_token": "test", "expires_at": now + 40 * DAY})
    found = _by_target(checks.check_social_logins(_ctx()))
    assert {key.split(":")[0]: item.status for key, item in found.items()} == {"renews": "ok", "ends": "warning", "far": "ok"}


def test_a_changed_account_is_looked_at_before_the_day_is_over():
    now = time.time()
    assert not checks._social_changed(_ctx(), now)
    _accounts("brand", status="needs_reconnect")
    assert checks._social_changed(_ctx(), now - 60) and not checks._social_changed(_ctx(), time.time() + 60)


def _assistant(name: str, *, ends: float, used: float, created: float = 25, revoked: bool = False) -> None:
    now, key = time.time(), f"{name}-{created}"
    _insert("mcp_oauth_clients", client_id=key, client_name=name, redirect_uris_json="[]", grant_types_json="[]",
            response_types_json="[]", token_endpoint_auth_method="none")
    _insert("mcp_oauth_grants", grant_id=f"g-{key}", actor_id=f"a-{key}", client_id=key, admin_user_id=1, approved_scopes_json="[]")
    _insert("mcp_oauth_refresh_families", family_id=f"f-{key}", grant_id=f"g-{key}", client_id=key, resource="r",
            created_at_epoch=now - created * DAY, expires_at_epoch=now + ends * DAY, revoked_at_epoch=now if revoked else None)
    _insert("mcp_oauth_refresh_tokens", token_hash=f"h-{key}", family_id=f"f-{key}", scopes_json="[]", created_at_epoch=now - used * DAY)


def test_assistant_sign_ins_that_end_soon():
    _assistant("Soon", ends=2, used=0.1)
    _assistant("Fresh", ends=20, used=0.1)
    _assistant("Unused", ends=2, used=20)
    _assistant("Ended", ends=-0.5, used=0.6)
    _assistant("Removed", ends=2, used=0.1, revoked=True)
    _assistant("Again", ends=1, used=1, created=29)
    _assistant("Again", ends=29, used=0.1, created=1)         # signed in again: the old one no longer counts
    found = {item.name: item for item in checks.check_assistant_logins(_ctx())}
    assert {key: item.status for key, item in found.items()} == {
        "Sign-in of Soon": "warning", "Sign-in of Fresh": "ok", "Sign-in of Ended": "warning", "Sign-in of Again": "ok"}
    for item in found.values():
        _readable(item)


def test_assistant_sign_ins_with_other_columns():
    """Another release may add an end after which an unused sign-in stops, or drop the fixed one."""
    _assistant("Claude", ends=300, used=0.1)
    assert checks.check_assistant_logins(_ctx())[0].status == "ok"
    _sql("ALTER TABLE mcp_oauth_refresh_families ADD COLUMN idle_expires_at_epoch REAL")
    assert checks.check_assistant_logins(_ctx())[0].status == "ok"
    _sql("UPDATE mcp_oauth_refresh_families SET idle_expires_at_epoch=?", time.time() + DAY)
    assert checks.check_assistant_logins(_ctx())[0].status == "warning"
    _sql("DROP INDEX idx_mcp_oauth_refresh_family_grant")
    _sql("ALTER TABLE mcp_oauth_refresh_families DROP COLUMN expires_at_epoch")
    _sql("ALTER TABLE mcp_oauth_refresh_families DROP COLUMN idle_expires_at_epoch")
    assert checks.check_assistant_logins(_ctx())[0].status == "ok"


def test_messages_that_do_not_arrive():
    assert checks.check_messages(_ctx()) == []
    _insert("tenant_projects", project_id="demo", tenant_id=TENANT, name="Demo")
    _insert("interaction_connections", id="c1", tenant_id=TENANT, project_id="demo", channel_type="telegram")

    def delivery(index: int, status: str, event_class: str = "run_failed", ago: float = 60) -> None:
        _insert("notification_deliveries", id=f"n{index}", tenant_id=TENANT, project_id="demo", notification_key=str(index),
                event_class=event_class, status=status, created_at=_text(time.time() - ago))

    delivery(1, "sent")
    delivery(2, "failed")
    delivery(3, "failed", ago=2 * DAY)
    for index in range(10, 15):
        delivery(index, "failed", event_class="health_problem")          # its own messages do not count
    assert {item.status for item in checks.check_messages(_ctx())} == {"ok"}
    delivery(4, "failed")
    delivery(5, "suppressed")
    found = _by_target(checks.check_messages(_ctx()))
    assert found["undelivered"].status == "warning" and "3 of 4 messages" in found["undelivered"].summary
    _sql("UPDATE interaction_connections SET last_error='Unauthorized'")
    found = _by_target(checks.check_messages(_ctx()))
    assert found["c1"].status == "bad"
    for item in found.values():
        _readable(item)


def test_backup_is_watched_only_once_it_is_set_up(monkeypatch):
    from app.services import backup_service

    assert checks.check_backup(_ctx()) == []            # backups made outside the application are not visible here
    state: dict[str, Any] = {}
    monkeypatch.setattr(backup_service, "get_backup_settings", lambda: {"remote_enabled": True})
    monkeypatch.setattr(backup_service, "get_backup_status", lambda: {"last_remote_sync": state or None})

    def at(hours: float) -> str:
        return datetime.fromtimestamp(time.time() - hours * 3600, tz=timezone.utc).isoformat()

    for value, expected in (({}, "warning"), ({"ok": True, "completed_at": at(3)}, "ok"), ({"ok": True, "completed_at": at(72)}, "warning"),
                            ({"ok": False, "completed_at": at(1)}, "bad")):
        state.clear()
        state.update(value)
        found = checks.check_backup(_ctx())
        assert [item.status for item in found] == [expected]
        _readable(found[0])


# ---- listed, never a message


def test_held_lines_and_waiting_decisions_are_listed():
    now = time.time()
    _line("held", held_at=now - 60, hold_reason="New pictures first")
    _line("gate", {"stages": [{"id": "ok", "kind": "gate:review"}, {"id": "work", "kind": "async_operation"}]})
    for run_id, stage, status in (("r1", "ok", "waiting"), ("r2", "work", "waiting"), ("r3", "ok", "done")):
        _insert("line_runs", tenant_id=TENANT, id=run_id, line_id="gate", project_id="demo", status=status, current_stage=stage,
                created_at=now, updated_at=now)
    held, waiting = checks.list_held_lines(_ctx()), checks.list_waiting_for_person(_ctx())
    assert [(item.target, item.status) for item in held] == [("held", "info")] and "New pictures first" in held[0].summary
    assert [(item.target, item.status) for item in waiting] == [("r1", "info")]
    for item in (*held, *waiting):
        _readable(item)
    assert {check.id for check in hw.registered_checks() if not check.alerts} == {"held_lines", "waiting_for_you"}


# ---- all together


def test_a_fresh_installation_is_silent_fast_and_offline(monkeypatch):
    import socket

    def no_network(*_: Any, **__: Any) -> None:
        raise AssertionError("a health check used the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=50 * 10**9, total=100 * 10**9, used=0))
    monkeypatch.setattr(checks, "check_job_worker", lambda _: [])
    monkeypatch.setattr(hw, "registered_checks", lambda: tuple(
        check for check in hw._registry.values() if check.id not in {"job_worker", "loops"}))     # nothing runs in a test
    monkeypatch.setattr(hw, "_message_project", lambda *_: "demo")
    sent: list[Any] = []
    now, began = time.time(), time.monotonic()
    for index in range(3):
        hw.run_health_pass(now=now + index * 60, send=lambda **message: sent.append(message) or True)
    assert time.monotonic() - began < 10
    state = hw.health_status(TENANT, now=now + 120)
    assert sent == [] and state["ok"], state
    assert not [item for item in state["checks"] if item["status"] == "unknown"], state["checks"]


def test_every_check_and_limit_can_be_shown():
    keys: list[str] = []
    for check in hw.registered_checks():
        assert check.title and check.scope in {"tenant", "platform"}
        for item in check.thresholds:
            assert item.minimum <= item.default <= item.maximum and item.label and item.unit
            keys.append(item.key)
    assert len(keys) == len(set(keys))
    assert set(hw.load_settings()["thresholds"]) == set(keys)
