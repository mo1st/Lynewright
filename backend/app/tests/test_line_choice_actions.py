"""Choice actions: drop an option for good, or ask the producing stage for new options."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.services import choice_channel, review_media
from app.services.line_engine import ProductionLineEngine, handle_runner_update, validate_definition
from app.services.platform_services import PlatformConflictError, PlatformStore, PlatformValidationError

TENANT = "ten_choice_actions"
PROJECT = "choice-project"
OPERATIONS = {("demo", "submit"): {"schema": {"type": "object"}}}


def _topics(*names: str) -> list[dict[str, Any]]:
    return [{"label": f"Why {name}?", "topic_query": name, "brief": f"long brief about {name}"} for name in names]


def _stages(**gate: Any) -> list[dict[str, Any]]:
    return [
        {"id": "topic", "kind": "operation", "contract": "demo", "operation": "submit", "args_template": {"n": 1}},
        {"id": "pick", "kind": "gate:choice", "options_template": "{{stages.topic.output.candidates}}", **gate},
        {"id": "after", "kind": "operation", "contract": "demo", "operation": "submit",
         "args_template": {"picked": "{{stages.pick.output.topic_query}}"}},
    ]


ACTIONS = {"drop": {"keep_fields": ["topic_query", "label"]}, "regenerate": {"rerun_from": "topic", "max": 2}}


@pytest.fixture
def store(tmp_path: Path):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "choice.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    yield PlatformStore(connect)
    for connection in opened:
        connection.close()


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def schedule(self: ProductionLineEngine, run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        calls.append(str(stage["id"]))
        self._stage_update(run_id, str(stage["id"]), status="running", runner_key="rk-start",
                           runner_phase="start", runner_payload={}, increment=True)
        self._set_run(run_id, status="running", current_stage=str(stage["id"]))
        return {"run_key": "rk-start", "status": "queued"}

    monkeypatch.setattr(ProductionLineEngine, "_schedule_stage", schedule)
    monkeypatch.setattr(ProductionLineEngine, "_notify_status_change", lambda *_a, **_k: None)
    return calls


class _Chat:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sent: list[dict[str, Any]] = []
        self.superseded: list[str] = []
        monkeypatch.setattr(choice_channel, "request_choice", self.request)
        monkeypatch.setattr(choice_channel, "supersede", self.superseded.append)
        monkeypatch.setattr(choice_channel, "supersede_live", lambda **_k: 0)
        monkeypatch.setattr(review_media, "attach_review_media", lambda items, **_k: items)

    def request(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"session_id": f"chc_{len(self.sent)}", "status": "sending"}


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> _Chat:
    return _Chat(monkeypatch)


def _engine(store: PlatformStore, **gate: Any) -> ProductionLineEngine:
    engine = ProductionLineEngine(store=store, tenant_id=TENANT)
    engine.db.put_line("choice-line", name="Daily", project_id=PROJECT, definition={"stages": _stages(**gate)},
                       enabled=True, actor_id="test", operation_directory=OPERATIONS, create_only=True)
    return engine


def _finish(store: PlatformStore, run_id: str, stage_id: str, result: dict[str, Any]) -> None:
    handle_runner_update({
        "tenant_id": TENANT, "run_key": "rk-start", "status": "succeeded", "result": result, "error": "",
        "metadata": {"line_run_id": run_id, "stage_id": stage_id, "phase": "start"},
    }, store=store)


def _waiting_items(engine: ProductionLineEngine, run_id: str) -> list[dict[str, Any]]:
    run = engine.get_run(run_id)
    assert run["status"] == "waiting" and run["current_stage"] == "pick"
    return next(s for s in run["stages"] if s["stage_id"] == "pick")["output"]["items"]


def _started(store: PlatformStore, chat: _Chat, **gate: Any) -> tuple[ProductionLineEngine, str]:
    engine = _engine(store, **gate)
    run = engine.start("choice-line", variables={}, project_id=PROJECT)
    _finish(store, run["id"], "topic", {"candidates": _topics("desk", "lamp", "chair")})
    return engine, run["id"]


def test_the_choice_message_lists_numbered_options_and_its_buttons(store, scheduled, chat) -> None:
    _started(store, chat, **ACTIONS)
    request = chat.sent[-1]
    assert "1. Why desk?" in request["text"] and "3. Why chair?" in request["text"]
    assert request["submit"]["choice_actions"] == {"drop": "Drop", "regenerate": "New options (1/2)"}
    assert request["submit"]["payload"]["line_run_id"]


def test_a_choice_without_actions_says_what_it_is_for_and_lists_nothing(store, scheduled, chat) -> None:
    _started(store, chat)
    request = chat.sent[-1]
    assert request["text"] == ("👉 Choose one: pick\nLine: Daily\n\n"
                               "What it is for: the run is waiting, and it goes on with the option you tap.")
    assert "choice_actions" not in request["submit"]


def test_a_dropped_option_leaves_the_choice_and_is_kept_in_the_run(store, scheduled, chat) -> None:
    engine, run_id = _started(store, chat, **ACTIONS)
    engine.choice_drop(run_id, 1, choice_session_id="chc_1")
    assert [item["topic_query"] for item in _waiting_items(engine, run_id)] == ["desk", "chair"]
    dropped = engine.get_run(run_id)["context"]["vars"]["choice_dropped"]["pick"]
    assert dropped == [{"topic_query": "lamp", "label": "Why lamp?"}]  # keep_fields only, no brief
    assert chat.superseded == ["chc_1"]
    resent = chat.sent[-1]
    assert [option["label"] for option in resent["options"]] == ["Why desk?", "Why chair?"]
    assert "Dropped so far: Why lamp?" in resent["text"]
    picked = engine.continue_run(run_id, value={"choice": resent["options"][1]["key"]}, decision_source="telegram")
    assert picked["current_stage"] == "after"
    assert engine.get_run(run_id)["context"]["vars"]["choice_dropped"]["pick"][0]["topic_query"] == "lamp"


def test_new_options_rerun_the_producer_with_the_shown_ones_as_notes(store, scheduled, chat) -> None:
    engine, run_id = _started(store, chat, **ACTIONS)
    engine.choice_drop(run_id, 0)
    engine.choice_regenerate(run_id, choice_session_id="chc_2")
    run = engine.get_run(run_id)
    assert run["current_stage"] == "topic" and scheduled[-1] == "topic"
    note = run["context"]["review_feedback"]["topic"][-1]
    assert "completely new options" in note and "lamp" in note and "chair" in note and "desk" in note
    assert "long brief" not in note
    assert "chc_2" in chat.superseded
    _finish(store, run_id, "topic", {"candidates": _topics("shelf", "door")})
    assert [item["topic_query"] for item in _waiting_items(engine, run_id)] == ["shelf", "door"]
    assert chat.sent[-1]["submit"]["choice_actions"]["regenerate"] == "New options (2/2)"
    # The dropped option is still on record after the re-run.
    assert engine.get_run(run_id)["context"]["vars"]["choice_dropped"]["pick"][0]["topic_query"] == "desk"


def test_new_options_stop_at_the_gates_maximum(store, scheduled, chat) -> None:
    engine, run_id = _started(store, chat, drop=True, regenerate={"rerun_from": "topic", "max": 1})
    engine.choice_regenerate(run_id)
    _finish(store, run_id, "topic", {"candidates": _topics("shelf")})
    assert "regenerate" not in chat.sent[-1]["submit"]["choice_actions"]
    with pytest.raises(PlatformConflictError):
        engine.choice_regenerate(run_id)
    assert _waiting_items(engine, run_id)[0]["topic_query"] == "shelf"


def test_dropping_the_last_option_asks_for_new_ones(store, scheduled, chat) -> None:
    engine, run_id = _started(store, chat, **ACTIONS)
    for _ in range(3):
        engine.choice_drop(run_id, 0)
    run = engine.get_run(run_id)
    assert run["current_stage"] == "topic"
    assert len(run["context"]["vars"]["choice_dropped"]["pick"]) == 3


def test_a_gate_without_the_actions_refuses_them(store, scheduled, chat) -> None:
    engine, run_id = _started(store, chat)
    with pytest.raises(PlatformConflictError):
        engine.choice_drop(run_id, 0)
    with pytest.raises(PlatformConflictError):
        engine.choice_regenerate(run_id)


def test_actions_need_a_run_waiting_at_the_choice(store, scheduled, chat) -> None:
    engine, run_id = _started(store, chat, **ACTIONS)
    engine.continue_run(run_id, value={"choice": chat.sent[-1]["options"][0]["key"]})
    with pytest.raises(PlatformConflictError):
        engine.choice_drop(run_id, 0)
    with pytest.raises(PlatformConflictError):
        engine.choice_regenerate(run_id)


@pytest.mark.parametrize("gate", [
    {"regenerate": {"rerun_from": "pick"}},
    {"regenerate": {"rerun_from": "nowhere"}},
    {"regenerate": {"rerun_from": "topic", "max": 9}},
    {"regenerate": {"rerun_from": "topic", "extra": 1}},
    {"drop": {"keep_fields": []}},
    {"drop": "yes"},
])
def test_bad_action_settings_are_refused(gate: dict[str, Any]) -> None:
    with pytest.raises(PlatformValidationError):
        validate_definition({"stages": _stages(**gate)}, operation_directory=OPERATIONS)


def test_regenerate_cannot_cross_another_decision() -> None:
    stages = _stages(regenerate={"rerun_from": "topic"})
    stages.insert(1, {"id": "check", "kind": "gate:review", "items_template": []})
    with pytest.raises(PlatformValidationError):
        validate_definition({"stages": stages}, operation_directory=OPERATIONS)


def test_good_action_settings_are_accepted() -> None:
    validate_definition({"stages": _stages(**ACTIONS)}, operation_directory=OPERATIONS)
    validate_definition({"stages": _stages(drop=True, regenerate={"rerun_from": "topic", "label": "Other topics"})},
                        operation_directory=OPERATIONS)


# ------------------------------------------------------------------ Telegram buttons

@pytest.fixture
def channel_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(tmp_path / "choices.sqlite3")
        db.row_factory = sqlite3.Row
        db.executescript(choice_channel._SCHEMA_SQL)
        return db

    monkeypatch.setattr(choice_channel, "_db", connect)
    return connect


def _sent_buttons(monkeypatch: pytest.MonkeyPatch, actions: dict[str, str] | None) -> tuple[str, list[tuple[str, str]]]:
    from app.services import interaction_channels
    from app.services.interaction_channels import SendResult

    sent: list[Any] = []

    class _Adapter:
        async def send_message(self, *, connection: Any, chat_ref: str, message: Any) -> SendResult:
            sent.append(message)
            return SendResult(ok=True, external_message_id="m1")

    class _Registry:
        def get(self, _name: str) -> _Adapter:
            return _Adapter()

    monkeypatch.setattr(interaction_channels, "default_registry", lambda: _Registry())
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_a: ({"id": "conn"}, "chat-1"))
    submit: dict[str, Any] = {"contract": "lynewright.production.lines", "operation": "continue",
                              "payload": {"line_run_id": "run-1"}}
    if actions:
        submit["choice_actions"] = actions
    session_id = choice_channel.request_choice(
        tenant_id="t", project_id="p", set_key="gate", title="Line", text="Pick",
        options=[{"key": {"label": "A"}, "label": "A"}, {"key": {"label": "B"}, "label": "B"}],
        submit=submit, allow_none=False, background=False,
    )["session_id"]
    return session_id, list(sent[-1].buttons)


def test_actions_add_drop_and_new_option_buttons(channel_db, monkeypatch) -> None:
    session_id, buttons = _sent_buttons(monkeypatch, {"drop": "Drop", "regenerate": "New options (1/3)"})
    labels = [label for label, _data in buttons]
    assert labels[:2] == ["1. A", "2. B"]
    assert labels[2:4] == ["\u2716 Drop 1", "\u2716 Drop 2"]
    assert labels[4] == "\U0001F504 New options (1/3)"
    assert [data for _l, data in buttons][2:] == [f"c:d:{session_id}:0", f"c:d:{session_id}:1", f"c:g:{session_id}"]
    assert all(len(data) <= 64 for _l, data in buttons)


def test_without_actions_the_buttons_are_unchanged(channel_db, monkeypatch) -> None:
    session_id, buttons = _sent_buttons(monkeypatch, None)
    assert buttons == [("A", f"c:p:{session_id}:0"), ("B", f"c:p:{session_id}:1")]


def test_drop_and_regenerate_from_telegram_reach_the_engine(channel_db, monkeypatch) -> None:
    session_id, _buttons = _sent_buttons(monkeypatch, {"drop": "Drop", "regenerate": "New options (1/3)"})
    calls: list[tuple[str, Any]] = []

    class _Engine:
        def __init__(self, **_k: Any) -> None:
            pass

        def get_run(self, run_id: str) -> dict[str, Any]:
            return {"current_stage": "pick", "stages": [
                {"stage_id": "pick", "output": {"items": [{"label": "B"}, {"label": "A"}]}}]}

        def choice_drop(self, run_id: str, index: int, **kwargs: Any) -> None:
            calls.append(("drop", (run_id, index, kwargs["choice_session_id"])))

        def choice_regenerate(self, run_id: str, **kwargs: Any) -> None:
            calls.append(("regenerate", (run_id, kwargs["choice_session_id"])))

    from app.services import line_engine

    monkeypatch.setattr(line_engine, "ProductionLineEngine", _Engine)
    link = {"tenant_id": "t", "id": "link-1", "external_user_id": "42"}
    done = choice_channel.drop(session_id=session_id, index=0, link=link)
    # Button 1 is "A", which the gate now holds at position 1.
    assert calls[-1] == ("drop", ("run-1", 1, session_id))
    assert "Dropped: A" in choice_channel.picked_text(done["result"])
    with pytest.raises(choice_channel.ChoiceError):  # the message was replaced by a new one
        choice_channel.regenerate(session_id=session_id, link=link)

    second, _ = _sent_buttons(monkeypatch, {"regenerate": "New options (1/3)"})
    choice_channel.regenerate(session_id=second, link=link)
    assert calls[-1] == ("regenerate", ("run-1", second))
    with pytest.raises(choice_channel.ChoiceError):
        third, _ = _sent_buttons(monkeypatch, {"regenerate": "New options (1/3)"})
        choice_channel.drop(session_id=third, index=0, link=link)  # this choice offers no drop
