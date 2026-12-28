"""Edit a waiting review from Telegram: exact edits, change requests, re-runs, history."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.services import choice_channel, review_edits, run_failure_channel as rfc
from app.services.line_engine import ProductionLineEngine, _resolve, fresh_references, validate_definition
from app.services.platform_services import PlatformStore, PlatformValidationError

PROJECT = "review-edit-project"
OPERATIONS = {("demo", "op"): {"schema": {"type": "object"}}}
FATHA = "َ"


def _op(stage_id: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": stage_id, "kind": "operation", "contract": "demo", "operation": "op",
            "args_template": {**args, "idempotency_key": f"k-{stage_id}"}}


DEFINITION = {
    "review_by": "telegram",
    "stages": [
        _op("research", {"topic": "{{run.vars.topic}}"}),
        _op("draft", {"instructions": "Write the draft.", "facts": "{{stages.research.output.document}}"}),
        _op("format_text", {"text": "{{stages.draft.output.document}}"}),
        _op("format_check", {"text": "{{stages.format_text.output.document}}"}),
        _op("validate", {"intent": "Validate.", "doc": "{{stages.format_check.output.document}}",
                         "draft_file": "{{stages.draft.output.artifacts.0}}",
                         "job": {"execution_reference": "{{run.vars.topic}}-validate"}}),
        {"id": "approve_draft", "kind": "gate:review", "items_template": [
            {"label": "Draft review", "media_id": "{{stages.validate.output.artifacts.0.media_id}}",
             "choices": {"stage": "draft", "options": "alternatives", "value": "text",
                         "target": "nodes.-1.text", "label": "Option {n}", "swap": True}},
            {"label": "Research", "media_id": "{{stages.research.output.artifacts.0.media_id}}", "editable": False},
        ]},
        _op("render", {"intent": "Render.", "doc": "{{stages.format_check.output.document}}"}),
        {"id": "approve_result", "kind": "gate:review", "items_template": [
            {"label": "Result", "media_id": "{{stages.render.output.artifacts.0.media_id}}"},
        ]},
    ],
}


def _marked(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: (v if k == "id" else _marked(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_marked(v) for v in value]
    if isinstance(value, str):
        return "".join(ch + FATHA if "ء" <= ch <= "ي" else ch for ch in value)
    return value


def _fake_operation(stage_id: str, args: dict[str, Any], runs: int) -> dict[str, Any]:
    media = {"artifacts": [{"media_id": f"med-{stage_id}-{runs}"}]}
    if stage_id == "research":
        return {"document": {"facts": ["pencils come in boxes"]}, **media}
    if stage_id == "draft":
        ending = "السطر الأخير" if "REVIEWER CHANGE REQUESTS" not in args["instructions"] else "سطر أقصر"
        document = {"nodes": [{"id": "n-06", "text": "التقرير جاهز للمراجعة"},
                              {"id": "n-07", "text": "اجتماعنا يبدأ موعده"},
                              {"id": "n-08", "text": ending}],
                    "alternatives": [{"kind": "a", "text": "الخيار الأول"},
                                            {"kind": "b", "text": "الخيار الثاني"}]}
        # Like the workspace writer: the document is also stored as a sorted-key JSON file.
        body = json.dumps(document, ensure_ascii=False, sort_keys=True).encode()
        file_id = f"med-draft-{runs}"
        return {"document": document,
                "artifacts": [{"artifact_id": file_id, "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}],
                "items": [{"label": "Generated document", "media_id": file_id}]}
    if stage_id == "format_text":
        return {"document": _marked(args["text"]), **media}
    if stage_id == "format_check":
        return {"document": args["text"], **media}
    return {"ok": True, "seen": args.get("doc"), "draft_file": args.get("draft_file"),
            "intent": args.get("intent"), **media}


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Edited review artifacts are written to managed media; keep them under tmp_path, not /app.
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "managed-media"))
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "lines.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    engine = ProductionLineEngine(store=PlatformStore(connect), tenant_id="ten_review_edits")
    engine.db.put_line("main", name="Main line", project_id=PROJECT, definition=DEFINITION,
                       enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    calls: list[tuple[str, dict[str, Any]]] = []
    sent: list[dict[str, Any]] = []
    superseded: list[str] = []

    def schedule(run_id: str, stage: dict[str, Any], **_kwargs: Any) -> dict[str, str]:
        row = engine._run_row(run_id)
        context = engine.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        args = _resolve(stage["args_template"], context)
        sid = str(stage["id"])
        reruns = int((context.get("review_reruns") or {}).get(sid, 0))
        if reruns:  # mirror _schedule_stage's review re-run handling
            args = review_edits.inject_feedback(args, review_edits.feedback_for(context, sid))
            args = fresh_references(args, f"-rv{reruns}")
        calls.append((sid, args))
        output = _fake_operation(sid, args, sum(1 for name, _ in calls if name == sid))
        engine._stage_update(run_id, sid, status="done", output=output)
        engine._merge_stage_output(run_id, sid, output)
        engine._advance(run_id)
        return {"run_key": "k", "status": "queued"}

    monkeypatch.setattr(engine, "_schedule_stage", schedule)
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_k: True)
    monkeypatch.setattr(choice_channel, "request_choice",
                        lambda **kw: (sent.append(kw) or {"session_id": f"chc_{len(sent):016x}", "status": "sending"}))
    monkeypatch.setattr(choice_channel, "supersede", superseded.append)
    monkeypatch.setattr("app.services.review_media.attach_review_media", lambda items, **_k: items)
    yield engine, calls, sent, superseded
    for connection in opened:
        connection.close()


def _start(engine: ProductionLineEngine) -> dict[str, Any]:
    run = engine.start("main", variables={"topic": "pencils"}, project_id=PROJECT)
    assert run["status"] == "waiting" and run["current_stage"] == "approve_draft"
    return run


def _assert_draft_file_matches(engine: ProductionLineEngine, run_id: str) -> None:
    """After an edit every view of the draft agrees: context, stage row, file, and what validate read."""
    from app.services.platform_services import MediaService

    run = engine.get_run(run_id)
    output = run["context"]["stages"]["draft"]["output"]
    row = next(s for s in run["stages"] if s["stage_id"] == "draft")["output"]
    assert row == output  # the run view shows the edited version
    ref = output["artifacts"][0]
    assert ref["artifact_id"] != "med-draft-1" and output["items"][0]["media_id"] == ref["artifact_id"]
    body = json.dumps(output["document"], ensure_ascii=False, sort_keys=True).encode()
    assert ref["sha256"] == hashlib.sha256(body).hexdigest() and ref["bytes"] == len(body)
    media = MediaService(engine.store, tenant_id=engine.tenant_id).get(ref["artifact_id"])
    assert review_edits._read_managed_text(media).encode() == body
    assert _output(engine, run_id, "validate")["draft_file"] == ref  # downstream read the new file


def _output(engine: ProductionLineEngine, run_id: str, stage_id: str) -> Any:
    return engine.get_run(run_id)["context"]["stages"][stage_id]["output"]


# ------------------------------------------------------------------ parsing

def test_parse_reply_understands_edits_scopes_and_feedback() -> None:
    stages = {"draft", "render"}
    parsed = review_edits.parse_reply("n-07: replace يبدأ موعده with تبدأ جلسته تقريبا", stage_ids=stages)
    assert parsed["part"] == "n-07" and parsed["edit"] == {"old": "يبدأ موعده", "new": "تبدأ جلسته تقريبا", "all": False}
    parsed = review_edits.parse_reply("2: draft: replace all \"a b\" with 'c'", stage_ids=stages)
    assert parsed["item"] == 2 and parsed["stage"] == "draft" and parsed["edit"]["all"] is True
    assert parsed["edit"]["old"] == "a b" and parsed["edit"]["new"] == "c"
    assert review_edits.parse_reply("استبدل يبدأ ب تبدأ")["edit"]["old"] == "يبدأ"
    assert review_edits.parse_reply("x => y")["edit"] == {"old": "x", "new": "y", "all": False}
    parsed = review_edits.parse_reply("render: make the first picture bigger", stage_ids=stages)
    assert parsed["stage"] == "render" and parsed["edit"] is None
    assert parsed["feedback"] == "make the first picture bigger"
    # a label-like prefix that is not a stage stays part of the feedback
    assert review_edits.parse_reply("hook: bigger please")["feedback"] == "hook: bigger please"


def test_item_specs_infer_source_and_honour_declarations() -> None:
    gate = DEFINITION["stages"][5]
    specs = review_edits.item_specs(gate, [{"label": "Draft review"}, {"label": "Research"}])
    assert [(s["source_stage"], s["editable"]) for s in specs] == [("validate", True), ("research", False)]
    declared = {**gate, "review_edit": {"source_stage": "draft"}}
    assert review_edits.item_specs(declared, [{}])[0]["source_stage"] == "draft"  # explicit default beats inference
    single = {"id": "g", "kind": "gate:review", "items_template": "{{stages.each.items}}"}
    assert review_edits.item_specs(single, [{}, {}])[1]["source_stage"] == "each"


def test_dependency_helpers_follow_templates() -> None:
    stages = DEFINITION["stages"]
    assert review_edits.dependents(stages, "draft", until="approve_draft") == ["format_text", "format_check", "validate"]
    assert review_edits.dependents(stages, "format_check", until="approve_draft") == ["validate"]
    assert review_edits.ancestors(stages, "validate") == ["validate", "format_check", "format_text", "draft", "research"]


def test_apply_edit_scopes_refuses_ambiguity_and_ignores_diacritics() -> None:
    doc = {"nodes": [{"id": "n-1", "text": "قال قال"}, {"id": "n-2", "text": "قال"}], "media_id": "قال"}
    with pytest.raises(review_edits.ReviewEditError, match="appears 3 times"):
        review_edits.apply_edit(doc, old="قال", new="X")
    edited, changes = review_edits.apply_edit(doc, old="قال", new="X", part="n-2")
    assert edited["nodes"][1]["text"] == "X" and edited["nodes"][0]["text"] == "قال قال"
    assert edited["media_id"] == "قال" and changes[0]["path"] == "nodes.1.text"
    edited, changes = review_edits.apply_edit(doc, old="قال", new="X", replace_all=True)
    assert edited["nodes"][0]["text"] == "X X" and len(changes) == 2
    marked = {"t": "يَبْدَأُ اجتماعنا"}
    edited, _ = review_edits.apply_edit(marked, old="يبدأ", new="يَبْدَأَ", loose=True)
    assert edited["t"] == "يَبْدَأَ اجتماعنا"
    with pytest.raises(review_edits.ReviewEditError, match="No part named"):
        review_edits.apply_edit(doc, old="قال", new="X", part="n-9")


def test_inject_feedback_prefers_declared_field_then_text_fields() -> None:
    assert review_edits.inject_feedback({"a": 1}, []) == {"a": 1}
    schema = {"properties": {"review_feedback": {"type": "string"}}}
    assert review_edits.inject_feedback({"instructions": "x"}, ["bigger"], schema)["review_feedback"] == "- bigger"
    assert "- bigger" in review_edits.inject_feedback({"intent": "Render."}, ["bigger"])["intent"]
    assert review_edits.inject_feedback({"n": 1}, ["bigger"]) == {"n": 1}


def test_validator_accepts_and_checks_review_edit() -> None:
    gate = {"id": "g", "kind": "gate:review", "items_template": [], "review_edit": {"source_stage": "x", "editable": False}}
    validate_definition({"stages": [gate]}, operation_directory=set(), project_id=PROJECT)
    with pytest.raises(PlatformValidationError, match="review_edit"):
        validate_definition({"stages": [{**gate, "review_edit": {"oops": 1}}]}, operation_directory=set(), project_id=PROJECT)


# --------------------------------------------------------------- end to end

def test_draft_edit_reruns_only_dependents_and_resends_with_diff(harness) -> None:
    engine, calls, sent, superseded = harness
    run = _start(engine)
    calls.clear()
    result = review_edits.plan_and_apply(
        engine, run_id=run["id"], gate_id="approve_draft",
        text="n-07: replace يبدأ موعده with تبدأ جلسته تقريبا", actor_id="telegram:lnk", choice_session_id="chc_old",
    )
    assert result["kind"] == "edit" and result["target_stage"] == "draft"
    assert result["rerun"] == ["format_text", "format_check", "validate"]
    assert [name for name, _ in calls] == ["format_text", "format_check", "validate"]  # research/draft untouched
    assert all(args["idempotency_key"].endswith("-rv1") for _, args in calls)
    assert dict(calls)["validate"]["job"]["execution_reference"] == "pencils-validate-rv1"  # no executor 409
    after = engine.get_run(run["id"])
    assert after["status"] == "waiting" and after["current_stage"] == "approve_draft"
    assert _output(engine, run["id"], "draft")["document"]["nodes"][1]["text"] == "اجتماعنا تبدأ جلسته تقريبا"
    assert "تبدأ" in str(_output(engine, run["id"], "validate")["seen"]).replace(FATHA, "")
    _assert_draft_file_matches(engine, run["id"])
    assert superseded == ["chc_old"] and len(sent) == 2
    assert "Changed since last review (version 2 of draft)" in sent[-1]["text"]
    assert "- اجتماعنا يبدأ موعده" in sent[-1]["text"] and "+ اجتماعنا تبدأ جلسته تقريبا" in sent[-1]["text"]
    assert sent[-1]["submit"]["review_edits"] is True
    assert any(event["type"] == "review.changed" for event in after["timeline"])
    history = review_edits.history(engine.tenant_id, run["id"])
    assert history[-1]["kind"] == "edit" and history[-1]["target_stage_id"] == "draft"


def test_marked_word_fix_edits_latest_marked_pass_and_reruns_validate_only(harness) -> None:
    engine, calls, _sent, _ = harness
    run = _start(engine)
    word = _output(engine, run["id"], "format_check")["document"]["nodes"][0]["text"].split()[0]
    calls.clear()
    fixed = word.replace(FATHA, "ُ")
    result = review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                         text=f"replace {word} with {fixed}", actor_id="t")
    assert result["target_stage"] == "format_check" and result["rerun"] == ["validate"]
    assert [name for name, _ in calls] == ["validate"]
    assert _output(engine, run["id"], "format_check")["document"]["nodes"][0]["text"].startswith(fixed)


def test_change_request_reruns_named_stage_with_feedback(harness) -> None:
    engine, calls, _sent, _ = harness
    run = _start(engine)
    calls.clear()
    result = review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                         text="draft: change the last line, make it shorter", actor_id="t")
    assert result["kind"] == "feedback" and result["rerun"] == ["draft", "format_text", "format_check", "validate"]
    script_args = dict(calls)["draft"]
    assert "change the last line, make it shorter" in script_args["instructions"]
    assert _output(engine, run["id"], "draft")["document"]["nodes"][2]["text"] == "سطر أقصر"
    assert engine.get_run(run["id"])["context"]["vars"]["review_feedback"] == "change the last line, make it shorter"


def test_video_change_request_goes_to_producer_by_default(harness) -> None:
    engine, calls, sent, _ = harness
    run = _start(engine)
    engine.continue_run(run["id"], value={"choice": sent[-1]["options"][0]["key"]}, decision_source="telegram")
    assert engine.get_run(run["id"])["current_stage"] == "approve_result"
    calls.clear()
    result = review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_result",
                                         text="make the first picture bigger", actor_id="t")
    assert result["target_stage"] == "render" and [name for name, _ in calls] == ["render"]
    assert "make the first picture bigger" in calls[0][1]["intent"]


def test_refusals_leave_the_run_unchanged(harness) -> None:
    engine, calls, sent, _ = harness
    run = _start(engine)
    calls.clear()
    with pytest.raises(review_edits.ReviewEditError, match="not found"):
        review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                    text="replace غير موجود with x", actor_id="t")
    with pytest.raises(review_edits.ReviewEditError, match="only takes change requests"):
        review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                    text="2: replace pencils with crayons", actor_id="t")
    with pytest.raises(review_edits.ReviewEditError, match="no item 9"):
        review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                    text="9: bigger", actor_id="t")
    with pytest.raises(review_edits.ReviewEditError, match="runs after this review"):
        review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                    text="render: bigger", actor_id="t")
    assert calls == [] and engine.get_run(run["id"])["status"] == "waiting"
    engine.continue_run(run["id"], value={"choice": sent[-1]["options"][0]["key"]}, decision_source="telegram")
    with pytest.raises(review_edits.ReviewEditError, match="no longer waiting"):
        review_edits.plan_and_apply(engine, run_id=run["id"], gate_id="approve_draft",
                                    text="draft: again", actor_id="t")


# ------------------------------------------------------------ telegram glue

def test_edit_button_and_wait_state_round_trip() -> None:
    label, data = review_edits.edit_button("chc_0123456789abcdef")
    assert len(data.encode()) <= 64 and review_edits.decode(data) == "chc_0123456789abcdef"
    assert review_edits.decode("e:m:../x") is None
    review_edits.start_wait(connection_id="conn-w", chat_ref="9", choice_session_id="chc_0123456789abcdef")
    assert review_edits.take_wait(connection_id="conn-w", chat_ref="9") == "chc_0123456789abcdef"
    assert review_edits.take_wait(connection_id="conn-w", chat_ref="9") is None
    assert review_edits.parse_set_key("production-line-review:run-1:approve_result") == ("run-1", "approve_result")
    assert review_edits.parse_set_key("production-line:run-1:x") is None


def test_apply_reply_checks_the_link_owns_the_review(monkeypatch) -> None:
    session = {"id": "chc_1", "tenant_id": "t1", "project_id": "p1", "connection_id": "c1", "status": "open",
               "set_key": "production-line-review:r1:g"}
    monkeypatch.setattr(choice_channel, "get_session", lambda _sid: dict(session))
    with pytest.raises(PermissionError):
        review_edits.apply_reply(choice_session_id="chc_1", text="x", link={"tenant_id": "t2"})
    with pytest.raises(PermissionError):
        review_edits.apply_reply(choice_session_id="chc_1", text="x",
                                 link={"tenant_id": "t1", "project_id": "p1", "connection_id": "other"})
    session["status"] = "picked"
    with pytest.raises(review_edits.ReviewEditError, match="already decided"):
        review_edits.apply_reply(choice_session_id="chc_1", text="x",
                                 link={"tenant_id": "t1", "project_id": "p1", "connection_id": "c1"})


class _Result:
    def __init__(self, ok: bool, detail: str = "") -> None:
        self.ok, self.detail, self.external_message_id = ok, detail, "5"


class _FlakyAdapter:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes, self.calls = outcomes, 0

    async def send_message(self, **_kwargs: Any) -> _Result:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _no_sleep(_seconds: float) -> None:
    return None


def test_send_with_retry_retries_timeouts_but_not_rejections() -> None:
    adapter = _FlakyAdapter([TimeoutError("timed out"), _Result(False, "Telegram timeout"), _Result(True)])
    result = asyncio.run(choice_channel.send_with_retry(adapter, connection={}, chat_ref="1", message=None, sleep=_no_sleep))
    assert result.ok and adapter.calls == 3
    adapter = _FlakyAdapter([_Result(False, "Bad Request: chat not found"), _Result(True)])
    result = asyncio.run(choice_channel.send_with_retry(adapter, connection={}, chat_ref="1", message=None, sleep=_no_sleep))
    assert not result.ok and adapter.calls == 1
    adapter = _FlakyAdapter([TimeoutError("timed out")] * 3)
    with pytest.raises(TimeoutError):
        asyncio.run(choice_channel.send_with_retry(adapter, connection={}, chat_ref="1", message=None, sleep=_no_sleep))


def test_failure_buttons_offer_provider_retry_and_limits_link() -> None:
    rows = rfc.buttons("rfs_0123456789abcdef", settings_url="https://app.test/settings/limits")
    assert [label for label, _ in rows] == ["Retry this step", "Retry with another AI provider", "Restart run",
                                           "Cancel run", "Raise a limit (Settings → Limits)"]
    assert rows[-1][1] == {"url": "https://app.test/settings/limits"}
    assert rfc.decode(rows[1][1]) == ("retry_provider", "rfs_0123456789abcdef")
    from app.services.telegram_adapter import TelegramChannelAdapter

    keyboard = TelegramChannelAdapter._inline_keyboard(rows)
    assert keyboard[-1] == [{"text": "Raise a limit (Settings → Limits)", "url": "https://app.test/settings/limits"}]


def test_provider_skip_drops_the_primary_candidate() -> None:
    from app.services import ai_provider

    settings = {"provider": "codex", "fallback_chain": [{"provider": "openai"}]}
    ai_provider.skip_primary_provider(minutes=1)
    try:
        assert [c["provider"] for c in ai_provider._provider_candidates(settings)] == ["openai"]
        assert [c["provider"] for c in ai_provider._provider_candidates({"provider": "codex"})] == ["codex"]
    finally:
        ai_provider.skip_primary_provider(minutes=1)
        from contextlib import closing
        from app.database import get_connection

        with closing(get_connection()) as db, db:
            db.execute("DELETE FROM ai_provider_skips")
    assert [c["provider"] for c in ai_provider._provider_candidates(settings)] == ["codex", "openai"]


def test_telegram_reply_to_review_routes_to_review_edits(monkeypatch) -> None:
    from app.services import telegram_updates

    replies: list[str] = []
    applied: list[dict[str, Any]] = []

    async def fake_reply(*, connection, chat_ref, text):
        replies.append(text)

    async def fake_buttons(*_args, **_kwargs):
        return None

    monkeypatch.setattr(telegram_updates, "_reply", fake_reply)
    monkeypatch.setattr(telegram_updates, "_set_buttons", fake_buttons)
    monkeypatch.setattr(choice_channel, "is_choice_reply", lambda **_k: {
        "id": "chc_0123456789abcdef", "set_key": "production-line-review:run-1:approve_draft"})
    monkeypatch.setattr(choice_channel, "get_session", lambda _sid: {"message_id": "77"})

    def fake_apply(**kwargs):
        applied.append(kwargs)
        return {"kind": "edit", "target_stage": "draft", "rerun": ["validate"], "message": "Edited draft"}

    monkeypatch.setattr(review_edits, "apply_reply", fake_apply)
    connection = {"id": "conn-route"}
    out = asyncio.run(telegram_updates._maybe_review_edit(
        connection=connection, link={"tenant_id": "t"}, chat_ref="5", text="replace a with b",
        replied_message_id="77"))
    assert out["handled"] == "review_edit" and applied[0]["choice_session_id"] == "chc_0123456789abcdef"
    assert replies == ["Edited draft"]
    # a plain message with no reply and no Edit tap is not a review change
    monkeypatch.setattr(choice_channel, "is_choice_reply", lambda **_k: None)
    assert asyncio.run(telegram_updates._maybe_review_edit(
        connection=connection, link={}, chat_ref="5", text="hello", replied_message_id="")) is None
    # after tapping Edit, the next message is the change; a refusal re-arms the wait
    review_edits.start_wait(connection_id="conn-route", chat_ref="5", choice_session_id="chc_0123456789abcdef")

    def refuse(**_kwargs):
        raise review_edits.ReviewEditError("not found")

    monkeypatch.setattr(review_edits, "apply_reply", refuse)
    out = asyncio.run(telegram_updates._maybe_review_edit(
        connection=connection, link={}, chat_ref="5", text="replace x with y", replied_message_id=""))
    assert out["handled"] == "review_edit_rejected" and replies[-1] == "Not changed: not found"
    assert asyncio.run(telegram_updates._maybe_review_edit(
        connection=connection, link={}, chat_ref="5", text="/cancel", replied_message_id=""))["handled"] == "review_edit_cancelled"



# ------------------------------------------------------------------ choices

def test_choice_buttons_round_trip() -> None:
    label, data = review_edits.choice_button("chc_0123456789abcdef", 0, 2, "Option 3")
    assert label == "Option 3" and len(data.encode()) <= 64
    assert review_edits.decode_choice(data) == ("chc_0123456789abcdef", 0, 2)
    assert review_edits.decode(data) is None and review_edits.decode_choice("e:m:chc_0123456789abcdef") is None


def test_review_offers_choices_and_picking_one_reruns_downstream(harness) -> None:
    engine, calls, sent, superseded = harness
    run = _start(engine)
    assert [o["label"] for o in sent[-1]["submit"]["_review_choices"]] == ["Option 1", "Option 2"]
    assert "Option 2: الخيار الثاني" in sent[-1]["text"]
    calls.clear()
    result = review_edits.plan_choice(engine, run_id=run["id"], gate_id="approve_draft", item=0, option=1,
                                      actor_id="telegram:lnk", choice_session_id="chc_old")
    assert result["kind"] == "choice" and result["rerun"] == ["format_text", "format_check", "validate"]
    assert [name for name, _ in calls] == ["format_text", "format_check", "validate"]
    doc = _output(engine, run["id"], "draft")["document"]
    assert doc["nodes"][-1]["text"] == "الخيار الثاني"
    # swap keeps the old main ending pickable as a new last option; existing options never move
    assert [e["text"] for e in doc["alternatives"]] == ["الخيار الأول", "الخيار الثاني", "السطر الأخير"]
    _assert_draft_file_matches(engine, run["id"])
    assert superseded == ["chc_old"] and "Picked Option 2" in sent[-1]["text"]
    assert "In use now: Option 2" in sent[-1]["text"] and "Option 2 ✓ (in use)" in sent[-1]["text"]
    # the option already in use gets no button
    assert [o["label"] for o in sent[-1]["submit"]["_review_choices"]] == ["Option 1", "Option 3"]
    # a repeat tap on the same (stale) button changes nothing
    calls.clear()
    with pytest.raises(review_edits.ReviewEditError, match="already in use"):
        review_edits.plan_choice(engine, run_id=run["id"], gate_id="approve_draft", item=0, option=1, actor_id="t")
    assert calls == [] and _output(engine, run["id"], "draft")["document"]["nodes"][-1]["text"] == "الخيار الثاني"
    # picking the original back works and adds no duplicate option
    review_edits.plan_choice(engine, run_id=run["id"], gate_id="approve_draft", item=0, option=2, actor_id="t")
    doc = _output(engine, run["id"], "draft")["document"]
    assert doc["nodes"][-1]["text"] == "السطر الأخير" and len(doc["alternatives"]) == 3
    assert review_edits.history(engine.tenant_id, run["id"])[-1]["kind"] == "choice"
    with pytest.raises(review_edits.ReviewEditError, match="no choices"):
        review_edits.plan_choice(engine, run_id=run["id"], gate_id="approve_draft", item=1, option=0, actor_id="t")
    with pytest.raises(review_edits.ReviewEditError, match="no longer exists"):
        review_edits.plan_choice(engine, run_id=run["id"], gate_id="approve_draft", item=0, option=7, actor_id="t")


def test_paths_support_negative_indexes() -> None:
    doc = {"a": [{"x": 1}, {"x": 2}]}
    assert review_edits.get_path(doc, "a.-1.x") == 2
    assert review_edits.set_path(doc, "a.-1.x", 5) == 2 and doc["a"][1]["x"] == 5
    with pytest.raises(review_edits.ReviewEditError):
        review_edits.get_path(doc, "a.9.x")


# --------------------------------------------------------- readable artifacts

def test_split_message_fits_telegram() -> None:
    newline = chr(10)
    text = newline.join(f"سطر {i} " + "ب" * 90 for i in range(120)) + newline + "x" * 9000
    parts = review_edits.split_message(text, 4000)
    assert all(len(part) <= 4000 for part in parts)
    assert "".join(parts).replace(newline, "") == text.replace(newline, "")


def test_readable_parts_show_markdown_and_opted_in_json(monkeypatch) -> None:
    from app.services import platform_services

    media = {
        "m-md": {"project_id": PROJECT, "body": "# Review" + chr(10) + "نص " * 3000},
        "m-json": {"project_id": PROJECT, "body": '{"a": 1}'},
        "m-other": {"project_id": "other", "body": "secret"},
    }
    monkeypatch.setattr(platform_services.MediaService, "get", lambda self, mid: {"id": mid, **media[mid]})
    reader = lambda row: row["body"]
    items = [
        {"label": "Draft review", "media_previews": [{"media_id": "m-md", "content_type": "text/markdown"}]},
        {"label": "Data", "media_previews": [{"media_id": "m-json", "content_type": "application/json"}]},
        {"label": "Data shown", "show_text": True,
         "media_previews": [{"media_id": "m-json", "content_type": "application/json"}]},
        {"label": "Elsewhere", "media_previews": [{"media_id": "m-other", "content_type": "text/plain"}]},
        {"label": "Result", "media_previews": [{"media_id": "m-md", "content_type": "video/mp4"}]},
        {"label": "Hidden", "show_text": False,
         "media_previews": [{"media_id": "m-md", "content_type": "text/markdown"}]},
    ]
    parts = review_edits.readable_parts(items, tenant_id="t", project_id=PROJECT, store=object(), reader=reader)
    assert parts[0].startswith("1. Draft review (1/") and all(len(p) <= 4096 for p in parts)
    assert any(p.startswith("3. Data shown") and '"a": 1' in p for p in parts)
    assert not any("secret" in p or p.startswith("2. ") or p.startswith("5. ") or p.startswith("6. ") for p in parts)


def test_choice_channel_sends_text_parts_then_review_with_choice_buttons(monkeypatch) -> None:
    sent: list[Any] = []

    class Adapter:
        async def send_message(self, *, connection, chat_ref, message):
            sent.append(message)
            return _Result(True)

    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_a: ({"id": "conn-x"}, "42"))
    monkeypatch.setattr("app.services.interaction_channels.default_registry", lambda: type("R", (), {"get": lambda self, _n: Adapter()})())
    created = choice_channel.request_choice(
        tenant_id="t-cc", project_id=PROJECT, set_key=f"production-line-review:run-{id(sent)}:g", text="Review",
        options=[{"key": {"approved": True}, "label": "Approve"}],
        submit={"contract": "c", "operation": "o", "review_edits": True, "_text_parts": ["part one", "part two"],
                "_review_choices": [{"item": 0, "option": 1, "label": "Option 2"}]},
        allow_none=False, background=False,
    )
    assert created["status"] == "open"
    assert [m.text for m in sent] == ["part one", "part two", "Review"]
    labels = [label for label, _ in sent[-1].buttons]
    assert labels == ["Approve", "Option 2", "✏️ Edit / request changes"]



# ------------------------------------------------- fresh executor references

def test_fresh_references_reach_nested_execution_references() -> None:
    args = {"idempotency_key": "k-build", "intent": {"execution_reference": "inv-build", "inputs": [
        {"execution_reference": "inner"}]}, "text": "execution_reference"}
    out = fresh_references(args, "-rv2")
    assert out["idempotency_key"] == "k-build-rv2" and out["intent"]["execution_reference"] == "inv-build-rv2"
    assert out["intent"]["inputs"][0]["execution_reference"] == "inner-rv2" and out["text"] == "execution_reference"
    assert args["intent"]["execution_reference"] == "inv-build"  # the template is not mutated
    assert fresh_references(out, "-rv2") == out  # idempotent for the same suffix
    long = fresh_references({"execution_reference": "x" * 255}, "-rv1")["execution_reference"]
    assert len(long) == 255 and long.endswith("-rv1")


def test_new_attempt_on_failed_async_stage_gets_fresh_execution_reference() -> None:
    from app.services.platform_services import PlatformConflictError

    engine = ProductionLineEngine.__new__(ProductionLineEngine)
    run = {"context": {}, "stages": [{"stage_id": "validate", "status": "failed"}]}
    stage = {"id": "validate", "kind": "async_operation",
             "args_template": {"idempotency_key": "inv-validate", "intent": {"execution_reference": "inv-validate"}}}
    engine.get_run = lambda _r: run
    engine._stage = lambda *_a: stage
    engine._template_context = lambda *_a: {}
    engine._stage_update = lambda *_a, **_k: None
    engine._set_run = lambda *_a, **_k: None
    engine._event = lambda *_a, **_k: None
    calls: list[dict[str, Any]] = []
    engine._schedule_stage = lambda *_a, **k: calls.append(k)
    engine.retry_stage("run", "validate", new_attempt=True)
    first = calls[-1]["payload"]
    assert first["idempotency_key"].startswith("line-new-attempt-")
    assert first["intent"]["execution_reference"].startswith("inv-validate-na")
    engine.retry_stage("run", "validate", new_attempt=True)
    assert calls[-1]["payload"]["intent"]["execution_reference"] != first["intent"]["execution_reference"]
    assert stage["args_template"]["intent"]["execution_reference"] == "inv-validate"
    run["stages"][0]["status"] = "queued"
    with pytest.raises(PlatformConflictError, match="validate is queued"):
        engine.retry_stage("run", "validate", new_attempt=True)


# ------------------------------------- edits of a later review route upstream

BUILD_STAGES = [
    {"id": "draft", "kind": "operation", "args_template": {"instructions": "Write."}},
    {"id": "format_text", "kind": "operation", "args_template": {"text": "{{stages.draft.output.document}}"}},
    {"id": "build", "kind": "async_operation",
     "args_template": {"intent": {"text": "{{stages.format_text.output.document}}", "execution_reference": "x"}}},
    {"id": "approve_build", "kind": "gate:review", "items_template": [{"media_id": "{{stages.build.output.id}}"}]},
]


def test_exact_edit_with_part_prefix_and_arabic_text_parses_as_an_edit() -> None:
    parsed = review_edits.parse_reply('n-09: replace "غرفة 12" with "الغُرْفَةُ رَقْمُ اثْنَيْ عَشَرَ"',
                                      stage_ids={"draft", "build"})
    assert parsed["part"] == "n-09" and parsed["edit"]["old"] == "غرفة 12"
    assert parsed["edit"]["new"] == "الغُرْفَةُ رَقْمُ اثْنَيْ عَشَرَ"
    loose = review_edits.parse_reply('please fix: «غرفة 12» بـ «غرفة اثني عشر»')
    assert loose["edit"] == {"old": "غرفة 12", "new": "غرفة اثني عشر", "all": False}


def test_exact_edit_lands_in_the_upstream_text_stage_that_has_the_words() -> None:
    context = {"stages": {
        "draft": {"output": {"document": {"nodes": [{"id": "n-09", "text": "في غرفة 12 اجتمعوا"}]}}},
        "format_text": {"output": {"document": {"nodes": [{"id": "n-09", "text": "فِي غُرْفَةِ 12 اجْتَمَعُوا"}]}}},
        "build": {"output": {"id": "job-1"}},
    }}
    edit = {"old": "غرفة 12", "new": "غرفة اثني عشر", "all": False}
    target, output, _changes = review_edits.find_and_edit(context, ["build", "format_text", "draft"], edit, "n-09")
    assert target == "draft" and "اثني" in output["document"]["nodes"][0]["text"]
    assert review_edits.dependents(BUILD_STAGES, "draft", until="approve_build") == ["format_text", "build"]


def test_change_requests_go_to_a_stage_that_can_use_them() -> None:
    assert not review_edits.accepts_feedback(BUILD_STAGES[2])  # structured intent, no instructions
    assert review_edits.accepts_feedback(BUILD_STAGES[0])
    assert review_edits.feedback_target(BUILD_STAGES, "build", gate_id="approve_build") == "draft"
    with pytest.raises(review_edits.ReviewEditError, match="cannot use written change requests"):
        review_edits.feedback_target(BUILD_STAGES, "build", gate_id="approve_build", explicit=True)
    no_ai = [dict(s, args_template={"text": "t"}) if s["id"] == "draft" else s for s in BUILD_STAGES]
    with pytest.raises(review_edits.ReviewEditError, match="replace"):
        review_edits.feedback_target(no_ai, "build", gate_id="approve_build")
    assert review_edits.accepts_feedback({**BUILD_STAGES[2], "accepts_feedback": True})
