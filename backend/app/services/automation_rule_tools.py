"""MCP tools for automation rules: "when this happens, and these checks hold, start that line".

Read-only: ``automation.list_rules``, ``automation.rule_history``,
``automation.rule_options``.
Human-approval tools (gated in mcp_server._HUMAN_APPROVAL_TOOL_NAMES):
``automation.save_rule`` (create or change) and ``automation.delete_rule``.
The approval is bound to the exact rule shown to the person and to the state
of the automation it changes; the handler recomputes that subject and refuses
on any difference.

Scope on purpose: these tools only write rules whose action starts a
production line of the assistant's own project. Objective and contract
automations are listed but stay dashboard-only.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.services.json_edits import EDITS_SCHEMA, apply_edits, same
from app.services.mcp_human_approval import current_human_approval
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformValidationError,
)

RULE_APPROVAL_TOOL_NAMES = frozenset({"automation.save_rule", "automation.delete_rule"})
RULE_TOOL_NAMES = RULE_APPROVAL_TOOL_NAMES | {
    "automation.list_rules", "automation.rule_history", "automation.rule_options",
}
_RULE_FIELDS = ("name", "trigger_type", "trigger_config", "action", "guard", "cooldown_seconds", "enabled")
_CHANGEABLE = ("name", "trigger_config", "action", "guard", "cooldown_seconds", "enabled")


def _scope(actor: CapabilityActor, args: dict[str, Any]) -> tuple[str, str]:
    from app.services.assistant_tools import _project

    return _project(actor, str(args.get("project_id") or ""))


def _service(store: Any, tenant_id: str):
    from app.services.operator_automation import OperatorAutomationService

    return OperatorAutomationService(store, tenant_id=tenant_id)


def _short(value: Any, limit: int = 5000) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    return text[:limit] + ("\n…" if len(text) > limit else "")


# The Telegram reviewer sees at most this many characters of the prompt (interaction_actions.create_action
# keeps summary[:2000]); MCP elicitation has no length limit of its own.
_PROMPT_CHARS = 2000


def _compact(rule: Any, preview: int) -> Any:
    """The rule with each long value inside its action and decider payloads cut to ``preview`` characters
    and marked with its full size; every key and every value outside the payloads stays as it is."""
    def cut(value: Any) -> Any:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(text) <= preview:
            return value
        size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))
        return f"{text[:preview]}… ({size:,} bytes)"

    def payload_cut(holder: Any) -> Any:
        if not isinstance(holder, dict) or not isinstance(holder.get("payload"), dict):
            return holder
        return {**holder, "payload": {key: cut(item) for key, item in holder["payload"].items()}}

    if not isinstance(rule, dict):
        return rule
    shown = {**rule, "action": payload_cut(rule.get("action"))} if "action" in rule else dict(rule)
    guard = rule.get("guard")
    if isinstance(guard, dict) and "decide" in guard:
        shown["guard"] = {**guard, "decide": payload_cut(guard["decide"])}
    return shown


_SHORTENED = re.compile(r"… \([\d,]+ bytes\)$")
_LIST_PREVIEW = 120


def _shortened_values(value: Any) -> bool:
    """Whether a value was copied from a shortened answer; saving it would destroy the real text."""
    if isinstance(value, dict):
        return any(_shortened_values(item) for item in value.values())
    if isinstance(value, list):
        return any(_shortened_values(item) for item in value)
    return isinstance(value, str) and _SHORTENED.search(value) is not None


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def rule_hash(automation: dict[str, Any]) -> str:
    """Names one exact content of a rule. When it last started or is due next does not count."""
    return _hash({key: automation.get(key) for key in ("id", *_RULE_FIELDS)})


def _edited(current: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """The changed fields that small edits to the current rule make, as if they had been sent in full."""
    if arguments.get("rule"):
        raise PlatformValidationError("Send either rule or edits, not both.")
    if not arguments.get("expected_hash"):
        raise PlatformValidationError("Edits need expected_hash: the rule_hash of this rule from automation.list_rules.")
    before = {key: current.get(key) for key in _CHANGEABLE}
    after = apply_edits(before, arguments["edits"])
    after.setdefault("guard", None)  # removing the guard is how a rule loses it
    missing = sorted(set(before) - set(after))
    if missing:
        raise PlatformValidationError(f"These fields cannot be removed: {', '.join(missing)}.")
    return {key: value for key, value in after.items() if key not in before or not same(before[key], value)}


def _view(automation: dict[str, Any]) -> dict[str, Any]:
    return {key: automation.get(key) for key in (
        "id", "name", "enabled", "project_id", "trigger_type", "trigger_config", "action", "guard",
        "cooldown_seconds", "last_triggered_at", "next_due_at_epoch",
    )} | {"manageable_here": bool((automation.get("action") or {}).get("line_id"))}


def _owned(service: Any, project_id: str, automation_id: str) -> dict[str, Any]:
    automation = service.get(automation_id)
    if str(automation.get("project_id") or "") != project_id:
        raise PlatformNotFoundError("Operator automation not found.")
    return automation


def _on_or_off(value: Any) -> bool:
    if not isinstance(value, bool):  # the text "false" would otherwise switch a rule on
        raise PlatformValidationError("enabled must be true or false.")
    return value


def _check_lines(store: Any, tenant_id: str, project_id: str, rule: dict[str, Any]) -> None:
    """A rule may only start lines of its own project (or lines without a project)."""
    from app.services.line_engine import ProductionLineStore

    lines = ProductionLineStore(store, tenant_id=tenant_id)
    wanted = [str((rule.get("action") or {}).get("line_id") or "")]
    decide = (rule.get("guard") or {}).get("decide") if isinstance(rule.get("guard"), dict) else None
    if isinstance(decide, dict) and decide.get("line_id"):
        wanted.append(str(decide["line_id"]))
    for line_id in wanted:
        if not line_id:
            raise PlatformValidationError("A rule needs an action with the line_id to start.")
        owner = str(lines.get_line(line_id).get("project_id") or "")
        if owner and owner != project_id:
            raise PlatformNotFoundError("Production line was not found in this project.")


def _planned(store: Any, actor: CapabilityActor, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """What this call would do, validated against the CURRENT state; changes nothing."""
    tenant_id, project_id = _scope(actor, arguments)
    service = _service(store, tenant_id)
    automation_id = str(arguments.get("automation_id") or "").strip()
    if name == "automation.delete_rule":
        current = _owned(service, project_id, automation_id)
        if not (current.get("action") or {}).get("line_id"):
            raise PlatformValidationError("Only automations that start a line can be deleted here.")
        return {"mode": "delete", "tenant_id": tenant_id, "project_id": project_id, "current": current, "rule": None}
    rule, edits = arguments.get("rule"), arguments.get("edits")
    if edits is not None and not automation_id:
        raise PlatformValidationError("Edits need the automation_id of the rule to change.")
    if edits is None and (not isinstance(rule, dict) or not rule):
        raise PlatformValidationError("rule must be an object.")
    if _shortened_values(rule):
        raise PlatformValidationError(
            "This rule contains a shortened value (it ends with a size in bytes). Read the full rule with "
            "automation.list_rules and its automation_id, then send the complete value.")
    if automation_id:
        current = _owned(service, project_id, automation_id)
        if not (current.get("action") or {}).get("line_id"):
            raise PlatformValidationError("Only automations that start a line can be changed here.")
        if arguments.get("expected_hash") and arguments["expected_hash"] != rule_hash(current):
            raise PlatformConflictError("This rule changed after it was read, and nothing was overwritten. "
                                        "Call automation.list_rules again and make the change against that version.")
        if edits is not None:
            rule = _edited(current, arguments)
        unknown = sorted(set(rule) - set(_CHANGEABLE))
        if unknown:
            raise PlatformValidationError(
                f"These fields cannot be changed: {', '.join(unknown)}. Changeable: {', '.join(_CHANGEABLE)}."
            )
        if "action" in rule and not (isinstance(rule["action"], dict) and rule["action"].get("line_id")):
            raise PlatformValidationError("A rule needs an action with the line_id to start.")
        merged = service.check(
            name=rule.get("name", current["name"]), trigger_type=current["trigger_type"],
            trigger_config=rule.get("trigger_config", current["trigger_config"]),
            action=rule.get("action", current["action"]), guard=rule.get("guard", current.get("guard")),
            cooldown_seconds=rule.get("cooldown_seconds", current["cooldown_seconds"]),
        )
        merged["enabled"] = _on_or_off(rule.get("enabled", bool(current["enabled"])))
        _check_lines(store, tenant_id, project_id, merged)
        patch = {key: rule[key] for key in _CHANGEABLE if key in rule}
        return {"mode": "update", "tenant_id": tenant_id, "project_id": project_id, "current": current,
                "rule": merged, "patch": patch}
    unknown = sorted(set(rule) - set(_RULE_FIELDS))
    if unknown:
        raise PlatformValidationError(f"Unknown rule field(s): {', '.join(unknown)}. Allowed: {', '.join(_RULE_FIELDS)}.")
    if not (isinstance(rule.get("action"), dict) and rule["action"].get("line_id")):
        raise PlatformValidationError("A rule needs an action with the line_id to start.")
    checked = service.check(
        name=rule.get("name", ""), trigger_type=str(rule.get("trigger_type") or ""),
        trigger_config=rule.get("trigger_config"), action=rule["action"], guard=rule.get("guard"),
        cooldown_seconds=rule.get("cooldown_seconds", 0),
    )
    checked["enabled"] = _on_or_off(rule.get("enabled", True))
    _check_lines(store, tenant_id, project_id, checked)
    return {"mode": "create", "tenant_id": tenant_id, "project_id": project_id, "current": None, "rule": checked}


def _subject(plan: dict[str, Any]) -> dict[str, Any]:
    current = plan["current"]
    return {
        "project_id": plan["project_id"], "mode": plan["mode"],
        "automation_id": str(current["id"]) if current else "",
        # Binds the approval to the content of the rule as it was shown and to the exact new rule.
        # A start in between changes neither, so the answer still counts.
        "current_hash": rule_hash(current) if current else "",
        "rule_hash": _hash(plan["rule"]) if plan["rule"] is not None else "",
    }


def approval_request(store: Any, actor: CapabilityActor, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """(project_id, subject, prompt) for one approval tool, from the CURRENT state."""
    if name not in RULE_APPROVAL_TOOL_NAMES:
        raise PlatformValidationError("Not an automation rule approval tool.")
    plan = _planned(store, actor, name, arguments)
    # The subject (and its hash) always covers the FULL rule; only the text shown may shorten payload values.
    subject = _subject(plan)
    prompt = _prompt(plan, _short)
    if len(prompt) > _PROMPT_CHARS:
        # A long rule: show every key and every short value, cutting only long payload values.
        for preview in (120, 60, 30):
            prompt = _prompt(plan, lambda value, limit, preview=preview: _short(_compact(value, preview), limit))
            if len(prompt) <= _PROMPT_CHARS:
                break
    return plan["project_id"], subject, prompt


def _prompt(plan: dict[str, Any], show: Any) -> str:
    current = plan["current"]
    if plan["mode"] == "delete":
        return (
            "Approve DELETING this Lynewright automation rule? It will no longer start anything. "
            "Lines, runs and history are kept.\n\n"
            f"Project: {plan['project_id']}\nRule: {current['name']} ({current['id']})\n"
            f"Current rule: {show(_view(current), 3000)}"
        )
    if plan["mode"] == "update":
        return (
            "Approve CHANGING this Lynewright automation rule? Saving starts no run by itself; an enabled rule "
            "starts its line whenever its trigger and checks hold.\n\n"
            f"Project: {plan['project_id']}\nRule: {current['name']} ({current['id']})\n"
            f"Changed fields: {', '.join(sorted(plan['patch']))}\n{_what_changes(current, plan['rule'])}"
            f"Rule after the change: {show(plan['rule'], 3500)}\n"
            f"Rule now: {show({key: current.get(key) for key in _RULE_FIELDS}, 2500)}"
        )
    return (
        "Approve CREATING this Lynewright automation rule? Saving starts no run by itself; an enabled rule "
        "starts its line whenever its trigger and checks hold, without asking again.\n\n"
        f"Project: {plan['project_id']}\nRule: {show(plan['rule'], 5000)}"
    )


def _what_changes(current: dict[str, Any], rule: dict[str, Any]) -> str:
    from app.services.clear_messages import change_lines

    lines = change_lines({key: current.get(key) for key in _RULE_FIELDS}, {key: rule.get(key) for key in _RULE_FIELDS})
    return "What changes:\n" + "\n".join(lines) + "\n" if lines else ""


def register_automation_rule_tools(runtime: Any) -> None:
    obj = {"type": "object", "additionalProperties": False}
    project_property = {"project_id": {"type": "string", "description": "Optional authorized project ID."}}
    automation_property = {"automation_id": {"type": "string", "pattern": "^oam_[a-f0-9]{24}$"}}

    def list_rules(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _scope(actor, args)
        service = _service(runtime.store, tenant_id)
        one = str(args.get("automation_id") or "")
        rules = []
        for automation in [_owned(service, project_id, one)] if one else service.list(project_id=project_id):
            latest = service.list_firings(automation["id"], limit=1)
            view = _view(automation)
            rules.append((view if one else _compact(view, _LIST_PREVIEW)) | {"rule_hash": rule_hash(automation), "last_firing": (
                {key: latest[0].get(key) for key in ("status", "summary", "triggered_at")} if latest else None
            )})
        return {"project_id": project_id, "rules": rules, **({} if one else {
            "more": "Long payload values are shortened. Pass automation_id to read one rule in full before changing it."})}

    def rule_history(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        tenant_id, project_id = _scope(actor, args)
        service = _service(runtime.store, tenant_id)
        automation = _owned(service, project_id, str(args.get("automation_id") or ""))
        firings = service.list_firings(automation["id"], limit=int(args.get("limit") or 20))
        return {"automation_id": automation["id"], "name": automation["name"], "firings": [
            {key: firing.get(key) for key in ("trigger_identity", "status", "summary", "reason", "request_id", "triggered_at", "detail")}
            for firing in firings
        ]}

    def rule_options(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.line_engine import ProductionLineStore
        from app.services.operator_automation import LINE_PAYLOAD_PLACEHOLDERS, WHERE_OPERATORS

        tenant_id, project_id = _scope(actor, args)
        lines = [
            {"line_id": line["id"], "name": line["name"]} for scope in ("", project_id)
            for line in ProductionLineStore(runtime.store, tenant_id=tenant_id).list_line_summaries(project_id=scope)
            if line["enabled"]
        ]
        return {
            "project_id": project_id,
            "lines": lines,
            "triggers": {
                "schedule": {"trigger_config": {"kind": "daily", "time": "06:00", "timezone": "America/New_York"},
                             "note": "Also kind interval with interval_seconds."},
                "event": {
                    "trigger_config": {"patterns": ["line.run.done"], "max_chain_depth": 3,
                                       "where": [{"path": "payload.line_id", "op": "eq", "value": "<line id>"}]},
                    "line_events": ["line.run.started", "line.run.waiting", "line.run.done", "line.run.done_with_errors",
                                    "line.run.failed", "line.run.rejected", "line.run.cancelled"],
                    "event_payload_fields": ["line_id", "line_name", "run_id", "project_id", "status", "previous_status",
                                             "stage_id", "error", "chain_depth"],
                    "where_operators": list(WHERE_OPERATORS),
                },
                "condition": {"trigger_config": {"all": [], "any": []},
                              "note": "Fires once each time the conditions become true."},
            },
            "guard": {
                "conditions": {"shape": {"all": [{"metric": "line.last_run_status", "metric_args": {"line_id": "<line id>"},
                                                   "op": "eq", "value": "done"}], "any": []},
                               "operators": ["eq", "neq", "gt", "gte", "lt", "lte", "in"],
                               "meaning": "Checked when the trigger arrives; every 'all' clause and at least one 'any' clause must hold."},
                "decide": {"shape": {"line_id": "<decider line id>", "payload": {}, "path": "stages.<stage id>.output.<field>",
                                     "op": "eq", "value": True, "timeout_seconds": 900},
                           "meaning": "Custom logic: this line runs first; the action starts only if the value at path "
                                      "satisfies op/value. A review gate in the decider line makes it a human decision."},
            },
            "metrics": service_metrics(tenant_id),
            "action": {"shape": {"line_id": "<line id>", "payload": {}},
                       "payload_placeholders": ["{{" + item + "}}" for item in LINE_PAYLOAD_PLACEHOLDERS]
                       + ["{{event.payload.<field>}}", "{{automation.name}}", "{{decision.value}}",
                          "{{decision.stages.<stage id>.output.<field>}}",
                          "{{history.stages.<stage id>.output.<field>}}",
                          "{{history_all.vars.choice_dropped.<choice stage id>}}"],
                       "note": "End a reference with ? to accept a missing value. {{history.<path>}} is a list of the "
                               "values at <path> in the line's earlier runs that ended done (all revisions of the line, "
                               "newest first, no repeats, at most 100 runs): use it to avoid repeating what was already made. "
                               "{{history_all.<path>}} reads every run of the line whatever its status, e.g. the options "
                               "a person dropped from a choice. A reference may also be one item of a list."},
        }

    def service_metrics(tenant_id: str) -> list[dict[str, Any]]:
        return _service(runtime.store, tenant_id).metric_list()

    def _approved(name: str, actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            raise PlatformOperationError("A human approval through MCP elicitation or the linked Telegram reviewer is required.")
        plan = _planned(runtime.store, actor, name, args)
        if approval.get("approval_subject") != _subject(plan) or approval.get("approval_project_id") != plan["project_id"]:
            raise PlatformConflictError("The rule changed after it was shown. Read it again and request approval again.")
        return plan

    def save_rule(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        plan = _approved("automation.save_rule", actor, args)
        service = _service(runtime.store, plan["tenant_id"])
        if plan["mode"] == "update":
            saved = service.update(plan["current"]["id"], plan["patch"])
        else:
            rule = plan["rule"]
            saved = service.create(
                name=rule["name"], trigger_type=rule["trigger_type"], trigger_config=rule["trigger_config"],
                action=rule["action"], guard=rule.get("guard"), cooldown_seconds=rule["cooldown_seconds"],
                enabled=rule["enabled"], project_id=plan["project_id"],
            )
        return {"status": "saved", "mode": plan["mode"], "rule": _compact(_view(saved), _LIST_PREVIEW) | {"rule_hash": rule_hash(saved)}}

    def delete_rule(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        plan = _approved("automation.delete_rule", actor, args)
        _service(runtime.store, plan["tenant_id"]).delete(plan["current"]["id"])
        return {"status": "deleted", "automation_id": plan["current"]["id"], "name": plan["current"]["name"]}

    rule_schema = {
        "type": "object", "default": None,
        "description": "For a new rule: name, trigger_type (schedule|event|condition), trigger_config, action {line_id, payload}, "
                       "optional guard {conditions, decide}, cooldown_seconds, enabled. With automation_id: only the fields to change, "
                       "each in full (guard null removes it); to change part of one, send edits instead. See automation.rule_options for shapes.",
    }
    tools = [
        ("automation.list_rules", "automation:read",
         "List this project's automation rules: what triggers each one (time, a line starting/finishing/failing, or a condition), "
         "its guard checks and decider line, what it starts, and what happened last time. Long payload values are shortened; "
         "automation_id returns one rule in full. Changes nothing.",
         list_rules, obj | {"properties": {**project_property, **automation_property}}, True, False),
        ("automation.rule_history", "automation:read",
         "Recent firings of one automation rule, each with a plain sentence saying what happened and why "
         "(started, guard not met, decider said no, waiting while busy, loop protection, failed).",
         rule_history, obj | {"required": ["automation_id"], "properties": {
             **project_property, **automation_property,
             "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}}, True, False),
        ("automation.rule_options", "automation:read",
         "Everything needed to write a rule: the lines that can be started, trigger shapes and line events, filter operators, "
         "guard metrics with their meaning, the decider (custom logic) shape and payload placeholders. Changes nothing.",
         rule_options, obj | {"properties": project_property}, True, False),
        ("automation.save_rule", "automation:approve",
         "Create or change an automation rule. For one setting of an existing rule send automation_id, expected_hash and edits. "
         "Request human approval in this AI conversation or the linked Telegram reviewer to create an automation rule, or to "
         "change one (pass automation_id). Only rules that start a production line of this project. The approval is bound to the "
         "exact rule shown; saving starts no run by itself.",
         save_rule, obj | {"properties": {
             **project_property, **automation_property, "rule": rule_schema,
             "edits": EDITS_SCHEMA | {"description": 'With automation_id, instead of rule: only what changes. Example: '
                                                     '[{"path": "/action/payload/mood", "value": "calm"}]'},
             "expected_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$",
                               "description": "rule_hash from automation.list_rules. Needed with edits; a rule that changed since is refused."}}},
         False, True),
        ("automation.delete_rule", "automation:approve",
         "Request human approval to delete one automation rule that starts a line. Lines, runs and history are kept.",
         delete_rule, obj | {"required": ["automation_id"], "properties": {
             **project_property, **automation_property}}, False, True),
    ]
    from app.services.assistant_tools import _tool

    for name, capability, description, handler, schema, read_only, destructive in tools:
        _tool(runtime, name, capability, description, handler, schema, read_only=read_only, destructive=destructive)


__all__ = ["RULE_APPROVAL_TOOL_NAMES", "RULE_TOOL_NAMES", "approval_request", "register_automation_rule_tools"]
