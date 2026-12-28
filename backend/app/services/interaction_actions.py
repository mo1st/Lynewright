"""Channel-level approval/action transport.

This module is deliberately *transport only*: it moves an approval request to a
human through a channel and carries the decision back. Business approval rules
and the authoritative approval record belong to Lynewright's core systems
(``payload_ref`` is an opaque reference into whichever system created the
request). Nothing here decides whether an action is allowed — only whether the
transport delivered and resolved it.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time as _clock
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from app.config import get_settings
from app.database import get_connection, init_db
from app.services.interaction_channels import OutboundMessage, default_registry
from app.services.interaction_conversations import record_message, require_tenant_conversation
from app.services.interaction_schema import init_interaction_schema

ACTION_TYPES = ("approval.request",)

DECISION_APPROVE = "approve"
DECISION_REJECT = "reject"
DECISION_REQUEST_CHANGES = "request_changes"
DECISIONS = (DECISION_APPROVE, DECISION_REJECT, DECISION_REQUEST_CHANGES)
_STATUS_FOR_DECISION = {
    DECISION_APPROVE: "approved",
    DECISION_REJECT: "rejected",
    DECISION_REQUEST_CHANGES: "changes_requested",
}

# Telegram callback_data is capped at 64 bytes; this encoding stays far below.
_CALLBACK_PREFIX = "q"
# Before the prompt had its own column, the sent message was kept in resolution_note with this mark.
_OLD_PROMPT_MARK = "prompt:"
ASSISTANT_REQUEST_KIND = "mcp_human_approval"


class ActionError(ValueError):
    pass


class ActionAlreadyResolvedError(ActionError):
    """The action was already decided; replays are ignored."""


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def encode_callback_data(action_id: str, decision: str) -> str:
    if decision not in DECISIONS:
        raise ActionError(f"Unsupported decision: {decision}")
    data = f"{_CALLBACK_PREFIX}:{action_id}:{decision}"
    if len(data) > 64:
        raise ActionError("Callback payload exceeds the channel limit.")
    return data


def decode_callback_data(data: str) -> tuple[str, str] | None:
    """Return (action_id, decision), or None for foreign/unparseable data."""

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != _CALLBACK_PREFIX:
        return None
    action_id, decision = parts[1], parts[2]
    if not action_id or decision not in DECISIONS:
        return None
    return action_id, decision


def _serialize_action(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    try:
        item["decision_options"] = json.loads(
            str(item.pop("decision_options_json", "[]") or "[]")
        )
    except ValueError:
        item["decision_options"] = []
    return _split_prompt(item)


def _split_prompt(item: dict[str, Any]) -> dict[str, Any]:
    """A row from an older release: the sent message is not something a person wrote."""
    note = str(item.get("resolution_note") or "")
    if note.startswith(_OLD_PROMPT_MARK):
        item["prompt_ref"] = item.get("prompt_ref") or note.removeprefix(_OLD_PROMPT_MARK)
        item["resolution_note"] = ""
    return item


def assistant_request(action: dict[str, Any]) -> dict[str, Any] | None:
    """What an assistant asked for: its tool, client and item key. None for any other kind of question."""
    try:
        payload = json.loads(str(action.get("payload_ref") or "{}"))
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict) or payload.get("kind") != ASSISTANT_REQUEST_KIND:
        if not action.get("request_key"):
            return None
        payload = {}
    return {
        **payload,
        "tool": str(action.get("tool_name") or payload.get("tool") or ""),
        "client_id": str(action.get("client_id") or payload.get("client_id") or ""),
        "key": str(action.get("request_key") or payload.get("key") or ""),
    }


def epoch_of(value: Any) -> float | None:
    """Seconds since 1970 of a stored CURRENT_TIMESTAMP text."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def create_action(
    *,
    tenant_id: str,
    project_id: str,
    conversation_id: str,
    payload_ref: str = "",
    summary: str = "",
    action_type: str = "approval.request",
    decision_options: list[str] | tuple[str, ...] | None = None,
    run_id: str | None = None,
    ttl_seconds: int | None = None,
    now_epoch: float | None = None,
    clock: Any = None,
    max_summary: int = 2000,
    request_key: str = "",
    client_id: str = "",
    tool_name: str = "",
    use_seconds: int | None = None,
    telegram_only: bool = False,
) -> dict[str, Any]:
    """Record a pending channel approval request.

    ``payload_ref`` points at the authoritative business approval; this row is
    only its transport envelope. With a ``request_key`` there is at most one open
    question per item: a second call at the same moment gets the first one back,
    marked ``reused``, and must not send it again.
    """

    init_db()
    import time as _time

    if action_type not in ACTION_TYPES:
        raise ActionError(f"Unsupported action type: {action_type}")
    options = list(decision_options) if decision_options else [
        DECISION_APPROVE, DECISION_REJECT, DECISION_REQUEST_CHANGES
    ]
    for option in options:
        if option not in DECISIONS:
            raise ActionError(f"Unsupported decision option: {option}")
    conversation = require_tenant_conversation(tenant_id=tenant_id, conversation_id=conversation_id)
    settings = get_settings()
    ttl = int(ttl_seconds if ttl_seconds is not None else settings.interaction_action_ttl_seconds)
    current_time = clock or _time.time
    now = float(current_time() if now_epoch is None else now_epoch)
    expires_at = now + ttl
    action_id = _new_id("iax")
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        if request_key:
            db.execute("BEGIN IMMEDIATE")  # The look and the insert are one step, also for two processes.
            open_row = db.execute(
                """SELECT * FROM interaction_actions WHERE tenant_id=? AND request_key=? AND expires_at_epoch>?
                   AND (status='pending' OR (status='approved' AND claim_token='' AND consumed_at_epoch IS NULL
                                             AND (?=0 OR resolved_via='telegram')))
                   ORDER BY rowid DESC LIMIT 1""",
                (tenant_id, request_key, now, int(telegram_only)),
            ).fetchone()
            if open_row is not None:
                return {**_serialize_action(open_row), "reused": True}
        db.execute(
            """INSERT INTO interaction_actions
               (id,tenant_id,project_id,conversation_id,run_id,action_type,
                decision_options_json,payload_ref,summary,status,expires_at_epoch,
                request_key,client_id,tool_name,use_seconds,telegram_only)
               VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)""",
            (
                action_id, tenant_id, project_id, conversation["id"], run_id, action_type,
                json.dumps(options), payload_ref[:500], summary[:max_summary], expires_at,
                request_key, client_id, tool_name, use_seconds, int(telegram_only),
            ),
        )
        row = db.execute("SELECT * FROM interaction_actions WHERE id=?", (action_id,)).fetchone()
        return _serialize_action(row)


def get_action(*, tenant_id: str, action_id: str) -> dict[str, Any] | None:
    init_db()
    with closing(get_connection()) as db:
        init_interaction_schema(db)
        row = db.execute(
            "SELECT * FROM interaction_actions WHERE id=? AND tenant_id=?",
            (action_id, tenant_id),
        ).fetchone()
    return _split_prompt(dict(row)) if row else None


def list_actions(
    *,
    tenant_id: str,
    conversation_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
    request_key: str | None = None,
) -> list[dict[str, Any]]:
    """Newest first. ``request_key`` also returns rows from before that column existed."""
    init_db()
    where = ["tenant_id=?"]
    params: list[Any] = [tenant_id]
    if conversation_id:
        require_tenant_conversation(tenant_id=tenant_id, conversation_id=conversation_id)
        where.append("conversation_id=?")
        params.append(conversation_id)
    if status:
        where.append("status=?")
        params.append(status)
    if request_key:
        where.append("(request_key=? OR (request_key='' AND instr(payload_ref,?)>0))")
        params.extend((request_key, request_key))
    params.append(max(1, min(int(limit), 500)))
    with closing(get_connection()) as db:
        init_interaction_schema(db)
        rows = db.execute(
            f"SELECT * FROM interaction_actions WHERE {' AND '.join(where)} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            params,
        ).fetchall()
    return [_serialize_action(row) for row in rows]


def buttons_for(action: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Render the neutral button set a channel adapter should present."""

    labels = {
        DECISION_APPROVE: "Approve",
        # Keep the wire decision as ``reject`` for backwards compatibility,
        # but make the destructive choice unambiguous to a human reviewer.
        DECISION_REJECT: "Refuse",
        DECISION_REQUEST_CHANGES: "Request changes",
    }
    return tuple(
        (labels[option], encode_callback_data(str(action["id"]), option))
        for option in action.get("decision_options", [])
    )


def find_pending_action_for_run(
    *, tenant_id: str, conversation_id: str, run_id: str,
) -> dict[str, Any] | None:
    """Return the transport envelope already waiting for one Operator run.

    Dispatch can be retried after Telegram is temporarily unavailable.  The
    authoritative Operator approval must not acquire a second pair of buttons
    on every retry, so the envelope is reused when its payload points at the
    same run.
    """

    for action in list_actions(
        tenant_id=tenant_id, conversation_id=conversation_id, status="pending", limit=100,
    ):
        try:
            payload = json.loads(str(action.get("payload_ref") or "{}"))
        except (TypeError, ValueError):
            continue
        if str(payload.get("run_id") or "") == str(run_id):
            return action
    return None


def find_pending_action_for_approval(
    *, tenant_id: str, conversation_id: str, run_id: str, approval_id: str,
) -> dict[str, Any] | None:
    """Find the one channel envelope bound to a specific operator approval.

    A run can pass through several approval boundaries. Looking up only by
    ``run_id`` would reuse the first prompt and leave later approvals without
    buttons, which is the failure mode this function prevents.
    """
    for action in list_actions(
        tenant_id=tenant_id, conversation_id=conversation_id, status="pending", limit=100,
    ):
        try:
            payload = json.loads(str(action.get("payload_ref") or "{}"))
        except (TypeError, ValueError):
            continue
        if (
            str(payload.get("run_id") or "") == str(run_id)
            and str(payload.get("approval_id") or "") == str(approval_id)
        ):
            return action
    return None


def bind_action_prompt(*, tenant_id: str, action_id: str, prompt_ref: str) -> bool:
    """Link the sent Telegram message to a pending action for later editing."""

    if not prompt_ref or len(prompt_ref) > 500:
        raise ActionError("An action prompt reference is invalid.")
    init_db()
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        updated = db.execute(
            "UPDATE interaction_actions SET prompt_ref=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND tenant_id=? AND status='pending' AND prompt_ref='' AND resolution_note=''",
            (prompt_ref, action_id, tenant_id),
        ).rowcount
    return updated == 1


def restrict_pending_action_to_approve_refuse(*, tenant_id: str, action_id: str) -> bool:
    """Migrate an older pending envelope to the current two-choice UI."""

    init_db()
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        updated = db.execute(
            "UPDATE interaction_actions SET decision_options_json=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND tenant_id=? AND status='pending'",
            (json.dumps([DECISION_APPROVE, DECISION_REJECT]), action_id, tenant_id),
        ).rowcount
    return updated == 1


async def deliver_action(
    *,
    connection: dict[str, Any],
    action: dict[str, Any],
    intro_text: str = "",
) -> dict[str, Any]:
    """Send an action's buttons to its conversation via the channel adapter.

    Records the outbound prompt message and links it to the action so the
    prompt can be edited after resolution.
    """

    from app.services.interaction_conversations import get_conversation

    registry = default_registry()
    adapter = registry.get(connection["channel_type"])
    conversation = get_conversation(tenant_id=connection["tenant_id"], conversation_id=action["conversation_id"])
    if conversation is None:
        raise LookupError("Action conversation not found.")
    text = "\n".join(part for part in [intro_text, str(action.get("summary") or "")] if part)
    result = await adapter.send_message(  # type: ignore[attr-defined]
        connection=connection,
        chat_ref=str(conversation["external_chat_id"]),
        message=OutboundMessage(text=text or "Approval requested.", buttons=buttons_for(action)),
    )
    prompt_ref = (
        f"{conversation['external_chat_id']}:{result.external_message_id}" if result.ok else ""
    )
    message_row = record_message(
        conversation=conversation,
        direction="outbound",
        actor="system",
        message_type="approval_request",
        text=text or "Approval requested.",
        action_id=str(action["id"]),
        external_message_id=result.external_message_id,
        status="sent" if result.ok else "failed",
        detail=result.detail,
    )
    if prompt_ref:
        with closing(get_connection()) as db, db:
            init_interaction_schema(db)
            db.execute(
                "UPDATE interaction_actions SET prompt_ref=?, updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND prompt_ref=''",
                (prompt_ref, action["id"]),
            )
    return {"action": action, "message": message_row, "send_result": {
        "ok": result.ok, "detail": result.detail, "external_message_id": result.external_message_id,
    }}


def resolve_action_from_channel(
    *,
    action_id: str,
    decision: str,
    link_tenant_id: str,
    link_project_id: str,
    link_id: str,
    note: str = "",
    now: Any = None,
) -> dict[str, Any]:
    """Resolve a pending action from a channel callback.

    Authorization model: the callback presenter must hold an *active link in
    the same tenant and project* as the action. Cross-scope callbacks are refused without
    disclosing the action's existence. Replay-safe: only one transition out of
    'pending' ever succeeds.
    """

    if decision not in DECISIONS:
        raise ActionError(f"Unsupported decision: {decision}")
    init_db()
    current_time = now or _clock.time
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        action = db.execute(
            "SELECT * FROM interaction_actions WHERE id=?", (action_id,)
        ).fetchone()
        if action is None:
            raise ActionError("Action not found.")
        if str(action["tenant_id"]) != link_tenant_id:
            raise PermissionError("This action does not belong to your workspace.")
        if str(action["project_id"]) != link_project_id:
            raise PermissionError("This action is not assigned to your Telegram project.")
        if action["status"] != "pending":
            raise ActionAlreadyResolvedError("This action was already resolved.")
        resolved = float(current_time())
        _refuse_if_expired(db, action, resolved)
        return _resolve(db, action, decision=decision, resolved_by=link_id, via="telegram", note=note, now=resolved)


def _refuse_if_expired(db: sqlite3.Connection, action: sqlite3.Row, now: float) -> None:
    expires = action["expires_at_epoch"]
    if expires is None or now < float(expires):
        return
    db.execute(
        "UPDATE interaction_actions SET status='expired', updated_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND status='pending'",
        (action["id"],),
    )
    db.commit()  # The error below would undo it.
    raise ActionError("This question has expired. Nothing was changed; ask for it to be sent again.")


def _resolve(db: sqlite3.Connection, action: sqlite3.Row, *, decision: str, resolved_by: str, via: str,
             note: str, now: float) -> dict[str, Any]:
    """The one transition out of 'pending'.

    ``expires_at_epoch`` always means "until when this state counts": first the time to answer and,
    once an assistant's request is approved, the time to use the answer. An older release that reads
    the same row therefore still sees a correct end.
    """
    row = _split_prompt(dict(action))
    expires = row["expires_at_epoch"]
    request = assistant_request(row) if decision == DECISION_APPROVE else None
    if request is not None:
        from app.services.mcp_human_approval import approval_use_seconds

        expires = now + int(row["use_seconds"] or approval_use_seconds(request["tool"]))
    updated = db.execute(
        "UPDATE interaction_actions SET status=?, resolved_by=?, resolved_via=?, resolution_note=?, "
        "prompt_ref=CASE WHEN prompt_ref='' THEN ? ELSE prompt_ref END, expires_at_epoch=?, resolved_at_epoch=?, "
        "resolved_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND status='pending'",
        (_STATUS_FOR_DECISION[decision], resolved_by[:120], via, note[:500] or str(row["resolution_note"] or ""),
         str(row["prompt_ref"] or ""), expires, now, row["id"]),
    ).rowcount
    if updated != 1:
        raise ActionAlreadyResolvedError("This action was already resolved.")
    fresh = db.execute("SELECT * FROM interaction_actions WHERE id=?", (row["id"],)).fetchone()
    return _serialize_action(fresh)


def resolve_action_via_api(
    *, tenant_id: str, action_id: str, decision: str, resolved_by: str, note: str = "", now: Any = None,
) -> dict[str, Any]:
    """Business-system-side resolution (the business system stays authoritative)."""

    if decision not in DECISIONS:
        raise ActionError(f"Unsupported decision: {decision}")
    init_db()
    current_time = now or _clock.time
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        action = db.execute(
            "SELECT * FROM interaction_actions WHERE id=? AND tenant_id=?",
            (action_id, tenant_id),
        ).fetchone()
        if action is None:
            raise ActionError("Action not found.")
        if action["status"] != "pending":
            raise ActionAlreadyResolvedError("This action was already resolved.")
        resolved = float(current_time())
        if assistant_request(dict(action)) is not None:
            if answerable_here(dict(action)):
                raise ActionError(answerable_here(dict(action)))
            _refuse_if_expired(db, action, resolved)
        return _resolve(db, action, decision=decision, resolved_by=resolved_by, via="api", note=note, now=resolved)


def cancel_action(*, tenant_id: str, action_id: str, reason: str = "") -> dict[str, Any]:
    """Withdraw a pending action (e.g. the underlying approval was withdrawn)."""

    init_db()
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        action = db.execute(
            "SELECT * FROM interaction_actions WHERE id=? AND tenant_id=?",
            (action_id, tenant_id),
        ).fetchone()
        if action is None:
            raise ActionError("Action not found.")
        if action["status"] != "pending":
            raise ActionAlreadyResolvedError("This action was already resolved.")
        db.execute(
            "UPDATE interaction_actions SET status='cancelled', resolved_by='system', "
            "resolved_via='api', resolution_note=?, resolved_at_epoch=?, resolved_at=CURRENT_TIMESTAMP, "
            "updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'",
            (reason[:500], _clock.time(), action_id),
        )
        fresh = db.execute("SELECT * FROM interaction_actions WHERE id=?", (action_id,)).fetchone()
        return _serialize_action(fresh)


def list_client_requests(*, tenant_ids: list[str], client_id: str, limit: int = 20) -> list[dict[str, Any]]:
    """Newest first: what one assistant asked for, including rows from before the client had its own column."""
    init_db()
    with closing(get_connection()) as db:
        init_interaction_schema(db)
        rows = db.execute(
            f"SELECT * FROM interaction_actions WHERE tenant_id IN ({','.join('?' * len(tenant_ids))}) "
            "AND (client_id=? OR (client_id='' AND instr(payload_ref,?)>0)) ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*tenant_ids, client_id, json.dumps(client_id), max(1, min(int(limit), 500))),
        ).fetchall()
    found = [_serialize_action(row) for row in rows]
    return [row for row in found if (assistant_request(row) or {}).get("client_id") == client_id]


def list_assistant_requests(*, tenant_id: str, limit: int = 100) -> list[dict[str, Any]]:
    """Newest first: what connected assistants asked a person of this workspace."""
    init_db()
    with closing(get_connection()) as db:
        init_interaction_schema(db)
        rows = db.execute(
            "SELECT * FROM interaction_actions WHERE tenant_id=? AND (request_key<>'' OR instr(payload_ref,?)>0) "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (tenant_id, json.dumps(ASSISTANT_REQUEST_KIND), max(1, min(int(limit), 500))),
        ).fetchall()
    return [item for item in map(_serialize_action, rows) if assistant_request(item) is not None]


def answerable_here(action: dict[str, Any]) -> str:
    """Why an assistant's question cannot be answered in the dashboard; empty when it can."""
    from app.services.mcp_human_approval import VPS_APPROVED_TOOLS

    if action.get("telegram_only") or (assistant_request(action) or {}).get("tool") in VPS_APPROVED_TOOLS:
        return "This question can only be answered in Telegram."
    return ""


# ---- one tap, one use


def _change_action(sql: str, params: tuple[Any, ...]) -> bool:
    init_db()
    with closing(get_connection()) as db, db:
        init_interaction_schema(db)
        return db.execute(sql, params).rowcount == 1


def claim_action(*, tenant_id: str, action_id: str, status: str = "approved", now: float | None = None) -> str | None:
    """Take a decision for one use. Only one caller ever gets the token; None means there is nothing to use."""
    current = _clock.time() if now is None else now
    token = secrets.token_hex(16)
    taken = _change_action(
        "UPDATE interaction_actions SET claim_token=?, claimed_at_epoch=?, updated_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND tenant_id=? AND status=? AND claim_token='' AND consumed_at_epoch IS NULL "
        "AND (status<>'approved' OR (expires_at_epoch IS NOT NULL AND expires_at_epoch>?))",
        (token, current, action_id, tenant_id, status, current),
    )
    return token if taken else None


def consume_action(*, action_id: str, token: str, outcome: str, now: float | None = None) -> bool:
    """Final: this decision can never be used again. An older release then sees it as expired."""
    current = _clock.time() if now is None else now
    return _change_action(
        "UPDATE interaction_actions SET consumed_at_epoch=?, use_outcome=?, "
        "expires_at_epoch=MIN(COALESCE(expires_at_epoch,?),?), updated_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND claim_token=? AND claim_token<>'' AND consumed_at_epoch IS NULL",
        (current, outcome[:40], current, current, action_id, token),
    )


def release_action(*, action_id: str, token: str) -> bool:
    """Give an unused decision back. Only for a caller that is certain nothing was done with it."""
    return _change_action(
        "UPDATE interaction_actions SET claim_token='', claimed_at_epoch=NULL, updated_at=CURRENT_TIMESTAMP "
        "WHERE id=? AND claim_token=? AND claim_token<>'' AND consumed_at_epoch IS NULL",
        (action_id, token),
    )


def mark_told(*, action_id: str, now: float | None = None) -> bool:
    """Remember that the asking assistant has heard the answer. True only the first time."""
    return _change_action(
        "UPDATE interaction_actions SET told_at_epoch=? WHERE id=? AND told_at_epoch IS NULL",
        (_clock.time() if now is None else now, action_id),
    )


def renew_unsent_action(action: dict[str, Any], *, open_seconds: int, use_seconds: int) -> bool:
    """Start the time of a question again that was recorded but never sent. Only one caller succeeds."""
    expires_at = _clock.time() + open_seconds
    renewed = _change_action(
        "UPDATE interaction_actions SET expires_at_epoch=?, use_seconds=?, created_at=CURRENT_TIMESTAMP, "
        "updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending' AND prompt_ref='' AND expires_at_epoch=?",
        (expires_at, use_seconds, action["id"], action["expires_at_epoch"]),
    )
    if renewed:
        action["expires_at_epoch"] = expires_at
    return renewed


def require_telegram_answer(*, action_id: str) -> bool:
    """An open question that from now on only a tap in Telegram may answer."""
    return _change_action(
        "UPDATE interaction_actions SET telegram_only=1 WHERE id=? AND status='pending'", (action_id,),
    )


def expire_due_actions(now: Any = None) -> int:
    """Mark lapsed pending actions expired. Callable from any maintenance path."""

    import time as _time

    init_db()
    current_time = now or _time.time
    with closing(get_connection()) as db, db:
        cursor = db.execute(
            "UPDATE interaction_actions SET status='expired', updated_at=CURRENT_TIMESTAMP "
            "WHERE status='pending' AND expires_at_epoch IS NOT NULL AND expires_at_epoch <= ?",
            (current_time(),),
        )
        return cursor.rowcount
