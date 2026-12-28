"""A failure message lost by a restart or a Telegram outage is sent again, but not for ever."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import choice_channel, notification_gateway, run_failure_channel as rfc
from app.services.platform_services import PlatformNotFoundError

TENANT, PROJECT = "ten_resend", "resend-project"


@pytest.fixture()
def chat(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "failures.sqlite"

    def connect() -> sqlite3.Connection:
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return db

    monkeypatch.setattr(rfc, "get_connection", connect)
    monkeypatch.setattr(rfc, "init_db", lambda: None)
    monkeypatch.setattr(rfc, "log_event", lambda **_: None)
    monkeypatch.setattr(choice_channel, "log_event", lambda **_: None)
    monkeypatch.setattr(choice_channel, "_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda *_: ({"id": "conn"}, "42"))
    switched_off: list[str] = []
    monkeypatch.setattr(notification_gateway, "is_switched_off", lambda **k: k["event_class"] in switched_off)
    runs: dict[str, str] = {}

    class Engine:
        def __init__(self, **_: Any) -> None:
            pass

        def _run_row(self, run_id: str) -> dict[str, str]:
            if run_id not in runs:
                raise PlatformNotFoundError("gone")
            return {"status": runs[run_id]}

    monkeypatch.setattr("app.services.line_engine.ProductionLineEngine", Engine)
    state = SimpleNamespace(up=False, sent=[], runs=runs, switched_off=switched_off)

    class Adapter:
        async def send_message(self, *, connection: Any, chat_ref: str, message: Any) -> Any:
            if not state.up:
                return SimpleNamespace(ok=False, detail="Bad gateway 502", external_message_id="")
            state.sent.append(message)
            return SimpleNamespace(ok=True, detail="", external_message_id="7")

    monkeypatch.setattr("app.services.interaction_channels.default_registry",
                        lambda: SimpleNamespace(get=lambda _name: Adapter()))

    def fail(run_id: str = "run-1", key: str = "a") -> str:
        runs[run_id] = "failed"
        return rfc.notify_line_failure(tenant_id=TENANT, project_id=PROJECT, run_id=run_id, stage_id="render",
                                       failure_key=f"{run_id}:{key}", text=f"Run stopped {key}")

    def rows() -> list[dict[str, Any]]:
        db = connect()
        found = [dict(row) for row in db.execute("SELECT * FROM run_failure_sessions ORDER BY rowid").fetchall()]
        db.close()
        return found

    def pass_time(seconds: int) -> None:
        db = connect()
        db.execute("UPDATE run_failure_sessions SET created_at=datetime(created_at,?), updated_at=datetime(updated_at,?)",
                   (f"-{seconds} seconds", f"-{seconds} seconds"))
        db.commit()
        db.close()

    def execute(sql: str) -> None:
        db = connect()
        db.execute(sql)
        db.commit()
        db.close()

    state.fail, state.rows, state.pass_time, state.execute = fail, rows, pass_time, execute
    return state


def test_a_message_telegram_did_not_take_arrives_when_telegram_is_back(chat) -> None:
    assert chat.fail() == "send_failed"
    assert rfc.recover_stale_deliveries() == []  # a pause first
    chat.pass_time(61)
    assert [item["status"] for item in rfc.recover_stale_deliveries()] == ["send_failed"]
    assert rfc.recover_stale_deliveries() == []
    chat.up = True
    chat.pass_time(121)
    assert [item["status"] for item in rfc.recover_stale_deliveries()] == ["open"]
    assert len(chat.sent) == 1
    message = chat.sent[0]
    assert message.text.startswith("Run stopped a") and "This message is late" in message.text
    assert [label for label, _ in message.buttons][:1] == ["Retry this step"]  # still actionable
    row = chat.rows()[0]
    assert (row["status"], row["message_id"], row["tries"]) == ("open", "7", 3)
    chat.pass_time(10_000)
    assert rfc.recover_stale_deliveries() == [] and len(chat.sent) == 1


@pytest.mark.parametrize("left_in", ["sending", "delivering"])
def test_a_message_cut_off_by_a_restart_is_sent_by_the_next_sweep(chat, left_in: str) -> None:
    chat.runs["run-1"] = "failed"
    rfc.request_failure_prompt(tenant_id=TENANT, project_id=PROJECT, run_id="run-1", stage_id="render",
                               failure_key="k", text="Run stopped")
    chat.execute(f"UPDATE run_failure_sessions SET status='{left_in}'")
    chat.up = True
    assert rfc.recover_stale_deliveries() == []  # it may still be on its way
    chat.pass_time(130)
    assert [item["status"] for item in rfc.recover_stale_deliveries()] == ["open"]
    assert len(chat.sent) == 1


@pytest.mark.parametrize("reason", ["retried", "deleted", "too_old", "switched_off", "off"])
def test_a_message_that_is_no_longer_useful_is_not_sent(chat, monkeypatch, reason: str) -> None:
    chat.fail()
    chat.up = True
    chat.pass_time(1000)
    if reason == "retried":
        chat.runs["run-1"] = "running"
    elif reason == "deleted":
        chat.runs.clear()
    elif reason == "too_old":
        chat.pass_time(86_400)
    elif reason == "switched_off":
        chat.switched_off.append("run_failed")
    else:
        monkeypatch.setenv("LYNEWRIGHT_FAILURE_MESSAGE_MAX_AGE_SECONDS", "0")
    assert rfc.recover_stale_deliveries() == [] and chat.sent == []
    assert chat.rows()[0]["status"] == "undelivered"


def test_only_the_newest_failure_of_a_run_is_sent(chat) -> None:
    chat.fail(key="first")
    chat.fail(key="second")
    chat.up = True
    chat.pass_time(1000)
    rfc.recover_stale_deliveries()
    assert [message.text.split("\n")[0] for message in chat.sent] == ["Run stopped second"]


def test_the_number_of_tries_is_bounded(chat) -> None:
    chat.fail()
    tries = 0
    for _ in range(800):
        chat.pass_time(120)
        tries += len(rfc.recover_stale_deliveries())
    assert 80 <= tries <= 110 and chat.rows()[0]["status"] == "undelivered"


def test_the_workers_sweep_delivers_both_kinds_of_failure_message(monkeypatch) -> None:
    from app.services import image_review_channel, operator_automation
    from app.workers import runtime_job_worker

    monkeypatch.setattr(image_review_channel, "recover_stale_deliveries", lambda: [])
    monkeypatch.setattr(choice_channel, "recover_stale_deliveries", lambda: [])
    monkeypatch.setattr(rfc, "recover_stale_deliveries", lambda: [{"status": "open"}])
    monkeypatch.setattr(operator_automation, "send_waiting_notices", lambda: ["a", "b"])
    monkeypatch.setattr(runtime_job_worker, "_log", lambda *_a, **_k: None)
    recovered = runtime_job_worker._sweep_stale_review_deliveries_safely("w")
    assert recovered["run_failure_delivery_sweep"] == 1 and recovered["rule_notice_sweep"] == 2
