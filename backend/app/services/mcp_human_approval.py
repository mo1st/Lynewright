"""Client-neutral human approval prompts for MCP actions.

Compatible MCP clients receive a standard elicitation request. Clients that do
not advertise form elicitation can use a linked Telegram reviewer; the calling
assistant resumes the same tool after the reviewer taps a button.

A tap is bound to one tool, client, project and exact item. It has its own time
to be used, counted from the tap, and it is used once: the action claims it just
before it runs, keeps it when it ran, and gives it back only when it is certain
that nothing was done.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field, field_validator


logger = logging.getLogger(__name__)

# resolution_note written by the system when the Telegram send itself failed.
# Combined with resolved_by == "system" (cancel_action) it is the only marker
# of a cancellation that no human ever saw, which is therefore safe to retry.
DELIVERY_FAILED_NOTE = "Telegram delivery failed."

_SECRET_PATTERNS = (
    re.compile(r"bot\d+:[A-Za-z0-9_-]+", re.I),
    re.compile(r"\d{5,}:[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)(bearer|token|secret|api[_-]?key|authorization)\s*[:=]?\s*\S+"),
    re.compile(r"(?i)chat[_ -]?id\W{0,4}-?\d+"),
    re.compile(r"[A-Za-z0-9_\-+/=]{24,}"),
    re.compile(r"-?\d{8,}"),
)


MAX_COMPLETE_SUMMARY = 3900
VPS_APPROVED_TOOLS = frozenset({
    "vps.patch.promote", "vps.patch.rollback", "vps.service.apply_approved_action",
})


# A claim this old belongs to a call that was cut off. Its result is unknown, so the tap stays spent.
CLAIM_STALE_SECONDS = 15 * 60
# A question without a sent message after this long was never delivered (for example a restart in between).
UNDELIVERED_AFTER_SECONDS = 60
# These end in an outside system. Only a failure before the call started proves that nothing happened there.
_OUTSIDE_TOOLS = frozenset({"integrations.probe_draft", "source_runtimes.verify_candidate"})


def approval_open_seconds() -> int:
    """How long a question can be answered."""
    from app.services.runtime_limits import APPROVAL_OPEN_MINUTES, get_limit

    return get_limit(APPROVAL_OPEN_MINUTES) * 60


def approval_use_seconds(tool_name: str = "") -> int:
    """How long after the tap the approved action may still run. Server file changes keep their own stricter limit."""
    from app.services.runtime_limits import APPROVAL_USE_MINUTES, get_limit

    seconds = get_limit(APPROVAL_USE_MINUTES) * 60
    if tool_name in VPS_APPROVED_TOOLS:
        from app.services.vps_access.approvals import MAX_APPROVAL_AGE_SECONDS

        seconds = min(seconds, int(MAX_APPROVAL_AGE_SECONDS))
    return seconds


def _ask_again_seconds() -> int:
    from app.services.runtime_limits import APPROVAL_ASK_AGAIN_MINUTES, get_limit

    return get_limit(APPROVAL_ASK_AGAIN_MINUTES) * 60


def _auto_decline_seconds() -> int:
    from app.services.runtime_limits import APPROVAL_AUTO_DECLINE_SECONDS, get_limit

    return get_limit(APPROVAL_AUTO_DECLINE_SECONDS)


def utc_text(epoch: Any) -> str | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None  # A time so far away that no calendar shows it.


def _vps_target(subject: dict[str, Any]) -> str:
    kind = subject.get("kind")
    key = {"vps.patch.promote": "prepared_id", "vps.patch.rollback": "change_id"}.get(str(kind), "action_id")
    return str(subject.get(key) or "")


def _redact_delivery_detail(value: Any, limit: int = 200) -> str:
    """Return a short, single-line failure reason with token-like strings removed."""
    text = " ".join(str(value or "").split())
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text[:limit]


def _is_delivery_failure_cancellation(action: dict[str, Any]) -> bool:
    """True only for an action the system cancelled because Telegram never received it."""
    return (
        str(action.get("status") or "") == "cancelled"
        and str(action.get("resolved_by") or "") == "system"
        and str(action.get("resolved_via") or "") == "api"
        and str(action.get("resolution_note") or "") == DELIVERY_FAILED_NOTE
    )


class HumanApprovalForm(BaseModel):
    decision: str = Field(json_schema_extra={"enum": ["approve", "reject"]})
    reason: str = Field(default="", max_length=500)

    @field_validator("decision")
    @classmethod
    def valid_decision(cls, value: str) -> str:
        if value not in {"approve", "reject"}:
            raise ValueError("Choose approve or reject.")
        return value


class RejectionReasonForm(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


_CURRENT_APPROVAL: ContextVar[dict[str, Any] | None] = ContextVar(
    "lynewright_mcp_human_approval", default=None,
)


@contextmanager
def bind_human_approval(value: dict[str, Any]):
    token = _CURRENT_APPROVAL.set(dict(value))
    try:
        yield
    finally:
        _CURRENT_APPROVAL.reset(token)


def current_human_approval() -> dict[str, Any] | None:
    value = _CURRENT_APPROVAL.get()
    return dict(value) if value is not None else None


def _validate_clean_approval_route(*, store: Any, actor: Any, route_tenant_id: str,
                                   route_project_id: str, target_project_id: str) -> None:
    if not route_project_id or not target_project_id or store is None:
        raise ValueError("A cross-workspace approval route requires an exact target and parent project.")
    from app.services.mcp_environments import oauth_owner_grant
    with store.connection() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone() is None:
            raise ValueError("Approval routing requires a recorded clean-workspace relationship.")
        environment = db.execute("SELECT source_tenant_id FROM mcp_clean_environments WHERE tenant_id=? AND project_id=?", (str(getattr(actor, "tenant_id", "") or "ten_default"), target_project_id)).fetchone()
        grant = oauth_owner_grant(db, actor, "integrations:deploy")
        if environment is None or str(environment["source_tenant_id"]) != str(route_tenant_id):
            raise ValueError("Approval routing is not bound to this connection's recorded clean workspace.")
        if not db.execute("SELECT 1 FROM tenant_projects WHERE project_id=? AND tenant_id=? AND status='active'", (route_project_id, route_tenant_id)).fetchone():
            raise ValueError("The parent approval project is outside the recorded source workspace.")
        if not db.execute("SELECT 1 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND m.role IN ('owner','admin') AND t.status='active'", (route_tenant_id, grant["admin_user_id"])).fetchone():
            raise ValueError("The connection owner is no longer an administrator of the source workspace.")


def _approval_key(*, tool_name: str, actor: Any, project_id: str, subject: dict[str, Any]) -> str:
    payload = {
        "tool": tool_name,
        "client_id": str(getattr(actor, "client_id", "")),
        "project_id": project_id,
        "subject": subject,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def request_state(action: dict[str, Any], now: float | None = None) -> str:
    """waiting, approved, refused, in_use, used, expired or cancelled: what this question is worth now."""
    current = time.time() if now is None else now
    status, ends = str(action.get("status") or ""), action.get("expires_at_epoch")
    lapsed = ends is not None and current >= float(ends)
    if action.get("consumed_at_epoch") is not None:
        return "used"
    if action.get("claim_token"):
        return "used" if current - float(action.get("claimed_at_epoch") or 0) >= CLAIM_STALE_SECONDS else "in_use"
    if status == "pending":
        return "expired" if lapsed else "waiting"
    if status == "approved":
        return "expired" if lapsed else "approved"
    return {"rejected": "refused", "cancelled": "cancelled"}.get(status, "expired")


def _answered_at(action: dict[str, Any]) -> float | None:
    from app.services.interaction_actions import epoch_of

    return action.get("resolved_at_epoch") or epoch_of(action.get("resolved_at"))


def may_ask_again_at(action: dict[str, Any]) -> float:
    """From when a refused or withdrawn question can be put to the person again."""
    return float(_answered_at(action) or action.get("told_at_epoch") or 0) + _ask_again_seconds()


def _heard_and_paused(action: dict[str, Any], now: float) -> bool:
    """True once the assistant knows this answer and the pause is over, so a new call is a new request."""
    from app.services.interaction_actions import mark_told

    if action.get("told_at_epoch") is None:
        mark_told(action_id=str(action["id"]))
        return False
    return now >= may_ask_again_at(action)


def _earlier_answer(action: dict[str, Any], state: str, now: float) -> str:
    """What the person should know when the same question comes again."""
    from app.services.clear_messages import ago
    from app.services.interaction_actions import epoch_of

    answered = _answered_at(action)
    when = ago(now - answered) if answered is not None else "before"
    if str(action.get("status")) == "rejected":
        return f"You refused this same request {when}."
    if state == "cancelled":
        return ""
    if state == "used":  # One short line: a long server change leaves little room in the message.
        ending = {"done": "It was done.", "failed": "It may be half done."}.get(
            str(action.get("use_outcome") or ""), "It may be done already.")
        return f"⚠️ You approved this same request {when}. {ending}"
    if str(action.get("status")) == "approved":
        return f"You approved this same request {when}, but it was not used in time."
    asked = epoch_of(action.get("created_at"))
    return f"This was asked before, {ago(now - asked)}, and got no answer in time." if asked is not None else ""


def _find_telegram_action(*, tenant_id: str, key: str) -> dict[str, Any] | None:
    from app.services.interaction_actions import assistant_request, list_actions

    for action in list_actions(tenant_id=tenant_id, limit=500, request_key=key):
        request = assistant_request(action)
        if request is not None and request["key"] == key:
            # A request that never reached Telegram was cancelled by the system
            # and is skipped so a retry creates a fresh one. Skipping (rather
            # than picking the newest row) keeps this independent of row order.
            if _is_delivery_failure_cancellation(action):
                continue
            return action
    return None


def _awaiting(action: dict[str, Any], tool_name: str, message: str) -> dict[str, Any]:
    return {
        "status": "awaiting_telegram_approval", "action_id": action["id"], "message": message,
        "open_until": utc_text(action.get("expires_at_epoch")),
        "next_step": (f"Call approvals.get with this action_id and wait_seconds 25; it answers as soon as the person taps. "
                      f"Then call {tool_name} again with the same arguments. Do not ask in another way."),
    }


def _known_answer(action: dict[str, Any], *, state: str, tool_name: str, telegram_only: bool, now: float) -> dict[str, Any] | None:
    """What an earlier question already settles. None means: put the question to the person (again)."""
    action_id = action.get("id")
    by_telegram = str(action.get("resolved_via") or "") == "telegram"
    who = f"{'telegram' if by_telegram else 'dashboard'}:{action.get('resolved_by') or 'reviewer'}"
    if state == "approved":
        if telegram_only and not by_telegram:
            return None
        return {
            "status": "approved", "decision": "approve", "approved_by": who, "reason": "", "action_id": action_id,
            "claim": {"action_id": action_id, "tenant_id": action.get("tenant_id"), "status": "approved"},
        }
    if state == "refused":
        if _heard_and_paused(action, now):
            return None
        result = {
            "status": "rejected", "decision": "reject", "reason": str(action.get("resolution_note") or ""),
            "action_id": action_id, "ask_again_after": utc_text(may_ask_again_at(action)),
        }
        if tool_name == "reviews.decide":  # The refusal is itself a decision to record, once.
            result |= {"approved_by": who, "claim": {
                "action_id": action_id, "tenant_id": action.get("tenant_id"), "status": "rejected"}}
        return result
    if state == "cancelled":
        return None if _heard_and_paused(action, now) else {"status": "cancelled", "action_id": action_id}
    if state == "in_use":
        return {
            "status": "approval_in_use", "action_id": action_id,
            "message": "Another call is using this approval right now. Nothing was done by this call. "
                       "Read the result of that call; do not ask the person again.",
        }
    return None


async def _telegram_approval(
    *, tenant_id: str, project_id: str, key: str, tool_name: str,
    actor: Any, summary: str, subject: dict[str, Any] | None = None, complete_summary: bool = False,
    telegram_only: bool = False,
) -> dict[str, Any]:
    from app.services import choice_channel
    from app.services.clear_messages import states_time, time_line
    from app.services.interaction_actions import (
        ActionError, cancel_action, create_action, deliver_action, epoch_of, renew_unsent_action, require_telegram_answer,
    )
    from app.services.interaction_conversations import list_conversations

    action = _find_telegram_action(tenant_id=tenant_id, key=key)
    earlier, waiting = "", None
    if action is not None:
        now = time.time()
        state = request_state(action, now)
        if state == "waiting":
            if telegram_only and not action.get("telegram_only"):
                require_telegram_answer(action_id=str(action["id"]))
            asked = epoch_of(action.get("created_at"))
            if action.get("prompt_ref") != "" or asked is None or now - asked < UNDELIVERED_AFTER_SECONDS:
                return _awaiting(action, tool_name, "The question is in Telegram and has no answer yet.")
            waiting = action  # Recorded but never sent: send this same question now.
        else:
            known = _known_answer(action, state=state, tool_name=tool_name, telegram_only=telegram_only, now=now)
            if known is not None:
                return known
            earlier = _earlier_answer(action, state, now)

    # Telegram counts UTF-16 units and allows 4096; the introduction line needs the rest.
    if complete_summary and len(summary.encode("utf-16-le")) // 2 > MAX_COMPLETE_SUMMARY:
        return {
            "status": "approval_unavailable",
            "message": "This request is too long for one Telegram message, and a shortened request must not be approved. "
                       "Split the change into smaller patches, or approve it in a client that shows approval prompts.",
        }

    target = choice_channel._telegram_target(tenant_id=tenant_id, project_id=project_id)
    if target is None:
        return {
            "status": "approval_unavailable",
            "message": "This question has to go to Telegram, but the project has no active Telegram reviewer. Nothing was changed. "
                       "An administrator can link one in the dashboard.",
        }
    connection, chat_ref = target
    conversation = next((
        item for item in list_conversations(
            tenant_id=tenant_id, project_id=project_id, channel_type="telegram",
        )
        if str(item.get("connection_id") or "") == str(connection.get("id") or "")
        and str(item.get("external_chat_id") or "") == str(chat_ref)
        and str(item.get("link_id") or "")
    ), None)
    if conversation is None:
        return {
            "status": "approval_unavailable",
            "message": "The active Telegram reviewer has no project conversation for this approval.",
        }

    payload = {
        "kind": "mcp_human_approval", "key": key,
        "tool": tool_name, "client_id": str(getattr(actor, "client_id", "")),
    }
    if tool_name == "source_builds.approve" and subject is not None:
        payload["subject"] = subject
    if tool_name in VPS_APPROVED_TOOLS and subject is not None:
        payload["vps"] = {"target": _vps_target(subject), "content_hash": subject.get("content_hash")}
    open_seconds, use_seconds = approval_open_seconds(), approval_use_seconds(tool_name)
    if waiting is not None and not renew_unsent_action(waiting, open_seconds=open_seconds, use_seconds=use_seconds):
        return _awaiting(waiting, tool_name, "The question is being sent to Telegram.")
    action = waiting or create_action(
        tenant_id=tenant_id, project_id=project_id,
        conversation_id=str(conversation["id"]), payload_ref=json.dumps(payload, separators=(",", ":")),
        summary=summary if complete_summary else summary[:MAX_COMPLETE_SUMMARY],
        decision_options=("approve", "reject"), ttl_seconds=open_seconds, max_summary=MAX_COMPLETE_SUMMARY,
        request_key=key, client_id=payload["client_id"], tool_name=tool_name, use_seconds=use_seconds,
        telegram_only=telegram_only,
    )
    if action.get("reused"):
        # Another call asked the same thing at this moment. Its message is the only one the person gets.
        return _known_answer(action, state=request_state(action), tool_name=tool_name, telegram_only=telegram_only,
                             now=time.time()) or _awaiting(action, tool_name, "The question is in Telegram and has no answer yet.")
    intro = [earlier, "" if states_time(summary) else time_line(open_seconds, use_seconds)]
    try:
        delivered = await deliver_action(connection=connection, action=action,
                                         intro_text="\n".join(part for part in intro if part))
    except Exception as exc:
        # Nothing was confirmed sent: withdraw the pending row so a crash in
        # the adapter cannot leave an unseen "pending" action that blocks retry.
        reason = _redact_delivery_detail(f"{type(exc).__name__}: {exc}")
        logger.warning("Telegram approval delivery raised: %s", reason)
        try:
            cancel_action(tenant_id=tenant_id, action_id=str(action["id"]), reason=DELIVERY_FAILED_NOTE)
        except Exception:
            logger.warning("Could not withdraw undelivered Telegram approval action.")
        return {
            "status": "approval_unavailable",
            "message": f"Lynewright could not deliver the approval request to Telegram ({reason}). Call this tool again to retry.",
        }
    send_result = delivered.get("send_result", {})
    if not send_result.get("ok"):
        reason = _redact_delivery_detail(send_result.get("detail"))
        logger.warning("Telegram approval delivery failed: %s", reason or "no detail")
        try:
            cancel_action(tenant_id=tenant_id, action_id=str(action["id"]), reason=DELIVERY_FAILED_NOTE)
        except ActionError:
            pass  # The send was reported as failed, but the person has it and answered. The next call sees that.
        suffix = f" ({reason})" if reason else ""
        return {
            "status": "approval_unavailable",
            "message": f"Lynewright could not deliver the approval request to Telegram{suffix}. Call this tool again to retry.",
        }
    return _awaiting(action, tool_name, "The question was sent to Telegram.")


async def request_human_approval(
    *, context: Any, actor: Any, tool_name: str, project_id: str,
    subject: dict[str, Any], prompt: str, telegram_summary: str,
    channel: str = "auto", route_tenant_id: str | None = None,
    target_project_id: str = "", store: Any = None, complete_summary: bool = False,
) -> dict[str, Any]:
    """Ask where the administrator's choice says: in the connected MCP client, or in the linked Telegram chat."""
    from app.services import approval_preferences

    own_tenant_id = tenant_id = str(getattr(actor, "tenant_id", "") or "ten_default")
    if route_tenant_id:
        _validate_clean_approval_route(store=store, actor=actor, route_tenant_id=route_tenant_id,
                                       route_project_id=project_id, target_project_id=target_project_id)
        tenant_id = str(route_tenant_id)
    channel, telegram_only = approval_preferences.resolve_channel(
        places=[(own_tenant_id, target_project_id or project_id), (tenant_id, project_id)],
        client_id=str(getattr(actor, "client_id", "") or ""), requested=channel, tool_name=tool_name,
        project_ids=getattr(actor, "project_ids", ()) or (),
    )
    # A server change whose approval must be signed: only the process that receives the tap can sign it.
    telegram_only = telegram_only or bool(tool_name in VPS_APPROVED_TOOLS and subject.get("signature_required"))
    key = _approval_key(
        tool_name=tool_name, actor=actor, project_id=project_id, subject=subject,
    )

    async def ask_in_telegram() -> dict[str, Any]:
        return await _telegram_approval(
            tenant_id=tenant_id, project_id=project_id, key=key,
            tool_name=tool_name, actor=actor, summary=telegram_summary,
            subject=subject, complete_summary=complete_summary,
            **({"telegram_only": True} if telegram_only else {}),
        )

    if channel == "telegram" or telegram_only:
        return await ask_in_telegram()
    client_params = context.session.client_params
    client_capabilities = getattr(client_params, "capabilities", None)
    elicitation_capability = getattr(client_capabilities, "elicitation", None)
    supports_form = elicitation_capability is not None and getattr(elicitation_capability, "form", None) is not None
    if not supports_form:
        return await ask_in_telegram()
    earlier = _find_telegram_action(tenant_id=tenant_id, key=key)
    if earlier is not None and request_state(earlier) in {"waiting", "approved", "refused", "in_use"}:
        # The person already has this exact question, or answered it. A second prompt could only contradict that.
        return await ask_in_telegram()

    asked_at = time.monotonic()
    try:
        response = await context.elicit(message=prompt, schema=HumanApprovalForm)
    except Exception as exc:
        # Some clients advertise elicitation but do not implement form mode.
        # Only the protocol's "method not found" response is safe to downgrade;
        # timeouts and transport failures must not create a second prompt.
        error = getattr(exc, "error", None)
        if (getattr(error, "code", None) == -32601
                or type(exc).__name__ == "NoBackChannelError"
                or "no back-channel" in str(exc).casefold()
                or "no back channel" in str(exc).casefold()):
            return await ask_in_telegram()
        raise

    if response.action in {"decline", "cancel"} and time.monotonic() - asked_at < _auto_decline_seconds():
        # Faster than a person can read: the app answered by itself. That is nobody's decision.
        logger.info("%s declined an approval prompt by itself; asking in Telegram.", getattr(actor, "client_id", "A client"))
        result = await ask_in_telegram()
        if result.get("status") == "approval_unavailable":
            return {**result, "message": (
                "The assistant's app answered this question by itself before a person could read it. That was not counted as a "
                f"refusal, and nothing was changed. Asking in Telegram did not work either: {result.get('message')}")}
        return result
    if response.action == "decline":
        return {"status": "declined", "decision": "reject"}
    if response.action == "cancel":
        return {"status": "cancelled"}
    decision = str(response.data.decision)
    reason = str(response.data.reason or "").strip()
    if decision == "reject" and tool_name == "reviews.decide" and not reason:
        reason_response = await context.elicit(
            message="Add a short reason for rejecting this review.",
            schema=RejectionReasonForm,
        )
        if reason_response.action != "accept":
            return {"status": "cancelled", "decision": "reject"}
        reason = str(reason_response.data.reason).strip()
    return {
        "status": "approved" if decision == "approve" else "rejected",
        "decision": decision, "reason": reason,
        "approved_by": f"mcp_client:{getattr(actor, 'client_id', 'unknown')}",
    }


_CURRENT_USE: ContextVar[dict[str, bool] | None] = ContextVar("lynewright_mcp_approval_use", default=None)


def note_action_started() -> None:
    """Called when all admission checks passed and the approved action itself begins."""
    use = _CURRENT_USE.get()
    if use is not None:
        use["started"] = True


def _nothing_was_done(exc: BaseException, *, tool_name: str, started: bool) -> bool:
    """Only when this is certain is a tap given back; every doubt keeps it spent."""
    from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError

    if not started:
        return True
    if tool_name in _OUTSIDE_TOOLS or tool_name.startswith(("social.", "vps.")):
        return False
    return isinstance(exc, (PlatformConflictError, PlatformNotFoundError, PlatformValidationError))


def _settle_claim(claim: dict[str, Any], token: str, *, outcome: str) -> None:
    from app.services.interaction_actions import consume_action, release_action

    try:
        if outcome == "released":
            release_action(action_id=str(claim["action_id"]), token=token)
        else:
            consume_action(action_id=str(claim["action_id"]), token=token, outcome=outcome)
    except Exception:
        # The claim stays, so the tap cannot be used again. The action's own result must still reach the caller.
        logger.exception("Could not record how an approval was used.")


async def use_approval_once(claim: dict[str, Any] | None, *, tool_name: str, action: Callable[[], Awaitable[Any]]) -> Any:
    """Run the approved action with a decision that no other call can use at the same time or again.

    ``claim`` is None for an answer given inside the client's own prompt: it lives only in this one call.
    """
    if claim is None:
        return await action()
    from app.services.interaction_actions import claim_action

    token = claim_action(tenant_id=str(claim["tenant_id"]), action_id=str(claim["action_id"]), status=str(claim["status"]))
    if token is None:
        return {
            "status": "approval_already_used", "action_id": claim["action_id"],
            "message": "Another call used this approval a moment ago, or its time ran out. Nothing was done by this call. "
                       "Check the current state before you ask the person again.",
        }
    use = {"started": False}
    binding = _CURRENT_USE.set(use)
    try:
        result = await action()
    except BaseException as exc:  # Also a cancelled call: its thread may still be working.
        certain = _nothing_was_done(exc, tool_name=tool_name, started=use["started"])
        _settle_claim(claim, token, outcome="released" if certain else "failed" if isinstance(exc, Exception) else "unknown")
        raise
    finally:
        _CURRENT_USE.reset(binding)
    # The server's writer was not reached. It keeps its own record of used decisions, so giving this one back is safe.
    unreachable = tool_name in VPS_APPROVED_TOOLS and isinstance(result, dict) and result.get("error") == "writer_unavailable"
    _settle_claim(claim, token, outcome="released" if unreachable else "done")
    return result


def _source_build_approval_target(store: Any, action: dict[str, Any], subject: dict[str, Any], actor_id: str) -> tuple[str, str]:
    from app.services.platform_services import PlatformConflictError

    action_tenant = str(action["tenant_id"])
    action_project = str(action["project_id"])
    target_tenant = str(subject.get("target_tenant_id") or action_tenant)
    target_project = str(subject.get("target_project_id") or action_project)
    if (target_tenant, target_project) == (action_tenant, action_project):
        return target_tenant, target_project
    if store is None:
        raise PlatformConflictError("A delegated source-build approval cannot be applied without its workspace registry.")
    with store.connection() as db:
        row = db.execute("""SELECT e.source_tenant_id,g.admin_user_id FROM mcp_clean_environments e
            JOIN mcp_oauth_grants g ON g.grant_id=e.grant_id
            WHERE e.tenant_id=? AND e.project_id=? AND g.actor_id=? AND g.revoked_at IS NULL""",
            (target_tenant, target_project, actor_id)).fetchone()
        if row is None or str(row["source_tenant_id"]) != action_tenant:
            raise PlatformConflictError("The Telegram approval is not bound to this active clean workspace and parent.")
        for tenant_id in (action_tenant, target_tenant):
            member = db.execute("""SELECT 1 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id
                WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND m.role IN ('owner','admin') AND t.status='active'""",
                (tenant_id, row["admin_user_id"])).fetchone()
            if member is None:
                raise PlatformConflictError("The clean-workspace owner is no longer an administrator of both workspaces.")
        for tenant_id, project_id in ((action_tenant, action_project), (target_tenant, target_project)):
            project = db.execute("SELECT 1 FROM tenant_projects WHERE tenant_id=? AND project_id=? AND status='active'",
                                 (tenant_id, project_id)).fetchone()
            if project is None:
                raise PlatformConflictError("The Telegram approval project is no longer active in its recorded workspace.")
    return target_tenant, target_project


def apply_tapped_source_build(action: dict[str, Any], *, store: Any = None) -> dict[str, Any] | None:
    """Queue the reviewed build right after the tap, using that tap up. None when there is nothing to queue here."""
    from app.services.interaction_actions import assistant_request, claim_action

    request = assistant_request(action)
    if (request is None or request["tool"] != "source_builds.approve" or action.get("status") != "approved"
            or not isinstance(request.get("subject"), dict)):
        return None
    claim = {"action_id": action["id"], "tenant_id": action["tenant_id"], "status": "approved"}
    token = claim_action(**claim)
    if token is None:
        return None  # The assistant's own call was faster and is doing it.
    try:
        build = apply_telegram_source_build_approval(action, store=store)
    except Exception as exc:
        certain = _nothing_was_done(exc, tool_name="source_builds.approve", started=True)
        _settle_claim(claim, token, outcome="released" if certain else "failed")
        raise
    _settle_claim(claim, token, outcome="done" if build is not None else "released")
    return build


def apply_telegram_source_build_approval(action: dict[str, Any], *, store: Any = None) -> dict[str, Any] | None:
    """Queue the exact reviewed build without requiring the assistant to resume."""
    from types import SimpleNamespace
    from app.services.source_builds import SourceBuilds
    from app.services.platform_services import PlatformConflictError

    try:
        payload = json.loads(str(action.get("payload_ref") or "{}"))
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("kind") != "mcp_human_approval" or payload.get("tool") != "source_builds.approve" or action.get("status") != "approved":
        return None
    if action.get("resolved_via") != "telegram" or not action.get("resolved_by"):
        raise PlatformConflictError("A verified Telegram reviewer decision is required.")
    subject = payload.get("subject")
    if not isinstance(subject, dict):
        return None  # Older prompts are resumed through the original MCP tool.
    actor = SimpleNamespace(client_id=payload.get("client_id", ""))
    project_id = str(action["project_id"])
    if payload.get("key") != _approval_key(tool_name="source_builds.approve", actor=actor, project_id=project_id, subject=subject):
        raise PlatformConflictError("Telegram build approval does not match its exact request.")
    tenant_id, project_id = _source_build_approval_target(store, action, subject, actor.client_id)
    builds, build_id = SourceBuilds(tenant_id=tenant_id), str(subject["build_id"])
    exact = {"intent_hash": str(subject["intent_hash"]), "project_id": project_id, "client_id": actor.client_id}
    approved_by = f"telegram:{action['resolved_by']}"
    try:
        return builds.approve(build_id, actor=approved_by, **exact)
    except PlatformConflictError:
        current = builds.get(build_id, project_id=project_id, client_id=actor.client_id)
        if current["state"] != "awaiting_approval" or float(current["expires_at"]) > time.time():
            raise
    # The tap is in time; only the build's own, shorter review window ran out. The approval tool renews it the same way.
    builds.refresh_approval_window(build_id, **exact)
    return builds.approve(build_id, actor=approved_by, **exact)


def _receipt_table(db: Any) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS vps_approval_receipts (
        action_id TEXT PRIMARY KEY, approved_by TEXT NOT NULL, approved_at REAL NOT NULL, signature TEXT NOT NULL)""")


def sign_vps_approval(action: dict[str, Any], *, store: Any = None) -> bool:
    """Sign a Telegram tap for the server's writer. Runs only in the process that received the tap.

    LYNEWRIGHT_VPS_APPROVAL_KEY_FILE belongs in the API service and never in the MCP service, so an MCP process that
    was taken over cannot invent an approval on its own.
    """
    import os

    key_file = os.getenv("LYNEWRIGHT_VPS_APPROVAL_KEY_FILE", "").strip()
    if not key_file or action.get("status") != "approved":
        return False
    if action.get("resolved_via") != "telegram" or not action.get("resolved_by"):
        return False
    try:
        payload = json.loads(str(action.get("payload_ref") or "{}"))
    except (TypeError, ValueError):
        return False
    target = payload.get("vps") if isinstance(payload, dict) else None
    if (not isinstance(target, dict) or payload.get("kind") != "mcp_human_approval"
            or payload.get("tool") not in VPS_APPROVED_TOOLS
            or not re.fullmatch(r"vps[pca]_[0-9a-f]{24}", str(target.get("target") or ""))
            or not re.fullmatch(r"[0-9a-f]{64}", str(target.get("content_hash") or ""))):
        return False
    from app.services.platform_services import PlatformStore
    from app.services.vps_access.approvals import read_key, sign_receipt

    approved_by, approved_at = f"telegram:{action['resolved_by']}", time.time()
    signature = sign_receipt(read_key(key_file), scope=f"{payload['tool']}:{target['target']}",
                             content_hash=target["content_hash"], decision_id=str(action["id"]), approved_by=approved_by, approved_at=approved_at)
    with (store or PlatformStore()).connection() as db:
        _receipt_table(db)
        db.execute("INSERT OR IGNORE INTO vps_approval_receipts VALUES(?,?,?,?)",
                   (str(action["id"]), approved_by, approved_at, signature))
        db.commit()
    return True


def vps_approval_receipt(store: Any, action_id: str) -> dict[str, Any]:
    """The signed fields of one tap, or nothing; the writer refuses an approval without a valid signature."""
    with store.connection() as db:
        _receipt_table(db)
        row = db.execute("SELECT approved_by,approved_at,signature FROM vps_approval_receipts WHERE action_id=?",
                         (action_id,)).fetchone()
    return {"approved_by": row[0], "approved_at": row[1], "signature": row[2]} if row else {}


__all__ = ["approval_open_seconds", "approval_use_seconds", "apply_tapped_source_build", "apply_telegram_source_build_approval",
           "bind_human_approval", "current_human_approval", "may_ask_again_at", "note_action_started", "request_human_approval",
           "request_state", "sign_vps_approval", "use_approval_once", "utc_text", "vps_approval_receipt"]
