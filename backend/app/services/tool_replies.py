"""Small replies for assistants: an outline by default, and one stage, one path or a byte range on request.

An assistant pays for every byte it reads, and a production line can be larger than 150 KiB. The
default reply names what exists and how large it is; ``include``, ``stage_id``, ``path``, ``offset``
and ``length`` fetch the rest. The REST API does not use this module: its answers stay complete.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.services.platform_services import PlatformNotFoundError, PlatformValidationError

PART_BYTES = 64 * 1024  # One part of a stored value when the caller names no length.
MAX_PART_BYTES = 256 * 1024
_SECRET_NAME = re.compile(r"(?i)(?:api[_-]?key|token|secret|password|authorization|cookie)$")
_HIDDEN = "[redacted]"


def compact_json(value: Any) -> str:
    from pydantic_core import to_json

    return to_json(value, fallback=str).decode("utf-8")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _size(value: Any) -> int:
    return len(_canonical(value))


# ---- one part of a stored value

def cut(data: bytes, offset: int | None, length: int | None, default: int) -> tuple[int, int]:
    """Start and end of a byte range that never splits a UTF-8 character."""
    def boundary(at: int) -> int:
        while 0 < at < len(data) and data[at] & 0xC0 == 0x80:
            at -= 1
        return at

    start = boundary(min(max(0, int(offset or 0)), len(data)))
    end = boundary(min(start + max(1, int(length or default)), len(data)))
    if end <= start < len(data):  # Shorter than one character: give the whole character.
        end = start + 1
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end += 1
    return start, end


def _steps(path: str) -> list[str]:
    if path.startswith("/"):
        return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]
    return [part for part in path.split(".") if part]


def _names(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [str(key) for key in value]
    if isinstance(value, list):
        return [str(item.get("id") or item.get("stage_id")) if isinstance(item, dict) and (item.get("id") or item.get("stage_id"))
                else str(index) for index, item in enumerate(value)]
    return []


def _find(value: Any, path: str) -> tuple[Any, list[str]]:
    """The value at a path, and the names on the way. List entries go by id or by number."""
    steps, used, joined = _steps(path), [], not path.startswith("/")
    while steps:
        found = False
        # A name can itself contain dots; the longest one that exists wins.
        for count in range(len(steps) if joined else 1, 0, -1):
            name = ".".join(steps[:count])
            if isinstance(value, dict) and name in value:
                value, found = value[name], True
            elif isinstance(value, list) and name:
                index = next((index for index, item in enumerate(value) if isinstance(item, dict)
                              and name in {str(item.get("id") or ""), str(item.get("stage_id") or "")}), None)
                if index is None and name.isdigit() and int(name) < len(value):
                    index = int(name)
                if index is not None:
                    value, found = value[index], True
            if found:
                used.append(name)
                steps = steps[count:]
                break
        if not found:
            names = _names(value)
            place = " under " + ".".join(used) if used else ""
            raise PlatformNotFoundError(
                f"There is no {steps[0][:80]!r}{place}."
                + (f" Available: {', '.join(names[:40])}." if names else " That value has no fields."))
    return value, used


def part_of(root: Any, path: str, *, offset: int | None = None, length: int | None = None,
            redacted: bool = False) -> dict[str, Any]:
    """One value inside ``root``: whole when it is small, otherwise a byte range of its text."""
    value, names = _find(root, str(path or ""))
    if redacted:
        value = _HIDDEN if any(_SECRET_NAME.search(name) for name in names) and isinstance(value, (str, int, float)) else redact_value(value)
    data = (value if isinstance(value, str) else compact_json(value)).encode("utf-8")
    result: dict[str, Any] = {"path": str(path or ""), "bytes": len(data)}
    if not offset and len(data) <= int(length or PART_BYTES):
        return {**result, "value": value}
    start, end = cut(data, offset, length, PART_BYTES)
    return {**result, "offset": start, "text": data[start:end].decode("utf-8"),
            "next_offset": end if end < len(data) else None}


def redact_value(value: Any) -> Any:
    """Hide likely secrets in values a run received or produced, as the compact run view does."""
    from app.services.run_diagnostics import redact

    if isinstance(value, dict):
        return {key: _HIDDEN if _SECRET_NAME.search(str(key)) and isinstance(item, (str, int, float)) and not isinstance(item, bool)
                else redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    return redact(value) if isinstance(value, str) else value


def wants_part(args: dict[str, Any]) -> bool:
    return any(args.get(key) not in (None, "") for key in ("stage_id", "path", "offset", "length"))


def wanted(args: dict[str, Any], *allowed: str) -> set[str]:
    chosen = args.get("include") or []
    chosen = {chosen} if isinstance(chosen, str) else set(chosen)
    if chosen - set(allowed):
        raise PlatformValidationError(f"include can only contain: {', '.join(allowed)}.")
    return chosen


# ---- lines and plans

def _stages(definition: Any) -> list[dict[str, Any]]:
    stages = definition.get("stages") if isinstance(definition, dict) else None
    return [stage for stage in stages if isinstance(stage, dict)] if isinstance(stages, list) else []


def outline(definition: Any) -> list[dict[str, Any]]:
    """Every stage by id, kind and size."""
    return [{
        "id": str(stage.get("id") or ""), "kind": str(stage.get("kind") or ""),
        **({"operation": str(stage["operation"])[:120]} if isinstance(stage.get("operation"), str) else {}),
        "bytes": _size(stage),
    } for stage in _stages(definition)]


def largest_stages(definition: Any, count: int = 3) -> list[tuple[str, int]]:
    sizes = [(str(stage.get("id") or "?")[:80], _size(stage)) for stage in _stages(definition)]
    return sorted(sizes, key=lambda item: -item[1])[:count]


def _measured(definition: Any) -> dict[str, Any]:
    data = _canonical(definition if isinstance(definition, dict) else {})
    return {"definition_bytes": len(data), "definition_sha256": hashlib.sha256(data).hexdigest()}


def line_head(line: dict[str, Any]) -> dict[str, Any]:
    """A line without its definition."""
    return {key: value for key, value in line.items() if key not in {"definition", "tenant_id"}} | _measured(line.get("definition"))


def _part_of_definition(definition: Any, args: dict[str, Any]) -> dict[str, Any]:
    root, stage_id = definition, str(args.get("stage_id") or "")
    if stage_id:
        root = _find({"stages": _stages(definition)}, "/stages/" + stage_id.replace("~", "~0").replace("/", "~1"))[0]
    found = part_of(root, str(args.get("path") or ""), offset=args.get("offset"), length=args.get("length"))
    return ({"stage_id": stage_id} if stage_id else {}) | found


def line_reply(line: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    from app.services.line_inputs import line_inputs

    definition = line.get("definition") or {}
    head = line_head(line)
    include = wanted(args, "definition")
    if wants_part(args):
        return {key: head[key] for key in ("id", "version", "definition_sha256")} | _part_of_definition(definition, args)
    return {**head, "review_by": definition.get("review_by", "dashboard"), "inputs": line_inputs(definition),
            **({"corrections": definition["corrections"]} if definition.get("corrections") else {}),
            "stages": outline(definition),
            **({"definition": definition} if "definition" in include else {
                "more": "stage_id or path reads one part, include=['definition'] everything."})}


def plan_reply(plan: dict[str, Any], args: dict[str, Any] | None = None) -> dict[str, Any]:
    args = args or {}
    include = wanted(args, "definition")
    line = plan.get("line_preview") if isinstance(plan.get("line_preview"), dict) else {}
    definition = line.get("definition") or {}
    if wants_part(args):
        return {key: plan[key] for key in ("id", "revision", "plan_hash")} | _part_of_definition(definition, args)
    approved = bool((plan.get("authorization") or {}).get("approved"))
    if line.get("persisted"):
        next_step = "The line exists." + ("" if line.get("enabled") else " automation.activate asks a person to switch it on.")
    elif approved:
        next_step = "Approved. automation.apply creates the disabled line."
    else:
        next_step = "automation.authorize asks a person to approve exactly this revision and plan_hash."
    return {
        **{key: value for key, value in plan.items() if key != "line_preview"},
        "line_preview": {key: value for key, value in line.items() if key != "definition"} | _measured(definition) | {
            "stages": outline(definition), **({"definition": definition} if "definition" in include else {})},
        "next_step": next_step,
        **({} if include else {"more": "automation.get_plan with stage_id, path or include=['definition'] reads the rest."}),
    }


def preflight_reply(result: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """The preflight answer without the copy of the definition and the sealed receipt; receipt_ref stands for both."""
    include = wanted(args, "definition", "receipt")
    definition = result.get("normalized_definition")
    dropped = {name for name, key in (("normalized_definition", "definition"), ("preflight_receipt", "receipt")) if key not in include}
    return {key: value for key, value in result.items() if key not in dropped} | (
        {**_measured(definition), "stages": outline(definition)} if isinstance(definition, dict) else {})


# ---- runs

def run_reply(run: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """One run: states and sizes by default. Values a run received or produced are redacted."""
    from app.services.run_diagnostics import compact_run

    include = wanted(args, "vars", "outputs", "timeline")
    context = run.get("context") if isinstance(run.get("context"), dict) else {}
    variables = context.get("vars") if isinstance(context.get("vars"), dict) else {}
    stages = run.get("stages") or []
    if wants_part(args):
        root: Any = {"vars": variables, "timeline": run.get("timeline") or [],
                     "stages": {stage["stage_id"]: {key: stage.get(key) for key in (
                         "status", "attempts", "error", "progress", "output_ref", "output")} for stage in stages}}
        stage_id, path = str(args.get("stage_id") or ""), str(args.get("path") or "").removeprefix("run.")
        if stage_id:
            root = _find(root["stages"], "/" + stage_id.replace("~", "~0").replace("/", "~1"))[0]
        found = part_of(root, path, offset=args.get("offset"), length=args.get("length"), redacted=True)
        return {"id": run["id"], "status": run["status"], **({"stage_id": stage_id} if stage_id else {}), **found}
    reply = compact_run(run)
    reply["verbose_hint"] = ("include=['vars','outputs','timeline'] adds that part; stage_id and path read one value, "
                             "for example stage_id='<stage>', path='output'. verbose=true gives everything.")
    reply["vars"] = redact_value(variables) if "vars" in include else {"names": sorted(map(str, variables))[:100], "bytes": _size(variables)}
    for shown, stage in zip(reply["stages"], stages):
        if "outputs" in include:
            shown["output"] = redact_value(stage.get("output"))
        else:
            shown["output_bytes"] = _size(stage.get("output"))
    if "timeline" in include:
        del reply["recent_events"]
        reply["timeline"] = redact_value(run.get("timeline") or [])
    return reply


__all__ = [
    "MAX_PART_BYTES", "PART_BYTES", "compact_json", "cut", "largest_stages", "line_head", "line_reply",
    "outline", "part_of", "plan_reply", "preflight_reply", "redact_value", "run_reply", "wanted", "wants_part",
]
