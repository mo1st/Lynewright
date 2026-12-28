from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from app.services import choice_channel
from app.services import review_media
from app.services.line_engine import ProductionLineEngine, validate_definition
from app.services.platform_services import PlatformConflictError, PlatformStore

TENANT = "telegram_review_test"
PROJECT = "telegram-review-project"


def _engine() -> tuple[ProductionLineEngine, sqlite3.Connection]:
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    engine = ProductionLineEngine(store=PlatformStore(lambda: db), tenant_id=TENANT)
    engine.db.put_line(
        "telegram-review-line", name="Telegram review", project_id=PROJECT,
        definition={
            "review_by": "telegram",
            "stages": [{
                "id": "strategy-review", "kind": "gate:review",
                "items_template": [{"id": "brief", "title": "Strategy brief", "description": "Review Acme's positioning."}],
            }],
        },
        enabled=True, actor_id="admin", operation_directory=set(),
    )
    return engine, db


def test_telegram_review_gate_sends_bound_approve_and_reject_choices(monkeypatch) -> None:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_kwargs: True)
    monkeypatch.setattr(
        review_media, "attach_review_media",
        lambda items, **_kwargs: [{**items[0], "media_previews": [{
            "media_id": "media-preview", "content_type": "image/png", "name": "desktop.png",
            "url": "https://example.test/scoped-preview",
        }]}],
    )
    monkeypatch.setattr(
        choice_channel, "request_choice",
        lambda **kwargs: (sent.append(kwargs) or {"session_id": "chc_test", "status": "sending"}),
    )
    engine, db = _engine()
    try:
        run = engine.start("telegram-review-line", variables={}, project_id=PROJECT)
        assert run["status"] == "waiting"
        assert len(sent) == 1
        prompt = sent[0]
        assert prompt["submit"]["telegram_review"] is True
        assert prompt["text"].startswith("👀 Your OK is needed: strategy review\nLine: Telegram review\n")
        assert "✅ If you approve: the run goes on. Nothing is published by this approval." in prompt["text"]
        assert "❌ If you reject: the run stops here." in prompt["text"]
        assert "Strategy brief" in prompt["text"]
        assert prompt["media_refs"] == [{
            "media_id": "media-preview", "content_type": "image/png", "name": "desktop.png",
            "url": "https://example.test/scoped-preview",
        }]
        assert [item["label"] for item in prompt["options"]] == ["Approve", "Reject"]

        with pytest.raises(PlatformConflictError, match="configured review channel"):
            engine.continue_run(run["id"], value={"approved": True})
        with pytest.raises(PlatformConflictError, match="configured review channel"):
            engine.continue_run(run["id"], value={"approved": True}, decision_source="assistant")

        approved = engine.continue_run(
            run["id"], value={"choice": prompt["options"][0]["key"]},
            decision_source="telegram", actor_id="telegram:linked-reviewer",
        )
        assert approved["status"] == "done"
        assert approved["timeline"][-2]["actor_id"] == "telegram:linked-reviewer"
    finally:
        db.close()


def test_telegram_reject_button_rejects_the_run(monkeypatch) -> None:
    prompt: dict[str, Any] = {}
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_kwargs: True)

    def capture(**kwargs: Any) -> dict[str, str]:
        prompt.update(kwargs)
        return {"session_id": "chc_reject", "status": "sending"}

    monkeypatch.setattr(choice_channel, "request_choice", capture)
    engine, db = _engine()
    try:
        run = engine.start("telegram-review-line", variables={}, project_id=PROJECT)
        rejected = engine.continue_run(
            run["id"], value={"choice": prompt["options"][1]["key"]},
            decision_source="telegram", actor_id="telegram:linked-reviewer",
        )
        assert rejected["status"] == "rejected"
        assert rejected["timeline"][-1]["type"] == "run.rejected"
    finally:
        db.close()


def test_telegram_review_run_requires_a_linked_project_chat(monkeypatch) -> None:
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_kwargs: False)
    engine, db = _engine()
    try:
        with pytest.raises(PlatformConflictError, match="Connect a Telegram bot"):
            engine.start("telegram-review-line", variables={}, project_id=PROJECT)
        assert engine.list_runs(project_id=PROJECT) == []
    finally:
        db.close()


def test_definition_validator_accepts_telegram_review_policy() -> None:
    definition = validate_definition(
        {"review_by": "telegram", "stages": [{
            "id": "review", "kind": "gate:review", "items_template": [],
        }]},
        operation_directory=set(), project_id=PROJECT,
    )
    assert definition["review_by"] == "telegram"


def test_telegram_review_choice_is_bound_to_project_and_bot(monkeypatch) -> None:
    session = {
        "tenant_id": TENANT, "project_id": PROJECT, "connection_id": "telegram-bot",
        "submit": {"telegram_review": True}, "status": "open",
    }
    monkeypatch.setattr(choice_channel, "get_session", lambda _session_id: session)
    wrong_project = {"tenant_id": TENANT, "project_id": "other-project", "connection_id": "telegram-bot"}
    with pytest.raises(PermissionError, match="not assigned"):
        choice_channel._require_open("chc_test", wrong_project)
    wrong_bot = {"tenant_id": TENANT, "project_id": PROJECT, "connection_id": "other-bot"}
    with pytest.raises(PermissionError, match="not assigned"):
        choice_channel._require_open("chc_test", wrong_bot)
