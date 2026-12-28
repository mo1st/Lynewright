"""Approval-bound line promotion and superseded-review hygiene."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.services.line_ops_tools import LINE_OPS_APPROVAL_TOOL_NAMES, LINE_OPS_TOOL_NAMES, register_line_ops_tools
from app.services.line_promotion import (
    EVENT_PROMOTION_APPLIED, EVENT_PROMOTION_ROLLED_BACK, EVENT_REVIEW_CLOSED, SUPERSEDED_REASON,
    LinePromotionService, name_prefix, publication_stages,
)
from app.services.mcp_human_approval import bind_human_approval
from app.services.operator_automation import OperatorAutomationService
from app.services.platform_services import PlatformConflictError, PlatformOperationError
from app.tests.test_assistant_mcp_tools import PROJECT, TENANT, _actor, _runtime

DASH = " — "
DIGEST = "sha256:" + "ab" * 32
CLIENT = "mcp_client:owner"
CAPS = {"automation:read", "automation:approve", "reviews:read", "reviews:decide", "lines:read"}


def _definition(*, publish: bool) -> dict:
    stages = [{"id": "approve_result", "kind": "gate:review", "items_template": [{"id": "video", "title": "Video", "text": DIGEST}]}]
    if publish:
        stages.append({"id": "publish_direct", "kind": "notify", "message_template": "published"})
    return {"review_by": "dashboard_or_assistant", "stages": stages}


@pytest.fixture
def env(monkeypatch):
    runtime, store, engine = _runtime(monkeypatch)
    register_line_ops_tools(runtime)
    actor = replace(_actor(), granted_capabilities=_actor().granted_capabilities | CAPS)
    for line_id, name, publish in (
        ("daily-1", "Daily" + DASH + "first revision", True),
        ("daily-2", "Daily" + DASH + "second revision", True),
        ("weekly-1", "Weekly" + DASH + "final encoder", True),
        ("weekly-2", "Weekly" + DASH + "newer cut", False),
        ("monthly-1", "Monthly" + DASH + "style pass", False),
    ):
        engine.db.put_line(line_id, name=name, project_id=PROJECT, definition=_definition(publish=publish),
                           enabled=True, actor_id="admin", operation_directory=set())
    automations = OperatorAutomationService(store, tenant_id=TENANT, metric_resolvers={})
    automation = automations.create(
        name="Daily 06:00", trigger_type="schedule",
        trigger_config={"kind": "daily", "time": "06:00", "timezone": "America/New_York"},
        action={"line_id": "daily-1", "payload": {"item_id": "daily-{{due_date}}", "avoid_topics": ["a", "b"]}},
        project_id=PROJECT, cooldown_seconds=36000,
    )
    service = LinePromotionService(store, tenant_id=TENANT)
    yield SimpleNamespace(runtime=runtime, store=store, engine=engine, actor=actor, automation=automation,
                          automations=automations, service=service)
    store._connection_factory().close()


def _approval(subject: dict, *, decision: str = "approve", approved_by: str = "telegram:owner") -> dict:
    return {"status": "approved" if decision == "approve" else "rejected", "decision": decision,
            "approved_by": approved_by, "action_id": "act_test",
            "approval_subject": subject, "approval_project_id": PROJECT}


def _row(store, automation_id: str) -> dict:
    with store.connection() as db:
        return dict(db.execute("SELECT * FROM operator_automations WHERE id=?", (automation_id,)).fetchone())


def _events(store, event_type: str) -> list[dict]:
    with store.connection() as db:
        rows = db.execute("SELECT id,payload_json FROM platform_events WHERE event_type=? ORDER BY rowid",
                          (event_type,)).fetchall()
    return [{"id": row["id"], **json.loads(row["payload_json"])} for row in rows]


def _prepare(env, target="daily-2", mode="promote") -> dict:
    return env.runtime.invoke("automation.prepare_promotion", env.actor, {
        "project_id": PROJECT, "automation_id": env.automation["id"], "target_line_id": target, "mode": mode})


def _promote(env, plan, *, tool="automation.promote", approval=None):
    subject = {"project_id": PROJECT, "automation_id": env.automation["id"], "plan_hash": plan["plan_hash"]}
    args = {"project_id": PROJECT, "automation_id": env.automation["id"], "plan_hash": plan["plan_hash"]}
    if tool == "automation.promote":
        args["target_line_id"] = plan["change"]["new"]
    with bind_human_approval(approval if approval is not None else _approval(subject)):
        return env.runtime.invoke(tool, env.actor, args)


# 1. Prepare -> apply with a matching hash; event with old and new; nothing else changed.
def test_prepare_then_apply_changes_only_line_id_and_records_event(env):
    plan = _prepare(env)
    assert plan["current_target"]["line_id"] == "daily-1" and plan["candidate"]["line_id"] == "daily-2"
    assert plan["candidate"]["image_digests"] == [DIGEST]
    assert plan["candidate"]["publication_stages"] == ["publish_direct"]
    codes = {item["code"] for item in plan["warnings"]}
    assert {"candidate_never_completed", "image_allowlist_unverified", "candidate_publishes"} <= codes
    before = _row(env.store, env.automation["id"])
    result = _promote(env, plan)
    assert result["status"] == "applied" and result["run_started"] is False
    after = _row(env.store, env.automation["id"])
    assert json.loads(after["action_json"]) == {**json.loads(before["action_json"]), "line_id": "daily-2"}
    for key in before:
        if key not in {"action_json", "updated_at"}:
            assert after[key] == before[key], key
    # payload stays byte-identical
    old_payload = json.dumps(json.loads(before["action_json"])["payload"], sort_keys=True)
    assert json.dumps(json.loads(after["action_json"])["payload"], sort_keys=True) == old_payload
    events = _events(env.store, EVENT_PROMOTION_APPLIED)
    assert len(events) == 1 and events[0]["old_line_id"] == "daily-1" and events[0]["new_line_id"] == "daily-2"
    assert events[0]["plan_hash"] == plan["plan_hash"] and events[0]["approved_by"] == "telegram:owner"
    assert result["event_id"] == events[0]["id"]


# 2. Candidate updated_at changed after prepare -> refused.
def test_apply_refuses_when_candidate_changed(env):
    plan = _prepare(env)
    with env.store.connection() as db, db:
        db.execute("UPDATE production_lines SET updated_at=updated_at+1 WHERE id='daily-2'")
    with pytest.raises(PlatformConflictError, match="changed"):
        _promote(env, plan)
    assert json.loads(_row(env.store, env.automation["id"])["action_json"])["line_id"] == "daily-1"
    assert _events(env.store, EVENT_PROMOTION_APPLIED) == []


def test_apply_refuses_when_automation_changed(env):
    plan = _prepare(env)
    env.automations.update(env.automation["id"], {"cooldown_seconds": 10})
    with pytest.raises(PlatformConflictError, match="changed"):
        _promote(env, plan)
    assert json.loads(_row(env.store, env.automation["id"])["action_json"])["line_id"] == "daily-1"


# 3. Without approval / declined / wrong subject -> no change.
@pytest.mark.parametrize("approval", [
    {}, {"decision": "reject", "approval_subject": None},
    {"decision": "approve", "approved_by": "x", "approval_subject": {"plan_hash": "0" * 64}, "approval_project_id": PROJECT},
])
def test_apply_without_matching_approval_changes_nothing(env, approval):
    plan = _prepare(env)
    before = _row(env.store, env.automation["id"])
    args = {"project_id": PROJECT, "automation_id": env.automation["id"], "plan_hash": plan["plan_hash"],
            "target_line_id": "daily-2"}
    with pytest.raises((PlatformOperationError, PlatformConflictError)):
        if approval:
            with bind_human_approval(approval):
                env.runtime.invoke("automation.promote", env.actor, args)
        else:
            env.runtime.invoke("automation.promote", env.actor, args)
    assert _row(env.store, env.automation["id"]) == before
    assert _events(env.store, EVENT_PROMOTION_APPLIED) == []


def test_promote_approval_cannot_be_reused_for_another_target(env):
    plan = _prepare(env)
    other = _prepare(env, target="monthly-1")
    subject = {"project_id": PROJECT, "automation_id": env.automation["id"], "plan_hash": plan["plan_hash"]}
    with bind_human_approval(_approval(subject)), pytest.raises(PlatformConflictError):
        env.runtime.invoke("automation.promote", env.actor, {
            "project_id": PROJECT, "automation_id": env.automation["id"], "plan_hash": other["plan_hash"],
            "target_line_id": "monthly-1"})
    assert json.loads(_row(env.store, env.automation["id"])["action_json"])["line_id"] == "daily-1"


# 4. Rollback restores the exact previous id.
def test_rollback_restores_exact_previous_line(env):
    _promote(env, _prepare(env))
    plan = _prepare(env, target=None, mode="rollback")
    assert plan["change"] == {"field": "action.line_id", "old": "daily-2", "new": "daily-1"}
    result = _promote(env, plan, tool="automation.rollback_promotion")
    assert result["status"] == "rolled_back"
    assert json.loads(_row(env.store, env.automation["id"])["action_json"])["line_id"] == "daily-1"
    rolled = _events(env.store, EVENT_PROMOTION_ROLLED_BACK)
    assert len(rolled) == 1 and rolled[0]["old_line_id"] == "daily-2" and rolled[0]["new_line_id"] == "daily-1"
    assert rolled[0]["rollback_of_event_id"] == _events(env.store, EVENT_PROMOTION_APPLIED)[0]["id"]
    with pytest.raises(PlatformConflictError, match="nothing to roll back"):
        _prepare(env, target=None, mode="rollback")


def test_rollback_without_applied_promotion_is_refused(env):
    with pytest.raises(PlatformConflictError, match="nothing to roll back"):
        _prepare(env, target=None, mode="rollback")


def _superseded_fixture(env):
    """4 waiting gates: target newest, old daily revision, old Weekly publication gate, 80 h Monthly."""
    _promote(env, _prepare(env))  # automation target is now daily-2
    now = time.time()
    runs = {}
    for key, line_id, age_hours in (
        ("monthly", "monthly-1", 80), ("weekly", "weekly-1", 30), ("daily_old", "daily-1", 20),
        ("weekly_newer", "weekly-2", 10), ("daily_new", "daily-2", 1),
    ):
        run = env.engine.start(line_id, variables={}, project_id=PROJECT)
        assert run["status"] == "waiting"
        with env.store.connection() as db, db:
            db.execute("UPDATE line_runs SET created_at=?,updated_at=? WHERE id=?",
                       (now - age_hours * 3600, now - age_hours * 3600, run["id"]))
        runs[key] = run["id"]
    with env.store.connection() as db, db:  # the newer Weekly run completed; it is not a waiting gate
        db.execute("UPDATE line_runs SET status='done' WHERE id=?", (runs["weekly_newer"],))
    return runs


# 5. Superseded list: expected 3 flagged with the right publication flag.
def test_superseded_list_flags_expected_gates(env):
    runs = _superseded_fixture(env)
    report = env.runtime.invoke("reviews.list_superseded", env.actor, {"project_id": PROJECT})
    flagged = {item["run_id"]: item for item in report["superseded"]}
    assert set(flagged) == {runs["daily_old"], runs["weekly"], runs["monthly"]}
    assert flagged[runs["daily_old"]]["publication_capable"] is True
    assert flagged[runs["weekly"]]["publication_capable"] is True
    assert flagged[runs["monthly"]]["publication_capable"] is False
    assert flagged[runs["monthly"]]["reasons"] == ["older_than_72h"]
    assert "newer_run_same_purpose" in flagged[runs["daily_old"]]["reasons"]
    assert [item["run_id"] for item in report["not_superseded"]] == [runs["daily_new"]]
    assert report["automation_targets"] == ["daily-2"]
    # Advisory: enabled same-prefix line that is not the target
    assert [item["line_id"] for item in report["old_line_candidates"]] == ["daily-1"]
    # read-only: nothing decided
    assert all(env.engine.get_run(run_id)["status"] in {"waiting", "done"} for run_id in runs.values())


# 6. Close refuses ids outside the list; success rejects every gate; no publish stage ran.
def test_close_refuses_ids_outside_the_current_list(env):
    runs = _superseded_fixture(env)
    ids = [runs["daily_new"], runs["monthly"]]
    subject = {"project_id": PROJECT, "review_ids": sorted(ids), "selection_hash": "0" * 64}
    with bind_human_approval(_approval(subject)), pytest.raises(PlatformConflictError, match="not in the current superseded list"):
        env.runtime.invoke("reviews.close_superseded", env.actor, {"project_id": PROJECT, "review_ids": ids})
    assert all(env.engine.get_run(run_id)["status"] == "waiting" for run_id in ids)


def test_close_rejects_every_gate_and_never_publishes(env, monkeypatch):
    runs = _superseded_fixture(env)
    ids = [runs["daily_old"], runs["weekly"], runs["monthly"]]
    social_calls = []
    from app.services.line_engine import ProductionLineEngine
    original_start = ProductionLineEngine.start
    monkeypatch.setattr(ProductionLineEngine, "start",
                        lambda self, *a, **k: social_calls.append(("start", a)) or original_start(self, *a, **k))
    subject, _ = env.service.close_subject(PROJECT, ids)
    with bind_human_approval(_approval(subject, approved_by=CLIENT)):
        result = env.runtime.invoke("reviews.close_superseded", env.actor, {"project_id": PROJECT, "review_ids": ids})
    assert result["status"] == "closed" and result["approved_anything"] is False, result
    assert {item["run_id"] for item in result["closed"]} == set(ids)
    for run_id in ids:
        run = env.engine.get_run(run_id)
        assert run["status"] == "rejected"
        assert not any(stage["stage_id"] == "publish_direct" and stage["status"] in {"running", "done"} for stage in run["stages"])
        assert any(SUPERSEDED_REASON in json.dumps(event["detail"]) for event in run["timeline"])
    assert env.engine.get_run(runs["daily_new"])["status"] == "waiting"
    events = _events(env.store, EVENT_REVIEW_CLOSED)
    assert {event["run_id"] for event in events} == set(ids)
    assert all(event["decision"] == "reject" and event["reason"] == SUPERSEDED_REASON for event in events)
    assert social_calls == []  # no run was started
    with env.store.connection() as db:
        types = {row[0] for row in db.execute("SELECT DISTINCT event_type FROM platform_events")}
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not any(t.startswith(("social.", "publish")) for t in types)
    assert not any(t.startswith("social_") for t in tables)  # the social ledger was never touched


def test_close_with_approval_for_another_selection_decides_nothing(env):
    runs = _superseded_fixture(env)
    approved, _ = env.service.close_subject(PROJECT, [runs["monthly"]])
    with bind_human_approval(_approval(approved, approved_by=CLIENT)), pytest.raises(PlatformConflictError):
        env.runtime.invoke("reviews.close_superseded", env.actor,
                           {"project_id": PROJECT, "review_ids": [runs["monthly"], runs["weekly"]]})
    assert env.engine.get_run(runs["monthly"])["status"] == "waiting"


def test_close_refuses_all_when_one_gate_is_dashboard_only(env):
    runs = _superseded_fixture(env)
    line = env.engine.db.get_line("monthly-1")
    env.engine.db.put_line("monthly-1", name=line["name"], project_id=PROJECT,
                           definition={**line["definition"], "review_by": "dashboard"},
                           enabled=True, actor_id="admin", operation_directory=set())
    ids = [runs["weekly"], runs["monthly"]]
    subject, _ = env.service.close_subject(PROJECT, ids)
    with bind_human_approval(_approval(subject, approved_by=CLIENT)), pytest.raises(PlatformOperationError, match="dashboard"):
        env.runtime.invoke("reviews.close_superseded", env.actor, {"project_id": PROJECT, "review_ids": ids})
    assert all(env.engine.get_run(run_id)["status"] == "waiting" for run_id in ids)


def test_close_refuses_all_when_approval_channel_does_not_match_gate_policy(env):
    runs = _superseded_fixture(env)
    ids = [runs["weekly"], runs["monthly"]]
    subject, _ = env.service.close_subject(PROJECT, ids)
    # dashboard_or_assistant gates refuse a Telegram-sourced decision (same rule as reviews.decide)
    with bind_human_approval(_approval(subject, approved_by="telegram:owner")), pytest.raises(PlatformConflictError, match="review channel"):
        env.runtime.invoke("reviews.close_superseded", env.actor, {"project_id": PROJECT, "review_ids": ids})
    assert all(env.engine.get_run(run_id)["status"] == "waiting" for run_id in ids)
    assert _events(env.store, EVENT_REVIEW_CLOSED) == []


# 7. Permission tests.
@pytest.mark.parametrize("tool,args", [
    ("automation.prepare_promotion", {"automation_id": "oam_" + "0" * 24}),
    ("automation.promote", {"automation_id": "oam_" + "0" * 24, "target_line_id": "x", "plan_hash": "0" * 64}),
    ("automation.rollback_promotion", {"automation_id": "oam_" + "0" * 24, "plan_hash": "0" * 64}),
    ("reviews.close_superseded", {"review_ids": ["x"]}),
])
def test_caller_without_capability_is_refused(env, tool, args):
    plain = replace(_actor(), granted_capabilities=frozenset({"lines:read", "runs:read"}))
    with pytest.raises(PlatformOperationError, match="not authorized"):
        env.runtime.invoke(tool, plain, {"project_id": PROJECT, **args})


def test_reviews_list_superseded_needs_reviews_read(env):
    plain = replace(_actor(), granted_capabilities=frozenset({"lines:read"}))
    with pytest.raises(PlatformOperationError, match="not authorized"):
        env.runtime.invoke("reviews.list_superseded", plain, {"project_id": PROJECT})


def test_other_project_automation_is_not_found(env):
    with pytest.raises(Exception):
        env.runtime.invoke("automation.prepare_promotion", env.actor, {
            "project_id": "other", "automation_id": env.automation["id"], "target_line_id": "daily-2"})


# MCP wiring: approval prompt, decline, change during approval.
def _registry(env):
    async def invoke(name, args):
        return env.runtime.invoke(name, env.actor, args, policy_context={"approved_action": True})
    return SimpleNamespace(store=env.store, current_actor=lambda: env.actor, consume_actor_call=lambda _: None,
                           get_definition=lambda name: env.runtime.get_definition(name), invoke_current=invoke)


def _context(action="accept", decision="approve", during=None):
    async def elicit(*, message, schema):
        if during is not None:
            during(message)
        return SimpleNamespace(action=action, data=SimpleNamespace(decision=decision, reason=""))
    return SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))), elicit=elicit)


def test_mcp_promote_binds_the_exact_plan(env):
    from app.mcp_server import _invoke_with_human_approval
    plan = _prepare(env)
    seen = []
    args = {"project_id": PROJECT, "automation_id": env.automation["id"], "target_line_id": "daily-2",
            "plan_hash": plan["plan_hash"]}
    result = asyncio.run(_invoke_with_human_approval(_registry(env), "automation.promote", args,
                                                     _context(during=seen.append)))
    assert result["status"] == "applied"
    assert plan["plan_hash"] in seen[0] and "daily-2" in seen[0] and "Only action.line_id changes" in seen[0]


def test_mcp_declined_approval_changes_nothing(env, monkeypatch):
    # These answers come at once in the test; here they stand for a person's own Decline.
    monkeypatch.setattr("app.services.mcp_human_approval._auto_decline_seconds", lambda: 0)
    from app.mcp_server import _invoke_with_human_approval
    plan = _prepare(env)
    before = _row(env.store, env.automation["id"])
    args = {"project_id": PROJECT, "automation_id": env.automation["id"], "target_line_id": "daily-2",
            "plan_hash": plan["plan_hash"]}
    result = asyncio.run(_invoke_with_human_approval(_registry(env), "automation.promote", args, _context(action="decline")))
    assert result["status"] == "declined"
    result = asyncio.run(_invoke_with_human_approval(_registry(env), "automation.promote", args, _context(decision="reject")))
    assert result["status"] == "rejected"
    assert _row(env.store, env.automation["id"]) == before


def test_mcp_refuses_stale_hash_before_prompting(env):
    from app.mcp_server import _invoke_with_human_approval
    args = {"project_id": PROJECT, "automation_id": env.automation["id"], "target_line_id": "daily-2",
            "plan_hash": "0" * 64}
    prompted = []
    with pytest.raises(PlatformConflictError):
        asyncio.run(_invoke_with_human_approval(_registry(env), "automation.promote", args, _context(during=prompted.append)))
    assert prompted == []


def test_mcp_change_during_approval_is_refused(env):
    from app.mcp_server import _invoke_with_human_approval
    plan = _prepare(env)
    before = _row(env.store, env.automation["id"])

    def change(_message):
        with env.store.connection() as db, db:
            db.execute("UPDATE production_lines SET updated_at=updated_at+1 WHERE id='daily-2'")
    args = {"project_id": PROJECT, "automation_id": env.automation["id"], "target_line_id": "daily-2",
            "plan_hash": plan["plan_hash"]}
    with pytest.raises(PlatformConflictError):
        asyncio.run(_invoke_with_human_approval(_registry(env), "automation.promote", args, _context(during=change)))
    assert _row(env.store, env.automation["id"]) == before


def test_mcp_close_superseded_only_rejects(env):
    from app.mcp_server import _invoke_with_human_approval
    runs = _superseded_fixture(env)
    seen = []
    result = asyncio.run(_invoke_with_human_approval(
        _registry(env), "reviews.close_superseded", {"project_id": PROJECT, "review_ids": [runs["monthly"]]},
        _context(during=seen.append)))
    assert result["status"] == "closed"
    assert "REJECTING" in seen[0] and SUPERSEDED_REASON in seen[0]
    assert env.engine.get_run(runs["monthly"])["status"] == "rejected"


# Registration and approval gating.
def test_tools_registered_and_gated():
    from app import mcp_server
    from app.services.assistant_tools import register_assistant_tools
    from app.services.core_tools import CoreToolRuntime

    runtime = CoreToolRuntime()
    register_assistant_tools(runtime, include_automation=True)
    definitions = {item.name: item for item in runtime.definitions()}
    assert LINE_OPS_TOOL_NAMES <= definitions.keys()
    assert LINE_OPS_APPROVAL_TOOL_NAMES <= mcp_server._HUMAN_APPROVAL_TOOL_NAMES
    assert LINE_OPS_TOOL_NAMES <= mcp_server._ASSISTANT_TOOL_NAMES
    assert not ({"automation.prepare_promotion", "reviews.list_superseded"} & mcp_server._HUMAN_APPROVAL_TOOL_NAMES)
    assert definitions["automation.prepare_promotion"].read_only and definitions["reviews.list_superseded"].read_only
    assert definitions["automation.promote"].capability == "automation:approve"
    assert definitions["automation.rollback_promotion"].capability == "automation:approve"
    assert definitions["reviews.close_superseded"].capability == "reviews:decide"
    plain = CoreToolRuntime()
    register_assistant_tools(plain)
    assert not (LINE_OPS_TOOL_NAMES & {item.name for item in plain.definitions()})


def test_pure_helpers():
    assert name_prefix("Main line" + DASH + "table alignment") == "Main line"
    assert name_prefix("Main line summary" + DASH + "style") == "Main line summary"
    definition = {"stages": [{"id": "publish_direct", "kind": "x"}, {"id": "approve_result", "kind": "gate:review"},
                             {"id": "package", "kind": "x"}]}
    assert publication_stages(definition, after_stage="approve_result") == []
    assert publication_stages(definition) == ["publish_direct"]


# Shared lines (empty project_id) follow the lines.get rule; other projects stay refused.
def test_shared_line_is_a_valid_candidate_and_other_project_is_not(env):
    env.engine.db.put_line("shared-1", name="Daily" + DASH + "shared", project_id="", definition=_definition(publish=False),
                           enabled=True, actor_id="admin", operation_directory=set())
    env.engine.db.put_line("other-1", name="Daily" + DASH + "other", project_id="another-project",
                           definition=_definition(publish=False), enabled=True, actor_id="admin", operation_directory=set())
    plan = _prepare(env, target="shared-1")
    assert plan["candidate"]["line_id"] == "shared-1" and plan["change"]["new"] == "shared-1"
    result = _promote(env, plan)
    assert result["status"] == "applied"
    assert json.loads(_row(env.store, env.automation["id"])["action_json"])["line_id"] == "shared-1"
    with pytest.raises(Exception, match="not found in this project"):
        _prepare(env, target="other-1")


# A run that finished all its stages with status done_with_errors (a for_each skipped a bad item and the run
# still reached publication) counts as completed, both for promotion and for superseded-review hygiene.
def _finished_run(env, line_id: str, status: str, *, age_hours: float = 0.0) -> str:
    run = env.engine.start(line_id, variables={}, project_id=PROJECT)
    stamp = time.time() - age_hours * 3600
    with env.store.connection() as db, db:
        db.execute("UPDATE line_runs SET status=?,current_stage='',created_at=?,updated_at=? WHERE id=?",
                   (status, stamp, stamp, run["id"]))
    return run["id"]


@pytest.mark.parametrize("status", ["done", "done_with_errors"])
def test_candidate_with_finished_run_has_no_never_completed_warning(env, status):
    _finished_run(env, "daily-2", status)
    plan = _prepare(env)
    assert plan["candidate"]["has_completed_run"] is True
    assert "candidate_never_completed" not in {item["code"] for item in plan["warnings"]}
    assert _promote(env, plan)["status"] == "applied"


@pytest.mark.parametrize("status", ["failed", "cancelled", "rejected", "waiting"])
def test_candidate_without_finished_run_keeps_never_completed_warning(env, status):
    _finished_run(env, "daily-2", status)
    plan = _prepare(env)
    assert plan["candidate"]["has_completed_run"] is False
    assert "candidate_never_completed" in {item["code"] for item in plan["warnings"]}


def test_newer_done_with_errors_run_supersedes_and_can_be_closed(env):
    runs = _superseded_fixture(env)
    with env.store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='done_with_errors' WHERE id=?", (runs["weekly_newer"],))
    report = env.service.list_superseded(PROJECT)
    flagged = {item["run_id"]: item for item in report["superseded"]}
    assert set(flagged) == {runs["daily_old"], runs["weekly"], runs["monthly"]}
    assert flagged[runs["weekly"]]["reasons"] == ["newer_run_same_purpose"]
    assert flagged[runs["weekly"]]["newer_run_ids"] == [runs["weekly_newer"]]
    subject, _ = env.service.close_subject(PROJECT, [runs["weekly"]])
    with bind_human_approval(_approval(subject, approved_by=CLIENT)):
        result = env.runtime.invoke("reviews.close_superseded", env.actor,
                                    {"project_id": PROJECT, "review_ids": [runs["weekly"]]})
    assert result["status"] == "closed" and result["approved_anything"] is False, result
    assert env.engine.get_run(runs["weekly"])["status"] == "rejected"
    assert env.engine.get_run(runs["weekly_newer"])["status"] == "done_with_errors"


def test_newer_failed_run_does_not_supersede(env):
    runs = _superseded_fixture(env)
    with env.store.connection() as db, db:
        db.execute("UPDATE line_runs SET status='failed' WHERE id=?", (runs["weekly_newer"],))
    flagged = {item["run_id"] for item in env.service.list_superseded(PROJECT)["superseded"]}
    assert runs["weekly"] not in flagged
    with pytest.raises(PlatformConflictError, match="not in the current superseded list"):
        env.service.close_subject(PROJECT, [runs["weekly"]])
