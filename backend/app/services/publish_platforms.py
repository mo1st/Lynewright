"""Ask on which platforms an approved result goes out by itself.

A line often publishes one result to several platforms. After the reviewer taps Approve in
Telegram, a second message lists those platforms with a tick each. Only the ticked ones are
published by the line; the others are left for the reviewer to publish by hand.

The question belongs to the review, not to a stage of its own: the review stays open until it is
answered, so its reminder, expiry and change buttons keep working and nothing is published in
between. The answer is stored with the approval as ``publish_services``; the line engine then
narrows or skips the publishing stages that follow (see ``ProductionLineEngine``).

A publishing stage is an operation stage named ``publish…`` whose arguments list its ``services``.
"""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from app.services import choice_channel

NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "linkedin": "LinkedIn", "x": "X"}
_OPERATION_KINDS = {"operation", "stepped_operation", "async_operation"}
STATE = "_publish_platforms"
# A platform does not list a fresh post at once; before this long nothing is posted a second time.
SETTLE_SECONDS = 300.0


def name(service: str) -> str:
    return NAMES.get(service, service.replace("_", " ").title())


def publishes(stage: dict[str, Any]) -> bool:
    """Whether this stage makes something public; it must never be started twice as new work."""
    return stage.get("kind") in _OPERATION_KINDS and str(stage.get("operation") or "").startswith("publish")


def stage_services(stage: dict[str, Any]) -> list[str]:
    """The platforms this stage publishes to, or an empty list when it is not a publishing stage."""
    args = stage.get("args_template")
    if not publishes(stage):
        return []
    services = args.get("services") if isinstance(args, dict) else None
    if not isinstance(services, list) or not all(isinstance(item, str) and "{{" not in item for item in services):
        return []
    return list(dict.fromkeys(services))


def chosen_before(stages: list[dict[str, Any]], context: dict[str, Any], stage_id: str) -> list[str] | None:
    """The reviewer's platforms that apply to this stage; None when nobody was asked."""
    chosen: list[str] | None = None
    for stage in stages:
        if str(stage["id"]) == stage_id:
            break
        if stage.get("kind") == "gate:review":
            output = ((context.get("stages") or {}).get(str(stage["id"])) or {}).get("output") or {}
            value = output.get("publish_services") if isinstance(output, dict) else None
            chosen = [str(item) for item in value] if isinstance(value, list) else None
    return chosen


# ---- the Telegram question


def _engine_and_run(session: dict[str, Any]) -> tuple[Any, str]:
    from app.services.line_engine import ProductionLineEngine

    run_id = str((session["submit"].get("payload") or {}).get("line_run_id") or "")
    return ProductionLineEngine(tenant_id=str(session["tenant_id"])), run_id


def services_for(session: dict[str, Any], index: int) -> list[str]:
    """The platforms to ask about when this option is tapped; empty when there is nothing to ask."""
    options = session.get("options") or []
    if not (session.get("submit") or {}).get("telegram_review") or not 0 <= index < len(options):
        return []
    key = options[index].get("key")
    if not isinstance(key, dict) or key.get("approved") is not True or "publish_services" in key:
        return []
    engine, run_id = _engine_and_run(session)
    return engine.publish_question(run_id) if run_id else []


def _save_state(session_id: str, change: Any) -> dict[str, Any]:
    """Change the question's stored state in one step, so two quick taps cannot undo each other."""
    with closing(choice_channel._db()) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT submit_json,status FROM choice_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None or row["status"] != "open":
            db.rollback()
            raise choice_channel.ChoiceError("That choice was already recorded.")
        submit = json.loads(row["submit_json"] or "{}")
        submit[STATE] = change(dict(submit.get(STATE) or {}))
        db.execute("UPDATE choice_sessions SET submit_json=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (json.dumps(submit), session_id))
        db.commit()
    return submit[STATE]


def state_of(session: dict[str, Any]) -> dict[str, Any]:
    state = (session.get("submit") or {}).get(STATE)
    if not isinstance(state, dict) or not state.get("services"):
        raise choice_channel.ChoiceError("Tap Approve on the review first.")
    return state


def message_id(session: dict[str, Any]) -> str:
    """The Telegram message that holds the platform question; empty when it was not asked."""
    return str(((session.get("submit") or {}).get(STATE) or {}).get("message_id") or "")


def begin(session_id: str, index: int, services: list[str]) -> dict[str, Any]:
    """Start (or start again) with every platform ticked. Returns the state, with the old message's id."""
    return _save_state(session_id, lambda old: {
        "services": services, "on": services, "option": index, "message_id": str(old.get("message_id") or ""),
    })


def remember_message(session_id: str, message_id: str) -> None:
    _save_state(session_id, lambda old: {**old, "message_id": str(message_id)})


def _approved(session: dict[str, Any]) -> str:
    about = str((session.get("submit") or {}).get("_about") or "")
    return f"✅ Approved: {session.get('title') or 'result'}" + (f"\nAbout: {about}" if about else "")


def question(session: dict[str, Any]) -> str:
    return (f"{_approved(session)}\n\n"
            "Where should I publish it for you? Tap a platform to switch it on or off, then tap Publish.\n"
            "Nothing is published until you do.")


def buttons(session_id: str, state: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    prefix, on = choice_channel.CALLBACK_PREFIX, state["on"]
    ticks = tuple((f"{'✅' if service in on else '⬜'} {name(service)}", f"{prefix}t:{session_id}:{index}")
                  for index, service in enumerate(state["services"]))
    publish = (f"🚀 Publish on {', '.join(name(service) for service in on)}"[:64], f"{prefix}s:{session_id}")
    return (*ticks, *((publish,) if on else ()), ("✋ Publish nothing, I'll do it myself", f"{prefix}o:{session_id}"))


def toggle(*, session_id: str, index: int, link: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    session = choice_channel._require_open(session_id, link)
    if not 0 <= index < len(state_of(session)["services"]):
        raise choice_channel.ChoiceError("Unknown option.")

    def change(old: dict[str, Any]) -> dict[str, Any]:
        service = old["services"][index]
        on = set(old["on"]) ^ {service}
        return {**old, "on": [item for item in old["services"] if item in on]}

    return session, _save_state(session_id, change)


def submit(*, session_id: str, by_hand: bool, link: dict[str, Any]) -> dict[str, Any]:
    """Record the approval together with the ticked platforms (or none) and let the run go on."""
    session = choice_channel._require_open(session_id, link)
    state = state_of(session)
    chosen = [] if by_hand else list(state["on"])
    if not chosen and not by_hand:
        raise choice_channel.ChoiceError("No platform is on. Switch one on, or tap Publish nothing.")
    return choice_channel.pick(session_id=session_id, index=int(state["option"]), link=link,
                               extra={"publish_services": chosen})


def answer_text(session: dict[str, Any], chosen: list[str]) -> str:
    rest = [service for service in state_of(session)["services"] if service not in chosen]
    lines = [_approved(session)]
    if chosen:
        lines.append(f"I publish on: {', '.join(name(service) for service in chosen)}")
    if rest:
        lines.append(f"Left for you: {', '.join(name(service) for service in rest)}")
    return "\n".join(lines)
