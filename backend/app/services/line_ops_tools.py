"""MCP tools for explicit line promotion and superseded-review hygiene.

Read-only: ``automation.prepare_promotion``, ``reviews.list_superseded``.
Human-approval tools (gated in mcp_server._HUMAN_APPROVAL_TOOL_NAMES):
``automation.promote``, ``automation.rollback_promotion``,
``reviews.close_superseded``. Each handler refuses unless the MCP approval
wrapper bound a human ``approve`` decision whose ``approval_subject`` equals the
subject recomputed here from the current state.
"""
from __future__ import annotations

from typing import Any

from app.services.mcp_human_approval import bind_human_approval, current_human_approval
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformConflictError, PlatformOperationError, PlatformValidationError

LINE_OPS_APPROVAL_TOOL_NAMES = frozenset({
    "automation.promote", "automation.rollback_promotion", "reviews.close_superseded",
})
LINE_OPS_TOOL_NAMES = LINE_OPS_APPROVAL_TOOL_NAMES | {"automation.prepare_promotion", "reviews.list_superseded"}


def _service(store: Any, tenant_id: str):
    from app.services.line_promotion import LinePromotionService

    return LinePromotionService(store, tenant_id=tenant_id)


def _scope(actor: CapabilityActor, args: dict[str, Any]) -> tuple[str, str]:
    from app.services.assistant_tools import _project

    return _project(actor, str(args.get("project_id") or ""))


def _mode(name: str) -> str:
    return "rollback" if name == "automation.rollback_promotion" else "promote"


def _short(value: Any, limit: int = 6000) -> str:
    import json

    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    return text[:limit] + ("\n…" if len(text) > limit else "")


def _line_difference(store: Any, tenant_id: str, change: dict[str, Any]) -> str:
    """What the new line does differently, field by field; empty when the old line is gone."""
    from app.services.clear_messages import change_lines
    from app.services.line_engine import ProductionLineStore
    from app.services.platform_services import PlatformNotFoundError

    lines = ProductionLineStore(store, tenant_id=tenant_id)
    try:
        old, new = lines.get_line(str(change["old"])), lines.get_line(str(change["new"]))
    except PlatformNotFoundError:
        return ""
    return "\n".join(["What changes in the line:", *change_lines(old["definition"], new["definition"], budget=6000, width=400)]) + "\n"


def approval_request(store: Any, actor: CapabilityActor, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """(project_id, subject, prompt) for one approval tool, from the CURRENT state.

    Refuses when the caller's plan_hash differs from the recomputed one, like
    automation.authorize refuses a changed plan revision.
    """
    if name not in LINE_OPS_APPROVAL_TOOL_NAMES:
        raise PlatformValidationError("Not a line-ops approval tool.")
    tenant_id, project_id = _scope(actor, arguments)
    service = _service(store, tenant_id)
    if name == "reviews.close_superseded":
        from app.services.line_promotion import SUPERSEDED_REASON

        subject, gates = service.close_subject(project_id, arguments.get("review_ids"))
        listing = [{key: gate[key] for key in (
            "run_id", "line_name", "stage_id", "age_hours", "publication_capable", "reasons",
        )} for gate in gates]
        prompt = (
            "Approve REJECTING these superseded Lynewright review gates? Each listed gate is decided as reject "
            f"with the reason \"{SUPERSEDED_REASON}\". Nothing is approved, published or deleted; "
            "run history is preserved.\n\n"
            f"Project: {project_id}\nGates ({len(gates)}): {_short(listing)}\n"
            f"Selection hash: {subject['selection_hash']}"
        )
        return project_id, subject, prompt
    automation_id = str(arguments.get("automation_id") or "")
    plan_hash = str(arguments.get("plan_hash") or "")
    plan = service.prepare(project_id, automation_id, arguments.get("target_line_id"), mode=_mode(name))
    if plan["plan_hash"] != plan_hash:
        raise PlatformConflictError("The promotion plan changed. Prepare it again and request approval again.")
    verb = "rolling back" if name == "automation.rollback_promotion" else "re-pointing"
    prompt = (
        f"Approve {verb} this Lynewright automation to a different production line? Only action.line_id changes; "
        "the schedule, payload and cooldown stay the same. This does not start a run.\n\n"
        f"Project: {project_id}\nAutomation: {plan['automation_name']} ({plan['automation_id']})\n"
        f"Current line: {plan['change']['old']}\nNew line: {plan['change']['new']}\n"
        f"{_line_difference(store, tenant_id, plan['change'])}"
        f"Candidate: {_short(plan['candidate'], 2500)}\nWarnings: {_short(plan['warnings'], 1500)}\n"
        f"Plan hash: {plan_hash}"
    )
    from app.services.line_promotion import LinePromotionService

    return project_id, LinePromotionService.approval_subject(project_id, plan["automation_id"], plan_hash), prompt


def register_line_ops_tools(runtime: Any) -> None:
    obj = {"type": "object", "additionalProperties": False}
    project_property = {"project_id": {"type": "string", "description": "Optional authorized project ID."}}
    automation_property = {"automation_id": {"type": "string", "pattern": "^oam_[a-f0-9]{24}$"}}
    hash_property = {"plan_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}
    line_property = {"target_line_id": {"type": "string", "minLength": 1, "maxLength": 160}}

    def prepare_promotion(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _scope(actor, args)
        mode = str(args.get("mode") or "promote")
        return _service(runtime.store, tenant_id).prepare(
            project_id, str(args.get("automation_id") or ""), args.get("target_line_id"), mode=mode,
        )

    def _apply(name: str, actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
        tenant_id, project_id = _scope(actor, args)
        return _service(runtime.store, tenant_id).apply(
            project_id, str(args.get("automation_id") or ""), str(args.get("plan_hash") or ""), approval,
            mode=_mode(name), target_line_id=args.get("target_line_id"),
        )

    def promote(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        return _apply("automation.promote", actor, args)

    def rollback_promotion(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        return _apply("automation.rollback_promotion", actor, args)

    def list_superseded(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _scope(actor, args)
        return _service(runtime.store, tenant_id).list_superseded(project_id)

    def close_superseded(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.line_promotion import SUPERSEDED_REASON

        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
        tenant_id, project_id = _scope(actor, args)
        definition = runtime.get_definition("reviews.decide")
        if definition is None:
            raise PlatformOperationError("The review decision path is unavailable.")
        # The human approved REJECTING this exact set. Each gate goes through the
        # reviews.decide handler with a bound decision of "reject" and the fixed
        # reason, so neither the assistant nor this tool can turn it into an approval.
        # Exception: with the owner's Telegram approval, gates on review_by:
        # telegram lines are rejected by the service through the Telegram bot's own
        # reject path instead (reviews.decide refuses every Telegram line).
        reject_context = {
            "status": "rejected", "decision": "reject", "reason": SUPERSEDED_REASON,
            "approved_by": str(approval.get("approved_by") or ""),
            "action_id": str(approval.get("action_id") or ""),
            "approval_subject": approval.get("approval_subject"),
            "approval_project_id": approval.get("approval_project_id"),
        }

        def decide(gate: dict[str, Any]) -> dict[str, Any]:
            with bind_human_approval(reject_context):
                return definition.handler(actor, {
                    "run_id": gate["run_id"], "stage_id": gate["stage_id"], "project_id": project_id,
                    "decision": "reject", "reason": SUPERSEDED_REASON,
                })

        return _service(runtime.store, tenant_id).close_superseded(
            project_id, args.get("review_ids"), approval, decide=decide,
        )

    tools = [
        ("automation.prepare_promotion", "automation:read",
         "Read-only plan to re-point one line automation to an exact enabled line revision (mode=promote, with target_line_id) "
         "or back to the target recorded by its last applied promotion (mode=rollback). Returns the current target, the candidate "
         "(version, updated_at, image digests, publication stages, whether it ever completed a run), warnings and plan_hash. Changes nothing.",
         prepare_promotion, obj | {"required": ["automation_id"], "properties": {
             **project_property, **automation_property, **line_property,
             "mode": {"type": "string", "enum": ["promote", "rollback"], "default": "promote"}}}, True, False),
        ("automation.promote", "automation:approve",
         "Request human approval in this AI conversation or the linked Telegram reviewer to re-point this automation to the "
         "prepared line. Bound to plan_hash; refuses if the automation or candidate changed. Changes only action.line_id, "
         "records line.promotion.applied, and starts no run.",
         promote, obj | {"required": ["automation_id", "target_line_id", "plan_hash"], "properties": {
             **project_property, **automation_property, **line_property, **hash_property}}, False, True),
        ("automation.rollback_promotion", "automation:approve",
         "Request human approval to restore the line recorded as old_line_id in this automation's last line.promotion.applied "
         "event. Prepare it with automation.prepare_promotion mode=rollback. Changes only action.line_id and records "
         "line.promotion.rolled_back.",
         rollback_promotion, obj | {"required": ["automation_id", "plan_hash"], "properties": {
             **project_property, **automation_property, **hash_property}}, False, True),
        ("reviews.list_superseded", "reviews:read",
         "Read-only report of waiting review gates on superseded runs (not an automation target, and a newer run of the same "
         "purpose exists or the run is older than 72 h), each with a publication_capable flag, plus enabled old line revisions "
         "the owner may decide to disable. Decides nothing.",
         list_superseded, obj | {"properties": project_property}, True, False),
        ("reviews.close_superseded", "reviews:decide",
         "Request human approval to REJECT the listed superseded review gates with the fixed reason "
         "'superseded: closed by line promotion hygiene'. Refuses any run id not in the current superseded list. Never approves "
         "or publishes anything.",
         close_superseded, obj | {"required": ["review_ids"], "properties": {
             **project_property,
             "review_ids": {"type": "array", "minItems": 1, "maxItems": 100,
                            "items": {"type": "string", "minLength": 1, "maxLength": 160},
                            "description": "Run ids from reviews.list_superseded."}}}, False, True),
    ]
    from app.services.assistant_tools import _tool

    for name, capability, description, handler, schema, read_only, destructive in tools:
        _tool(runtime, name, capability, description, handler, schema, read_only=read_only, destructive=destructive)


__all__ = ["LINE_OPS_APPROVAL_TOOL_NAMES", "LINE_OPS_TOOL_NAMES", "approval_request", "register_line_ops_tools"]
