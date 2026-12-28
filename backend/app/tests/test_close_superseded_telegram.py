"""reviews.close_superseded with the owner's Telegram approval on Telegram-reviewed lines."""
from __future__ import annotations

import pytest

from app.services import line_promotion
from app.services.line_engine import ProductionLineEngine
from app.services.line_promotion import EVENT_REVIEW_CLOSED, SUPERSEDED_REASON
from app.services.mcp_human_approval import bind_human_approval
from app.services.platform_services import PlatformConflictError, PlatformOperationError
from app.tests.test_line_promotion import (  # noqa: F401  (env is a fixture)
    CLIENT, PROJECT, _approval, _events, _superseded_fixture, env,
)

TELEGRAM = "telegram:owner"


def _set_policy(env, line_id: str, review_by: str) -> None:
    line = env.engine.db.get_line(line_id)
    env.engine.db.put_line(line_id, name=line["name"], project_id=PROJECT,
                           definition={**line["definition"], "review_by": review_by},
                           enabled=True, actor_id="admin", operation_directory=set())


@pytest.fixture
def tg(env, monkeypatch):
    """The three superseded gates sit on review_by: telegram lines."""
    runs = _superseded_fixture(env)
    for line_id in ("daily-1", "weekly-1", "monthly-1"):
        _set_policy(env, line_id, "telegram")
    retired: list[tuple[str, str]] = []
    monkeypatch.setattr(line_promotion, "_supersede_telegram_prompt",
                        lambda tenant_id, project_id, run_id, stage_id: retired.append((run_id, stage_id)))
    decided: list[dict] = []
    original = ProductionLineEngine.continue_run

    def spy(self, run_id, **kwargs):
        decided.append({"run_id": run_id, **kwargs})
        return original(self, run_id, **kwargs)

    monkeypatch.setattr(ProductionLineEngine, "continue_run", spy)
    env.runs, env.retired, env.decided = runs, retired, decided
    env.ids = [runs["daily_old"], runs["weekly"], runs["monthly"]]
    return env


def _close(env, ids, *, approved_by=TELEGRAM):
    subject, _ = env.service.close_subject(PROJECT, ids)
    with bind_human_approval(_approval(subject, approved_by=approved_by)):
        return env.runtime.invoke("reviews.close_superseded", env.actor, {"project_id": PROJECT, "review_ids": ids})


def _statuses(env, ids):
    return [env.engine.get_run(run_id)["status"] for run_id in ids]


def test_telegram_approved_close_rejects_each_telegram_gate_with_the_reason(tg):
    result = _close(tg, tg.ids)
    assert result["status"] == "closed" and result["approved_anything"] is False, result
    assert {item["run_id"] for item in result["closed"]} == set(tg.ids)
    for run_id in tg.ids:
        run = tg.engine.get_run(run_id)
        assert run["status"] == "rejected"
        continued = [event for event in run["timeline"] if event["type"] == "stage.continued"]
        assert len(continued) == 1 and continued[0]["actor_id"] == TELEGRAM
        assert continued[0]["detail"]["approved"] is False
        assert continued[0]["detail"]["reason"] == SUPERSEDED_REASON
        assert continued[0]["detail"]["approval_action_id"] == "act_test"
        assert any(event["type"] == "run.rejected" for event in run["timeline"])
        assert not any(stage["stage_id"] == "publish_direct" and stage["status"] in {"running", "done"}
                       for stage in run["stages"])
    # Same engine call the Telegram bot makes for its Reject button.
    assert [call["decision_source"] for call in tg.decided] == ["telegram"] * 3
    assert all(call["value"]["choice"] == {"approved": False} for call in tg.decided)
    events = _events(tg.store, EVENT_REVIEW_CLOSED)
    assert {event["run_id"] for event in events} == set(tg.ids)
    assert all(event["decision"] == "reject" and event["reason"] == SUPERSEDED_REASON
               and event["approved_by"] == TELEGRAM and event["approval_action_id"] == "act_test" for event in events)
    assert sorted(tg.retired) == sorted((run_id, "approve_result") for run_id in tg.ids)
    assert tg.engine.get_run(tg.runs["daily_new"])["status"] == "waiting"


@pytest.mark.parametrize("approved_by", [CLIENT, "assistant:claude", "mcp_client:other"])
def test_client_or_assistant_approved_close_on_telegram_lines_is_still_refused(tg, approved_by):
    with pytest.raises(PlatformOperationError, match="Telegram decision"):
        _close(tg, tg.ids, approved_by=approved_by)
    assert _statuses(tg, tg.ids) == ["waiting"] * 3
    assert tg.decided == [] and _events(tg.store, EVENT_REVIEW_CLOSED) == []


def test_telegram_approved_close_on_dashboard_only_line_is_refused(tg):
    _set_policy(tg, "monthly-1", "dashboard")
    with pytest.raises(PlatformOperationError, match="dashboard"):
        _close(tg, [tg.runs["monthly"]])
    assert _statuses(tg, [tg.runs["monthly"]]) == ["waiting"]
    assert tg.decided == [] and _events(tg.store, EVENT_REVIEW_CLOSED) == []


@pytest.mark.parametrize("policy, error, match", [
    ("dashboard", PlatformOperationError, "dashboard"),
    ("dashboard_or_assistant", PlatformConflictError, "review channel"),
])
def test_mixed_list_is_all_or_nothing(tg, policy, error, match):
    _set_policy(tg, "monthly-1", policy)
    with pytest.raises(error, match=match):
        _close(tg, tg.ids)
    assert _statuses(tg, tg.ids) == ["waiting"] * 3
    assert tg.decided == [] and _events(tg.store, EVENT_REVIEW_CLOSED) == []


def test_gate_that_moved_on_is_refused(tg):
    subject, _ = tg.service.close_subject(PROJECT, tg.ids)
    # The owner taps Reject on one gate in Telegram after approving the close.
    monthly = tg.runs["monthly"]
    tg.engine.continue_run(monthly, value={"choice": {"approved": False}}, decision_source="telegram", actor_id="telegram:tap")
    tg.decided.clear()
    with bind_human_approval(_approval(subject, approved_by=TELEGRAM)), \
            pytest.raises(PlatformConflictError, match="not in the current superseded list"):
        tg.runtime.invoke("reviews.close_superseded", tg.actor, {"project_id": PROJECT, "review_ids": tg.ids})
    assert _statuses(tg, [tg.runs["daily_old"], tg.runs["weekly"]]) == ["waiting"] * 2
    assert tg.decided == [] and _events(tg.store, EVENT_REVIEW_CLOSED) == []


def test_gate_check_refuses_a_different_current_stage(tg):
    gate = {"run_id": tg.runs["monthly"], "stage_id": "some_other_stage"}
    with pytest.raises(PlatformConflictError, match="moved on"):
        tg.service._telegram_gate(gate)
    with pytest.raises(PlatformConflictError, match="moved on"):
        tg.service._telegram_reject(gate, {"decision": "approve", "approved_by": TELEGRAM})
    assert _statuses(tg, [tg.runs["monthly"]]) == ["waiting"] and tg.decided == []


def test_non_gate_review_stage_is_refused_before_any_decision(tg, monkeypatch):
    original = ProductionLineEngine._stage
    monkeypatch.setattr(ProductionLineEngine, "_stage", lambda self, run_id, stage_id: (
        {**original(self, run_id, stage_id), "kind": "operation"} if run_id == tg.runs["monthly"]
        else original(self, run_id, stage_id)))
    with pytest.raises(PlatformConflictError, match="not waiting for a review decision"):
        tg.service._telegram_gate({"run_id": tg.runs["monthly"], "stage_id": "approve_result"})
    assert tg.decided == []


def test_telegram_reject_needs_a_telegram_approve(tg):
    gate = {"run_id": tg.runs["monthly"], "stage_id": "approve_result"}
    for approval in ({"decision": "approve", "approved_by": CLIENT},
                     {"decision": "reject", "approved_by": TELEGRAM}, {}):
        with pytest.raises(PlatformOperationError):
            tg.service._telegram_reject(gate, approval)
    assert _statuses(tg, [tg.runs["monthly"]]) == ["waiting"] and tg.decided == []


def test_declined_telegram_approval_never_decides(tg):
    subject, _ = tg.service.close_subject(PROJECT, tg.ids)
    with bind_human_approval(_approval(subject, decision="reject", approved_by=TELEGRAM)), \
            pytest.raises(PlatformOperationError, match="human approval"):
        tg.runtime.invoke("reviews.close_superseded", tg.actor, {"project_id": PROJECT, "review_ids": tg.ids})
    assert _statuses(tg, tg.ids) == ["waiting"] * 3 and tg.decided == []


def test_per_item_review_gate_is_refused_all_or_nothing(tg, monkeypatch):
    # item_review is derived by the engine (for_each-fed gates); force it on one gate.
    # A Reject there would continue the run with zero approved items, so it is refused.
    original = ProductionLineEngine._stage
    monkeypatch.setattr(ProductionLineEngine, "_stage", lambda self, run_id, stage_id: (
        {**original(self, run_id, stage_id), "item_review": True} if run_id == tg.runs["monthly"]
        else original(self, run_id, stage_id)))
    with pytest.raises(PlatformConflictError, match="per-item review gate"):
        _close(tg, tg.ids)
    assert _statuses(tg, tg.ids) == ["waiting"] * 3
    assert tg.decided == [] and _events(tg.store, EVENT_REVIEW_CLOSED) == []


def test_redo_gate_is_rejected_not_redone(tg):
    line = tg.engine.db.get_line("monthly-1")
    stages = [{**stage, "on_reject": "redo"} for stage in line["definition"]["stages"]]
    tg.engine.db.put_line("monthly-1", name=line["name"], project_id=PROJECT,
                          definition={**line["definition"], "stages": stages},
                          enabled=True, actor_id="admin", operation_directory=set())
    assert _close(tg, [tg.runs["monthly"]])["status"] == "closed"
    run = tg.engine.get_run(tg.runs["monthly"])
    assert run["status"] == "rejected"
    assert not any(event["type"].startswith("review.redo") for event in run["timeline"])


def test_recall_after_closing_is_refused_and_changes_nothing(tg):
    subject, _ = tg.service.close_subject(PROJECT, tg.ids)
    args = {"project_id": PROJECT, "review_ids": tg.ids}
    with bind_human_approval(_approval(subject, approved_by=TELEGRAM)):
        assert tg.runtime.invoke("reviews.close_superseded", tg.actor, args)["status"] == "closed"
    events = _events(tg.store, EVENT_REVIEW_CLOSED)
    tg.decided.clear()
    with bind_human_approval(_approval(subject, approved_by=TELEGRAM)), \
            pytest.raises(PlatformConflictError, match="not in the current superseded list"):
        tg.runtime.invoke("reviews.close_superseded", tg.actor, args)
    assert _statuses(tg, tg.ids) == ["rejected"] * 3
    assert tg.decided == [] and _events(tg.store, EVENT_REVIEW_CLOSED) == events
    report = tg.runtime.invoke("reviews.list_superseded", tg.actor, {"project_id": PROJECT})
    assert not {item["run_id"] for item in report["superseded"]} & set(tg.ids)


def test_assistant_reviews_decide_still_refuses_telegram_lines(tg):
    approval = {"status": "approved", "decision": "approve", "approved_by": TELEGRAM, "action_id": "act_x"}
    with bind_human_approval(approval), pytest.raises(PlatformOperationError, match="Telegram decision"):
        tg.runtime.invoke("reviews.decide", tg.actor, {
            "project_id": PROJECT, "run_id": tg.runs["monthly"], "stage_id": "approve_result", "decision": "approve"})
    assert _statuses(tg, [tg.runs["monthly"]]) == ["waiting"]


def test_retire_prompt_helper_is_best_effort(monkeypatch):
    from app.services import choice_channel

    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr(choice_channel, "_db", broken)
    assert line_promotion._supersede_telegram_prompt("t", "p", "r", "s") is None
