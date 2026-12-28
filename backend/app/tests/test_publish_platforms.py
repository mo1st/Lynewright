"""After an approval: ask on which platforms the line publishes, then publish only there."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import get_settings
from app.services import choice_channel, line_runner, publish_platforms, review_media, telegram_updates
from app.services import line_engine
from app.services.line_engine import ProductionLineEngine, handle_runner_update, validate_definition
from app.services.platform_services import PlatformStore, PlatformValidationError

TENANT, PROJECT = "ten_platforms", "project-platforms"
LINK = {"id": "iln_1", "tenant_id": TENANT, "project_id": PROJECT, "connection_id": "conn", "external_user_id": "42"}
ALL = ["youtube", "instagram", "facebook", "tiktok"]


def _publish(stage_id: str, services: Any, operation: str = "publish_video") -> dict[str, Any]:
    return {"id": stage_id, "kind": "operation", "contract": "demo", "operation": operation,
            "args_template": {"video": "med_1", "services": services}}


def _stages(*, gate: dict[str, Any] | None = None, services: list[str] | None = None) -> list[dict[str, Any]]:
    return [
        {"id": "approve", "kind": "gate:review", "items_template": [{"label": "Video"}], **(gate or {})},
        {"id": "package", "kind": "operation", "contract": "demo", "operation": "package", "args_template": {}},
        {"id": "rehearsal_stop", "kind": "condition",
         "when": {"action": "stop", "path": "run.vars.rehearsal?", "truthy": False}},
        _publish("direct", services or ALL[:3]),
        *([] if services else [_publish("tiktok", ["tiktok"])]),
    ]


class _Bot:
    """Stands in for Telegram: keeps what was sent and edited."""

    def __init__(self) -> None:
        self.messages: dict[str, dict[str, Any]] = {}
        self.fail = False
        self.client_for = lambda _connection: self
        self._inline_keyboard = lambda buttons: list(buttons)

    async def send_message(self, *, connection: Any, chat_ref: str, message: Any) -> Any:
        if self.fail:
            return SimpleNamespace(ok=False, detail="bad request", external_message_id="")
        message_id = message.edit_external_message_id or str(100 + len(self.messages))
        self.messages[message_id] = {"text": message.text, "buttons": list(message.buttons)}
        return SimpleNamespace(ok=True, detail="", external_message_id=message_id)

    async def edit_message_reply_markup(self, _chat: str, message_id: str, *, inline_keyboard: Any) -> None:
        self.messages[message_id]["buttons"] = list(inline_keyboard or [])


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(tmp_path / "platforms.sqlite3", timeout=10, check_same_thread=False)
        db.row_factory = sqlite3.Row
        opened.append(db)
        return db

    store, bot, started = PlatformStore(connect), _Bot(), []
    monkeypatch.setattr(choice_channel, "init_db", lambda: None)
    monkeypatch.setattr(choice_channel, "get_connection", connect)
    monkeypatch.setattr(choice_channel, "has_linked_chat", lambda **_k: True)
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_a: ({"id": "conn"}, "chat"))
    monkeypatch.setattr(choice_channel, "log_event", lambda **_k: None)
    from app.services import interaction_channels

    registry = SimpleNamespace(get=lambda _name: bot)
    monkeypatch.setattr(interaction_channels, "default_registry", lambda: registry)
    monkeypatch.setattr(telegram_updates, "default_registry", lambda: registry)
    monkeypatch.setattr(telegram_updates, "find_active_link", lambda **_k: LINK)
    monkeypatch.setattr(review_media, "attach_review_media", lambda items, **_k: items)
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change", lambda *_a, **_k: None)
    monkeypatch.setattr(ProductionLineEngine, "_operation_actor", lambda *_a, **_k: object())
    monkeypatch.setattr(line_engine, "_wire_media_arguments", lambda args, *_a, **_k: args)
    from app.services import integration_operations

    monkeypatch.setattr(integration_operations, "build_tenant_operation_catalog", lambda _t: SimpleNamespace(
        resolve_operation=lambda *_a, **k: {"operation_id": "op", "entry": {}, "descriptor": {}}))
    real_request = choice_channel.request_choice
    monkeypatch.setattr(choice_channel, "request_choice", lambda **k: real_request(**{**k, "background": False}))

    def schedule(contract: str, operation: str, args: dict[str, Any], **k: Any) -> dict[str, Any]:
        started.append((k["metadata"]["stage_id"], args.get("services")))
        return {"run_key": k["run_key"]}

    monkeypatch.setattr(line_runner, "schedule_step", schedule)
    # Every engine the button handler makes for itself works on this test's database.
    original = ProductionLineEngine.__init__
    monkeypatch.setattr(ProductionLineEngine, "__init__",
                        lambda self, store_=None, *, store=store, tenant_id=TENANT: original(self, store, tenant_id=tenant_id))
    engine = ProductionLineEngine()

    class World:
        def __init__(self) -> None:
            self.engine, self.bot, self.started, self.store = engine, bot, started, store
            self.run_id = ""

        def start(self, stages: list[dict[str, Any]], **variables: Any) -> None:
            operations = {("demo", name): {"schema": {"type": "object"}} for name in ("package", "publish_video", "list")}
            engine.db.put_line("line", name="Daily video", project_id=PROJECT, enabled=True, actor_id="t",
                               definition={"review_by": "telegram", "stages": stages}, operation_directory=operations)
            self.run_id = engine.start("line", variables=variables, project_id=PROJECT)["id"]

        def tap(self, label: str) -> dict[str, Any]:
            """Tap the newest button whose text contains ``label``."""
            data = next(data for message in reversed(list(bot.messages.values()))
                        for text, data in message["buttons"] if label in text)
            return self.send(data)

        def send(self, data: str) -> dict[str, Any]:
            self.answers: list[str] = []

            async def answer(text: str = "", *, alert: bool = False) -> None:
                self.answers.append(text)

            return asyncio.run(telegram_updates._handle_choice_callback(
                connection={"id": "conn"}, query={}, data=data, external_user_id="42", answer=answer))

        def finish(self, *stage_ids: str, status: str = "succeeded") -> None:
            for stage_id in stage_ids:
                key = engine._stage_runner(self.run_id, stage_id)["runner_key"]
                handle_runner_update({"tenant_id": TENANT, "run_key": key, "status": status, "result": {}, "error": "boom",
                                      "metadata": {"line_run_id": self.run_id, "stage_id": stage_id, "phase": "start"}},
                                     store=store)

        def statuses(self) -> dict[str, str]:
            run = engine.get_run(self.run_id)
            return {"run": run["status"], **{item["stage_id"]: item["status"] for item in run["stages"]}}

    yield World()
    for db in opened:
        db.close()


def test_approve_asks_first_and_starts_nothing(world) -> None:
    world.start(_stages())
    assert world.tap("Approve")["handled"] == "platforms_asked"
    assert world.started == [] and world.statuses()["run"] == "waiting"
    asked = list(world.bot.messages.values())[-1]
    assert "Where should I publish" in asked["text"]
    assert [text for text, _ in asked["buttons"]] == [
        "✅ YouTube", "✅ Instagram", "✅ Facebook", "✅ TikTok",
        "🚀 Publish on YouTube, Instagram, Facebook, TikTok", "✋ Publish nothing, I'll do it myself"]
    assert all(len(data.encode()) <= 64 for _, data in asked["buttons"])


@pytest.mark.parametrize("chosen", [list(c) for size in range(1, 5) for c in combinations(ALL, size)],
                         ids=lambda c: "+".join(c))
def test_only_the_ticked_platforms_are_published(world, chosen) -> None:
    world.start(_stages())
    world.tap("Approve")
    for service in ALL:
        if service not in chosen:
            world.tap(f"✅ {publish_platforms.name(service)}")
    assert world.tap("🚀 Publish")["services"] == chosen
    world.finish("package")
    direct, tiktok = [s for s in chosen if s != "tiktok"], "tiktok" in chosen
    if direct:
        world.finish("direct")
    if tiktok:
        world.finish("tiktok")
    assert world.started == [("package", None), *([("direct", direct)] if direct else []),
                             *([("tiktok", ["tiktok"])] if tiktok else [])]
    statuses = world.statuses()
    assert statuses["run"] == "done"  # so the topic counts as used
    assert statuses["direct"] == ("done" if direct else "skipped")
    assert statuses["tiktok"] == ("done" if tiktok else "skipped")
    final = list(world.bot.messages.values())[-1]
    assert final["buttons"] == []
    assert final["text"].count("I publish on: " + ", ".join(map(publish_platforms.name, chosen))) == 1
    assert ("Left for you" in final["text"]) == (len(chosen) < 4)


def test_by_hand_publishes_nothing_and_finishes_the_run(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    assert world.tap("I'll do it myself")["services"] == []
    world.finish("package")
    assert world.started == [("package", None)]
    assert world.statuses() == {"run": "done", "approve": "done", "package": "done", "rehearsal_stop": "done",
                                "direct": "skipped", "tiktok": "skipped"}


def test_a_platform_can_be_switched_on_again_and_none_is_not_published(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    for service in ALL:
        world.tap(f"✅ {publish_platforms.name(service)}")
    buttons = [text for text, _ in list(world.bot.messages.values())[-1]["buttons"]]
    assert not any("🚀" in text for text in buttons)
    session_id = next(data for _, data in list(world.bot.messages.values())[-1]["buttons"]).split(":")[2]
    assert world.send(f"c:s:{session_id}")["rejected"] == "invalid" and "No platform is on" in world.answers[0]
    world.tap("⬜ TikTok")
    assert world.tap("🚀 Publish")["services"] == ["tiktok"]


def test_a_second_tap_publishes_nothing_more(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    data = next(d for t, d in list(world.bot.messages.values())[-1]["buttons"] if "🚀" in t)
    world.send(data)
    assert world.send(data)["rejected"] == "invalid"
    assert world.started == [("package", None)]


def test_reject_still_works_before_and_after_the_question(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    world.tap("Reject")
    assert world.statuses()["run"] == "rejected" and world.started == []
    assert all(message["buttons"] == [] for message in world.bot.messages.values())


def test_approve_again_replaces_the_question(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    world.tap("✅ TikTok")
    world.tap("Approve")
    messages = list(world.bot.messages.values())
    assert len(messages) == 3 and messages[1]["buttons"] == [] and "✅ TikTok" in messages[2]["buttons"][3][0]


def test_an_undelivered_question_publishes_nothing_and_can_be_asked_again(world) -> None:
    world.start(_stages())
    world.bot.fail = True
    assert world.tap("Approve")["handled"] == "platforms_not_sent"
    assert world.started == [] and world.statuses()["run"] == "waiting"
    world.bot.fail = False
    assert world.tap("Approve")["handled"] == "platforms_asked"


def test_a_retry_keeps_the_chosen_platforms(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    world.tap("✅ Instagram")
    world.tap("🚀 Publish")
    world.finish("package")
    world.finish("direct", status="failed")
    assert world.statuses()["run"] == "failed"
    world.engine.retry_stage(world.run_id, "direct")
    direct = [services for stage, services in world.started if stage == "direct"]
    assert direct and all(services == ["youtube", "facebook"] for services in direct)


@pytest.mark.parametrize("stages, variables", [
    (_stages(gate={"ask_platforms": False}), {}),
    (_stages(services=["tiktok"]), {}),
    (_stages(), {"rehearsal": True}),
], ids=["switched off on the review", "one platform", "rehearsal"])
def test_no_question_when_there_is_nothing_to_choose(world, stages, variables) -> None:
    world.start(stages, **variables)
    assert world.tap("Approve")["handled"] == "choice_picked"
    assert world.started == [("package", None)]


def test_the_question_can_be_switched_off_for_the_server(world, monkeypatch) -> None:
    from dataclasses import replace

    import app.config as config

    settings = replace(get_settings(), line_ask_publish_platforms=False)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    world.start(_stages())
    assert world.tap("Approve")["handled"] == "choice_picked"
    world.finish("package")
    assert world.started[-1] == ("direct", ALL[:3])


def test_a_review_that_was_sent_before_the_upgrade_is_asked_too(world) -> None:
    world.start(_stages())
    with closing(choice_channel._db()) as db:
        submit = json.loads(db.execute("SELECT submit_json FROM choice_sessions").fetchone()[0])
    assert not any("platform" in key for key in submit)  # nothing about platforms is stored when the review is sent
    assert world.tap("Approve")["handled"] == "platforms_asked"


def test_a_text_reply_to_the_question_belongs_to_the_review(world) -> None:
    world.start(_stages())
    world.tap("Approve")
    question_id = list(world.bot.messages)[-1]
    info = choice_channel.is_choice_reply(connection_id="conn", chat_ref="chat", message_id=question_id)
    assert info and info["set_key"].endswith(":approve")


def test_a_reviewer_of_another_project_cannot_choose(world, monkeypatch) -> None:
    world.start(_stages())
    world.tap("Approve")
    data = next(d for t, d in list(world.bot.messages.values())[-1]["buttons"] if "🚀" in t)
    monkeypatch.setattr(telegram_updates, "find_active_link", lambda **_k: {**LINK, "project_id": "other"})
    assert world.send(data)["rejected"] == "cross_tenant" and world.started == []


def test_which_stages_count_as_publishing() -> None:
    assert publish_platforms.stage_services(_publish("a", ["youtube", "youtube", "x"])) == ["youtube", "x"]
    assert publish_platforms.stage_services(_publish("a", "{{run.vars.services}}")) == []
    assert publish_platforms.stage_services(_publish("a", ["{{run.vars.service}}"])) == []
    assert publish_platforms.stage_services(_publish("a", ["youtube"], operation="list")) == []


def test_ask_platforms_must_be_true_or_false() -> None:
    with pytest.raises(PlatformValidationError, match="ask_platforms"):
        validate_definition({"review_by": "telegram", "stages": [
            {"id": "r", "kind": "gate:review", "items_template": [], "ask_platforms": "no"}]},
            operation_directory=set(), project_id=PROJECT)
