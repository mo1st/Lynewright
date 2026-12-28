"""Pick one of N options in Telegram: the same review chat, a different question.

The flow a user sees:

  * one message: the caller's own text (a list, a summary, whatever the
    caller wants explained), with one button per option plus, when the
    caller allows it, "None of these";
  * tapping an option invokes the caller's named contract operation with
    that option's key, then a best-effort "then" follow-up;
  * a second tap on an already-decided choice answers "That choice was
    already recorded."

This module is transport and state handling only, exactly like
``image_review_channel``: the requester names a contract operation, and on
a pick that operation is invoked with the chosen key. Core never imports the
integration that asked for the choice.

Sessions live in one small table created here, following the interaction
schema's own pattern (no SQL migration) -- the same idiom as
``image_review_sessions``.
"""

from __future__ import annotations

import json
import secrets
import threading
import asyncio
from contextlib import closing
from typing import Any

from app.database import get_connection, init_db
from app.services.application_logging import log_event

CALLBACK_PREFIX = "c:"
MAX_OPTIONS = 8

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS choice_sessions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    connection_id TEXT NOT NULL DEFAULT '',
    chat_ref TEXT NOT NULL DEFAULT '',
    set_key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL,
    submit_json TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'sending',
    result_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_choice_sessions_chat
    ON choice_sessions(connection_id, chat_ref, status);
CREATE INDEX IF NOT EXISTS idx_choice_sessions_set
    ON choice_sessions(tenant_id, project_id, set_key, status);
"""

# A session is "live" while a tap can still act on it, or while a sender is
# actively delivering it (request_choice's own dedupe check must
# never create a second session while one is mid-send).
_LIVE = ("sending", "open", "delivering")

# A session stuck "delivering" for longer than this means its sender died
# mid-send; it may be reclaimed.
_STALE_DELIVERY_MINUTES = 2


class ChoiceError(ValueError):
    pass


def _db():
    init_db()
    db = get_connection()
    db.executescript(_SCHEMA_SQL)
    return db


def _load(row: Any) -> dict[str, Any]:
    session = dict(row)
    session["options"] = json.loads(session.pop("options_json") or "[]")
    session["submit"] = json.loads(session.pop("submit_json") or "{}")
    return session


def get_session(session_id: str) -> dict[str, Any] | None:
    with closing(_db()) as db:
        row = db.execute("SELECT * FROM choice_sessions WHERE id=?", (session_id,)).fetchone()
        return _load(row) if row else None


def is_choice_reply(*, connection_id: str, chat_ref: str, message_id: str) -> dict[str, Any] | None:
    """Return the choice a Telegram message replies to, if it is a choice message.

    Choice prompts are completed with their buttons. A free-text reply to one
    must never become a new operator instruction, including after the button
    has already been used.
    """
    if not connection_id or not chat_ref or not message_id:
        return None
    with closing(_db()) as db:
        row = db.execute(
            "SELECT id,tenant_id,project_id,title,status,set_key FROM choice_sessions "
            "WHERE connection_id=? AND chat_ref=? "
            "AND (message_id=? OR json_extract(submit_json,'$._publish_platforms.message_id')=?) "
            "ORDER BY updated_at DESC LIMIT 1",
            (connection_id, chat_ref, message_id, message_id),
        ).fetchone()
    return dict(row) if row else None


def _pick_button(session_id: str, index: int, label: str) -> tuple[str, str]:
    return (label[:64], f"{CALLBACK_PREFIX}p:{session_id}:{index}")


def _none_button(session_id: str) -> tuple[str, str]:
    return ("None of these", f"{CALLBACK_PREFIX}n:{session_id}")


def _drop_button(session_id: str, index: int, label: str) -> tuple[str, str]:
    return (f"\u2716 {label} {index + 1}"[:64], f"{CALLBACK_PREFIX}d:{session_id}:{index}")


def _regenerate_button(session_id: str, label: str) -> tuple[str, str]:
    return (f"\U0001F504 {label}"[:64], f"{CALLBACK_PREFIX}g:{session_id}")


def request_choice(
    *,
    tenant_id: str,
    project_id: str,
    set_key: str,
    title: str = "",
    text: str,
    options: list[dict[str, Any]],
    submit: dict[str, Any],
    allow_none: bool = True,
    background: bool = True,
    media_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Send one message with a button per option to the project's linked Telegram chat.

    ``options``: [{"key": opaque value passed back on pick, "label": button
    text}], at most ``MAX_OPTIONS``. ``submit``: {"contract", "operation",
    "payload", "then"?} -- invoked on a pick with ``choice_key`` (the picked
    option's key, or ``None`` for "None of these") added to ``payload``.
    ``then``, if present, is a second ``{"contract", "operation", "payload"?}``
    started in the background (best-effort) right after that invoke succeeds.

    Idempotent per ``set_key`` while a choice for it is still live, exactly
    like ``image_review_channel.request_review``.
    """
    if not options:
        raise ChoiceError("Nothing to choose from.")
    if len(options) > MAX_OPTIONS:
        raise ChoiceError(f"A Telegram choice covers at most {MAX_OPTIONS} options.")
    for field in ("contract", "operation"):
        if not str(submit.get(field) or "").strip():
            raise ChoiceError(f"submit.{field} is required.")
    clean = [{"key": option["key"], "label": str(option.get("label") or "")[:80]} for option in options]
    clean_media_refs = [
        {key: str(ref.get(key) or "") for key in ("media_id", "content_type", "name", "url") if ref.get(key)}
        for ref in (media_refs or [])
        if isinstance(ref, dict) and str(ref.get("media_id") or "").strip()
    ][:8]
    stored_submit = {**submit, "allow_none": allow_none}
    if clean_media_refs:
        stored_submit["_media_refs"] = clean_media_refs
    with closing(_db()) as db, db:
        live = db.execute(
            f"SELECT * FROM choice_sessions WHERE tenant_id=? AND project_id=? AND set_key=? "
            f"AND status IN ({','.join('?' * len(_LIVE))})",
            (tenant_id, project_id, set_key, *_LIVE),
        ).fetchone()
        if live:
            return {"session_id": live["id"], "status": "already_sent"}
        session_id = f"chc_{secrets.token_hex(8)}"
        db.execute(
            "INSERT INTO choice_sessions (id,tenant_id,project_id,set_key,title,text,options_json,submit_json) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (session_id, tenant_id, project_id, set_key, title[:200], text, json.dumps(clean), json.dumps(stored_submit)),
        )
    if background:
        threading.Thread(target=lambda: asyncio.run(send_session(session_id)), daemon=True).start()
        return {"session_id": session_id, "status": "sending"}
    result = asyncio.run(send_session(session_id))
    return {"session_id": session_id, **result}


def recover_stale_deliveries(*, limit: int = 50) -> list[dict[str, Any]]:
    """Resume stale operator choices from the runtime worker's periodic sweep."""
    bounded_limit = max(1, min(int(limit), 500))
    with closing(_db()) as db:
        rows = db.execute(
            "SELECT id FROM choice_sessions "
            "WHERE status IN ('sending','delivering') AND updated_at < datetime('now', ?) "
            "ORDER BY updated_at,id LIMIT ?",
            (f"-{_STALE_DELIVERY_MINUTES} minutes", bounded_limit),
        ).fetchall()
    return [
        {"session_id": str(row["id"]), **asyncio.run(send_session(str(row["id"])))}
        for row in rows
    ]


def _telegram_target(tenant_id: str, project_id: str) -> tuple[dict[str, Any], str] | None:
    from app.services.interaction_conversations import list_conversations

    for conversation in list_conversations(tenant_id=tenant_id, project_id=project_id, channel_type="telegram"):
        if not conversation.get("external_chat_id") or not conversation.get("link_id"):
            continue
        with closing(get_connection()) as db:
            row = db.execute(
                """SELECT connection.* FROM interaction_connections AS connection
                   JOIN interaction_channel_links AS link
                     ON link.connection_id=connection.id AND link.id=?
                    AND link.tenant_id=? AND link.project_id=? AND link.status='active'
                   WHERE connection.id=? AND connection.enabled=1
                     AND connection.channel_type='telegram'""",
                (conversation["link_id"], tenant_id, project_id, conversation["connection_id"]),
            ).fetchone()
        if row:
            return dict(row), str(conversation["external_chat_id"])
    return None


def has_linked_chat(*, tenant_id: str, project_id: str) -> bool:
    """Whether this project has an enabled Telegram connection and linked chat."""
    try:
        from app.config import get_settings

        if not get_settings().telegram_enabled:
            return False
        return _telegram_target(tenant_id, project_id) is not None
    except Exception:
        return False


def _finish(session_id: str, status: str, result: dict[str, Any]) -> None:
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE choice_sessions SET status=?, result_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, json.dumps(result)[:4000], session_id),
        )


_TRANSIENT = ("timeout", "timed out", "temporarily", "connection", "network", "502", "503", "504", "429",
              "too many requests", "readerror", "connecterror")
SEND_ATTEMPTS = 3
_RETRY_DELAYS = (2.0, 6.0)


def _transient(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _TRANSIENT)


async def send_with_retry(adapter: Any, *, connection: dict[str, Any], chat_ref: str, message: Any,
                          attempts: int = SEND_ATTEMPTS, sleep: Any = None) -> Any:
    """Send once, retrying a Telegram timeout or other transient failure a few times.

    Telegram's sendMessage occasionally times out on its side. A lost review is
    worse than a rare duplicate, so transient failures are retried with a short
    backoff; permanent rejections (bad request, blocked bot) are returned at once.
    """
    sleep = sleep or asyncio.sleep
    last: Any = None
    for attempt in range(max(1, attempts)):
        try:
            last = await adapter.send_message(connection=connection, chat_ref=chat_ref, message=message)
            if last.ok or not _transient(str(last.detail or "")):
                return last
            detail = str(last.detail or "")
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            if not _transient(detail) or attempt == attempts - 1:
                raise
        if attempt < attempts - 1:
            log_event(level="warning", category="interaction", source="telegram_retry",
                      message="Telegram send failed transiently; retrying.",
                      details={"attempt": attempt + 1, "detail": detail[:200]})
            await sleep(_RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)])
    return last


def supersede(session_id: str) -> None:
    """Close an open choice that was overtaken (e.g. a review being edited); its buttons stop working."""
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE choice_sessions SET status='superseded', updated_at=CURRENT_TIMESTAMP "
            f"WHERE id=? AND status IN ({','.join('?' * len(_LIVE))})",
            (session_id, *_LIVE),
        )


def latest_session(*, tenant_id: str, project_id: str, set_key: str) -> dict[str, Any] | None:
    """The newest session for ``set_key`` (any status), with its delivery detail; None when there is none."""
    with closing(_db()) as db:
        row = db.execute(
            "SELECT id,status,result_json,title,created_at,updated_at FROM choice_sessions "
            "WHERE tenant_id=? AND project_id=? AND set_key=? ORDER BY rowid DESC LIMIT 1",
            (tenant_id, project_id, set_key),
        ).fetchone()
    if row is None:
        return None
    try:
        result = json.loads(row["result_json"] or "{}")
    except ValueError:
        result = {}
    return {
        "id": str(row["id"]), "status": str(row["status"]), "title": str(row["title"] or ""),
        "live": str(row["status"]) in _LIVE,
        "detail": str(result.get("detail") or "") if isinstance(result, dict) else "",
        "created_at": str(row["created_at"] or ""), "updated_at": str(row["updated_at"] or ""),
    }


def supersede_live(*, tenant_id: str, project_id: str, set_key: str) -> int:
    """Close every live session for ``set_key``; their buttons stop working. Returns how many."""
    with closing(_db()) as db, db:
        return db.execute(
            "UPDATE choice_sessions SET status='superseded', updated_at=CURRENT_TIMESTAMP "
            f"WHERE tenant_id=? AND project_id=? AND set_key=? AND status IN ({','.join('?' * len(_LIVE))})",
            (tenant_id, project_id, set_key, *_LIVE),
        ).rowcount


async def send_reminder(session_id: str, *, text: str) -> dict[str, Any]:
    """Tell the chat that an open choice is still waiting.

    A plain message beside the original: the session, its message and its
    buttons are untouched, so there is still exactly one decision to make.
    """
    from app.services.interaction_channels import OutboundMessage, default_registry

    session = get_session(session_id)
    if session is None or session["status"] != "open":
        return {"status": "not_open"}
    target = _telegram_target(session["tenant_id"], session["project_id"])
    if target is None:
        return {"status": "no_chat"}
    connection, chat_ref = target
    try:
        result = await send_with_retry(
            default_registry().get("telegram"), connection=connection, chat_ref=chat_ref,
            message=OutboundMessage(text=str(text)[:4096]),
        )
        if not result.ok:
            raise ChoiceError(result.detail or "reminder not delivered")
    except Exception as exc:  # a reminder must never fail the requester
        log_event(level="warning", category="interaction", source="choice_channel",
                  message="A choice reminder could not be sent to Telegram.",
                  tenant_id=session["tenant_id"],
                  details={"session_id": session_id, "detail": str(exc)[:300]})
        return {"status": "send_failed"}
    return {"status": "sent", "session_id": session_id}


async def send_session(session_id: str) -> dict[str, Any]:
    """Deliver a session's one message. Idempotent: a session already sent is left alone.

    Claims the session atomically (sending -> delivering) before sending
    anything, so a second concurrent caller does nothing rather than both
    sending the same message (the same rule as image_review_channel).
    """

    from app.services.interaction_channels import OutboundMessage, default_registry

    session = get_session(session_id)
    if session is None or session["status"] not in _LIVE:
        return {"status": "not_live"}
    with closing(_db()) as db, db:
        cursor = db.execute(
            "UPDATE choice_sessions SET status='delivering', updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND (status='sending' OR "
            "(status='delivering' AND updated_at < datetime('now', ?)))",
            (session_id, f"-{_STALE_DELIVERY_MINUTES} minutes"),
        )
        if cursor.rowcount == 0:
            return {"status": "already_delivering"}
    try:
        target = _telegram_target(session["tenant_id"], session["project_id"])
    except Exception as exc:  # an unknown project has no chat either
        target = None
        detail = f"{type(exc).__name__}: {exc}"[:300]
    else:
        detail = "No linked Telegram chat for this project."
    if target is None:
        _finish(session_id, "no_chat", {"detail": detail})
        return {"status": "no_chat"}
    connection, chat_ref = target
    adapter = default_registry().get("telegram")
    actions = session["submit"].get("choice_actions") or {}
    numbered = bool(actions)
    buttons = [_pick_button(session_id, index, f"{index + 1}. {option['label']}" if numbered else option["label"])
               for index, option in enumerate(session["options"])]
    if actions.get("drop"):
        buttons.extend(_drop_button(session_id, index, str(actions["drop"]))
                       for index in range(len(session["options"])))
    if actions.get("regenerate"):
        buttons.append(_regenerate_button(session_id, str(actions["regenerate"])))
    if session["submit"].get("allow_none", True):
        buttons.append(_none_button(session_id))
    if session["submit"].get("review_edits"):
        from app.services.review_edits import choice_button, edit_button

        for option in session["submit"].get("_review_choices") or []:
            buttons.append(choice_button(session_id, int(option["item"]), int(option["option"]), str(option["label"])))
        buttons.append(edit_button(session_id))
    try:
        # Readable text artifacts first, then the review itself with its files and buttons.
        for part in session["submit"].get("_text_parts") or []:
            part_result = await send_with_retry(
                adapter, connection=connection, chat_ref=chat_ref, message=OutboundMessage(text=str(part)[:4096]),
            )
            if not part_result.ok:
                raise ChoiceError(part_result.detail or "review text not delivered")
        result = await send_with_retry(
            adapter, connection=connection, chat_ref=chat_ref,
            message=OutboundMessage(
                text=session["text"], buttons=tuple(buttons),
                media_refs=tuple(session["submit"].get("_media_refs") or ()),
            ),
        )
        if not result.ok:
            raise ChoiceError(result.detail or "choice message not delivered")
    except Exception as exc:  # delivery must never fail the requester
        _finish(session_id, "send_failed", {"detail": f"{type(exc).__name__}: {exc}"[:300]})
        log_event(level="warning", category="interaction", source="choice_channel",
                  message="A choice could not be sent to Telegram.",
                  tenant_id=session["tenant_id"],
                  details={"session_id": session_id, "detail": str(exc)[:300]})
        return {"status": "send_failed"}
    with closing(_db()) as db, db:
        db.execute(
            "UPDATE choice_sessions SET status='open', connection_id=?, chat_ref=?, "
            "message_id=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (str(connection["id"]), chat_ref, result.external_message_id, session_id),
        )
    _question_sent(session)
    return {"status": "open", "session_id": session_id}


def _question_sent(session: dict[str, Any]) -> None:
    """The question of a corrected version is out: the questions about the versions before it are closed."""
    submit = session.get("submit") or {}
    run_id = str((submit.get("payload") or {}).get("line_run_id") or "")
    if submit.get("contract") != "lynewright.production.lines" or not run_id:
        return
    try:
        from app.services.line_engine import ProductionLineEngine

        ProductionLineEngine(tenant_id=str(session["tenant_id"])).close_replaced(run_id)
    except Exception:  # the watch over waiting runs closes them within a minute
        pass


def show_closed(session_id: str, reason: str) -> bool:
    """Show ``reason`` in place of a question that no longer counts, without its buttons. Never raises."""
    from app.services import publish_platforms
    from app.services.interaction_channels import OutboundMessage, default_registry

    try:
        session = get_session(session_id)
        target = _telegram_target(session["tenant_id"], session["project_id"]) if session else None
        if target is None or str(target[0]["id"]) != str(session.get("connection_id") or ""):
            return False
        about = str((session.get("submit") or {}).get("_about") or "")
        text = "\n".join(line for line in (reason, f"About: {about}" if about else "", str(session["title"] or "")) if line)
        messages = [item for item in (str(session.get("message_id") or ""), publish_platforms.message_id(session)) if item]

        async def edit() -> None:
            for message_id in messages:
                await default_registry().get("telegram").send_message(
                    connection=target[0], chat_ref=str(session["chat_ref"]),
                    message=OutboundMessage(text=text, buttons=(), edit_external_message_id=message_id))

        asyncio.run(edit())
        return bool(messages)
    except Exception as exc:
        log_event(level="warning", category="interaction", source="choice_channel",
                  message="A closed question could not be changed in Telegram.",
                  details={"session_id": session_id, "detail": f"{type(exc).__name__}: {exc}"[:300]})
        return False


def _require_open(session_id: str, link: dict[str, Any]) -> dict[str, Any]:
    session = get_session(session_id)
    if session is None:
        raise ChoiceError("This choice no longer exists.")
    if str(session["tenant_id"]) != str(link.get("tenant_id")):
        raise PermissionError("This choice does not belong to your workspace.")
    if session.get("submit", {}).get("telegram_review") and (
        str(session["project_id"]) != str(link.get("project_id"))
        or str(session.get("connection_id") or "") != str(link.get("connection_id") or "")
    ):
        raise PermissionError("This review is not assigned to your Telegram link.")
    if session["status"] != "open":
        raise ChoiceError("That choice was already recorded.")
    return session


def _chooser_actor(link: dict[str, Any]) -> Any:
    from app.services.platform_capabilities import CapabilityActor

    who = str(link.get("external_username") or link.get("external_user_id") or link.get("id") or "")
    return CapabilityActor(
        client_id=f"telegram:{link.get('id')}",
        name=f"Telegram reviewer {who}".strip(),
        client_type="external",
        permission_mode="custom",
        granted_capabilities=frozenset({"publishing:write", "storage:read", "storage:write", "media:read"}),
    )


def _invoke_submit(session: dict[str, Any], *, choice_key: Any, link: dict[str, Any], invoke: Any) -> Any:
    submit = session["submit"]
    payload = {**(submit.get("payload") or {}), "choice_key": choice_key}
    line_run_id = str(payload.get("line_run_id") or "")
    if line_run_id and submit.get("contract") == "lynewright.production.lines" and submit.get("operation") == "continue":
        # The pick and dashboard continuation claim the same waiting stage.
        # ProductionLineEngine makes this a single-winner transition.
        from app.services.line_engine import ProductionLineEngine
        from app.services.platform_services import PlatformConflictError

        try:
            run = ProductionLineEngine(tenant_id=str(session["tenant_id"])).continue_run(
                line_run_id, value={"choice": choice_key}, actor_id=_chooser_actor(link).client_id,
                decision_source="telegram" if submit.get("telegram_review") else "dashboard",
            )
            if isinstance(run, dict) and run.get("held"):
                run = {**run, "message": f"Recorded. The run is on hold ({run['hold_reason']}) and goes on after its release."}
            return run
        except PlatformConflictError as exc:
            raise ChoiceError("This choice was already submitted.") from exc
    custom_invoke = invoke is not None
    if invoke is None:
        from app.services.operator_dispatch import _contract_registry

        def invoke(contract: str, operation: str, body: dict[str, Any], project_id: str, actor: Any) -> Any:
            return _contract_registry().invoke(contract, operation, body, project_id=project_id, actor=actor)

    outcome = invoke(submit["contract"], submit["operation"], payload, session["project_id"], _chooser_actor(link))
    then = submit.get("then")
    if isinstance(then, dict) and then.get("contract") and then.get("operation"):
        # Best-effort: a follow-up run that cannot be resumed automatically
        # is not a pick failure -- the record above already stands.
        try:
            from app.services import line_runner

            then_payload = then.get("payload") if isinstance(then.get("payload"), dict) else {}
            then_contract = str(then["contract"])
            then_operation = str(then["operation"])
            dispatch_invoke = invoke if custom_invoke or not line_runner._worker_is_configured() else None
            line_runner.schedule_step(
                contract=then_contract, operation=then_operation, payload=then_payload,
                run_key=str(then.get("run_key") or line_runner.run_key_for(then_contract, then_operation, then_payload)),
                project_id=session["project_id"], actor=_chooser_actor(link),
                tenant_id=str(session["tenant_id"]), resume=True,
                invoke=dispatch_invoke,
            )
        except Exception as exc:
            log_event(level="error", category="integration", source="choice_channel",
                      message=f"Could not resume the then operation after a pick: {exc}",
                      tenant_id=session["tenant_id"], details={"session_id": session["id"]})
    return outcome


def pick(*, session_id: str, index: int, link: dict[str, Any], invoke: Any = None,
         extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record one option. ``extra`` is added to the option's key (the platforms chosen after an approval)."""
    session = _require_open(session_id, link)
    options = session["options"]
    if not 0 <= index < len(options):
        raise ChoiceError("Unknown option.")
    option = options[index]
    key = {**option["key"], **extra} if extra and isinstance(option["key"], dict) else option["key"]
    outcome = _invoke_submit(session, choice_key=key, link=link, invoke=invoke)
    result = {"picked": option, "reviewer": _chooser_actor(link).name, "outcome": outcome if isinstance(outcome, dict) else {}}
    _finish(session_id, "picked", result)
    log_event(level="info", category="interaction", source="choice_channel",
              message="A choice was picked from Telegram.", tenant_id=session["tenant_id"],
              details={"session_id": session_id, "label": option["label"]})
    session["status"] = "picked"
    return {"session": session, "result": result}


def none(*, session_id: str, link: dict[str, Any], invoke: Any = None) -> dict[str, Any]:
    session = _require_open(session_id, link)
    outcome = _invoke_submit(session, choice_key=None, link=link, invoke=invoke)
    result = {"picked": None, "reviewer": _chooser_actor(link).name, "outcome": outcome if isinstance(outcome, dict) else {}}
    _finish(session_id, "none", result)
    log_event(level="info", category="interaction", source="choice_channel",
              message="\"None of these\" was picked from Telegram.", tenant_id=session["tenant_id"],
              details={"session_id": session_id})
    session["status"] = "none"
    return {"session": session, "result": result}


def _line_run(session: dict[str, Any]) -> str:
    submit = session.get("submit") or {}
    run_id = str((submit.get("payload") or {}).get("line_run_id") or "")
    if not run_id or not (submit.get("choice_actions") or {}):
        raise ChoiceError("This choice has no such button.")
    return run_id


def drop(*, session_id: str, index: int, link: dict[str, Any]) -> dict[str, Any]:
    """Drop one option of a line choice for good; the rest are sent again as a new message."""
    session = _require_open(session_id, link)
    if not (session["submit"].get("choice_actions") or {}).get("drop"):
        raise ChoiceError("This choice does not allow dropping options.")
    options = session["options"]
    if not 0 <= index < len(options):
        raise ChoiceError("Unknown option.")
    from app.services.line_engine import ProductionLineEngine
    from app.services.platform_services import PlatformConflictError

    run_id = _line_run(session)
    engine = ProductionLineEngine(tenant_id=str(session["tenant_id"]))
    waiting = engine.get_run(run_id)
    entry = next((item for item in waiting.get("stages") or [] if item["stage_id"] == waiting.get("current_stage")), {})
    items = (entry.get("output") or {}).get("items") or []
    # The button names a position in this message; find that option among the gate's current items.
    position = next((i for i, item in enumerate(items) if item == options[index]["key"]), None)
    if position is None:
        raise ChoiceError("That option is no longer offered.")
    try:
        engine.choice_drop(run_id, position, actor_id=_chooser_actor(link).client_id, choice_session_id=session_id)
    except PlatformConflictError as exc:
        raise ChoiceError(str(exc)) from exc
    result = {"dropped": options[index], "reviewer": _chooser_actor(link).name}
    _finish(session_id, "superseded", result)
    log_event(level="info", category="interaction", source="choice_channel",
              message="An option was dropped from Telegram.", tenant_id=session["tenant_id"],
              details={"session_id": session_id, "label": options[index]["label"]})
    return {"session": session, "result": result}


def regenerate(*, session_id: str, link: dict[str, Any]) -> dict[str, Any]:
    """Ask the line for new options instead of the ones in this message."""
    session = _require_open(session_id, link)
    if not (session["submit"].get("choice_actions") or {}).get("regenerate"):
        raise ChoiceError("This choice does not offer new options.")
    from app.services.line_engine import ProductionLineEngine
    from app.services.platform_services import PlatformConflictError

    run_id = _line_run(session)
    try:
        ProductionLineEngine(tenant_id=str(session["tenant_id"])).choice_regenerate(
            run_id, actor_id=_chooser_actor(link).client_id, choice_session_id=session_id)
    except PlatformConflictError as exc:
        raise ChoiceError(str(exc)) from exc
    result = {"regenerated": True, "reviewer": _chooser_actor(link).name}
    _finish(session_id, "superseded", result)
    log_event(level="info", category="interaction", source="choice_channel",
              message="New options were asked for from Telegram.", tenant_id=session["tenant_id"],
              details={"session_id": session_id})
    return {"session": session, "result": result}


def settled_text(session: dict[str, Any], result: dict[str, Any]) -> str:
    """The prompt after the tap: the decision, and which run and subject it was about."""
    submit = session.get("submit") or {}
    key = (result.get("picked") or {}).get("key")
    if submit.get("telegram_review") and isinstance(key, dict) and isinstance(key.get("approved"), bool):
        first = "✅ Approved" if key["approved"] else "❌ Rejected"
    else:
        first = picked_text(result)
    about = str(submit.get("_about") or "")
    return "\n".join(line for line in (first, f"About: {about}" if about else "", str(session.get("title") or "")) if line)


def picked_text(result: dict[str, Any]) -> str:
    if result.get("dropped"):
        return f"Dropped: {result['dropped']['label']}. The other options follow in a new message."
    if result.get("regenerated"):
        return "Asked for new options. They follow in a new message when ready."
    if result.get("picked") is None:
        return "Picked: None of these."
    picked = f"Picked: {result['picked']['label']}"
    outcome = result.get("outcome") if isinstance(result.get("outcome"), dict) else {}
    message = " ".join(str(outcome.get("message") or "").split())
    return f"{picked}. {message}" if message else picked
