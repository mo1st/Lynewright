"""Which inputs a line needs, read from the ``{{run.vars...}}`` references in its stages.

Used to refuse a start that would only fail later, sometimes after a person already approved
something. An input counts as required only when a stage that every run reaches reads it without
``?``. Anything less certain is reported, never refused.
"""
from __future__ import annotations

from typing import Any, Iterable

from app.services.line_corrections import WHEN
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError

_PREFIX = "run.vars."
# The engine fills these itself while a run goes on.
_SET_BY_THE_ENGINE = frozenset({"recovery", "review_feedback", "choice_dropped", "correction"})
_OPERATIONS = frozenset({"operation", "stepped_operation", "async_operation"})


def _fields(stage: dict[str, Any]) -> tuple[list[Any], list[Any], list[Any]]:
    """(always read when the stage runs, read only in some cases, read but may be missing)."""
    kind = stage.get("kind")
    if kind in _OPERATIONS:
        return [stage.get("args_template")], [stage.get("status_args_template")], []
    if kind == "for_each":  # Without items, the item arguments are never filled in.
        return [stage.get("items")], [stage.get("input"), stage.get("args_template"), stage.get("status_args_template")], []
    if kind == "map":
        return [stage.get("items")], [], []
    if kind == "gate:choice":
        return [stage.get("options_template")], [], []
    if kind == "gate:review":
        return [stage.get("items_template")], [], []
    if kind == "notify":
        return [stage.get("message_template")], [], []
    if kind == "condition":  # A missing value only means that the condition does not match.
        when = stage.get("when") if isinstance(stage.get("when"), dict) else {}
        return [], [], ["{{" + str(when.get("path") or "") + "}}"]
    return [], [], []


def _split_when(value: Any) -> tuple[Any, list[Any]]:
    """(the part every run reads, the list entries with ``$when``, which are there only when their value is given)."""
    if isinstance(value, dict):
        parts = {key: _split_when(item) for key, item in value.items()}
        return {key: part[0] for key, part in parts.items()}, [entry for part in parts.values() for entry in part[1]]
    if isinstance(value, list):
        sometimes = [entry for entry in value if isinstance(entry, dict) and WHEN in entry]
        always = [_split_when(entry) for entry in value if not (isinstance(entry, dict) and WHEN in entry)]
        return [part[0] for part in always], [*sometimes, *(entry for part in always for entry in part[1])]
    return value, []


def _references(definition: Any, skip: Iterable[str]) -> tuple[dict[str, dict[str, set[str]]], bool]:
    """{input: {"required" | "conditional" | "optional": stage ids}}, and whether a stage takes all inputs at once."""
    from app.services.line_engine import _template_paths
    from app.services.publish_platforms import stage_services

    found: dict[str, dict[str, set[str]]] = {}
    takes_all, certain, left_out = False, True, set(skip)
    for stage in (definition or {}).get("stages") or []:
        stage_id = str(stage.get("id") or "")
        if stage_id not in left_out:
            # The reviewer can switch single platforms off, so a publishing stage may be skipped.
            reached = certain and not stage_services(stage)
            always, maybe, may_miss = _fields(stage)
            always, extra = _split_when(always)
            maybe, more = _split_when(maybe)
            for group, fields in zip(("required" if reached else "conditional", "conditional", "optional"),
                                     (always, maybe, [*may_miss, *extra, *more])):
                for path in (path for field in fields for path in _template_paths(field)):
                    clean = path.removesuffix("?")
                    takes_all = takes_all or clean == "run.vars"
                    name = clean.removeprefix(_PREFIX)
                    if clean.startswith(_PREFIX) and name.split(".")[0] not in _SET_BY_THE_ENGINE:
                        found.setdefault(name, {}).setdefault("optional" if path.endswith("?") else group, set()).add(stage_id)
        if stage.get("kind") == "condition" and (stage.get("when") or {}).get("action") == "stop":
            certain = False  # From here on the run may already have ended.
    return found, takes_all


def line_inputs(definition: Any) -> dict[str, Any]:
    """What ``vars`` of runs.start may contain, with the stages that read each input."""
    found, takes_all = _references(definition, ())
    groups: dict[str, list[dict[str, Any]]] = {"required": [], "conditional": [], "optional": []}
    for name in sorted(found):
        group = next(key for key in groups if key in found[name])
        groups[group].append({"name": name, "stages": sorted(set().union(*found[name].values()))[:10]})
    return {key: value for key, value in groups.items() if value or key == "required"} | (
        {"takes_all": "One stage receives all vars together, so other names may matter too."} if takes_all else {})


def check_inputs(definition: Any, variables: dict[str, Any], *, skip: Iterable[str] = (),
                 given: Iterable[str] | None = None) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """(missing required inputs with their stages, plain warnings) for a start with these variables."""
    from app.services.line_engine import _path_value

    def missing(name: str) -> bool:
        try:
            _path_value({"vars": variables}, _PREFIX + name)
        except PlatformValidationError:
            return True
        return False

    found, takes_all = _references(definition, skip)
    absent = [name for name in sorted(found) if missing(name)]
    required = [(name, sorted(found[name]["required"])) for name in absent if "required" in found[name]]
    maybe = [name for name in absent if "required" not in found[name] and "conditional" in found[name]]
    warnings = []
    if maybe:
        warnings.append(f"Not given, and needed if their stages run: {', '.join(maybe[:20])}.")
    if not takes_all:
        used = {name.split(".")[0] for name in _references(definition, ())[0]}
        unused = sorted(str(name) for name in (variables if given is None else given) if str(name) not in used)
        if unused:
            warnings.append(f"This line does not use: {', '.join(repr(name[:60]) for name in unused[:20])}.")
    return required, warnings


def missing_inputs_message(missing: list[tuple[str, list[str]]]) -> str:
    names = "; ".join(f"{name!r} (read by {', '.join(stages[:3])})" for name, stages in missing[:20])
    return (f"This line needs inputs that were not given: {names}. Pass them in vars, take them from a rule with "
            "automation_id, or start anyway with allow_missing=true. Nothing was started.")


def rule_inputs(store: Any, *, tenant_id: str, project_id: str, automation_id: str,
                given: Iterable[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the rule, the variables it would give its line now), leaving out the names already given by hand."""
    from app.services.operator_automation import OperatorAutomationService, _action_reference_paths

    service = OperatorAutomationService(store, tenant_id=tenant_id)
    rule = service.get(automation_id)
    if str(rule.get("project_id") or "") != project_id:
        raise PlatformNotFoundError("This rule was not found in this project. automation.list_rules lists them.")
    action = rule.get("action") if isinstance(rule.get("action"), dict) else {}
    if not action.get("line_id"):
        raise PlatformValidationError("This rule does not start a production line, so it has no line inputs.")
    left_out = set(given)
    payload = {key: value for key, value in (action.get("payload") or {}).items() if key not in left_out}
    from_event = [key for key, value in payload.items() if any(
        path.startswith(("event.", "decision.")) and not path.endswith("?") for path in _action_reference_paths(value))]
    if from_event:
        raise PlatformValidationError(
            f"This rule takes {', '.join(map(repr, from_event))} from the event or decision that starts it, and a start "
            "by hand has none. Pass them in vars. Nothing was started.")
    return rule, service.line_variables({**rule, "action": {**action, "payload": payload}}, moment=service.now())


__all__ = ["check_inputs", "line_inputs", "missing_inputs_message", "rule_inputs"]
