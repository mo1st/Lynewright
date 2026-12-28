"""One tap in Telegram: its own time to answer and to use, used once, bound to one item and one assistant."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from app.database import get_db_path, init_db
from app.services import interaction_actions, mcp_human_approval as approvals, runtime_limits, telegram_updates
from app.services.interaction_conversations import ensure_conversation
from app.services.interaction_schema import init_interaction_schema
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformConflictError, PlatformOperationError, PlatformStore, PlatformValidationError

TENANT, PROJECT, CHAT = "ten_default", "demo-project", "chat-77001"
TOOL = "lines.delete"
SUBJECT = {"line_id": "daily", "revision": 3}


def database():
    db = sqlite3.connect(get_db_path())
    db.row_factory = sqlite3.Row
    return db


class Telegram:
    """A linked chat with the real store, the real buttons and the real tap handler; only the network is replaced."""

    def __init__(self, monkeypatch):
        self.sent: list[SimpleNamespace] = []
        self.edited: list[str] = []
        self.toasts: list[str] = []
        self.fail_with: str = ""
        link = ("lnk_a", TENANT, PROJECT, "conn_a", "5")
        with database() as db:
            init_interaction_schema(db)
            db.execute("INSERT INTO interaction_connections(id,tenant_id,project_id,channel_type) VALUES('conn_a',?,?,'telegram')",
                       (TENANT, PROJECT))
            db.execute("INSERT INTO interaction_channel_links(id,tenant_id,project_id,user_id,connection_id,channel_type,external_user_id) "
                       "VALUES(?,?,?,1,?,'telegram',?)", link)
        self.connection = {"id": "conn_a", "tenant_id": TENANT, "project_id": PROJECT, "channel_type": "telegram"}
        self.conversation = ensure_conversation(connection=self.connection, external_chat_id=CHAT, link_id="lnk_a")
        registry = SimpleNamespace(get=lambda _type: self)
        monkeypatch.setattr(interaction_actions, "default_registry", lambda: registry)
        monkeypatch.setattr(telegram_updates, "default_registry", lambda: registry)
        monkeypatch.setattr("app.services.interaction_channels.default_registry", lambda: registry)

    async def send_message(self, *, connection, chat_ref, message):
        if self.fail_with:
            return SimpleNamespace(ok=False, detail=self.fail_with, external_message_id="")
        self.sent.append(message)
        return SimpleNamespace(ok=True, detail="", external_message_id=str(100 + len(self.sent)))

    async def answer_action_prompt(self, *, connection, prompt_ref, outcome):
        self.edited.append(f"{prompt_ref} {outcome}")

    def supports(self, _capability):
        return False

    def client_for(self, _connection):
        async def answer_callback_query(_id, text="", show_alert=False):
            self.toasts.append(text)
        return SimpleNamespace(answer_callback_query=answer_callback_query)

    def tap(self, action_id, decision="approve"):
        return asyncio.run(telegram_updates._handle_callback_query(connection=self.connection, query={
            "id": "cb", "data": interaction_actions.encode_callback_data(action_id, decision), "from": {"id": 5}}))


@pytest.fixture
def telegram(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "approvals.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_WORK_WATCH_INTERVAL_SECONDS", "0.02")
    init_db()
    return Telegram(monkeypatch)


def person(client_id="client-a", **changed):
    return CapabilityActor(**{"client_id": client_id, "name": "Helper", "client_type": "mcp", "permission_mode": "custom",
                              "granted_capabilities": frozenset({"reviews:read", "lines:delete"}), "tenant_id": TENANT,
                              "project_ids": (PROJECT,), **changed})


def ask(subject=None, *, tool=TOOL, actor=None, channel="telegram", context=None, summary="Delete this line?", **more):
    return asyncio.run(approvals.request_human_approval(
        context=context, actor=actor or person(), tool_name=tool, project_id=PROJECT, subject=subject or SUBJECT,
        prompt="p", telegram_summary=summary, channel=channel, **more))


def use(result, *, tool=TOOL, action=None, started=True):
    """What the MCP server does with an answer: run the action under the claim."""
    ran = []

    async def run():
        if started:
            approvals.note_action_started()
        ran.append(1)
        return await action() if action else {"status": "deleted"}

    done = asyncio.run(approvals.use_approval_once(result["claim"], tool_name=tool, action=run))
    return done, len(ran)


def row(action_id):
    with database() as db:
        return dict(db.execute("SELECT * FROM interaction_actions WHERE id=?", (action_id,)).fetchone())


def change(action_id, **fields):
    with database() as db:
        db.execute(f"UPDATE interaction_actions SET {','.join(f'{name}=?' for name in fields)} WHERE id=?",
                   (*fields.values(), action_id))


def later(action_id, seconds):
    """Move everything about this question into the past."""
    with database() as db:
        db.execute("""UPDATE interaction_actions SET expires_at_epoch=expires_at_epoch-:s,resolved_at_epoch=resolved_at_epoch-:s,
                      told_at_epoch=told_at_epoch-:s,claimed_at_epoch=claimed_at_epoch-:s,consumed_at_epoch=consumed_at_epoch-:s,
                      created_at=datetime(created_at,'-'||:s||' seconds'),resolved_at=datetime(resolved_at,'-'||:s||' seconds')
                      WHERE id=:id""", {"s": seconds, "id": action_id})


# ---- time to answer, time to use


def test_the_two_times_are_separate_configured_and_stated(telegram):
    action_id = ask()["action_id"]
    assert telegram.sent[0].text.startswith("This question is open for 30 minutes. Approve allows it once, within 1 hour after your tap.")
    assert row(action_id)["expires_at_epoch"] == pytest.approx(time.time() + 1800, abs=5)
    later(action_id, 1700)  # Far beyond the old fixed ten minutes.
    telegram.tap(action_id)
    assert telegram.toasts == ["Approved"]
    assert row(action_id)["expires_at_epoch"] == pytest.approx(time.time() + 3600, abs=5)
    later(action_id, 3500)
    assert ask()["status"] == "approved"

    runtime_limits.update({"approval_open_minutes": 5, "approval_use_minutes": 90}, actor="admin")
    other = ask({"line_id": "other"})
    assert "open for 5 minutes. Approve allows it once, within 90 minutes" in telegram.sent[1].text
    assert row(other["action_id"])["expires_at_epoch"] == pytest.approx(time.time() + 300, abs=5)


def test_a_late_answer_and_a_late_use_change_nothing(telegram):
    first = ask()["action_id"]
    later(first, 1801)
    telegram.tap(first)
    assert "expired" in telegram.toasts[0] and row(first)["status"] == "expired"

    second = ask()["action_id"]
    assert second != first and "got no answer in time" in telegram.sent[1].text
    telegram.tap(second)
    known = ask()
    later(second, 3601)
    later(first, 3601)
    done, ran = use(known)  # Decided in time, but the use came too late.
    assert done["status"] == "approval_already_used" and ran == 0
    again = ask()
    assert again["status"] == "awaiting_telegram_approval" and again["action_id"] != second
    assert "was not used in time" in telegram.sent[2].text


def test_the_time_promised_in_the_message_is_kept_when_the_setting_changes(telegram):
    action_id = ask()["action_id"]
    runtime_limits.update({"approval_use_minutes": 1}, actor="admin")
    telegram.tap(action_id)
    assert row(action_id)["expires_at_epoch"] == pytest.approx(time.time() + 3600, abs=5)


def test_a_server_file_change_keeps_its_own_shorter_limit(telegram):
    from app.services.vps_access.approvals import MAX_APPROVAL_AGE_SECONDS

    action_id = ask({"patch_id": "vpsp_" + "1" * 24, "content_hash": "d" * 64}, tool="vps.patch.promote")["action_id"]
    assert "once, within 15 minutes" in telegram.sent[0].text
    telegram.tap(action_id)
    assert row(action_id)["expires_at_epoch"] == pytest.approx(time.time() + MAX_APPROVAL_AGE_SECONDS, abs=5)


@pytest.mark.parametrize("key,bad", [("approval_open_minutes", 1), ("approval_open_minutes", 1441), ("approval_use_minutes", 0),
                                     ("approval_use_minutes", 721), ("approval_auto_decline_seconds", 61)])
def test_the_settings_are_bounded(telegram, key, bad):
    with pytest.raises(PlatformValidationError):
        runtime_limits.update({key: bad}, actor="admin")


# ---- one tap, one use


def test_a_tap_is_used_once_and_a_repeat_asks_again_with_a_warning(telegram):
    action_id = ask()["action_id"]
    telegram.tap(action_id)
    first, second = ask(), ask()  # Two calls saw the same answer.
    assert use(first) == ({"status": "deleted"}, 1)
    done, ran = use(second)
    assert done["status"] == "approval_already_used" and ran == 0
    again = ask()
    assert again["status"] == "awaiting_telegram_approval" and again["action_id"] != action_id
    assert "You approved this same request less than a minute ago. It was done." in telegram.sent[1].text
    # An older release that is put back reads the same row and must not reuse it either.
    assert row(action_id)["expires_at_epoch"] <= time.time()


def test_two_calls_at_the_same_moment_run_the_action_once(telegram):
    telegram.tap(ask()["action_id"])
    known, ran, barrier = ask(), [], threading.Barrier(8)

    def call():
        async def action():
            ran.append(1)
            await asyncio.sleep(0.05)
            return "done"
        barrier.wait()
        results.append(asyncio.run(approvals.use_approval_once(known["claim"], tool_name=TOOL, action=action)))

    results: list = []
    threads = [threading.Thread(target=call) for _ in range(8)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert ran == [1] and results.count("done") == 1
    assert sum(isinstance(item, dict) and item["status"] == "approval_already_used" for item in results) == 7


def test_two_calls_at_the_same_moment_send_one_question(telegram):
    barrier, found = threading.Barrier(6), []

    def call():
        barrier.wait()
        found.append(ask()["action_id"])

    threads = [threading.Thread(target=call) for _ in range(6)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(found) == 6 and len(set(found)) == 1 and len(telegram.sent) == 1


def test_the_look_and_the_insert_are_one_step(telegram, monkeypatch):
    def slow_dumps(value, **options):  # Runs between the two; without one step every caller would insert its own row.
        time.sleep(0.05)
        return json.dumps(value, **options)

    monkeypatch.setattr(interaction_actions, "json", SimpleNamespace(dumps=slow_dumps, loads=json.loads))
    barrier, found = threading.Barrier(4), []

    def create():
        barrier.wait()
        found.append(interaction_actions.create_action(
            tenant_id=TENANT, project_id=PROJECT, conversation_id=telegram.conversation["id"], payload_ref="{}", summary="s",
            ttl_seconds=600, request_key="one-item", client_id="client-a", tool_name=TOOL))

    threads = [threading.Thread(target=create) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len({item["id"] for item in found}) == 1 and sum(bool(item.get("reused")) for item in found) == 3


@pytest.mark.parametrize("error,started,reusable", [
    (RuntimeError("no connection"), False, True),          # It never began.
    (PlatformValidationError("wrong value"), True, True),   # Refused before any change.
    (PlatformConflictError("busy"), True, True),
    (PlatformOperationError("broke half way"), True, False),
    (RuntimeError("unknown"), True, False),
    (asyncio.CancelledError(), True, False),
])
def test_only_a_failure_that_did_nothing_gives_the_tap_back(telegram, error, started, reusable):
    action_id = ask()["action_id"]
    telegram.tap(action_id)

    async def broken():
        raise error

    with pytest.raises(type(error)):
        use(ask(), action=broken, started=started)
    again = ask()
    assert (again["status"] == "approved") is reusable
    if not reusable:
        assert again["action_id"] != action_id and "⚠️ You approved this same request" in telegram.sent[1].text


def test_a_publication_that_failed_in_any_way_is_never_repeated_with_the_same_tap(telegram):
    action_id = ask(tool="social.publish.now")["action_id"]
    telegram.tap(action_id)

    async def broken():
        raise PlatformValidationError("The platform said no.")

    with pytest.raises(PlatformValidationError):
        use(ask(tool="social.publish.now"), tool="social.publish.now", action=broken)
    assert row(action_id)["use_outcome"] == "failed" and ask(tool="social.publish.now")["action_id"] != action_id


def test_a_server_writer_that_was_not_reached_gives_the_tap_back(telegram):
    subject, tool = {"patch_id": "vpsp_" + "1" * 24, "content_hash": "d" * 64}, "vps.patch.promote"
    action_id = ask(subject, tool=tool)["action_id"]
    telegram.tap(action_id)

    async def answer(error):
        return {"error": error}

    use(ask(subject, tool=tool), tool=tool, action=lambda: answer("writer_unavailable"))
    assert ask(subject, tool=tool)["status"] == "approved"
    use(ask(subject, tool=tool), tool=tool, action=lambda: answer("no_answer_yet"))
    assert ask(subject, tool=tool)["action_id"] != action_id


def test_a_restart_in_the_middle_never_repeats_the_action(telegram):
    action_id = ask()["action_id"]
    telegram.tap(action_id)
    assert interaction_actions.claim_action(tenant_id=TENANT, action_id=action_id)  # The process dies here.
    assert ask()["status"] == "approval_in_use" and len(telegram.sent) == 1
    later(action_id, approvals.CLAIM_STALE_SECONDS + 1)
    again = ask()
    assert again["status"] == "awaiting_telegram_approval" and "It may be done already." in telegram.sent[1].text


def test_a_decision_belongs_to_one_item_tool_project_and_assistant(telegram):
    telegram.tap(ask()["action_id"])
    for other in (ask({**SUBJECT, "revision": 4}), ask(tool="automation.delete_rule"), ask(actor=person("client-b"))):
        assert other["status"] == "awaiting_telegram_approval"
    key = {"tool_name": TOOL, "actor": person(), "subject": SUBJECT}
    assert approvals._approval_key(project_id="one", **key) != approvals._approval_key(project_id="two", **key)
    assert ask()["status"] == "approved"


def test_the_claim_needs_the_right_workspace(telegram):
    telegram.tap(ask()["action_id"])
    action_id = ask()["action_id"]
    assert interaction_actions.claim_action(tenant_id="ten_other", action_id=action_id) is None
    token = interaction_actions.claim_action(tenant_id=TENANT, action_id=action_id)
    assert not interaction_actions.release_action(action_id=action_id, token="wrong") and not interaction_actions.release_action(
        action_id=action_id, token="")
    assert interaction_actions.consume_action(action_id=action_id, token=token, outcome="done")
    assert not interaction_actions.release_action(action_id=action_id, token=token)


# ---- refusals


def test_a_refusal_has_no_invented_reason_and_can_be_asked_again_after_the_pause(telegram):
    action_id = ask()["action_id"]
    telegram.tap(action_id, "reject")
    first = ask()
    assert first["status"] == "rejected" and first["reason"] == "" and CHAT not in json.dumps(first)
    assert ask()["status"] == "rejected" and len(telegram.sent) == 1  # Still in the pause.
    later(action_id, 601)
    again = ask()
    assert again["status"] == "awaiting_telegram_approval" and again["action_id"] != action_id
    assert "You refused this same request 10 minutes ago." in telegram.sent[1].text


def test_an_old_refusal_is_told_once_before_it_can_be_asked_again(telegram):
    action_id = ask()["action_id"]
    telegram.tap(action_id, "reject")
    later(action_id, 86_400)
    assert ask()["action_id"] == action_id  # The assistant had not heard it yet.
    assert ask()["action_id"] != action_id


def test_the_message_loses_its_buttons_after_a_tap(telegram):
    telegram.tap(ask()["action_id"], "reject")
    assert telegram.edited[0].startswith(f"{CHAT}:101 ❌ Refused")


# ---- requests of the previous release


def legacy(status="pending", *, note=f"prompt:{CHAT}:900", expires=None, client_id="client-a", **fields):
    """A row exactly as the previous release wrote it, in a table without the new columns' values."""
    key = approvals._approval_key(tool_name=TOOL, actor=person(client_id), project_id=PROJECT, subject=SUBJECT)
    payload = json.dumps({"kind": "mcp_human_approval", "key": key, "tool": TOOL, "client_id": client_id}, separators=(",", ":"))
    with database() as db:
        conversation = db.execute("SELECT id FROM interaction_conversations").fetchone()[0]
        db.execute("""INSERT INTO interaction_actions(id,tenant_id,project_id,conversation_id,action_type,decision_options_json,
                      payload_ref,summary,status,expires_at_epoch,resolution_note) VALUES('iax_old',?,?,?,'approval',
                      '["approve","reject"]',?,'Delete?',?,?,?)""",
                   (TENANT, PROJECT, conversation, payload, status, expires or time.time() + 300, note))
    if fields:
        change("iax_old", **fields)
    return "iax_old"


def test_a_question_of_the_previous_release_still_works(telegram):
    action_id = legacy()
    assert ask()["action_id"] == action_id and telegram.sent == []
    telegram.tap(action_id)
    assert telegram.edited[0].startswith(f"{CHAT}:900 ✅ Approved")
    assert row(action_id)["expires_at_epoch"] == pytest.approx(time.time() + 3600, abs=5)
    assert use(ask())[1] == 1 and ask()["action_id"] != action_id


def test_answers_of_the_previous_release_keep_their_meaning(telegram):
    legacy("approved", resolved_by="lnk_a", resolved_via="telegram")
    assert ask()["status"] == "approved"
    change("iax_old", status="rejected")
    refused = ask()
    assert refused["status"] == "rejected" and refused["reason"] == "" and CHAT not in json.dumps(refused)


def test_an_older_database_gets_the_columns_and_the_older_code_still_writes(telegram):
    with database() as db:
        for name in ("request", "client", "resolved"):
            db.execute(f"DROP INDEX idx_interaction_actions_{name}")
        for name in ("prompt_ref", "request_key", "client_id", "tool_name", "telegram_only", "use_seconds", "resolved_at_epoch",
                     "told_at_epoch", "claim_token", "claimed_at_epoch", "consumed_at_epoch", "use_outcome"):
            db.execute(f"ALTER TABLE interaction_actions DROP COLUMN {name}")
        db.execute("DROP TABLE approval_preferences")
    legacy()  # An insert without any new column, before and after the upgrade.
    telegram.tap("iax_old")
    assert ask()["status"] == "approved"
    with database() as db:
        db.execute("DELETE FROM interaction_actions")
        db.execute("ALTER TABLE interaction_actions DROP COLUMN told_at_epoch")
    legacy()
    with database() as db:  # Refused long before the upgrade: the assistant knows that, so this is a new question.
        db.execute("UPDATE interaction_actions SET status='rejected',resolved_at=datetime('now','-1 day')")
    assert ask()["status"] == "awaiting_telegram_approval"
    with database() as db:
        db.execute("DELETE FROM interaction_actions")
    legacy()
    assert ask()["action_id"] == "iax_old"


# ---- delivery


def test_a_question_that_was_recorded_but_never_sent_is_sent_later_as_the_same_question(telegram):
    action_id = ask()["action_id"]
    change(action_id, prompt_ref="")
    assert ask()["action_id"] == action_id and len(telegram.sent) == 1  # It may still be on its way.
    later(action_id, 90)
    assert ask()["action_id"] == action_id and len(telegram.sent) == 2
    assert row(action_id)["prompt_ref"] and row(action_id)["expires_at_epoch"] == pytest.approx(time.time() + 1800, abs=5)


def test_a_failed_delivery_is_not_an_answer(telegram):
    telegram.fail_with = "chat not found"
    assert ask()["status"] == "approval_unavailable"
    telegram.fail_with = ""
    assert ask()["status"] == "awaiting_telegram_approval"


# ---- other ways into the same table


def message(telegram, text):
    return asyncio.run(telegram_updates._handle_message(connection=telegram.connection, message={
        "message_id": 1, "text": text, "from": {"id": 5}, "chat": {"id": CHAT, "type": "private"}}))


def test_plain_text_never_answers_or_withdraws_an_assistants_question(telegram, monkeypatch):
    monkeypatch.setattr(telegram_updates, "_reply", lambda **_kw: asyncio.sleep(0))
    action_id = ask()["action_id"]
    with database() as db:
        db.execute("UPDATE interaction_conversations SET run_state='waiting_approval',active_run_id='run-1'")
    message(telegram, "yes")
    assert row(action_id)["status"] == "pending"
    message(telegram, "/new")
    assert row(action_id)["status"] == "pending"


def build_request(telegram, monkeypatch, approve):
    from app.services.source_builds import SourceBuilds

    monkeypatch.setattr(SourceBuilds, "__init__", lambda self, **_kw: None)
    monkeypatch.setattr(SourceBuilds, "approve", approve)
    subject = {"build_id": "bld_" + "1" * 32, "intent_hash": "a" * 64}
    action_id = ask(subject, tool="source_builds.approve")["action_id"]
    return subject, action_id


def test_a_build_queued_by_the_tap_uses_the_tap_up(telegram, monkeypatch):
    calls = []
    subject, action_id = build_request(telegram, monkeypatch, lambda self, *a, **k: calls.append(a) or {"state": "queued"})
    telegram.tap(action_id)
    assert telegram.toasts == ["Approved; source build queued"] and len(calls) == 1
    assert row(action_id)["use_outcome"] == "done" and ask(subject, tool="source_builds.approve")["action_id"] != action_id


def test_a_build_that_could_not_be_queued_leaves_the_tap_for_the_assistant(telegram, monkeypatch):
    def busy(self, *_args, **_kw):
        raise PlatformConflictError("This source worker already has an active build.")
    from app.services.source_builds import SourceBuilds

    monkeypatch.setattr(SourceBuilds, "get", lambda self, *a, **k: {"state": "awaiting_approval", "expires_at": time.time() + 60})
    subject, action_id = build_request(telegram, monkeypatch, busy)
    telegram.tap(action_id)
    assert "build not queued" in telegram.toasts[0] and ask(subject, tool="source_builds.approve")["status"] == "approved"


def test_a_tap_after_the_builds_own_window_renews_it_like_the_tool_does(telegram, monkeypatch):
    from app.services.source_builds import SourceBuilds

    window = {"until": time.time() - 1}

    def approve(self, *_args, **_kw):
        if window["until"] < time.time():
            raise PlatformConflictError("Source build approval is expired or no longer pending.")
        return {"state": "queued"}
    monkeypatch.setattr(SourceBuilds, "get", lambda self, *a, **k: {"state": "awaiting_approval", "expires_at": window["until"]})
    monkeypatch.setattr(SourceBuilds, "refresh_approval_window", lambda self, *a, **k: window.update(until=time.time() + 600))
    _, action_id = build_request(telegram, monkeypatch, approve)
    telegram.tap(action_id)
    assert telegram.toasts == ["Approved; source build queued"]


# ---- the whole way through the MCP server


def test_the_server_uses_a_tap_once_for_the_real_tool(telegram, monkeypatch):
    from app import mcp_server
    from app.services.tool_models import CoreToolDefinition

    registry, runs = mcp_server.MCPToolRegistry(PlatformStore()), []
    tool = "environments.create"
    registry.register_tool(CoreToolDefinition(
        name=tool, capability="environments:create", risk_class="SAFE_OPERATION",
        handler=lambda _actor, args: runs.append(approvals.current_human_approval()["approved_by"]) or {"status": "created"}))
    actor = person(client_type="mcp-oauth", granted_capabilities=frozenset({"environments:create"}))
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    context = SimpleNamespace(session=SimpleNamespace(client_params=None))

    def call():
        return asyncio.run(mcp_server._invoke_with_human_approval(registry, tool, {"name": "Clean test"}, context))

    first = call()
    assert first["status"] == "awaiting_telegram_approval" and "approvals.get" in first["next_step"] and "claim" not in first
    telegram.tap(first["action_id"])
    assert call() == {"status": "created"} and runs == ["telegram:lnk_a"]
    assert call()["status"] == "awaiting_telegram_approval" and len(runs) == 1
