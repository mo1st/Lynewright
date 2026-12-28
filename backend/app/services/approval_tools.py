"""Read-only MCP tools: an assistant sees the approvals it asked for itself, and can wait for the answer.

Nothing here can answer, cancel or change a request. A waiting call holds no thread: it is woken by
the commit that records the tap, from whichever process received it.
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import Any

from app.database import get_connection, init_db
from app.services.interaction_actions import assistant_request, epoch_of, get_action, list_client_requests
from app.services.mcp_human_approval import DELIVERY_FAILED_NOTE, may_ask_again_at, request_state, utc_text
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformNotFoundError
from app.services.tenant_schema import DEFAULT_TENANT_ID
from app.services.tool_models import CoreToolDefinition
from app.services.work_watch import claim_with_wait, pending_probe

APPROVAL_TOOL_NAMES = frozenset({"approvals.list", "approvals.get"})
WAIT_SECONDS = 25
_LISTED = 20
_JUST_ANSWERED = "resolved_at_epoch>CAST(strftime('%s','now') AS INTEGER)-120"
# One row per request and one per assistant, for answers of the last two minutes only.
ANSWERS = pending_probe(
    f"SELECT id AS key,status AS token FROM interaction_actions WHERE {_JUST_ANSWERED}",
    f"SELECT client_id AS key,id||status AS token FROM interaction_actions WHERE {_JUST_ANSWERED} AND client_id<>''",
)


def _workspaces(actor: CapabilityActor) -> list[str]:
    """The assistant's workspace and, for a clean test workspace, the one whose reviewer answers for it."""
    own = str(actor.tenant_id or DEFAULT_TENANT_ID)
    found = [own]
    with closing(get_connection()) as db:
        try:
            row = db.execute("SELECT source_tenant_id FROM mcp_clean_environments WHERE tenant_id=?", (own,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
            row = None
    if row is not None and row[0]:
        found.append(str(row[0]))
    return found


def _next_step(state: str, tool: str, action: dict[str, Any]) -> str:
    if state == "waiting":
        return (f"The person has not answered yet. Call approvals.get with this action_id and wait_seconds {WAIT_SECONDS}. "
                "Do not send the question again and do not look for another way.")
    if state == "approved":
        return f"Approved. Call {tool} again now with exactly the same arguments. This works once, until usable_until."
    if state == "in_use":
        return f"Another call to {tool} is using this approval now. Read the result of that call. Do not repeat it."
    if state == "used":
        if action.get("use_outcome") == "done":
            return "This approval was used and the action was carried out. Do not repeat it; read the current state."
        return ("This approval is used up, but the action did not end normally. Read the current state first. "
                f"Only if it is still needed, call {tool} again: the person is asked again.")
    if state == "refused":
        return ("The person refused. Do not do it in another way. Tell them, and ask what should change. "
                "The very same request can be sent again after ask_again_after.")
    if state == "cancelled":
        failed = action.get("resolution_note") == DELIVERY_FAILED_NOTE
        return f"The question {'could not be delivered' if failed else 'was withdrawn'}. Call {tool} again to ask again."
    unused = action.get("status") == "approved"
    return (f"{'The approval was not used in time' if unused else 'The person did not answer in time'}. "
            f"Call {tool} again with the same arguments to ask again.")


def describe(action: dict[str, Any], *, now: float | None = None, full: bool = True) -> dict[str, Any]:
    """One request in the words of an assistant: its state, its times and the next tool to call."""
    request = assistant_request(action) or {}
    status, ends = str(action.get("status") or ""), utc_text(action.get("expires_at_epoch"))
    # A refusal that was carried out (a refused review) is still a refusal.
    state, tool = "refused" if status == "rejected" else request_state(action, now), str(request.get("tool") or "")
    answered = action.get("resolved_at_epoch") or epoch_of(action.get("resolved_at"))
    question = str(action.get("summary") or "")
    return {
        "action_id": action["id"], "tool": tool, "project_id": str(action.get("project_id") or ""), "state": state,
        "question": question if full else next((line for line in question.splitlines() if line.strip()), "")[:300],
        "asked_at": utc_text(epoch_of(action.get("created_at"))),
        "open_until": ends if status == "pending" else None,
        "answered_at": utc_text(answered) if status in {"approved", "rejected"} else None,
        "usable_until": ends if state == "approved" else None,
        "reason": str(action.get("resolution_note") or "") if state == "refused" else "",
        "ask_again_after": utc_text(may_ask_again_at(action)) if state == "refused" else None,
        "next_tool": "approvals.get" if state == "waiting" else tool if state in {"approved", "expired", "cancelled"} else None,
        "next_step": _next_step(state, tool, action),
    }


def _within_access(actor: CapabilityActor, action: dict[str, Any]) -> bool:
    """A project that was taken away from this assistant takes its questions along."""
    return (str(action.get("tenant_id") or "") != str(actor.tenant_id or DEFAULT_TENANT_ID)
            or str(action.get("project_id") or "") in set(actor.project_ids))


def _own_request(actor: CapabilityActor, action_id: str) -> dict[str, Any]:
    for tenant_id in _workspaces(actor):
        action = get_action(tenant_id=tenant_id, action_id=action_id)
        request = assistant_request(action) if action is not None else None
        # The same answer for "not yours" and "does not exist".
        if request is not None and actor.client_id and request["client_id"] == actor.client_id and _within_access(actor, action):
            return action
    raise PlatformNotFoundError("This assistant has no approval request with that action_id.")


def _get(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
    return describe(_own_request(actor, str(args.get("action_id") or "")))


def _list(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    rows = list_client_requests(tenant_ids=_workspaces(actor), client_id=actor.client_id,
                                limit=int(args.get("limit") or _LISTED)) if actor.client_id else []
    items = [describe(row, now=now, full=False) for row in rows if _within_access(actor, row)]
    # What still needs somebody comes first; both halves stay newest first.
    items.sort(key=lambda item: item["state"] not in {"waiting", "approved", "in_use"})
    waiting = [item["action_id"] for item in items if item["state"] == "waiting"]
    return {"approvals": items, "waiting": len(waiting), "next_step": (
        f"Call approvals.get with an action_id and wait_seconds {WAIT_SECONDS} to wait for that answer."
        if waiting else "No question of this assistant is waiting for an answer.")}


def register_approval_tools(runtime: Any) -> None:
    init_db()
    base = {"type": "object", "additionalProperties": False}
    wait = {"type": "integer", "minimum": 0, "maximum": 60, "default": 0,
            "description": f"Wait up to this long for the person's answer; use {WAIT_SECONDS}. The call returns at once when they "
                           "tap, and may return earlier than asked. Call it again while the state is waiting."}
    for name, description, handler, schema in (
        ("approvals.list", "List the approval requests this assistant sent, newest first, with their state and the next step. "
                           "Read-only: it cannot answer or cancel a request.",
         _list, base | {"properties": {
             "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": _LISTED}, "wait_seconds": wait}}),
        ("approvals.get", "Read one approval request of this assistant, or wait for its answer with wait_seconds. "
                          "Use it after a tool said that a person has to approve. Read-only: it cannot answer the request.",
         _get, base | {"required": ["action_id"], "properties": {
             "action_id": {"type": "string", "pattern": "^iax_[A-Za-z0-9_-]{1,80}$",
                           "description": "The action_id from the reply that asked for approval."},
             "wait_seconds": wait}}),
    ):
        runtime.register_tool(CoreToolDefinition(
            name=name, capability="reviews:read", description=description, handler=handler, input_schema=schema,
            read_only=True, destructive=False, risk_class="READ_ONLY"))


async def wait_for_answer(registry: Any, name: str, arguments: dict[str, Any]) -> Any:
    """The same read, held until one of the questions it shows is answered or the time is up."""
    actor = registry.current_actor()
    registry.consume_actor_call(actor)
    open_at_start: set[str] | None = None

    def read() -> dict[str, Any]:
        return registry.invoke(name, actor, arguments, policy_context={"approved_action": False})

    def answered(result: dict[str, Any]) -> bool:
        nonlocal open_at_start
        items = result["approvals"] if name == "approvals.list" else [result]
        waiting = {item["action_id"] for item in items if item["state"] == "waiting"}
        if open_at_start is None:
            open_at_start = waiting
        return not open_at_start or not open_at_start <= waiting

    return await claim_with_wait(
        registry.store, probe=ANSWERS, key=actor.client_id if name == "approvals.list" else str(arguments.get("action_id") or ""),
        wait_seconds=float(arguments.get("wait_seconds") or 0), claim=read, ready=answered, refresh_on_timeout=True,
        revalidate=registry.current_actor)


__all__ = ["ANSWERS", "APPROVAL_TOOL_NAMES", "describe", "register_approval_tools", "wait_for_answer"]
