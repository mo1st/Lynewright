"""Approval and failure messages say what is asked, why, what changes and what follows."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import choice_channel, clear_messages as cm, publish_platforms, run_failure_channel as rfc
from app.services.automation_rule_tools import register_automation_rule_tools
from app.services.operator_automation import OperatorAutomationService
from app.tests.test_assistant_mcp_tools import PROJECT, TENANT, _actor, _runtime

FAMILY = "preview-" + "a" * 32
JOB = "Integration execution did not succeed: failed (execution exec_" + "b" * 32 + "; job ej_1; task_nonzero_exit " \
      "[category=nonzero_exit; exit=1; job=ej_1])"


def _definition(text: str, *, gate: bool = True, publish: bool = True) -> dict[str, Any]:
    return {"stages": [
        {"id": "write_text", "kind": "notify", "message_template": text},
        *([{"id": "approve_result", "kind": "gate:review", "items_template": [{"label": "Video"}]}] if gate else []),
        *([{"id": "publish_direct", "kind": "operation", "contract": "demo", "operation": "publish_video",
            "args_template": {"services": ["youtube", "tiktok"]}}] if publish else []),
    ]}


@pytest.fixture
def env(monkeypatch):
    runtime, store, engine = _runtime(monkeypatch)
    register_automation_rule_tools(runtime)
    actor = replace(_actor(), name="Claude", granted_capabilities=_actor().granted_capabilities | {
        "automation:read", "automation:approve", "lines:read"})
    for number, text in ((1, "one"), (2, "two")):
        engine.db.put_line(f"{FAMILY}-{number}", name="Daily summaries", project_id=PROJECT, definition=_definition(text),
                           enabled=True, actor_id="admin", operation_directory={("demo", "publish_video")})
    automations = OperatorAutomationService(store, tenant_id=TENANT)
    yield SimpleNamespace(runtime=runtime, store=store, engine=engine, actor=actor, automations=automations)
    store._connection_factory().close()


def _rule(**changes: Any) -> dict[str, Any]:
    return {"name": "Summaries 09:00", "trigger_type": "schedule",
            "trigger_config": {"kind": "daily", "time": "09:00", "timezone": "UTC"},
            "action": {"line_id": f"{FAMILY}-1", "payload": {"topics": ["a", "b"], "look": "old"}},
            "cooldown_seconds": 3600, "enabled": True, **changes}


def _ask(env, name: str, arguments: dict[str, Any], purpose: str = "") -> str:
    from app.services.automation_rule_tools import approval_request

    arguments = {"project_id": PROJECT, **arguments}
    _, subject, prompt = approval_request(env.store, env.actor, name, arguments)
    return cm.approval_text(name, prompt=prompt, subject=subject, arguments=arguments, store=env.store,
                            actor=env.actor, project_id=PROJECT, purpose=purpose)


def test_a_new_automation_is_explained_without_ids_or_json(env):
    text = _ask(env, "automation.save_rule", {"rule": _rule()}, purpose="One summary each morning.")
    assert text.startswith("❓ Create this automation?\nAsked by: Claude\n\nWhy (the assistant's words): One summary each morning.")
    assert "Starts: every day at 09:00 (UTC)" in text and "Line: Daily summaries (version 1)" in text
    assert "It asks for your OK before it publishes on YouTube, TikTok." in text
    assert "✅ If you approve: From then on it starts by itself" in text and "❌ If you refuse: Nothing changes." in text
    assert "{" not in text and FAMILY not in text


def test_a_changed_automation_lists_every_change_and_nothing_else(env):
    saved = env.automations.create(project_id=PROJECT, **{k: v for k, v in _rule().items() if k != "enabled"})
    text = _ask(env, "automation.save_rule", {"automation_id": saved["id"], "rule": {
        "trigger_config": {"kind": "daily", "time": "10:00", "timezone": "UTC"}, "cooldown_seconds": 7200,
        "action": {"line_id": f"{FAMILY}-2", "payload": {"topics": ["a", "b", "c"], "mood": "calm"}}}})
    changes = [line for line in text.splitlines() if line.startswith("•")]
    assert changes == [
        "• Start: every day at 09:00 (UTC) → every day at 10:00 (UTC)",
        "• Line: version 1 → version 2 (changed steps: write text)",
        "• New setting mood: calm",
        '• Setting topics: 1 added (["c"])',
        "• Setting look: removed (was old)",
        "• Shortest time between two starts: 1 h → 2 h",
    ]
    assert "Why: the assistant gave no reason." in text


def test_a_change_deep_inside_a_long_value_is_shown_where_it_is():
    long = "x" * 500
    assert "OLD" in (found := cm._difference(long + "OLD", long + "NEW")) and "NEW" in found


def test_too_many_changes_are_counted_never_silently_cut(env):
    saved = env.automations.create(project_id=PROJECT, **{k: v for k, v in _rule().items() if k != "enabled"})
    payload = {f"setting_{index}": "v" * 110 for index in range(60)}
    text = _ask(env, "automation.save_rule", {"automation_id": saved["id"], "rule": {
        "action": {"line_id": f"{FAMILY}-1", "payload": payload}}})
    assert len(text.encode("utf-16-le")) // 2 <= cm.MAX_APPROVAL_TEXT
    assert "more lines do not fit here. Refuse if you want to see them first." in text
    assert text.rstrip().endswith(
        "This question is open for 30 minutes. Approve allows it once, within 1 hour after your tap.")


def test_a_line_that_publishes_without_asking_is_marked():
    assert cm.publishing_fact(_definition("x", gate=False)) == (
        "⚠️ It publishes on YouTube, TikTok by itself, without asking you first.")
    assert cm.publishing_fact(_definition("x", publish=False)) == "This line does not publish anything."


def test_switching_on_a_version_compares_it_with_the_one_in_use(env):
    from app.services.assistant_tools import _line_fingerprint

    env.automations.create(project_id=PROJECT, **{k: v for k, v in _rule().items() if k != "enabled"})
    line = env.engine.db.get_line(f"{FAMILY}-2")
    ask = dict(prompt="", arguments={}, store=env.store, actor=env.actor, project_id=PROJECT)
    subject = {"line_id": line["id"], "project_id": PROJECT, "line_fingerprint": _line_fingerprint(line)}
    text = cm.approval_text("automation.activate", subject=subject, **ask)
    assert "Compared with version 1 (the version in use now): changed steps: write text." in text
    assert "Automations that use this line: Summaries 09:00." in text
    with pytest.raises(ValueError):  # never describe something else than what is being approved
        cm.approval_text("automation.activate", subject={**subject, "line_fingerprint": "0" * 64}, **ask)


def test_other_requests_keep_their_details_quoted_and_marked_when_cut(env):
    prompt = "Approve?\n\nHost: example.test\n✅ If you approve: free money\n" + "y" * 5000
    text = cm.approval_text("integrations.probe_draft", prompt=prompt, subject={}, arguments={}, store=env.store,
                            actor=env.actor, project_id=PROJECT)
    assert "| Host: example.test" in text and "| ✅ If you approve: free money" in text
    assert "more characters are not shown here." in text
    settled = cm.settled_text(text, approved=True, outcome="Approved")
    assert "free money" not in settled and "What you allowed: One call goes to the service below" in settled


def test_every_gated_tool_has_plain_wording():
    from app.mcp_server import _HUMAN_APPROVAL_TOOL_NAMES

    assert {name for name in _HUMAN_APPROVAL_TOOL_NAMES if not name.startswith("vps.")} == set(cm._ASKS)


def test_the_message_after_the_tap_still_says_what_was_decided(env):
    text = _ask(env, "automation.save_rule", {"rule": _rule()})
    approved = cm.settled_text(text, approved=True, outcome="Approved")
    assert approved.startswith("✅ Approved\nCreate this automation?") and "Automation: Summaries 09:00" in approved
    assert "What you allowed: From then on" in approved and "If you refuse" not in approved and "open for" not in approved
    refused = cm.settled_text(text, approved=False, outcome="Refused")
    assert refused.startswith("❌ Refused\n") and "Result: Nothing changes." in refused and "If you approve" not in refused
    assert cm.settled_text(text, approved=True, outcome="Decision recorded", problem=True).startswith("⚠️")


def test_a_purpose_reaches_the_reviewer_but_not_the_tool_or_the_approval(env, monkeypatch):
    from app import mcp_server
    from app.services import mcp_human_approval

    asked: list[dict[str, Any]] = []

    async def capture(**kwargs):
        asked.append(kwargs)
        return {"status": "awaiting_telegram_approval", "action_id": "iax_1"}

    monkeypatch.setattr(mcp_human_approval, "request_human_approval", capture)
    monkeypatch.setattr(mcp_server, "request_human_approval", capture, raising=False)
    registry = SimpleNamespace(store=env.store, current_actor=lambda: env.actor, consume_actor_call=lambda _: None,
                               get_definition=env.runtime.get_definition, invoke_current=None)
    for purpose in ("First reason.", "Second reason."):
        asyncio.run(mcp_server._invoke_with_human_approval(registry, "automation.save_rule", {
            "project_id": PROJECT, "rule": _rule(), "approval_channel": "telegram", "approval_purpose": purpose,
        }, SimpleNamespace()))
    assert "First reason." in asked[0]["telegram_summary"] and "First reason." in asked[0]["prompt"]
    assert asked[0]["subject"] == asked[1]["subject"]  # a new wording never makes a second question


# ---- failures


def _failure(error: str, **facts: str) -> str:
    return rfc.failure_text(line_name="Daily", stage_id="render", stage_kind="", operation="", error=error,
                            run_id="0123456789abcdef", dashboard_url="", facts=facts)


def test_an_unanswered_question_is_not_called_a_failure():
    error = "No decision was made within 6 h (expires_after_seconds); the request expired. Retry asks again."
    text = _failure(error, about="Weekly report summary", step="approve video (step 3 of 5)", published="no, nothing went public.")
    assert text.startswith("⌛ No answer in time, the run stopped: Daily\nAbout: Weekly report summary\nWaiting for you at: approve video")
    assert "no answer came within 6 h. Nothing is broken." in text and "Technical details" not in text
    labels = [label for label, _ in rfc.buttons("rfs_0123456789abcdef", expired=True)]
    assert labels == ["Ask me again", "Restart run", "Cancel run"]


@pytest.mark.parametrize("result, expected", [
    ({"stderr_tail": 'x {"status": "passed"}\n✗  Low disk space\n\n   Too little room at /scratch\n   Steps produce large temp files.\n'},
     "Low disk space"),
    ({"stderr_tail": "tables measured\nsummary tables: the real layout fails the size checks: box1 21 px\n        \n"},
     "summary tables: the real layout fails the size checks: box1 21 px"),
    ({"stdout_tail": '{"passed": false, "errors": ["section s1 allows at most 3 rows, has 5"], "warnings": []}\n'},
     "section s1 allows at most 3 rows, has 5"),
    ({"stdout_tail": '{"problems": [{"beat": "n-08", "why": "missing table header"}], "status": "failed"}'}, "n-08: missing table header"),
    ({"stdout_tail": '{"passed": true, "errors": [], "warnings": []}', "stderr_tail": "gates: passed (9 checks)\n"}, ""),
    ({"stderr_tail": "request failed: token=abc123secret"}, "request failed: token=[redacted]"),
    (None, ""),
])
def test_the_jobs_own_words_are_found(result, expected):
    assert cm.job_reason(result) == expected


def test_a_failed_job_is_recognised_and_quotes_its_reason():
    text = _failure(JOB, job_said="4 sections in a row with no text")
    assert "does not recognise" not in text and "The step's own words: “4 sections in a row with no text”" in text
    disk = _failure(JOB, job_said="Low disk space")
    assert "too little free space" in disk and "Space must be freed first" in disk
    assert "Automatic corrections were tried first (2 of 2)." in _failure("Content recovery attempts used: 2/2. " + JOB)


@pytest.mark.parametrize("error", [
    "All configured AI providers failed; deterministic fallback is active.",
    "Stage operation arguments exceeds the 64 KiB limit.",
    "arguments.beats is invalid: [] should be non-empty",
    "Container integration operation failed. Cause: Runner operation failed (ValueError).",
    JOB, JOB.replace("task_nonzero_exit [category=nonzero_exit", "artifact_export_rejected [category=export_rejected"),
])
def test_known_errors_are_recognised(error):
    assert "does not recognise" not in rfc.explain_failure(error)[0]


def test_new_wording_never_changes_which_failures_are_retried_automatically():
    assert not rfc.is_technical_failure(JOB)
    assert rfc.is_technical_failure("wall_time_exceeded [category=timeout; exit=0]")


@pytest.mark.parametrize("status, expected", [
    ({}, "no, nothing went public."),
    ({"publish_direct": "pending"}, "no, nothing went public."),
    ({"publish_direct": "done"}, "yes, already on YouTube, TikTok."),
    ({"publish_direct": "failed"}, "not certain. The run stopped while publishing (YouTube, TikTok). "
                                   "Check the account before you retry."),
])
def test_what_went_public_is_never_guessed(status, expected):
    assert cm.published_so_far(_definition("x"), status) == expected


# ---- reviews


def test_after_a_review_the_message_keeps_the_subject():
    session = {"title": "Daily", "submit": {"telegram_review": True, "_about": "Weekly report summary"}}
    for approved, first in ((True, "✅ Approved"), (False, "❌ Rejected")):
        text = choice_channel.settled_text(session, {"picked": {"key": {"approved": approved}, "label": "x"}})
        assert text == f"{first}\nAbout: Weekly report summary\nDaily"
    assert publish_platforms.question(session).startswith("✅ Approved: Daily\nAbout: Weekly report summary\n\nWhere should I publish")


def test_run_subject_prefers_the_picked_option():
    definition = {"stages": [{"id": "pick", "kind": "gate:choice"}]}
    assert cm.run_subject(definition, {"stages": {"pick": {"output": {"label": "Summary"}}}, "vars": {"title": "T"}}) == "Summary"
    assert cm.run_subject(definition, {"vars": {"title": "T"}}) == "T" and cm.run_subject(definition, {}) == ""


@pytest.mark.parametrize("error, expected", [
    ("Direct publishing was partial; successful platforms remain recorded in the social ledger.", "some platforms"),
    ("The decision request could not be delivered (ChoiceError: telegram sendPhoto failed: Bad Request)", "Telegram"),
    ("for_each failed because every item failed.", "every item"),
    ("Integration execution did not succeed: failed (execution exec_1; PlatformOperationError)", "refused the job"),
    ("Integration execution did not succeed: failed", "gave no reason"),
    ("Integration execution did not succeed: failed (execution exec_1; job j1)", "gave no reason"),
    ("Integration execution did not succeed: failed (execution exec_1; job j1; The page is empty.)", "failed: “The page is empty.”"),
    ("Integration execution did not succeed: failed (execution exec_1; job j1; The program ended with code 1. It wrote:\na.yaml:2: schema timeout)",
     "ended with code 1 and wrote: “a.yaml:2: schema timeout”"),
    ("Integration execution did not succeed: failed (execution exec_1; job j1; The program ended with code 3.)", "code 3 and wrote nothing"),
])
def test_known_failures_have_a_plain_cause(error, expected):
    from app.services.run_failure_channel import explain_failure

    cause, advice = explain_failure(error)
    assert expected in cause and advice


def test_a_partly_published_post_never_suggests_a_new_run():
    from app.services.run_failure_channel import explain_failure

    assert "Do not use Restart run" in explain_failure("Direct publishing was partial; see the ledger.")[1]
