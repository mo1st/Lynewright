"""The MCP side: mode switch, what a person sees, and how a decision reaches the writer."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

import app.mcp_server as mcp_server
from app.mcp_server import (
    MCPToolRegistry, _ASSISTANT_TOOL_NAMES, _HUMAN_APPROVAL_TOOL_NAMES, _invoke_with_human_approval, _validate_tool_input_size,
)
from app.services import mcp_human_approval as approvals
from app.services.core_tools import CoreToolRuntime
from app.services.mcp_human_approval import bind_human_approval
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformStore, PlatformValidationError
from app.services.vps_access import tools, writer_client
from app.services.vps_access.approvals import seal, sign_receipt
from app.services.vps_access.tools import register_vps_tools, vps_approval_text
from app.tests.vps_writer_support import LINUX, Stack

WRITE_TOOLS = {
    "vps.patch.prepare", "vps.patch.test", "vps.patch.promote", "vps.patch.rollback", "vps.patch.get", "vps.patch.list",
    "vps.service.prepare_action", "vps.service.apply_approved_action", "vps.service.get_action",
}
APPROVE = {"status": "approved", "decision": "approve", "approved_by": "ada", "action_id": "iax_9"}
APPROVED = {"vps.patch.promote", "vps.patch.rollback", "vps.service.apply_approved_action"}
ACTOR = CapabilityActor(
    client_id="c1", name="Assistant", client_type="mcp", permission_mode="custom",
    granted_capabilities=frozenset({"vps:read", "vps:write", "vps:service"}), tenant_id="ten_default", project_ids=("project-1",))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("LYNEWRIGHT_VPS_READER_SOCKET", "LYNEWRIGHT_VPS_WRITER_SOCKET", "LYNEWRIGHT_VPS_MODE", "LYNEWRIGHT_SOCIAL_DIRECT",
                 "LYNEWRIGHT_VPS_APPROVAL_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)


def _store(tmp_path) -> PlatformStore:
    return PlatformStore(connection_factory=lambda: sqlite3.connect(tmp_path / "platform.sqlite3", check_same_thread=False))


def _tools(monkeypatch, **environment) -> dict:
    for name, value in environment.items():
        monkeypatch.setenv("LYNEWRIGHT_VPS_" + name, value)
    runtime = CoreToolRuntime()
    register_vps_tools(runtime)
    return {item.name: item for item in runtime.definitions()}


@pytest.mark.parametrize("environment", [
    {"WRITER_SOCKET": "/run/w.sock"}, {"MODE": "readonly", "WRITER_SOCKET": "/run/w.sock"}, {"MODE": "managed"},
    {"MODE": "managed", "WRITER_SOCKET": "  "},
])
def test_write_tools_need_the_mode_and_the_socket(monkeypatch, environment) -> None:
    assert _tools(monkeypatch, **environment) == {}
    with pytest.raises(ValueError, match="readonly mode"):
        tools.vps_approval_subject(None, "vps.patch.promote", {"prepared_id": "x"})


def test_managed_mode_keeps_the_reader_tools_unchanged(monkeypatch) -> None:
    before = _tools(monkeypatch, READER_SOCKET="/run/r.sock")
    after = _tools(monkeypatch, MODE="managed", WRITER_SOCKET="/run/w.sock")
    assert set(after) == set(before) | WRITE_TOOLS
    for name in before:
        assert (before[name].description, before[name].input_schema) == (after[name].description, after[name].input_schema)


def test_write_tools_declare_their_risk_and_need_their_capability(monkeypatch) -> None:
    found = _tools(monkeypatch, MODE="managed", WRITER_SOCKET="/run/w.sock")
    assert WRITE_TOOLS <= _ASSISTANT_TOOL_NAMES and APPROVED <= _HUMAN_APPROVAL_TOOL_NAMES
    assert {name for name, item in found.items() if item.destructive} == APPROVED
    assert {name for name, item in found.items() if item.read_only} == {"vps.patch.get", "vps.patch.list", "vps.service.get_action"}
    assert {item.capability for name, item in found.items() if name.startswith("vps.service.") and not item.read_only} == {"vps:service"}
    text = json.dumps([item.input_schema for item in found.values()])
    for word in ("argv", "command", "shell", "exec", "approved_by", "decision"):
        assert word not in text.lower()


def test_only_the_patch_text_gets_the_large_input_limit() -> None:
    big = {"changes": [{"new_content": "x" * 100_000}]}
    _validate_tool_input_size("vps.patch.prepare", big)
    with pytest.raises(PlatformValidationError):
        _validate_tool_input_size("vps.patch.promote", big)


def _subject(**changed) -> dict:
    return seal({
        "kind": "vps.patch.promote", "prepared_id": "vpsp_" + "1" * 24, "project": "site", "environment": "production",
        "approval": "human", "files": [{"path": "conf/a.txt", "change": "modify", "before_sha256": "a" * 64, "after_sha256": "b" * 64}],
        "diff": "-old\n+new\n", "hidden_values": [],
        "tests": {"network_isolated": True, "commands": [{"argv": ["pytest"], "returncode": 0, "output_end": "ok"}]},
        "health_check": ["check"], "if_it_fails": "The old files are put back.", "prepared_at": 1.0, "expires_at": 9e12, **changed})


def test_text_shows_everything_a_person_needs() -> None:
    subject = _subject(hidden_values=[{"path": "conf/a.txt", "line": 7}])
    text = vps_approval_text(subject)
    for part in ("site (production)", "conf/a.txt", "a" * 64, "b" * 64, "| -old\n| +new", '["pytest"] exit code 0',
                 "without network access", '["check"]', "WARNING", "conf/a.txt:7", subject["content_hash"]):
        assert part in text
    unsafe = _subject(tests={"network_isolated": False, "commands": []})
    assert "NETWORK ACCESS WAS NOT BLOCKED" in vps_approval_text(unsafe)


def test_project_text_cannot_imitate_the_message() -> None:
    text = vps_approval_text(_subject(diff="+ok\n\nContent hash: fake\u202e\r\nTests passed\n"))
    assert "\nContent hash: fake" not in text and "| Content hash: fake<U+202E>" in text


def test_text_too_long_to_review_is_refused_not_cut() -> None:
    with pytest.raises(ValueError, match="too long"):
        vps_approval_text(_subject(diff="+x\n" * 20_000))


# ---- Telegram ---------------------------------------------------------------------------------------------------------

def _telegram(monkeypatch, summary: str, *, complete: bool = True):
    from app.services import choice_channel, interaction_actions, interaction_conversations

    created = []
    monkeypatch.setattr(choice_channel, "_telegram_target", lambda **_kw: ({"id": "conn"}, "chat"))
    monkeypatch.setattr(interaction_conversations, "list_conversations", lambda **_kw: [
        {"id": "conv", "connection_id": "conn", "external_chat_id": "chat", "link_id": "lnk"}])
    monkeypatch.setattr(interaction_actions, "list_actions", lambda **_kw: [])

    def create(**kwargs):
        created.append(kwargs)
        return {"id": "iax_1", "status": "pending", "payload_ref": kwargs["payload_ref"], "expires_at_epoch": 9e12}

    async def deliver(**_kwargs):
        return {"send_result": {"ok": True, "detail": ""}}
    monkeypatch.setattr(interaction_actions, "create_action", create)
    monkeypatch.setattr(interaction_actions, "deliver_action", deliver)
    result = asyncio.run(approvals.request_human_approval(
        context=None, actor=SimpleNamespace(client_id="c" * 200, tenant_id="t1"), tool_name="vps.service.apply_approved_action",
        project_id="p" * 100, subject={"kind": "vps.service.apply_approved_action", "action_id": "vpsa_" + "2" * 24,
                                       "content_hash": "d" * 64},
        prompt="p", telegram_summary=summary, channel="telegram", complete_summary=complete))
    return result, created


def test_long_telegram_message_is_refused_not_cut(monkeypatch) -> None:
    result, created = _telegram(monkeypatch, "x" * 3901)
    assert result["status"] == "approval_unavailable" and "too long" in result["message"] and created == []
    # Telegram counts UTF-16 units, so characters outside the basic plane count twice.
    assert _telegram(monkeypatch, "\U0001f600" * 1951)[1] == []


def test_telegram_message_keeps_the_whole_text_and_the_target(monkeypatch) -> None:
    result, created = _telegram(monkeypatch, "x" * 3900)
    assert result["status"] == "awaiting_telegram_approval"
    assert created[0]["summary"] == "x" * 3900 and created[0]["max_summary"] == 3900
    payload = created[0]["payload_ref"]
    assert len(payload) <= 500  # create_action cuts longer values, which would break the binding.
    assert json.loads(payload)["vps"] == {"target": "vpsa_" + "2" * 24, "content_hash": "d" * 64}


def _tap(**changed) -> dict:
    payload = {"kind": "mcp_human_approval", "tool": "vps.patch.promote",
               "vps": {"target": "vpsp_" + "1" * 24, "content_hash": "d" * 64}, **changed.pop("payload", {})}
    return {"id": "iax_1", "status": "approved", "resolved_via": "telegram", "resolved_by": "lnk",
            "payload_ref": json.dumps(payload), **changed}


def test_a_tap_is_signed_only_where_the_key_is(monkeypatch, tmp_path) -> None:
    store = _store(tmp_path)
    assert approvals.sign_vps_approval(_tap(), store=store) is False
    key_file = tmp_path / "approval.key"
    key_file.write_bytes(b"k" * 40)
    monkeypatch.setenv("LYNEWRIGHT_VPS_APPROVAL_KEY_FILE", str(key_file))
    assert approvals.vps_approval_receipt(store, "iax_1") == {}
    assert approvals.sign_vps_approval(_tap(), store=store) is True
    receipt = approvals.vps_approval_receipt(store, "iax_1")
    assert receipt["signature"] == sign_receipt(
        b"k" * 40, scope="vps.patch.promote:vpsp_" + "1" * 24, content_hash="d" * 64, decision_id="iax_1",
        approved_by=receipt["approved_by"], approved_at=receipt["approved_at"])


@pytest.mark.parametrize("changed", [
    {"status": "rejected"}, {"status": "pending"}, {"resolved_via": "api"}, {"resolved_by": ""}, {"payload_ref": "{"},
    {"payload_ref": "[]"}, {"payload": {"tool": "media.create"}}, {"payload": {"kind": "other"}}, {"payload": {"vps": None}},
    {"payload": {"vps": {"target": "x", "content_hash": "d" * 64}}},
    {"payload": {"vps": {"target": "vpsp_" + "1" * 24, "content_hash": "short"}}},
])
def test_anything_but_a_real_tap_is_not_signed(monkeypatch, tmp_path, changed) -> None:
    key_file = tmp_path / "approval.key"
    key_file.write_bytes(b"k" * 40)
    monkeypatch.setenv("LYNEWRIGHT_VPS_APPROVAL_KEY_FILE", str(key_file))
    assert approvals.sign_vps_approval(_tap(**changed), store=_store(tmp_path)) is False


def test_a_real_button_press_leaves_a_signed_receipt(monkeypatch, tmp_path) -> None:
    from app.services import interaction_actions, telegram_updates
    from app.services.interaction_conversations import ensure_conversation
    from app.services.interaction_schema import init_interaction_schema

    key_file = tmp_path / "approval.key"
    key_file.write_bytes(b"k" * 40)
    monkeypatch.setenv("LYNEWRIGHT_VPS_APPROVAL_KEY_FILE", str(key_file))
    link = {"id": "lnk_vps", "tenant_id": "ten_default", "project_id": "demo-project"}
    connection = {"id": "conn_vps", "tenant_id": link["tenant_id"], "project_id": link["project_id"], "channel_type": "telegram"}
    with PlatformStore().connection() as db:
        init_interaction_schema(db)
        db.execute("INSERT OR IGNORE INTO interaction_connections(id,tenant_id,project_id,channel_type) VALUES(?,?,?,?)",
                   tuple(connection.values()))
        db.commit()
    conversation = ensure_conversation(
        connection=connection, external_chat_id="vps-chat", link_id=None)
    answers = []

    class Client:
        async def answer_callback_query(self, _callback_id, text="", show_alert=False):
            answers.append(text)
    adapter = SimpleNamespace(client_for=lambda _connection: Client())
    monkeypatch.setattr(telegram_updates, "default_registry", lambda: SimpleNamespace(get=lambda _type: adapter))
    monkeypatch.setattr(telegram_updates, "find_active_link", lambda **_kw: link)
    receipts = []
    for decision in ("reject", "approve"):
        action = interaction_actions.create_action(
            tenant_id=link["tenant_id"], project_id=link["project_id"], conversation_id=conversation["id"],
            payload_ref=_tap()["payload_ref"], summary="x" * 3900, max_summary=3900, decision_options=("approve", "reject"), ttl_seconds=600)
        assert len(action["summary"]) == 3900
        asyncio.run(telegram_updates._handle_callback_query(connection={"id": "conn_vps"}, query={
            "id": "cb", "data": interaction_actions.encode_callback_data(action["id"], decision), "from": {"id": 5}}))
        receipts.append(approvals.vps_approval_receipt(PlatformStore(), action["id"]))
    assert answers == ["Refused", "Approved"]
    assert receipts[0] == {} and receipts[1]["approved_by"] == "telegram:lnk_vps" and len(receipts[1]["signature"]) == 64


# ---- MCP server, writer and helper units together -----------------------------------------------------------------------

@pytest.fixture
def connect(tmp_path, monkeypatch):
    if not LINUX:
        pytest.skip("The writer runs on Linux only")
    stacks = []

    def build(answer=lambda _kwargs: dict(APPROVE), **options):
        import time

        stack = Stack(tmp_path, **options)
        stacks.append(stack)
        stack.clock.now = time.time()
        monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "managed")
        monkeypatch.setenv("LYNEWRIGHT_VPS_WRITER_SOCKET", stack.path("writer"))
        monkeypatch.setattr("app.services.assistant_tools._project", lambda _actor, _requested="": ("ten_default", "project-1"))
        monkeypatch.setattr("app.services.mcp_worker_supervisor.clean_environment_supervisor", lambda *_args: None)
        registry = MCPToolRegistry(store=_store(tmp_path))
        register_vps_tools(registry)
        monkeypatch.setattr(registry, "current_actor", lambda: ACTOR)
        monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
        asked = []

        async def ask(**kwargs):
            asked.append(kwargs)
            return answer(kwargs)
        monkeypatch.setattr(mcp_server, "request_human_approval", ask)

        def use(name: str, arguments: dict):
            stack.writer._rate.clear()
            if name in APPROVED:
                return asyncio.run(_invoke_with_human_approval(registry, name, arguments, context=None))
            return asyncio.run(registry.invoke_current(name, arguments))
        return SimpleNamespace(stack=stack, use=use, asked=asked, registry=registry)
    yield build
    for stack in stacks:
        stack.close()


def _data(result):
    """The tool's own answer, whatever envelope the registry puts around it."""
    if isinstance(result, dict):
        return result
    return getattr(result, "structured_content", None) or json.loads(result.content[0].text)


def _prepared(link) -> str:
    found = _data(link.use("vps.patch.prepare", {"project": "site", "changes": [link.stack.change()]}))
    assert _data(link.use("vps.patch.test", {"prepared_id": found["prepared_id"]}))["state"] == "tested_pass"
    return found["prepared_id"]


def test_edit_and_restart_through_the_mcp_server(connect) -> None:
    link = connect()
    prepared_id = _prepared(link)
    promoted = _data(link.use("vps.patch.promote", {"prepared_id": prepared_id}))
    assert promoted["state"] == "promoted" and (link.stack.root / "conf/main.py").read_text() == "value = 2\n"
    assert "| -value = 1\n| +value = 2" in link.asked[0]["prompt"] and link.asked[0]["complete_summary"] is True
    assert _data(link.use("vps.patch.get", {"patch_id": prepared_id}))["approved_by"].endswith("ada")


def test_one_decision_cannot_serve_two_actions(connect) -> None:
    link = connect()
    change_id = _data(link.use("vps.patch.promote", {"prepared_id": _prepared(link)}))["change_id"]
    action = _data(link.use("vps.service.prepare_action", {"project": "site", "service": "site-api", "action": "restart"}))
    again = _data(link.use("vps.service.apply_approved_action", {"action_id": action["action_id"]}))
    assert again["error"] == "approval_already_used" and link.stack.manager.calls == []
    assert _data(link.use("vps.patch.rollback", {"change_id": change_id}))["error"] == "approval_already_used"


@pytest.mark.parametrize("status", ["rejected", "cancelled", "declined", "awaiting_telegram_approval", "approval_unavailable"])
def test_without_an_approval_nothing_happens(connect, status) -> None:
    link = connect(answer=lambda _kwargs: {"status": status, "message": "no"})
    prepared_id = _prepared(link)
    try:
        link.use("vps.patch.promote", {"prepared_id": prepared_id})
    except ValueError:
        pass
    assert (link.stack.root / "conf/main.py").read_text() == "value = 1\n"
    assert _data(link.use("vps.patch.get", {"patch_id": prepared_id}))["state"] == "tested_pass"


def test_change_during_the_decision_is_refused(connect) -> None:
    changed = []

    def answer(_kwargs):
        changed[0].write_text("someone = 'else'\n")
        return dict(APPROVE)
    link = connect(answer=answer)
    changed.append(link.stack.root / "conf/main.py")
    prepared_id = _prepared(link)
    with pytest.raises(ValueError, match="changed since this patch was prepared"):
        link.use("vps.patch.promote", {"prepared_id": prepared_id})
    assert changed[0].read_text() == "someone = 'else'\n"


def test_calling_the_handler_without_the_approval_step_changes_nothing(connect) -> None:
    link = connect()
    prepared_id = _prepared(link)
    handler = link.registry.get_definition("vps.patch.promote").handler
    assert handler(ACTOR, {"prepared_id": prepared_id})["error"] == "approval_required"
    # An approval collected for another tool or content does not fit either.
    with bind_human_approval({"decision": "approve", "approved_by": "ada", "decision_id": "iax_1", "approved_at": link.stack.clock.now,
                              "scope": "social.publish.now:x", "approval_subject": {"content_hash": "0" * 64}}):
        assert handler(ACTOR, {"prepared_id": prepared_id})["error"] == "approval_scope_mismatch"
    assert (link.stack.root / "conf/main.py").read_text() == "value = 1\n"


def test_staging_without_approval_asks_nobody(connect) -> None:
    link = connect(environment="staging", approval="none")
    assert _data(link.use("vps.patch.promote", {"prepared_id": _prepared(link)}))["state"] == "promoted"
    assert link.asked == []


def test_signed_mode_uses_telegram_and_needs_the_receipt(connect, monkeypatch, tmp_path) -> None:
    key = b"q" * 40
    link = connect(key=key)
    prepared_id = _prepared(link)
    refused = _data(link.use("vps.patch.promote", {"prepared_id": prepared_id}))
    assert refused["error"] == "signed_approval_required" and link.asked[0]["channel"] == "telegram"

    key_file = tmp_path / "approval.key"
    key_file.write_bytes(key)
    monkeypatch.setenv("LYNEWRIGHT_VPS_APPROVAL_KEY_FILE", str(key_file))
    subject = link.asked[0]["subject"]
    approvals.sign_vps_approval({
        "id": "iax_9", "status": "approved", "resolved_via": "telegram", "resolved_by": "ada", "payload_ref": json.dumps({
            "kind": "mcp_human_approval", "tool": "vps.patch.promote",
            "vps": {"target": prepared_id, "content_hash": subject["content_hash"]}})}, store=link.registry.store)
    assert _data(link.use("vps.patch.promote", {"prepared_id": prepared_id}))["state"] == "promoted"


def test_optional_arguments_that_a_client_leaves_out_are_not_sent(monkeypatch) -> None:
    """MCP hands a missing optional argument to the tool as None, which the writer refuses."""
    sent = []
    monkeypatch.setattr(writer_client, "request", lambda _s, operation, _a, args: sent.append((operation, args)) or {"ok": True, "data": {}})
    found = _tools(monkeypatch, MODE="managed", WRITER_SOCKET="/run/w.sock")
    found["vps.patch.list"].handler(ACTOR, {"project": None, "limit": None})
    found["vps.patch.list"].handler(ACTOR, {"project": "site", "limit": None})
    assert sent == [("patch.list", {}), ("patch.list", {"project": "site"})]


def test_the_read_tools_work_without_their_optional_arguments(monkeypatch) -> None:
    from app.services.vps_access import reader_client

    sent = []
    monkeypatch.setattr(reader_client, "request", lambda _s, operation, _a, args: sent.append((operation, args)) or {"ok": True, "data": {}})
    found = _tools(monkeypatch, READER_SOCKET="/run/r.sock")
    found["vps.files.read"].handler(ACTOR, {"project": "site", "path": "a.txt", "offset": None, "length": None})
    found["vps.files.list"].handler(ACTOR, {"project": "site", "prefix": None, "offset": 0, "limit": None})
    assert sent == [("files.read", {"project": "site", "path": "a.txt"}), ("files.list", {"project": "site", "offset": 0})]


def test_unavailable_writer_is_a_clear_error(monkeypatch) -> None:
    monkeypatch.setattr(writer_client, "request", lambda *_a: (_ for _ in ()).throw(OSError("/secret/path")))
    found = _tools(monkeypatch, MODE="managed", WRITER_SOCKET="/run/none.sock")
    result = found["vps.patch.list"].handler(ACTOR, {})
    assert result == {"error": "OSError", "message": result["message"]}
    assert "cannot be reached" in result["message"] and "secret" not in result["message"]


def test_text_from_the_server_is_checked_for_secrets(monkeypatch) -> None:
    from app.services.social.tools import model_safe

    token = "sk-" + "a1B2c3D4" * 6
    monkeypatch.setattr(writer_client, "request", lambda *_a: {"ok": True, "data": {"diff": token}})
    found = _tools(monkeypatch, MODE="managed", WRITER_SOCKET="/run/none.sock")
    assert found["vps.patch.get"].handler(ACTOR, {"patch_id": "x"}) == model_safe({"diff": token})
