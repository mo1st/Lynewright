"""Provider-neutral execution for data-defined production lines."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.services import decision_scope, line_corrections, publish_platforms, run_failure_channel
from app.services.line_corrections import LineCorrections
from app.services.line_holds import (
    ACTIVE_STATUSES,
    CLEAR_RUN_HOLD_SQL,
    LINE_HOLD,
    LineHolds,
    ensure_hold_columns,
    held_explanation,
    hold_view,
)
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformStore,
    PlatformValidationError,
)
from app.services.tenant_schema import DEFAULT_TENANT_ID


_MAX_JSON_BYTES = 64 * 1024
# A line definition has its own, larger bound: a long line with review stages needs much more
# than other values, and it must still fit the sealed MCP preflight receipt
# (automation_plans._MAX_PREFLIGHT_RECEIPT_CHARS). Stage outputs, events and arguments keep 64 KiB.
_MAX_DEFINITION_BYTES = 160 * 1024
_TEMPLATE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+\??)\s*\}\}")
_STAGE_KINDS = {"operation", "stepped_operation", "async_operation", "for_each", "map", "gate:choice", "gate:review", "notify", "condition"}
_MAX_FOR_EACH_ITEMS = 500
_MAX_FOR_EACH_CONCURRENCY = 10
_FINISHED_STAGE = frozenset({"done", "done_with_errors", "skipped"})
_DB_LOCK = __import__("threading").RLock()


def _encode(value: Any, label: str) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise PlatformValidationError(f"{label} must contain JSON values only.") from exc
    if label == "Run context":
        limit = _run_context_limit()
    elif label == "Line definition":
        limit = definition_limit()
    else:
        limit = _MAX_JSON_BYTES
    size = len(encoded.encode("utf-8"))
    if size > limit:
        raise PlatformValidationError(
            f"{label} exceeds the {limit // 1024} KiB limit."
            + (" Raise it in Settings > Limits > Run context size." if label == "Run context" else "")
            + (_definition_size_help(value, size) if label == "Line definition" else ""))
    return encoded


def definition_limit() -> int:
    """How large one line definition may be; editable, never below the built-in size."""
    try:
        from app.services import runtime_limits

        return max(_MAX_DEFINITION_BYTES, int(runtime_limits.get_limit(runtime_limits.LINE_DEFINITION_BYTES)))
    except Exception:
        return _MAX_DEFINITION_BYTES


def _definition_size_help(definition: Any, size: int) -> str:
    from app.services.tool_replies import largest_stages

    largest = ", ".join(f"{stage_id} ({stage_size / 1024:.1f} KiB)" for stage_id, stage_size in largest_stages(definition))
    return (f" It is {size / 1024:.1f} KiB." + (f" Largest stages: {largest}." if largest else "")
            + " Shorten their texts, or raise the limit in Settings > Limits > Line definition size.")


def _run_context_limit() -> int:
    """The whole run context (all stage outputs together) has its own editable bound;
    each single stage output, event and argument keeps the fixed 64 KiB bound."""
    try:
        from app.services import runtime_limits

        return int(runtime_limits.get_limit(runtime_limits.RUN_CONTEXT_BYTES))
    except Exception:
        return 512 * 1024


def _compact_result(value: dict[str, Any]) -> dict[str, Any]:
    try:
        _encode(value, "Stage output")
        return value
    except PlatformValidationError:
        compact = {"status": str(value.get("status") or ""),
                   "output_ref": str(value.get("output_ref") or value.get("ref") or ""),
                   "truncated": True}
        if isinstance(value.get("progress"), dict):
            compact["progress"] = value["progress"]
        if isinstance(value.get("waiting"), dict):
            compact["waiting"] = value["waiting"]
        return compact


def _run_origin_detail(origin: dict[str, Any]) -> dict[str, Any]:
    try:
        depth = max(0, min(int(origin.get("chain_depth") or 0), 1000))
    except (TypeError, ValueError):
        depth = 0
    detail = {
        "automation_id": str(origin.get("automation_id") or "")[:160],
        "event_id": str(origin.get("event_id") or "")[:160],
        "chain_depth": depth,
    }
    if origin.get("role"):
        # "decider": the run answers an automation's question instead of being its action.
        detail["role"] = str(origin["role"])[:40]
    return detail


def _path_value(context: dict[str, Any], path: str) -> Any:
    optional = path.endswith("?")
    if optional:
        path = path[:-1]
    is_action_input = path.startswith("action.") and isinstance(context.get("action"), dict)
    is_item_input = path == "item" or path.startswith("item.") or path == "item_index"
    if path == "review.feedback":
        return str((context.get("vars") or {}).get("review_feedback") or "")
    recovery_stage_id = path.removeprefix("run.vars.recovery.") if path.startswith("run.vars.recovery.") else None
    run_vars = context.get("vars")
    recovery_values = run_vars.get("recovery") if isinstance(run_vars, dict) else None
    recovery_counts = context.get("content_recovery_attempts")
    if (recovery_stage_id is not None and isinstance(recovery_counts, dict)
            and recovery_stage_id in recovery_counts and isinstance(recovery_values, dict)
            and recovery_stage_id in recovery_values):
        return recovery_values[recovery_stage_id]
    if not (path == "run.vars" or path.startswith("run.vars.") or path.startswith("stages.") or is_action_input or is_item_input):
        raise PlatformValidationError(f"Unsupported template reference: {path}")
    value: Any = {
        "run": {"vars": context.get("vars", {})}, "stages": context.get("stages", {}),
        "action": context.get("action", {}), "item": context.get("item", {}),
        "item_index": context.get("item_index"),
    }
    missing = False
    for part in path.split("."):
        if isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            missing = True
            break
    if missing and recovery_stage_id is not None:
        if isinstance(recovery_values, dict) and recovery_stage_id in recovery_values:
            return recovery_values[recovery_stage_id]
        return None if optional else ""
    if missing:
        if optional:
            return None
        raise PlatformValidationError(f"Template reference has no value: {path}")
    return value


def _resolve(value: Any, context: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {str(key): _resolve(item, context) for key, item in value.items()}
    if isinstance(value, list):
        used = line_corrections.entries_in_use(value, lambda part: _resolve(part, context))
        return [_resolve(item, context) for item in used]
    if not isinstance(value, str):
        return value
    match = _TEMPLATE.fullmatch(value)
    if match:
        return _path_value(context, match.group(1))
    return _TEMPLATE.sub(lambda found: str(_path_value(context, found.group(1))), value)


_REFERENCE_KEYS = frozenset({"idempotency_key", "execution_reference"})


def fresh_references(value: Any, suffix: str) -> Any:
    """Copy of stage arguments whose idempotency keys and executor references carry ``suffix``.

    A re-run with new inputs (a review edit) or an explicit new attempt must not
    reuse a reference the remote side already holds with different inputs: an
    executor answers that with HTTP 409. ``execution_reference`` is commonly
    nested inside an execution ``intent``, so the whole argument tree is walked.
    """
    if isinstance(value, list):
        return [fresh_references(item, suffix) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key in _REFERENCE_KEYS and isinstance(item, str) and item:
            limit = 255 if key == "execution_reference" else 128
            out[key] = (item[: limit - len(suffix)] + suffix) if not item.endswith(suffix) else item
        else:
            out[key] = fresh_references(item, suffix)
    return out


def is_template_reference(value: Any) -> bool:
    """Whether a field resolves wholly to another typed value at dispatch."""
    return isinstance(value, str) and _TEMPLATE.fullmatch(value) is not None


def _template_paths(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [path for item in value.values() for path in _template_paths(item)]
    if isinstance(value, list):
        return [path for item in value for path in _template_paths(item)]
    if isinstance(value, str):
        return [match.group(1) for match in _TEMPLATE.finditer(value)]
    return []


def _dynamic(value: Any) -> bool:
    return isinstance(value, str) and _TEMPLATE.search(value) is not None


def _matches_schema_type(value: Any, schema_type: Any) -> bool:
    types = schema_type if isinstance(schema_type, list) else [schema_type]
    for kind in types:
        if kind == "null" and value is None:
            return True
        if kind == "object" and isinstance(value, dict):
            return True
        if kind == "array" and isinstance(value, list):
            return True
        if kind == "string" and isinstance(value, str):
            return True
        if kind == "boolean" and isinstance(value, bool):
            return True
        if kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if kind == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
    return False


def _optional_path_value(value: Any, path: str) -> tuple[bool, Any]:
    current = value
    for part in path.split(".") if path else []:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return False, None
    return True, current


def _map_sort_key(value: Any) -> tuple[int, Any]:
    if value is None:
        return (4, "")
    if isinstance(value, bool):
        return (0, int(value))
    if isinstance(value, (int, float)):
        return (1, float(value))
    if isinstance(value, str):
        return (2, value)
    return (3, json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _map_item_path(item: Any, path: str, item_index: int) -> Any:
    path = path.removesuffix("?")
    if path == "item":
        return item
    if path == "item_index":
        return item_index
    if not path.startswith("item."):
        raise PlatformValidationError(f"Map field reference {path} must use item or item_index.")
    _found, value = _optional_path_value(item, path[5:])
    return value


def _apply_map(stage: dict[str, Any], items: Any) -> dict[str, Any]:
    if not isinstance(items, list):
        raise PlatformValidationError("map items must resolve to a list.")
    fields = stage.get("fields")
    if not isinstance(fields, dict):
        raise PlatformValidationError("map fields must be an object.")
    mapped: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        output: dict[str, Any] = {}
        for key, spec in fields.items():
            if isinstance(spec, str) and (match := _TEMPLATE.fullmatch(spec)):
                output[str(key)] = _map_item_path(item, match.group(1), index)
            else:
                output[str(key)] = spec
        mapped.append(output)

    condition = stage.get("where")
    if isinstance(condition, dict):
        path = str(condition["path"])
        op = str(condition["op"])
        expected = condition.get("value")
        filtered: list[dict[str, Any]] = []
        for item in mapped:
            exists, actual = _optional_path_value(item, path)
            matched = False
            if op == "exists":
                matched = exists
            elif op == "=":
                actual = actual if exists else None
                matched = type(actual) is type(expected) and actual == expected
            elif op == "!=":
                actual = actual if exists else None
                matched = type(actual) is not type(expected) or actual != expected
            elif exists and isinstance(actual, (int, float, str)) and not isinstance(actual, bool):
                try:
                    if op == ">":
                        matched = actual > expected
                    elif op == ">=":
                        matched = actual >= expected
                    elif op == "<":
                        matched = actual < expected
                    elif op == "<=":
                        matched = actual <= expected
                except TypeError:
                    matched = False
            if matched:
                filtered.append(item)
        mapped = filtered

    sort_spec = stage.get("sort")
    if isinstance(sort_spec, dict):
        path = str(sort_spec["path"])
        reverse = sort_spec["order"] == "desc"
        found_items: list[tuple[Any, dict[str, Any]]] = []
        missing_items: list[dict[str, Any]] = []
        for item in mapped:
            exists, value = _optional_path_value(item, path)
            if exists and value is not None:
                found_items.append((_map_sort_key(value), item))
            else:
                missing_items.append(item)
        found_items.sort(key=lambda pair: pair[0], reverse=reverse)
        mapped = [item for _key, item in found_items] + missing_items

    if stage.get("limit") is not None:
        mapped = mapped[:int(stage["limit"])]
    return {"items": mapped}


def _validate_arguments(stage_id: str, operation: str, args_template: Any, defaults: Any, schema: Any) -> None:
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        return
    if isinstance(args_template, str) and _TEMPLATE.fullmatch(args_template):
        return
    values = dict(defaults) if isinstance(defaults, dict) else {}
    if isinstance(args_template, dict):
        values.update(args_template)
    properties = schema.get("properties") or {}
    for key in values:
        if key not in properties and schema.get("additionalProperties") is False:
            raise PlatformValidationError(f"Stage {stage_id} supplies an unknown argument for {operation}: {key}.")
    missing = [key for key in schema.get("required", []) if key not in values and key not in {"project_id", "idempotency_key"}]
    if missing:
        raise PlatformValidationError(f"Stage {stage_id} is missing required arguments for {operation}: {', '.join(missing)}.")
    for key, value in values.items():
        if _dynamic(value):
            continue
        field_schema = properties.get(key)
        if isinstance(field_schema, dict) and field_schema.get("type") and not _matches_schema_type(value, field_schema["type"]):
            raise PlatformValidationError(f"Stage {stage_id} argument {key} does not match the schema for {operation}.")
        if isinstance(field_schema, dict) and isinstance(field_schema.get("enum"), list) and value not in field_schema["enum"]:
            raise PlatformValidationError(f"Stage {stage_id} argument {key} is outside the allowed values for {operation}.")


def _media_schema_fields(schema: Any, prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], str]]:
    if not isinstance(schema, dict):
        return []
    fields: list[tuple[tuple[str, ...], str]] = []
    fmt = schema.get("format")
    if fmt in {"lynewright-media", "lynewright-upload"}:
        fields.append((prefix, str(fmt)))
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for key, child in properties.items():
            fields.extend(_media_schema_fields(child, (*prefix, str(key))))
    return fields


def _nested_get(value: Any, path: tuple[str, ...]) -> Any:
    current = value
    for part in path:
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _nested_set(value: dict[str, Any], path: tuple[str, ...], replacement: Any) -> None:
    current: Any = value
    for part in path[:-1]:
        if not isinstance(current, dict) or not isinstance(current.get(part), dict):
            return
        current = current[part]
    if path and isinstance(current, dict):
        current[path[-1]] = replacement


_STORED_FILE = re.compile(r"med_[A-Za-z0-9_-]{1,120}")


def _wire_media_arguments(
    args: dict[str, Any], args_template: Any, schema: Any, *, tenant_id: str,
    project_id: str, run_id: str, stage_id: str, actor: Any, internal: bool,
    timeout_seconds: float,
) -> dict[str, Any]:
    from app.services.integration_artifacts import extract_media_refs
    from app.services.integration_media_transfer import UPLOAD_MEDIA_SCHEME
    from app.services.media_links import MediaLinksService

    fields = _media_schema_fields(schema)
    if not fields:
        return args
    links = MediaLinksService(tenant_id=tenant_id)
    result = dict(args)
    for path, media_format in fields:
        raw_template = _nested_get(args_template, path)
        if not isinstance(raw_template, str):
            continue
        value = _nested_get(result, path)
        # The id of a stored file is enough, written in the line or given at the start.
        if isinstance(value, str) and _STORED_FILE.fullmatch(value.strip()):
            value = f"managed://{value.strip()}"
        elif template_match := _TEMPLATE.fullmatch(raw_template):
            source_path = template_match.group(1).removesuffix("?")
            if not (
                source_path.startswith("run.vars.")
                or (source_path.startswith("stages.") and ".output" in source_path)
                or source_path == "item" or source_path.startswith("item.")
            ):
                continue
        elif not (isinstance(value, str) and value.startswith("managed://")):
            continue
        if isinstance(value, str) and value.startswith("managed://"):
            value = {"media_url": value}
        refs = extract_media_refs(value)
        if len(refs) != 1 or not refs[0].get("media_id"):
            raise PlatformValidationError(
                f"Stage {stage_id} argument {'.'.join(path)} must resolve to exactly one managed media reference."
            )
        media_id = str(refs[0]["media_id"])
        if media_format == "lynewright-media":
            token = links.issue(
                media_id, ttl_seconds=int(timeout_seconds + 0.999999) + 60, purpose="line-operation",
                actor=actor, project_id=project_id, run_id=run_id,
            )
            replacement = links.public_url(token, tenant_id=tenant_id, internal=internal)
        else:
            replacement = UPLOAD_MEDIA_SCHEME + media_id
        _nested_set(result, path, replacement)
    return result


def _operation_directory() -> dict[tuple[str, str], dict[str, Any]]:
    from app.services.integration_host import contributions
    from app.services.operator_dispatch import discover_contract_operations

    return {
        (contract, operation): declared
        for contract, operation, declared in discover_contract_operations(contributions)
    }


def _catalogue_operation(
    catalogue: Any, *, actor: Any, project_id: str, operation_id: str = "",
    contract: str = "", operation: str = "", integration_id: str = "",
    connection_id: str = "",
) -> dict[str, Any]:
    try:
        return catalogue.resolve_operation(
            actor, project_id=project_id, operation_id=operation_id,
            contract=contract, operation=operation, integration_id=integration_id,
            connection_id=connection_id,
        )["descriptor"]
    except PlatformOperationError as exc:
        raise PlatformValidationError(str(exc)) from exc


# Optional per-stage overrides of the wait settings (app.config, ``line_*``).
_POLL_FIELDS = ("poll_interval_seconds", "poll_interval_max_seconds", "max_wait_seconds")
_GATE_WAIT_FIELDS = ("remind_after_seconds", "expires_after_seconds")


def _stage_seconds(stage: dict[str, Any], field: str, default: float) -> float:
    """A stage's own number of seconds for ``field``, or the configured default."""
    value = stage.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return max(0.0, float(default))
    return max(0.0, float(value))


def _poll_overrides(stage: dict[str, Any]) -> dict[str, float]:
    """A stage's own status-check pace, when its definition sets one."""
    return {field: float(stage[field]) for field in ("poll_interval_seconds", "poll_interval_max_seconds")
            if isinstance(stage.get(field), (int, float)) and not isinstance(stage.get(field), bool)}


def _max_wait_seconds(stage: dict[str, Any]) -> float:
    """Longest an async stage may wait for its job; 0 means no limit."""
    from app.config import get_settings

    return _stage_seconds(stage, "max_wait_seconds", get_settings().line_async_max_wait_seconds)


def _next_poll_delay(stage: dict[str, Any], polls_done: int) -> float:
    from app.services.line_runner import poll_delay, poll_pacing

    return poll_delay(poll_pacing(_poll_overrides(stage)), polls_done)


def _duration_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}".rstrip("0").rstrip(".") + " h"
    if seconds >= 60:
        return f"{seconds // 60} min"
    return f"{seconds} s"


def _auto_retry_pause(tries_done: int) -> float:
    """Seconds before the next automatic try of a failed stage; the last configured pause repeats."""
    from app.config import get_settings

    pauses = get_settings().line_auto_retry_delays_seconds
    return float(pauses[min(tries_done, len(pauses) - 1)]) if pauses else 0.0


def _as_attempt(payload: dict[str, Any], tag: str) -> dict[str, Any]:
    """Stage arguments under the key of one fresh attempt; the same tag always gives the same key."""
    return {**fresh_references(payload, f"-na{tag[:10]}"), "idempotency_key": "line-new-attempt-" + tag}


def _tries_from_now(context: dict[str, Any], stage_ids: list[str], *, new_inputs: bool = False) -> None:
    """These stages start again on purpose: their automatic tries and the time limit of them begin anew."""
    since = dict(context.get("_auto_retry_since") or {})
    since.update({stage_id: time.time() for stage_id in stage_ids})
    context["_auto_retry_since"] = since
    for field in ("_auto_retries", *(("_attempt_tags",) if new_inputs else ())):
        context[field] = {key: value for key, value in (context.get(field) or {}).items() if key not in stage_ids}


def _wait_limit_error(waited: float, limit: float) -> PlatformOperationError:
    # "deadline" marks this as a technical stop, so it never starts a content re-run.
    return PlatformOperationError(
        f"Wait deadline reached: the job is still running after {_duration_text(waited)} "
        f"(max_wait_seconds allows {_duration_text(limit)}). It was not cancelled; Retry resumes checking it."
    )


def _async_status_template(stage_id: str, job_id_path: str, status_argument_path: str) -> dict[str, Any]:
    parts = [part for part in status_argument_path.split(".") if part]
    if not parts:
        raise PlatformValidationError(f"Stage {stage_id} async status_argument_path must be a dotted input path.")
    template: dict[str, Any] = {}
    current = template
    for part in parts[:-1]:
        child: dict[str, Any] = {}
        current[part] = child
        current = child
    current[parts[-1]] = "{{stages." + stage_id + ".output." + job_id_path + "}}"
    return template


_CHOICE_RERUN_KINDS = {"operation", "stepped_operation", "async_operation"}
MAX_AUTO_RETRIES = 6


def _validate_choice_actions(stage_id: str, stage: dict[str, Any], stage_kinds: dict[str, str]) -> None:
    """``regenerate`` / ``drop`` on a choice: extra buttons beside the options.

    regenerate: {"rerun_from": <earlier operation stage>, "max"?: 1-5, "label"?: text}
      asks the producer for new options; the options already shown go to it as reviewer notes.
    drop: true or {"keep_fields"?: [field, ...], "label"?: text}
      removes one option for good; it is recorded in run.vars.choice_dropped.<gate id>.
    """
    if "regenerate" in stage:
        spec = stage["regenerate"]
        order = list(stage_kinds)
        rerun_from = spec.get("rerun_from") if isinstance(spec, dict) else None
        if (not isinstance(spec, dict) or set(spec) - {"rerun_from", "max", "label"}
                or not isinstance(rerun_from, str) or rerun_from == stage_id or rerun_from not in stage_kinds
                or stage_kinds[rerun_from] not in _CHOICE_RERUN_KINDS):
            raise PlatformValidationError(
                f"Stage {stage_id} regenerate must be an object whose rerun_from names an earlier operation stage."
            )
        between = order[order.index(rerun_from):order.index(stage_id)] if stage_id in order else order[order.index(rerun_from):]
        if any(stage_kinds[sid].startswith("gate:") for sid in between):
            raise PlatformValidationError(f"Stage {stage_id} regenerate cannot cross another decision stage.")
        limit = spec.get("max", 3)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5:
            raise PlatformValidationError(f"Stage {stage_id} regenerate max must be an integer from 1 to 5.")
        if not isinstance(spec.get("label", ""), str) or len(str(spec.get("label", ""))) > 40:
            raise PlatformValidationError(f"Stage {stage_id} regenerate label must be text of at most 40 characters.")
    if "drop" in stage:
        spec = stage["drop"]
        if spec is True:
            return
        keep = spec.get("keep_fields", ["label"]) if isinstance(spec, dict) else None
        if (not isinstance(spec, dict) or set(spec) - {"keep_fields", "label"}
                or not isinstance(keep, list) or not 1 <= len(keep) <= 8
                or not all(isinstance(field, str) and field for field in keep)
                or not isinstance(spec.get("label", ""), str) or len(str(spec.get("label", ""))) > 40):
            raise PlatformValidationError(
                f"Stage {stage_id} drop must be true or an object with keep_fields (1-8 field names) and an optional label."
            )


def validate_definition(
    definition: Any, *,
    operation_directory: Any = None,
    actor: Any = None,
    project_id: str = "",
    _allow_item_templates: bool = False,
) -> dict[str, Any]:
    if not isinstance(definition, dict):
        raise PlatformValidationError("A line definition must be an object.")
    unknown_definition_fields = set(definition) - {"stages", "review_by", "corrections"}
    if unknown_definition_fields:
        fields = ", ".join(sorted(str(field) for field in unknown_definition_fields))
        raise PlatformValidationError(f"A line definition contains unsupported fields: {fields}.")
    review_by = definition.get("review_by", "dashboard")
    if review_by not in {"dashboard", "dashboard_or_assistant", "telegram"}:
        raise PlatformValidationError("review_by must be dashboard, dashboard_or_assistant, or telegram.")
    stages = definition.get("stages")
    if not isinstance(stages, list) or not stages or len(stages) > 100:
        raise PlatformValidationError("A line definition needs between 1 and 100 stages.")
    ids: set[str] = set()
    stage_kinds: dict[str, str] = {}
    operations = operation_directory if operation_directory is not None else _operation_directory()
    for stage in stages:
        if not isinstance(stage, dict):
            raise PlatformValidationError("Each stage must be an object.")
        stage_id = str(stage.get("id") or "").strip()
        kind = str(stage.get("kind") or "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", stage_id) or stage_id in ids:
            raise PlatformValidationError("Stage ids must be unique, non-empty identifiers.")
        if kind not in _STAGE_KINDS:
            raise PlatformValidationError(f"Unsupported stage kind: {kind}")
        common_fields = {"id", "kind", "label", "title", "description", "on_content_failure"}
        run_fields = {"reuse_unchanged", "auto_retry"} | set(_POLL_FIELDS)
        stage_fields = {
            "for_each": common_fields | {
                "items", "operation", "operation_name", "operation_id", "contract", "input",
                "args_template", "args_defaults", "timeout_seconds", "status_operation",
                "status_args_template", "status_ref_field", "async_ref_path", "concurrency",
                "max_items", "on_item_error", "operation_kind", *_POLL_FIELDS,
            },
            "map": common_fields | {"items", "fields", "where", "sort", "limit"},
            "operation": common_fields | run_fields | {
                "contract", "operation", "operation_id", "args_template", "args_defaults",
                "timeout_seconds", "status_operation", "status_args_template", "status_ref_field", "async_ref_path",
            },
            "stepped_operation": common_fields | run_fields | {
                "contract", "operation", "operation_id", "args_template", "args_defaults",
                "timeout_seconds", "status_operation", "status_args_template", "status_ref_field", "async_ref_path",
            },
            "async_operation": common_fields | run_fields | {
                "contract", "operation", "operation_id", "args_template", "args_defaults",
                "timeout_seconds", "status_operation", "status_args_template", "status_ref_field", "async_ref_path",
            },
            "gate:choice": common_fields | {"options_template", "options_limit", "regenerate", "drop",
                                            *_GATE_WAIT_FIELDS},
            "gate:review": common_fields | {"items_template", "item_review", "review_edit", "on_reject",
                                            "max_redo_rounds", "redo_stage", "ask_platforms", *_GATE_WAIT_FIELDS},
            "notify": common_fields | {"message_template"},
            "condition": common_fields | {"when"},
        }[kind]
        unknown_stage_fields = set(stage) - stage_fields
        if unknown_stage_fields:
            fields = ", ".join(sorted(str(field) for field in unknown_stage_fields))
            raise PlatformValidationError(f"Stage {stage_id} contains unsupported fields: {fields}.")
        for field in (*_POLL_FIELDS, *_GATE_WAIT_FIELDS):
            if field in stage and (isinstance(stage[field], bool) or not isinstance(stage[field], (int, float))
                                   or not 0 <= float(stage[field]) < float("inf")):
                raise PlatformValidationError(f"Stage {stage_id} {field} must be a number of seconds, 0 or more.")
        if "on_content_failure" in stage:
            recovery = stage["on_content_failure"]
            if not isinstance(recovery, dict) or set(recovery) != {"rerun_from", "max", "note"}:
                raise PlatformValidationError(
                    f"Stage {stage_id} on_content_failure must contain rerun_from, max and note."
                )
            rerun_from = recovery.get("rerun_from")
            if not isinstance(rerun_from, str) or (rerun_from != stage_id and rerun_from not in stage_kinds):
                raise PlatformValidationError(
                    f"Stage {stage_id} on_content_failure rerun_from must name this stage or an earlier stage."
                )
            recovery_path = [*stage_kinds, stage_id]
            recovery_path = recovery_path[recovery_path.index(rerun_from):]
            if any(
                str(stage_kinds.get(path_id, kind)).startswith("gate:")
                for path_id in recovery_path
            ):
                raise PlatformValidationError("content recovery cannot cross a review gate")
            if stage_kinds.get(rerun_from, kind) not in {"operation", "stepped_operation", "async_operation"}:
                raise PlatformValidationError(
                    f"Stage {stage_id} on_content_failure rerun_from must name this or an earlier operation stage."
                )
            recovery_max = recovery.get("max")
            if isinstance(recovery_max, bool) or not isinstance(recovery_max, int) or not 1 <= recovery_max <= 2:
                raise PlatformValidationError(f"Stage {stage_id} on_content_failure max must be 1 or 2.")
            if not isinstance(recovery.get("note"), str):
                raise PlatformValidationError(f"Stage {stage_id} on_content_failure note must be text.")
        ids.add(stage_id)
        stage_kinds[stage_id] = kind
        line_corrections.check_when_entries(stage)
        item_template_fields = {
            "for_each": {"input", "args_template", "args_defaults", "status_args_template"},
            "map": {"fields"},
        }.get(kind, set())
        if _allow_item_templates:
            item_template_fields = {"args_template", "args_defaults", "status_args_template"}
        for field, value in stage.items():
            if any(
                path.removesuffix("?") == "item" or path.removesuffix("?").startswith("item.") or path.removesuffix("?") == "item_index"
                for path in _template_paths(value)
            ) and field not in item_template_fields:
                raise PlatformValidationError(f"Item templates are outside the item scope for stage {stage_id}.")
        for path in _template_paths(stage):
            path = path[:-1] if path.endswith("?") else path
            item_reference = path == "item" or path.startswith("item.") or path == "item_index"
            if path == "review.feedback":
                continue
            if not (path == "run.vars" or path.startswith("run.vars.") or path.startswith("stages.") or item_reference):
                raise PlatformValidationError(f"Unsupported template reference: {path}")
            if path.startswith("stages."):
                referenced_stage = path.split(".", 2)[1] if len(path.split(".")) > 1 else ""
                if referenced_stage not in ids:
                    raise PlatformValidationError(f"Stage {stage_id} references a stage that must run earlier: {referenced_stage}.")
        if kind == "for_each":
            items_template = stage.get("items")
            if not isinstance(items_template, str) or _TEMPLATE.fullmatch(items_template) is None:
                raise PlatformValidationError(f"Stage {stage_id} items must be a template reference.")
            items_path = _TEMPLATE.fullmatch(items_template).group(1).removesuffix("?")
            if not (items_path == "run.vars" or items_path.startswith("run.vars.") or items_path.startswith("stages.")):
                raise PlatformValidationError(f"Stage {stage_id} items must reference run.vars or a previous stage.")
            input_template = stage.get("input", {})
            if not isinstance(input_template, dict):
                raise PlatformValidationError(f"Stage {stage_id} input must be an object.")
            operation_ref = str(stage.get("operation") or "").strip()
            contract = str(stage.get("contract") or "").strip()
            operation = str(stage.get("operation_name") or "").strip()
            operation_id = str(stage.get("operation_id") or "").strip()
            if operation_ref and not operation and not operation_id:
                if contract:
                    operation = operation_ref
                elif hasattr(operations, "resolve_operation"):
                    operation_id = operation_ref
                elif "." in operation_ref:
                    contract, operation = operation_ref.rsplit(".", 1)
                else:
                    operation_id = operation_ref
            elif operation_ref and not operation:
                operation = operation_ref
            operation_stage = {
                "id": stage_id,
                "kind": "operation",
                "contract": contract,
                "operation": operation,
                "operation_id": operation_id,
                "args_template": input_template,
                "args_defaults": stage.get("args_defaults", {}),
                "timeout_seconds": stage.get("timeout_seconds", 30),
            }
            for field in ("status_operation", "status_args_template", "status_ref_field", "async_ref_path",
                          *_POLL_FIELDS):
                if field in stage:
                    operation_stage[field] = stage[field]
            declared = None
            if hasattr(operations, "resolve_operation"):
                try:
                    declared = _catalogue_operation(
                        operations, actor=actor, project_id=project_id, operation_id=operation_id,
                        contract=contract, operation=operation,
                    )
                except PlatformValidationError:
                    if operation_id != operation_ref or contract or operation or "." not in operation_ref:
                        raise
                    contract, operation = operation_ref.rsplit(".", 1)
                    operation_id = ""
                    declared = _catalogue_operation(
                        operations, actor=actor, project_id=project_id, contract=contract, operation=operation,
                    )
                if not contract:
                    contract = str(declared.get("contract") or "")
                if not operation:
                    operation = str(declared.get("operation") or "")
                operation_id = str(declared.get("operation_id") or operation_id)
                operation_stage.update({
                    "contract": contract, "operation": operation, "operation_id": operation_id,
                })
                operation_kind = "async_operation" if isinstance(declared.get("async"), dict) else "operation"
                if operation_kind != "async_operation":
                    line_operations = operations.operations_for_lines(actor, project_id=project_id)
                    line_operation = next((item for item in line_operations if item.get("operation_id") == operation_id), {})
                    if declared.get("run_actions") or line_operation.get("run_actions"):
                        operation_kind = "stepped_operation"
                operation_stage["kind"] = operation_kind
            else:
                key = (contract, operation)
                if not contract or not operation or key not in operations:
                    raise PlatformValidationError(f"Stage {stage_id} references an operation that is not in the operation_directory.")
                declared = operations[key] if isinstance(operations, dict) else {}
                operation_stage["kind"] = str((declared or {}).get("stage_kind") or ("async_operation" if isinstance((declared or {}).get("async"), dict) else "stepped_operation" if (declared or {}).get("run_actions") else "operation"))
            operation_stage["kind"] = str(operation_stage["kind"])
            if operation_stage["kind"] not in {"operation", "stepped_operation", "async_operation"}:
                raise PlatformValidationError(f"Stage {stage_id} operation kind is not supported.")
            normalized_operation = validate_definition(
                {"stages": [operation_stage]}, operation_directory=operations,
                actor=actor, project_id=project_id, _allow_item_templates=True,
            )["stages"][0]
            stage["contract"] = normalized_operation["contract"]
            stage["operation"] = normalized_operation["operation"]
            stage["operation_id"] = normalized_operation.get("operation_id", "")
            stage["operation_kind"] = normalized_operation["kind"]
            stage["args_template"] = input_template
            for field in ("status_operation", "status_args_template", "status_ref_field", "async_ref_path", "timeout_seconds"):
                if field in normalized_operation:
                    stage[field] = normalized_operation[field]
            concurrency = stage.get("concurrency", 1)
            max_items = stage.get("max_items", 100)
            if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= _MAX_FOR_EACH_CONCURRENCY:
                raise PlatformValidationError(f"Stage {stage_id} concurrency must be an integer from 1 to {_MAX_FOR_EACH_CONCURRENCY}.")
            if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= _MAX_FOR_EACH_ITEMS:
                raise PlatformValidationError(f"Stage {stage_id} max_items must be an integer from 1 to {_MAX_FOR_EACH_ITEMS}.")
            if stage.get("on_item_error", "continue") not in {"continue", "stop", "ignore"}:
                raise PlatformValidationError(f"Stage {stage_id} on_item_error must be continue, stop or ignore.")
        if kind == "map":
            items_template = stage.get("items")
            if not isinstance(items_template, str) or _TEMPLATE.fullmatch(items_template) is None:
                raise PlatformValidationError(f"Stage {stage_id} items must be a template reference.")
            items_path = _TEMPLATE.fullmatch(items_template).group(1).removesuffix("?")
            if not (items_path == "run.vars" or items_path.startswith("run.vars.") or items_path.startswith("stages.")):
                raise PlatformValidationError(f"Stage {stage_id} items must reference run.vars or a previous stage.")
            fields = stage.get("fields")
            if not isinstance(fields, dict) or len(fields) > 100:
                raise PlatformValidationError(f"Stage {stage_id} fields must be an object with at most 100 fields.")
            for name, spec in fields.items():
                if not isinstance(name, str) or not name or len(name) > 100:
                    raise PlatformValidationError(f"Stage {stage_id} field names must be non-empty strings up to 100 characters.")
                references = _template_paths(spec)
                if references:
                    if not isinstance(spec, str) or _TEMPLATE.fullmatch(spec) is None:
                        raise PlatformValidationError(f"Stage {stage_id} fields support only a direct item template or a JSON constant.")
                    reference = _TEMPLATE.fullmatch(spec).group(1).removesuffix("?")
                    if not (reference == "item" or reference.startswith("item.") or reference == "item_index"):
                        raise PlatformValidationError(f"Stage {stage_id} fields may reference only item or item_index.")
                else:
                    _encode(spec, f"Stage {stage_id} map field")
            where = stage.get("where")
            if where is not None:
                if not isinstance(where, dict) or set(where) - {"path", "op", "value"}:
                    raise PlatformValidationError(f"Stage {stage_id} where must contain path, op, and an optional value.")
                where_path, where_op = where.get("path"), where.get("op")
                if not isinstance(where_path, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", where_path):
                    raise PlatformValidationError(f"Stage {stage_id} where path must be a relative field path.")
                if not isinstance(where_op, str) or where_op not in ("=", "!=", ">", ">=", "<", "<=", "exists"):
                    raise PlatformValidationError(f"Stage {stage_id} where op is unsupported.")
                if (where_op == "exists" and "value" in where) or (where_op != "exists" and "value" not in where):
                    raise PlatformValidationError(f"Stage {stage_id} where value is required except for exists.")
                if "value" in where:
                    _encode(where["value"], f"Stage {stage_id} filter value")
            sort = stage.get("sort")
            if sort is not None:
                if not isinstance(sort, dict) or set(sort) != {"path", "order"}:
                    raise PlatformValidationError(f"Stage {stage_id} sort must contain path and order.")
                if not isinstance(sort.get("path"), str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", sort["path"]):
                    raise PlatformValidationError(f"Stage {stage_id} sort path must be a relative field path.")
                if sort.get("order") not in ("asc", "desc"):
                    raise PlatformValidationError(f"Stage {stage_id} sort order must be asc or desc.")
            limit = stage.get("limit")
            if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_FOR_EACH_ITEMS):
                raise PlatformValidationError(f"Stage {stage_id} limit must be an integer from 1 to {_MAX_FOR_EACH_ITEMS}.")
        if kind in {"operation", "stepped_operation", "async_operation"}:
            contract, operation = str(stage.get("contract") or "").strip(), str(stage.get("operation") or "").strip()
            operation_id = str(stage.get("operation_id") or "").strip()
            if not operation_id and (not contract or not operation):
                raise PlatformValidationError(f"Stage {stage_id} must name a contract and operation.")
            if hasattr(operations, "resolve_operation"):
                declared = _catalogue_operation(
                    operations, actor=actor, project_id=project_id, operation_id=operation_id,
                    contract=contract, operation=operation,
                )
                contract = str(declared.get("contract") or contract).strip()
                operation = str(declared.get("operation") or operation).strip()
                if not contract or not operation:
                    raise PlatformValidationError(f"Stage {stage_id} operation could not be resolved to a contract and operation.")
                stage["contract"] = contract
                stage["operation"] = operation
                stage["operation_id"] = str(declared["operation_id"])
                if declared.get("requires_review_gate") is True and not any(
                    earlier_kind == "gate:review"
                    for earlier_id, earlier_kind in stage_kinds.items() if earlier_id != stage_id
                ):
                    raise PlatformValidationError(
                        f"Stage {stage_id} publishes externally and must come after a gate:review stage "
                        "so a human approves it first."
                    )
                argument_schema = declared.get("input_schema")
                if declared.get("kind") == "mcp" and any(
                    media_format == "lynewright-upload" for _path, media_format in _media_schema_fields(argument_schema)
                ):
                    raise PlatformValidationError(
                        f"Stage {stage_id} uses lynewright-upload, but MCP tools do not accept uploads; use lynewright-media."
                    )
            else:
                if not contract or not operation:
                    raise PlatformValidationError(f"Stage {stage_id} must name a contract and operation when operation IDs are unavailable.")
                key = (contract, operation)
                if key not in operations:
                    if isinstance(operations, dict):
                        raise PlatformValidationError(f"Stage {stage_id} references an operation that is not in the operation_directory.")
                    raise PlatformValidationError(f"Stage {stage_id} references an operation that is not in the operation_directory.")
                declared = operations[key] if isinstance(operations, dict) else {}
                argument_schema = declared.get("schema") if isinstance(declared, dict) else None
            args_template = stage.get("args_template", {})
            if not isinstance(args_template, (dict, str)):
                raise PlatformValidationError(f"Stage {stage_id} args_template must be an object or a context reference.")
            if not isinstance(operations, set):
                _validate_arguments(stage_id, operation, args_template, stage.get("args_defaults"), argument_schema)
            if kind == "async_operation":
                status_operation = stage.get("status_operation")
                async_declaration = declared.get("async") if isinstance(declared.get("async"), dict) else None
                if not isinstance(status_operation, dict) and async_declaration and hasattr(operations, "resolve_operation"):
                    status_operation_id = str(async_declaration.get("status_operation_id") or "")
                    job_id_path = str(async_declaration.get("job_id_path") or "job_id")
                    if status_operation_id:
                        status_contract = str(async_declaration.get("status_contract") or "lynewright.openapi")
                        status_operation_name = str(async_declaration.get("status_operation") or status_operation_id)
                        status_descriptor = _catalogue_operation(
                            operations, actor=actor, project_id=project_id,
                            contract=status_contract, operation=status_operation_name,
                            integration_id=str(declared.get("integration_id") or ""),
                            connection_id=str(declared.get("connection_id") or ""),
                        )
                        argument_path = str(async_declaration.get("status_argument_path") or "path.job_id")
                        stage["status_args_template"] = _async_status_template(stage_id, job_id_path, argument_path)
                        stage["status_ref_field"] = argument_path.split(".")[-1]
                    else:
                        status_contract = str(async_declaration.get("status_contract") or "")
                        status_operation_name = str(async_declaration.get("status_operation") or "")
                        status_descriptor = _catalogue_operation(
                            operations, actor=actor, project_id=project_id,
                            contract=status_contract, operation=status_operation_name,
                            integration_id=str(declared.get("integration_id") or ""),
                            connection_id=str(declared.get("connection_id") or ""),
                        )
                        argument = str(async_declaration.get("status_argument") or "")
                        stage["status_ref_field"] = argument or "ref"
                        stage["status_args_template"] = (
                            {argument: f"{{{{stages.{stage_id}.output.{job_id_path}}}}}"}
                            if argument else {}
                        )
                    stage["status_operation"] = {
                        "operation_id": status_descriptor["operation_id"],
                        "contract": status_descriptor["contract"],
                        "operation": status_descriptor["operation"],
                    }
                    stage["async_ref_path"] = job_id_path
                    status_operation = stage["status_operation"]
                if not isinstance(status_operation, dict):
                    raise PlatformValidationError(f"Stage {stage_id} needs a status_operation object or a mapped async declaration.")
                unknown_status_fields = set(status_operation) - {"contract", "operation", "operation_id"}
                if unknown_status_fields:
                    fields = ", ".join(sorted(str(field) for field in unknown_status_fields))
                    raise PlatformValidationError(f"Stage {stage_id} status_operation contains unsupported fields: {fields}.")
                status_contract = str(status_operation.get("contract") or "").strip()
                status_name = str(status_operation.get("operation") or "").strip()
                status_id = str(status_operation.get("operation_id") or "").strip()
                if hasattr(operations, "resolve_operation"):
                    status_descriptor = _catalogue_operation(
                        operations, actor=actor, project_id=project_id,
                        operation_id=status_id, contract=status_contract, operation=status_name,
                    )
                    status_schema = status_descriptor.get("input_schema")
                    if not status_contract or not status_name:
                        raise PlatformValidationError(f"Stage {stage_id} status operation must name a contract and operation.")
                    status_operation["operation_id"] = str(status_descriptor["operation_id"])
                else:
                    status_key = (status_contract, status_name)
                    if status_key not in operations or not isinstance(stage.get("status_args_template", {}), (dict, str)):
                        raise PlatformValidationError(f"Stage {stage_id} status operation is not in the operation_directory.")
                    status_schema = operations[status_key].get("schema") if isinstance(operations, dict) else None
                if not stage.get("async_ref_path") and not stage.get("status_args_template"):
                    raise PlatformValidationError(f"Stage {stage_id} needs a reference or status arguments for polling.")
                if not isinstance(stage.get("status_args_template", {}), (dict, str)):
                    raise PlatformValidationError(f"Stage {stage_id} status arguments must be an object or context reference.")
                if not isinstance(operations, set):
                    _validate_arguments(stage_id, status_name, stage.get("status_args_template", {}), None, status_schema)
        if kind == "gate:choice":
            if not isinstance(stage.get("options_template"), (list, str)):
                raise PlatformValidationError(f"Stage {stage_id} needs an options_template list.")
            options_limit = stage.get("options_limit", 8)
            if isinstance(options_limit, bool) or not isinstance(options_limit, int) or not 1 <= options_limit <= 8:
                raise PlatformValidationError(f"Stage {stage_id} options_limit must be an integer from 1 to 8.")
            _validate_choice_actions(stage_id, stage, stage_kinds)
        if kind == "gate:review" and not isinstance(stage.get("items_template"), (list, str)):
            raise PlatformValidationError(f"Stage {stage_id} needs an items_template list.")
        if kind == "gate:review" and "review_edit" in stage:
            review_edit = stage["review_edit"]
            if (not isinstance(review_edit, dict) or set(review_edit) - {"source_stage", "editable"}
                    or not isinstance(review_edit.get("source_stage", ""), str)
                    or not isinstance(review_edit.get("editable", True), bool)):
                raise PlatformValidationError(
                    f"Stage {stage_id} review_edit must be an object with optional source_stage (text) and editable (true/false)."
                )
        if kind == "gate:review":
            if not isinstance(stage.get("ask_platforms", True), bool):
                raise PlatformValidationError(f"Stage {stage_id} ask_platforms must be true or false.")
            if stage.get("on_reject", "end") not in {"end", "redo"}:
                raise PlatformValidationError(f"Stage {stage_id} on_reject must be end or redo.")
            rounds = stage.get("max_redo_rounds", 3)
            if isinstance(rounds, bool) or not isinstance(rounds, int) or not 1 <= rounds <= 5:
                raise PlatformValidationError(f"Stage {stage_id} max_redo_rounds must be an integer from 1 to 5.")
            if "redo_stage" in stage and (not isinstance(stage["redo_stage"], str) or stage["redo_stage"] not in ids):
                raise PlatformValidationError(f"Stage {stage_id} redo_stage must name an earlier stage.")
        if "reuse_unchanged" in stage and not isinstance(stage["reuse_unchanged"], bool):
            raise PlatformValidationError(f"Stage {stage_id} reuse_unchanged must be true or false.")
        if "auto_retry" in stage and (isinstance(stage["auto_retry"], bool) or not isinstance(stage["auto_retry"], int)
                                      or not 0 <= stage["auto_retry"] <= MAX_AUTO_RETRIES):
            raise PlatformValidationError(f"Stage {stage_id} auto_retry must be a whole number from 0 to {MAX_AUTO_RETRIES}.")
        if kind == "gate:review":
            stage["item_review"] = any(
                len(parts := path.removesuffix("?").split(".")) >= 3
                and parts[0] == "stages" and parts[2] == "items"
                and stage_kinds.get(parts[1]) == "for_each"
                for path in _template_paths(stage.get("items_template"))
            )
        if kind in {"operation", "stepped_operation", "async_operation"}:
            timeout = stage.get("timeout_seconds", 30)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= float(timeout) <= 300:
                raise PlatformValidationError(f"Stage {stage_id} timeout_seconds must be between 1 and 300.")
        if kind == "condition":
            condition = stage.get("when")
            if not isinstance(condition, dict) or not isinstance(condition.get("path"), str):
                raise PlatformValidationError(f"Stage {stage_id} needs a simple condition path.")
            unknown_condition_fields = set(condition) - {"path", "op", "value", "equals", "truthy", "action"}
            if unknown_condition_fields:
                fields = ", ".join(sorted(str(field) for field in unknown_condition_fields))
                raise PlatformValidationError(f"Stage {stage_id} condition contains unsupported fields: {fields}.")
            condition_path = str(condition["path"])
            if not (condition_path == "run.vars" or condition_path.startswith("run.vars.") or condition_path.startswith("stages.")):
                raise PlatformValidationError(f"Unsupported template reference: {condition_path}")
            if condition_path.startswith("stages."):
                referenced_stage = condition_path.split(".", 2)[1] if len(condition_path.split(".")) > 1 else ""
                if referenced_stage not in ids:
                    raise PlatformValidationError(f"Stage {stage_id} references a stage that must run earlier: {referenced_stage}.")
            if condition.get("action", "skip") not in {"skip", "stop"}:
                raise PlatformValidationError(f"Stage {stage_id} condition action must be skip or stop.")
    if "corrections" in definition:
        line_corrections.validate_block(definition["corrections"], stages, ProductionLineEngine._stops_here)
    normalized = dict(definition)
    normalized["stages"] = stages
    _encode(normalized, "Line definition")
    return normalized


class ProductionLineStore:
    """Tenant-scoped SQLite persistence for definitions, runs, and events."""

    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str = DEFAULT_TENANT_ID) -> None:
        self.store = store or PlatformStore()
        self.tenant_id = str(tenant_id or DEFAULT_TENANT_ID)
        with self._connection() as db:
            self.ensure_schema(db)

    @contextmanager
    def _connection(self):
        with _DB_LOCK:
            with self.store.connection() as db:
                yield db

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS production_lines (
                tenant_id TEXT NOT NULL, id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                definition_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, id)
            );
            CREATE INDEX IF NOT EXISTS production_lines_scope ON production_lines(tenant_id, project_id, enabled);
            CREATE TABLE IF NOT EXISTS line_runs (
                tenant_id TEXT NOT NULL, id TEXT NOT NULL, line_id TEXT NOT NULL, project_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL, current_stage TEXT NOT NULL DEFAULT '', vars_json TEXT NOT NULL DEFAULT '{}',
                actor_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                archived_at TEXT, line_version INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (tenant_id, id)
            );
            CREATE INDEX IF NOT EXISTS line_runs_scope ON line_runs(tenant_id, line_id, status, created_at);
            CREATE TABLE IF NOT EXISTS line_stage_runs (
                tenant_id TEXT NOT NULL, run_id TEXT NOT NULL, stage_id TEXT NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                started_at REAL, ended_at REAL, duration_s REAL, output_ref TEXT NOT NULL DEFAULT '',
                output_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '', runner_key TEXT NOT NULL DEFAULT '',
                runner_phase TEXT NOT NULL DEFAULT 'start', runner_payload_json TEXT NOT NULL DEFAULT '{}',
                progress_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (tenant_id, run_id, stage_id)
            );
            CREATE TABLE IF NOT EXISTS line_stage_items (
                tenant_id TEXT NOT NULL, run_id TEXT NOT NULL, stage_id TEXT NOT NULL,
                item_index INTEGER NOT NULL, status TEXT NOT NULL, input_json TEXT NOT NULL,
                output_json TEXT NOT NULL DEFAULT 'null', error TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
                started_at REAL, ended_at REAL, runner_key TEXT NOT NULL DEFAULT '',
                runner_phase TEXT NOT NULL DEFAULT 'start', runner_payload_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY (tenant_id, run_id, stage_id, item_index)
            );
            CREATE INDEX IF NOT EXISTS line_stage_items_status ON line_stage_items(tenant_id, run_id, stage_id, status, item_index);
            CREATE TABLE IF NOT EXISTS line_run_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, run_id TEXT NOT NULL DEFAULT '',
                line_id TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL, stage_id TEXT NOT NULL DEFAULT '',
                detail_json TEXT NOT NULL DEFAULT '{}', actor_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS line_run_events_timeline ON line_run_events(tenant_id, run_id, id);
            """
        )
        columns = {str(row[1]) for row in db.execute("PRAGMA table_info(line_stage_runs)").fetchall()}
        if "runner_phase" not in columns:
            db.execute("ALTER TABLE line_stage_runs ADD COLUMN runner_phase TEXT NOT NULL DEFAULT 'start'")
        if "runner_payload_json" not in columns:
            db.execute("ALTER TABLE line_stage_runs ADD COLUMN runner_payload_json TEXT NOT NULL DEFAULT '{}'")
        if "progress_json" not in columns:
            db.execute("ALTER TABLE line_stage_runs ADD COLUMN progress_json TEXT NOT NULL DEFAULT '{}'")
        run_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(line_runs)").fetchall()}
        if "archived_at" not in run_columns:
            db.execute("ALTER TABLE line_runs ADD COLUMN archived_at TEXT")
        if "line_version" not in run_columns:
            db.execute("ALTER TABLE line_runs ADD COLUMN line_version INTEGER NOT NULL DEFAULT 0")
        ensure_hold_columns(db)

    @staticmethod
    def _object(value: str | None, fallback: Any = None) -> Any:
        try:
            return json.loads(value or "null")
        except (TypeError, ValueError):
            return fallback

    def list_lines(self, *, project_id: str | None = None, enabled: bool | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM production_lines WHERE tenant_id=?", [self.tenant_id]
        if project_id is not None:
            sql += " AND project_id=?"
            args.append(str(project_id))
        if enabled is not None:
            sql += " AND enabled=?"
            args.append(int(enabled))
        sql += " ORDER BY name,id"
        with self._connection() as db:
            rows = db.execute(sql, args).fetchall()
        return [self._line(row) for row in rows]

    def list_line_summaries(self, *, project_id: str) -> list[dict[str, Any]]:
        """Lines without their definitions, which can be megabytes in total and are never read here."""
        with self._connection() as db:
            columns = [str(row["name"]) for row in db.execute("PRAGMA table_info(production_lines)")
                       if str(row["name"]) != "definition_json"]
            rows = db.execute(
                f"SELECT {','.join(columns)} FROM production_lines WHERE tenant_id=? AND project_id=? ORDER BY name,id",
                (self.tenant_id, str(project_id))).fetchall()
        return [{"id": str(row["id"]), "project_id": str(row["project_id"]), "name": str(row["name"]),
                 "version": int(row["version"]), "enabled": bool(row["enabled"]),
                 "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"]),
                 **hold_view(row)} for row in rows]

    def line_names(self) -> dict[str, str]:
        """Every line's name by id, without reading any definition."""
        with self._connection() as db:
            rows = db.execute("SELECT id,name FROM production_lines WHERE tenant_id=?", (self.tenant_id,)).fetchall()
        return {str(row["id"]): str(row["name"]) for row in rows}

    def get_line(self, line_id: str) -> dict[str, Any]:
        with self._connection() as db:
            row = db.execute("SELECT * FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Production line was not found.")
        return self._line(row)

    def set_line_enabled(
        self, line_id: str, *, enabled: bool, expected_version: int, actor_id: str,
    ) -> dict[str, Any]:
        """Change a line's enabled state without replacing its definition."""
        if not isinstance(enabled, bool):
            raise PlatformValidationError("Line enabled must be a boolean.")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM production_lines WHERE tenant_id=? AND id=?",
                (self.tenant_id, str(line_id)),
            ).fetchone()
            if row is None:
                db.rollback()
                raise PlatformNotFoundError("Production line was not found.")
            current_version = int(row["version"])
            if current_version != int(expected_version):
                db.rollback()
                raise PlatformConflictError("The production line changed after approval. Read it again and request fresh approval.")
            if bool(row["enabled"]) == enabled:
                db.commit()
                return self._line(row)
            new_version = current_version + 1
            now = time.time()
            db.execute(
                "UPDATE production_lines SET enabled=?,version=?,updated_at=? WHERE tenant_id=? AND id=?",
                (int(enabled), new_version, now, self.tenant_id, str(line_id)),
            )
            self._event(
                db, line_id=str(line_id),
                event_type="line.activated" if enabled else "line.deactivated",
                actor_id=actor_id,
                detail={"version": new_version, "enabled": enabled},
            )
            db.commit()
        return self.get_line(line_id)

    def put_line(self, line_id: str, *, name: str, project_id: str, definition: dict[str, Any], enabled: bool, actor_id: str,
                 operation_directory: Any = None, operation_actor: Any = None,
                 create_only: bool = False) -> dict[str, Any]:
        line_id, name, project_id = str(line_id or "").strip(), str(name or "").strip(), str(project_id or "").strip()
        if not line_id or len(line_id) > 160 or not name or len(name) > 200 or len(project_id) > 160:
            raise PlatformValidationError("Line id, name, or project id is invalid.")
        if not isinstance(enabled, bool):
            raise PlatformValidationError("Line enabled must be a boolean.")
        definition = validate_definition(
            definition, operation_directory=operation_directory,
            actor=operation_actor, project_id=project_id,
        )
        encoded = _encode(definition, "Line definition")
        now = time.time()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id)).fetchone()
            if create_only and row is not None:
                db.rollback()
                raise PlatformConflictError("Production line id already exists.")
            version = int(row["version"]) + 1 if row else 1
            db.execute(
                """INSERT INTO production_lines(tenant_id,id,project_id,name,version,definition_json,enabled,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant_id,id) DO UPDATE SET project_id=excluded.project_id,
                   name=excluded.name,version=excluded.version,definition_json=excluded.definition_json,
                   enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (self.tenant_id, line_id, project_id, name, version, encoded, int(enabled), now, now),
            )
            self._event(db, line_id=line_id, event_type="line.created" if row is None else "line.updated", actor_id=actor_id,
                        detail={"version": version})
            db.commit()
        return self.get_line(line_id)

    def delete_line(self, line_id: str, *, actor_id: str, expected_version: int | None = None) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,version FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id)).fetchone()
            if row is None:
                db.rollback()
                raise PlatformNotFoundError("Production line was not found.")
            if expected_version is not None and int(row["version"]) != expected_version:
                db.rollback()
                raise PlatformConflictError("The production line changed after approval. Read it again and request fresh approval.")
            active = db.execute("SELECT 1 FROM line_runs WHERE tenant_id=? AND line_id=? AND status IN ('queued','running','waiting') LIMIT 1", (self.tenant_id, line_id)).fetchone()
            if active:
                db.rollback()
                raise PlatformConflictError("A line with active runs cannot be removed.")
            db.execute("DELETE FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id))
            self._event(db, line_id=line_id, event_type="line.deleted", actor_id=actor_id, detail={})
            db.commit()

    @staticmethod
    def _line(row: sqlite3.Row) -> dict[str, Any]:
        return {"id": str(row["id"]), "tenant_id": str(row["tenant_id"]), "project_id": str(row["project_id"]),
                "name": str(row["name"]), "version": int(row["version"]),
                "definition": ProductionLineStore._object(row["definition_json"], {}), "enabled": bool(row["enabled"]),
                "created_at": float(row["created_at"]), "updated_at": float(row["updated_at"]), **hold_view(row)}

    def _event(self, db: sqlite3.Connection, *, event_type: str, actor_id: str = "", detail: Any,
               run_id: str = "", line_id: str = "", stage_id: str = "") -> None:
        db.execute("INSERT INTO line_run_events(tenant_id,run_id,line_id,event_type,stage_id,detail_json,actor_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
                   (self.tenant_id, run_id, line_id, event_type, stage_id, _encode(detail, "Event detail"), actor_id, time.time()))


RESTARTED_EVENT = "run.restarted"


class RunRestartedError(PlatformConflictError):
    """A failed run was replaced by a new one before."""


class ProductionLineEngine(LineHolds, LineCorrections, decision_scope.Decisions):
    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str = DEFAULT_TENANT_ID) -> None:
        self.store = store or PlatformStore()
        self.db = ProductionLineStore(self.store, tenant_id=tenant_id)
        self.tenant_id = self.db.tenant_id

    def seed_directory(self, directory: str | Path) -> int:
        added = 0
        for path in Path(directory).glob("*/data/lines/*.json"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                self.db.get_line(str(value["id"]))
            except PlatformNotFoundError:
                operation_directory = _operation_directory()
                try:
                    definition = validate_definition(value["definition"], operation_directory=operation_directory)
                except PlatformValidationError as exc:
                    if "not in the operation_directory" not in str(exc):
                        raise
                    trusted_keys = {
                        (str(stage.get("contract") or ""), str(stage.get("operation") or ""))
                        for stage in value["definition"].get("stages", []) if isinstance(stage, dict)
                        and stage.get("contract") and stage.get("operation")
                    }
                    operation_directory = trusted_keys
                    definition = validate_definition(value["definition"], operation_directory=operation_directory)
                self.db.put_line(str(value["id"]), name=str(value["name"]), project_id="",
                                 definition=definition, enabled=bool(value.get("enabled", True)), actor_id="system", operation_directory=operation_directory)
                added += 1
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return added

    def _continuation(self, line: dict[str, Any], project_id: str, variables: dict[str, Any],
                      continue_from: dict[str, Any], *, correcting: bool = False) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        """What a new run of ``line`` takes over from a failed or cancelled run, or from the run it corrects.

        Returns the run context, the stage ids whose finished results are carried
        over, and the detail recorded on the run. Every stage before the continue
        point must have finished in the earlier run and be defined identically in
        both lines, so a carried result is exactly what this line would have produced.
        A correction keeps the earlier results on purpose, also those of an older revision.
        A person's decision is only carried over for what it was given for; otherwise the
        run starts at that decision and asks again (``asks_again`` in the detail). A correction
        asks its own question later, so the decisions before its first stage are kept.
        """
        source_id = str(continue_from.get("run_id") or "")
        source = self._run_row(source_id)
        if str(source["project_id"] or "") != project_id:
            raise PlatformNotFoundError("Production line run was not found.")
        if correcting:
            self._check_correctable(source)
        elif source["status"] not in {"failed", "cancelled"}:
            raise PlatformConflictError("Only a failed or cancelled run can be continued.")
        source_run = self.get_run(source_id)
        source_line = None if correcting else self.db.get_line(str(source["line_id"]))
        source_stages = {str(stage["id"]): stage for stage in source_line["definition"]["stages"]} if source_line else {}
        finished = {item["stage_id"] for item in source_run["stages"]
                    if item["status"] in {"done", "done_with_errors", "skipped"}}
        stages = {str(stage["id"]): stage for stage in line["definition"]["stages"]}
        ids = list(stages)
        stage_id = str(continue_from.get("stage_id") or "") or next((item for item in ids if item not in finished), "")
        if not stage_id:
            raise PlatformConflictError("Every stage of this line already finished in that run.")
        if stage_id not in stages:
            raise PlatformValidationError("The stage to continue from is not part of this line.")
        carried = ids[:ids.index(stage_id)]
        unfinished = [item for item in carried if item not in finished]
        if unfinished:
            raise PlatformConflictError(
                "These earlier stages did not finish in the run being continued: " + ", ".join(unfinished[:8]) + ".")
        different = [item for item in carried if not correcting and source_stages.get(item) != stages[item]]
        if different:
            raise PlatformConflictError(
                "These earlier stages differ between the two lines, so their results cannot be reused: "
                + ", ".join(different[:8]) + ". Continue from the first of them instead.")
        earlier = self.db._object(source["vars_json"], {"vars": {}, "stages": {}})
        merged = {**(earlier.get("vars") or {}), **variables}
        same_revision = source_line is not None and int(source["line_version"] or 0) == int(source_line["version"])
        if correcting:
            known = earlier.get(decision_scope.KEY)
            again, scope = None, dict(known) if isinstance(known, dict) else {}
        else:
            again, scope = self._decision_to_repeat(
                source_run, earlier, line, position=len(carried), variables=merged, project_id=project_id,
                earlier_definition=source_line["definition"] if same_revision else None)
        extra: dict[str, Any] = {}
        detail: dict[str, Any] = {}
        if again:
            stage_id = again["stage_id"]
            decision = ids.index(stage_id)
            between = ids[decision + 1:len(carried)]
            # What already went out stays done. The rest is kept too once the answer is in, unless its inputs changed.
            kept = [item for item in between if self._reaches_outside(stages[item], project_id)]
            redo = [item for item in between if item not in kept]
            carried = ids[:decision] + kept
            previous = {}
            for item in redo if same_revision else []:
                digest = self._stage_input_hash(source_id, item, earlier)
                output = ((earlier.get("stages") or {}).get(item) or {}).get("output")
                if digest and output is not None:
                    previous[item] = {"hash": digest, "output": output}
            extra = {"review_previous": previous, "review_reruns": {item: 1 for item in redo},
                     "review_last_change": {stage_id: {"summary": again.pop("summary")}},
                     decision_scope.ALREADY_OUT: kept}
            detail = {"asks_again": again}
        scope = {key: value for key, value in scope.items() if key in set(carried)}
        context = {
            "vars": merged,
            "stages": {key: value for key, value in (earlier.get("stages") or {}).items() if key in set(carried)},
            **({decision_scope.KEY: scope} if scope else {}), **extra,
        }
        return context, carried, {"run_id": source_id, "line_id": str(source["line_id"]), "stage_id": stage_id,
                                  "carried_stages": len(carried), **detail}

    def start(self, line_id: str, *, variables: dict[str, Any], project_id: str = "", actor: Any = None,
              origin: dict[str, Any] | None = None, continue_from: dict[str, Any] | None = None,
              restart_of: str = "") -> dict[str, Any]:
        """Start a run. ``origin`` records what started it (an automation and
        its trigger chain depth) so follow-up triggers can stop a loop.

        ``restart_of`` names the failed run this one replaces. A run is replaced once: a second
        restart, from another place or a second tap, would make and publish the same thing twice.

        ``continue_from`` (``{"run_id", "stage_id"?}``) starts the run at a stage,
        reusing the finished results of a failed or cancelled run for every stage
        before it; ``variables`` then only override that run's variables. A corrected
        version (variable ``correction``) always goes on from the run it corrects.

        On a held line the run is still created, but held from the beginning: it starts nothing.
        """
        line = self.db.get_line(line_id)
        if not line["enabled"]:
            raise PlatformConflictError("Production line is disabled.")
        if line["project_id"] and line["project_id"] != project_id:
            raise PlatformNotFoundError("Production line was not found.")
        if line["definition"].get("review_by", "dashboard") == "telegram":
            if not project_id:
                raise PlatformConflictError("Telegram review requires a project-scoped production line.")
            from app.config import get_settings

            if not get_settings().telegram_enabled:
                raise PlatformConflictError(
                    "Telegram is disabled on this server. Enable LYNEWRIGHT_TELEGRAM_ENABLED and restart before starting this line."
                )
            from app.services import choice_channel

            if not choice_channel.has_linked_chat(tenant_id=self.tenant_id, project_id=project_id):
                raise PlatformConflictError(
                    "This line requires Telegram approvals. Connect a Telegram bot and link a reviewer "
                    "for this project before starting a run."
                )
        if not isinstance(variables, dict):
            raise PlatformValidationError("Run variables must be an object.")
        _encode(variables, "Run variables")
        context, carried, continued = {"vars": variables, "stages": {}}, [], None
        corrected = self._corrected_from(line, variables)
        continue_from = corrected or continue_from
        if continue_from is not None:
            if not isinstance(continue_from, dict):
                raise PlatformValidationError("continue_from must be an object.")
            context, carried, continued = self._continuation(
                line, project_id, variables, continue_from, correcting=corrected is not None)
        run_id = uuid.uuid4().hex
        now = time.time()
        actor_data = self._actor(actor)
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM production_lines WHERE tenant_id=? AND id=?",(self.tenant_id,line_id)).fetchone()
            if current is None:
                db.rollback()
                raise PlatformNotFoundError("Production line was not found.")
            if int(current["version"]) != int(line["version"]):
                db.rollback()
                raise PlatformConflictError("Production line changed before the run started. Read it again.")
            if restart_of:
                try:
                    self._claim_restart(db, restart_of, run_id, actor_data)
                except Exception:
                    db.rollback()
                    raise
            db.execute("INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,current_stage,vars_json,actor_json,created_at,updated_at,line_version) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (self.tenant_id, run_id, line_id, project_id, "queued", "", _encode(context, "Run context"), _encode(actor_data, "Actor"), now, now, int(line["version"])))
            for stage_id in carried:
                db.execute(
                    """INSERT INTO line_stage_runs(tenant_id,run_id,stage_id,status,attempts,started_at,ended_at,duration_s,
                       output_ref,output_json,progress_json)
                       SELECT tenant_id,?,stage_id,status,attempts,started_at,ended_at,duration_s,output_ref,output_json,progress_json
                       FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?""",
                    (run_id, self.tenant_id, continued["run_id"], stage_id))
                db.execute(
                    """INSERT INTO line_stage_items(tenant_id,run_id,stage_id,item_index,status,input_json,output_json,error,
                       attempts,started_at,ended_at)
                       SELECT tenant_id,?,stage_id,item_index,status,input_json,output_json,error,attempts,started_at,ended_at
                       FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=?""",
                    (run_id, self.tenant_id, continued["run_id"], stage_id))
            self.db._event(db, run_id=run_id, line_id=line_id, event_type="run.started", actor_id=actor_data.get("user_id", ""),
                           detail={"project_id": project_id, **({"origin": _run_origin_detail(origin)} if origin else {}),
                                   **({"continued_from": continued} if continued else {})})
            held = current["held_at"] is not None
            if held:
                self._hold_row(
                    db, db.execute("SELECT * FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone(),
                    reason=str(current["hold_reason"]), actor_id=str(current["held_by"]), source=LINE_HOLD, at=now)
            db.commit()
        self._publish_run_event(run_id, "started")
        if not held:
            self._advance(run_id, actor=actor)
        again = (continued or {}).get("asks_again")
        if not again:
            return self.get_run(run_id)
        from app.services import clear_messages

        question = next(stage for stage in line["definition"]["stages"] if str(stage["id"]) == again["stage_id"])
        return {**self.get_run(run_id), "approval_note": (
            f"The earlier decision at \"{clear_messages.stage_name(question)}\" was not reused, because {again['reason']}. "
            "The run asks for it again before it goes on.")}

    @staticmethod
    def _actor(actor: Any) -> dict[str, Any]:
        if isinstance(actor, dict):
            return {key: str(value) for key, value in actor.items() if key in {"user_id", "name", "client_id"}}
        if actor is None:
            return {}
        client_id = str(getattr(actor, "client_id", ""))
        return {"user_id": client_id, "client_id": client_id, "name": str(getattr(actor, "name", ""))}

    def _run_row(self, run_id: str) -> sqlite3.Row:
        with self.db._connection() as db:
            row = db.execute("SELECT * FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Production line run was not found.")
        return row

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self._run_row(run_id)
        with self.db._connection() as db:
            stages = db.execute("SELECT * FROM line_stage_runs WHERE tenant_id=? AND run_id=? ORDER BY started_at,stage_id", (self.tenant_id, run_id)).fetchall()
            events = db.execute("SELECT * FROM line_run_events WHERE tenant_id=? AND run_id=? ORDER BY id", (self.tenant_id, run_id)).fetchall()
        actor_data = self.db._object(row["actor_json"], {})
        return {"id": str(row["id"]), "line_id": str(row["line_id"]), "project_id": str(row["project_id"]),
                "status": str(row["status"]), "current_stage": str(row["current_stage"]),
                "line_version": int(row["line_version"] or 0), "owner_client_id": str(actor_data.get("client_id") or ""),
                "context": self.db._object(row["vars_json"], {}), "created_at": float(row["created_at"]),
                "updated_at": float(row["updated_at"]), "archived_at": str(row["archived_at"] or ""), **hold_view(row),
                "stages": [{"stage_id": str(s["stage_id"]), "status": str(s["status"]), "attempts": int(s["attempts"]),
                            "started_at": s["started_at"], "ended_at": s["ended_at"], "duration_s": s["duration_s"],
                            "output_ref": str(s["output_ref"]), "output": self.db._object(s["output_json"], {}),
                            "progress": self.db._object(s["progress_json"], {}), "error": str(s["error"])} for s in stages],
                "timeline": [{"id": int(e["id"]), "type": str(e["event_type"]), "stage_id": str(e["stage_id"]),
                              "detail": self.db._object(e["detail_json"], {}), "actor_id": str(e["actor_id"]),
                              "created_at": float(e["created_at"])} for e in events]}

    def retry_snapshot(self, run_id: str, stage_id: str) -> dict[str, Any]:
        run = self.get_run(run_id)
        line = self.db.get_line(str(run["line_id"]))
        with self.db._connection() as db:
            stage_run = db.execute(
                "SELECT status,attempts,runner_key,runner_phase,runner_payload_json FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()
        stage = next((item for item in line["definition"]["stages"] if item["id"] == stage_id), None)
        return {
            "run": run, "line_version": int(line["version"]), "line_enabled": bool(line["enabled"]),
            "stage": stage, "stage_status": str(stage_run["status"]) if stage_run else "",
            "attempts": int(stage_run["attempts"]) if stage_run else 0,
            "runner_key": str(stage_run["runner_key"] or "") if stage_run else "",
            "runner_phase": str(stage_run["runner_phase"] or "start") if stage_run else "",
            "runner_payload": self.db._object(stage_run["runner_payload_json"], {}) if stage_run else {},
        }

    def assert_assistant_review_allowed(self, run_id: str) -> dict[str, Any]:
        """Apply the saved line review policy before an assistant decides a gate."""
        run = self.get_run(run_id)
        if run["status"] != "waiting" or not run["current_stage"]:
            raise PlatformConflictError("This run is not waiting for a review decision.")
        line = self.db.get_line(str(run["line_id"]))
        if line["definition"].get("review_by", "dashboard") != "dashboard_or_assistant":
            if line["definition"].get("review_by", "dashboard") == "telegram":
                raise PlatformOperationError(
                    "This line requires a Telegram decision. Approve or reject it in the linked Telegram chat."
                )
            raise PlatformOperationError(
                "This line allows review decisions only in the dashboard. Open /reviews to decide."
            )
        stage = self._stage(run_id, str(run["current_stage"]))
        output = next((item.get("output") for item in run["stages"] if item["stage_id"] == run["current_stage"]), {})
        waiting = output.get("waiting", {}) if isinstance(output, dict) else {}
        if stage.get("kind") != "gate:review" and waiting.get("kind") != "review":
            raise PlatformConflictError("This run is not waiting for a review decision.")
        return run

    def list_run_heads(
        self, *, line_id: str | None = None, project_id: str | None = None,
        status: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Newest runs as id, line, status and creation time only: no stages, outputs or history."""
        sql, args = "SELECT id,line_id,status,created_at FROM line_runs WHERE tenant_id=? AND archived_at IS NULL", [self.tenant_id]
        if line_id:
            sql += " AND line_id=?"; args.append(line_id)
        if project_id:
            sql += " AND project_id=?"; args.append(project_id)
        if status:
            # Filter before LIMIT so older runs in this status are not cut off.
            sql += " AND status=?"; args.append(status)
        sql += " ORDER BY rowid DESC LIMIT ?"; args.append(max(1, min(int(limit), 500)))  # not by time: a clock can jump back
        with self.db._connection() as db:
            return [{"id": str(row["id"]), "line_id": str(row["line_id"]), "status": str(row["status"]),
                     "created_at": float(row["created_at"])} for row in db.execute(sql, args).fetchall()]

    def list_run_ids(
        self, *, line_id: str | None = None, project_id: str | None = None,
        status: str | None = None, limit: int = 100,
    ) -> list[str]:
        return [head["id"] for head in self.list_run_heads(
            line_id=line_id, project_id=project_id, status=status, limit=limit)]

    def list_runs(
        self, *, line_id: str | None = None, project_id: str | None = None,
        status: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        ids = self.list_run_ids(line_id=line_id, project_id=project_id, status=status, limit=limit)
        return [self.get_run(run_id) for run_id in ids]

    def finished_run_contexts(self, line_id: str, *, limit: int = 100, any_status: bool = False) -> list[dict[str, Any]]:
        """Contexts ({"vars", "stages"}) of the line's runs that ended "done", newest first.

        ``any_status``: every run of the line whatever its status (a choice dropped in a run that
        was later cancelled still counts).

        A plan's revisions are one line for this purpose: ``preview-<plan>-6`` also reads the
        runs of ``preview-<plan>-5`` and of deleted revisions, whose run history is kept.
        Archived runs count too: archiving hides a run, it does not undo what it made.
        The preview of a correction made nothing and is left out.
        """
        match = re.fullmatch(r"(preview-[0-9a-f]{32}-)\d+", line_id or "")
        if match:
            prefix = match.group(1)
            where, args = "substr(line_id,1,?)=?", [len(prefix), prefix]
        else:
            where, args = "line_id=?", [line_id]
        status_filter = "" if any_status else " AND status='done'"
        with self.db._connection() as db:
            rows = db.execute(
                f"SELECT vars_json FROM line_runs WHERE tenant_id=? AND {where}{status_filter} "
                f"AND NOT {line_corrections.preview_sql()} "
                "ORDER BY rowid DESC LIMIT ?",
                [self.tenant_id, *args, max(1, min(int(limit), 500))],
            ).fetchall()
        return [self.db._object(row["vars_json"], {}) for row in rows]

    def archive_run(self, run_id: str, *, actor_id: str) -> None:
        terminal = {"done", "done_with_errors", "failed", "rejected", "cancelled", "canceled"}
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status,archived_at FROM line_runs WHERE tenant_id=? AND id=?",
                (self.tenant_id, run_id),
            ).fetchone()
            if row is None:
                db.rollback()
                raise PlatformNotFoundError("Production run was not found.")
            if row["status"] not in terminal:
                db.rollback()
                raise PlatformConflictError("Only completed, failed, rejected, or cancelled runs can be archived.")
            if row["archived_at"]:
                db.rollback()
                raise PlatformConflictError("This run is already archived.")
            archived_at = datetime.now(UTC).isoformat()
            db.execute(
                "UPDATE line_runs SET archived_at=?,updated_at=? WHERE tenant_id=? AND id=?",
                (archived_at, time.time(), self.tenant_id, run_id),
            )
            db.execute("DELETE FROM line_stage_items WHERE tenant_id=? AND run_id=?", (self.tenant_id, run_id))
            line_id = str(db.execute(
                "SELECT line_id FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id),
            ).fetchone()[0])
            self.db._event(db, run_id=run_id, line_id=line_id, event_type="run.archived", actor_id=actor_id, detail={"archived_at": archived_at})
            db.commit()

    def _set_run(self, run_id: str, *, status: str | None = None, current_stage: str | None = None,
                 context: dict[str, Any] | None = None, only_if_active: bool = False) -> bool:
        """Update a run. ``only_if_active``: change nothing (False) when the run already ended."""
        updates, args = [], []
        for column, value in (("status", status), ("current_stage", current_stage), ("vars_json", _encode(context, "Run context") if context is not None else None)):
            if value is not None:
                updates.append(f"{column}=?"); args.append(value)
        updates.append("updated_at=?"); args.append(time.time()); args.extend([self.tenant_id, run_id])
        if status in {"done", "done_with_errors", "rejected", "cancelled", "canceled"}:
            # A finished run is not held. A failed one stays held: Retry must wait for the release.
            updates.append(CLEAR_RUN_HOLD_SQL)
        condition = " AND status IN ({})".format(",".join("?" for _ in ACTIVE_STATUSES)) if only_if_active else ""
        if only_if_active:
            args.extend(ACTIVE_STATUSES)
        with self.db._connection() as db, db:
            previous = db.execute("SELECT status FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
            changed = db.execute(f"UPDATE line_runs SET {','.join(updates)} WHERE tenant_id=? AND id=?{condition}", args).rowcount
        if only_if_active and changed != 1:
            return False
        if status in {"done", "done_with_errors", "failed", "rejected", "cancelled", "canceled"}:
            from app.services.media_links import MediaLinksService

            MediaLinksService(self.store, tenant_id=self.tenant_id).revoke_run(
                run_id, reason=f"line_run_{status}",
            )
        # Notify only after the run's links are revoked, so nothing observes a
        # finished run whose review links still work.
        if status is not None and (previous is None or str(previous["status"]) != status):
            if not self._told_by_assistant(run_id, status):
                self._notify_status_change(run_id, status)
            event_name = self._RUN_EVENT_NAMES.get(status)
            if event_name:
                self._publish_run_event(run_id, event_name, previous_status=str(previous["status"]) if previous else "")
            if status == "failed":
                self._hold_after_failures(run_id)
        return True

    # Run status -> platform event suffix ("line.run.<suffix>"). "running" is
    # left out on purpose: it repeats on every stage and after every retry.
    _RUN_EVENT_NAMES = {
        "waiting": "waiting", "done": "done", "done_with_errors": "done_with_errors",
        "failed": "failed", "rejected": "rejected", "cancelled": "cancelled", "canceled": "cancelled",
    }

    def run_origin(self, run_id: str) -> dict[str, Any]:
        """What started this run, as recorded on its ``run.started`` event."""
        with self.db._connection() as db:
            row = db.execute(
                "SELECT detail_json FROM line_run_events WHERE tenant_id=? AND run_id=? AND event_type='run.started' ORDER BY id LIMIT 1",
                (self.tenant_id, run_id),
            ).fetchone()
        detail = self.db._object(row["detail_json"], {}) if row is not None else {}
        origin = detail.get("origin") if isinstance(detail, dict) else None
        return origin if isinstance(origin, dict) else {}

    def _publish_run_event(self, run_id: str, event_name: str, *, previous_status: str = "") -> None:
        """Publish a run lifecycle change to the platform event log.

        ``line_run_events`` is the run's own timeline; automations read
        ``platform_events``. Without this copy an event trigger can never see a
        line start, finish or fail. Best effort: it must never break a run.
        """
        if self._unknown_to_rules(run_id):
            return
        try:
            row = self._run_row(run_id)
            line_id, stage_id = str(row["line_id"]), str(row["current_stage"] or "")
            project_id = str(row["project_id"] or "")
            try:
                line_name = str(self.db.get_line(line_id)["name"])
            except Exception:
                line_name = ""
            error = ""
            if stage_id and event_name in {"failed", "rejected"}:
                with self.db._connection() as db:
                    stage_row = db.execute(
                        "SELECT error FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                        (self.tenant_id, run_id, stage_id),
                    ).fetchone()
                error = str(stage_row["error"] or "")[:500] if stage_row is not None else ""
            origin = self.run_origin(run_id)
            payload = {
                "line_id": line_id, "line_name": line_name, "run_id": run_id, "project_id": project_id,
                "status": str(row["status"]), "previous_status": previous_status,
                "stage_id": stage_id, "error": error,
                "chain_depth": int(origin.get("chain_depth") or 0),
                "origin_automation_id": str(origin.get("automation_id") or ""),
                "origin_role": str(origin.get("role") or ""),
            }
            from app.services.platform_services import EventService

            events = EventService(self.store, tenant_id=self.tenant_id)
            try:
                events.publish({"type": f"line.run.{event_name}", "payload": payload, "project_id": project_id or None})
            except PlatformValidationError:
                # A project id the event log cannot index still gets its event;
                # the payload carries the project for filtering.
                events.publish({"type": f"line.run.{event_name}", "payload": payload})
        except Exception:
            return

    _STATUS_EVENTS = {
        "waiting": ("review_waiting", "Review waiting"),
        "failed": ("run_failed", "Run failed"),
        "done": ("run_done", "Run finished"),
        "done_with_errors": ("run_done", "Run finished with errors"),
    }

    def _waiting_for_review(self, run_id: str, stage_id: str) -> bool:
        # Choice gates send their own Telegram prompt; only reviews notify here.
        if self._stage(run_id, stage_id).get("kind") == "gate:review":
            return True
        with self.db._connection() as db:
            row = db.execute(
                "SELECT output_json FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()
        try:
            output = json.loads(str(row["output_json"])) if row is not None else {}
        except ValueError:
            return False
        waiting = output.get("waiting") if isinstance(output, dict) else None
        return isinstance(waiting, dict) and waiting.get("kind") == "review"

    def _notify_status_change(self, run_id: str, status: str) -> None:
        """Tell linked chats about reviews, failures and finished runs.

        Sent from a short-lived thread: the engine is called from sync workers,
        request threads and async MCP tools, and a notification must never slow
        down or break a run.
        """
        event = self._STATUS_EVENTS.get(status)
        if event is None:
            return
        try:
            row = self._run_row(run_id)
            project_id = str(row["project_id"] or "")
            if not project_id:
                return
            stage_id = str(row["current_stage"] or "")
            if status == "waiting" and not self._waiting_for_review(run_id, stage_id):
                return
            line = self.db.get_line(str(row["line_id"]))
            if (status == "waiting"
                    and line["definition"].get("review_by", "dashboard") == "telegram"
                    and self._stage(run_id, stage_id).get("kind") == "gate:review"):
                # The actionable Telegram review prompt is sent by the gate
                # itself; avoid sending a second notification that points to
                # the dashboard.
                return
        except Exception:
            return
        event_class, label = event
        from app.config import get_settings

        base = get_settings().public_url.rstrip("/")
        where = f"{base}/reviews" if status == "waiting" else f"{base}/runs/{run_id}"
        body = f"{line['name']}" + (f" · stage {stage_id}" if stage_id else "") + "\n" + where
        tenant_id = self.tenant_id
        failure_prompt = self._failure_prompt(run_id, line, stage_id, where) if status == "failed" else None

        def send() -> None:
            switched_off = False
            try:
                from app.services.notification_gateway import is_switched_off

                switched_off = is_switched_off(tenant_id=tenant_id, project_id=project_id, event_class=event_class)
            except Exception:
                pass
            if failure_prompt is not None and not switched_off:
                # An actionable Telegram message replaces the plain notice.
                try:
                    from app.services import run_failure_channel

                    delivered = run_failure_channel.notify_line_failure(
                        tenant_id=tenant_id, project_id=project_id, **failure_prompt,
                    )
                    if delivered in {"open", "duplicate"}:
                        return
                except Exception:
                    pass
            try:
                from app.services.notification_gateway import send_notification

                asyncio.run(send_notification(
                    tenant_id=tenant_id, project_id=project_id, event_class=event_class,
                    title=label, body=body, intent="IMMEDIATE",
                    dedupe_key=f"line-status:{run_id}:{stage_id}:{status}", actor="system",
                ))
            except Exception:
                pass

        threading.Thread(target=send, name=f"line-notify-{run_id[:8]}", daemon=True).start()

    def _failure_prompt(self, run_id: str, line: dict[str, Any], stage_id: str, where: str) -> dict[str, Any] | None:
        """Describe a failure for the Telegram repair prompt, or None without a chat."""
        try:
            from app.services import choice_channel, run_failure_channel

            row = self._run_row(run_id)
            if not choice_channel.has_linked_chat(tenant_id=self.tenant_id, project_id=str(row["project_id"] or "")):
                return None
            stage = self._stage(run_id, stage_id) if stage_id else {}
            with self.db._connection() as db:
                stage_row = db.execute(
                    "SELECT error,attempts,ended_at FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                    (self.tenant_id, run_id, stage_id),
                ).fetchone()
            error = str(stage_row["error"]) if stage_row is not None else ""
            marker = f"{stage_row['attempts']}:{stage_row['ended_at']}" if stage_row is not None else str(row["updated_at"])
            operation = ".".join(part for part in (str(stage.get("contract") or ""), str(stage.get("operation") or "")) if part)
            return {
                "run_id": run_id, "stage_id": stage_id,
                "failure_key": f"{run_id}:{stage_id}:{marker}",
                "text": run_failure_channel.failure_text(
                    line_name=str(line.get("name") or line.get("id") or ""), stage_id=stage_id,
                    stage_kind=str(stage.get("kind") or ""), operation=operation, error=error,
                    run_id=run_id, dashboard_url=where, facts=self._failure_facts(run_id, line, stage_id, error),
                ),
            }
        except Exception:
            return None

    def _failure_facts(self, run_id: str, line: dict[str, Any], stage_id: str, error: str) -> dict[str, str]:
        """Topic, step, publishing state and the job's own words. A problem here never hides the failure."""
        from app.services import clear_messages

        try:
            with self.db._connection() as db:
                statuses = {str(item["stage_id"]): str(item["status"]) for item in db.execute(
                    "SELECT stage_id,status FROM line_stage_runs WHERE tenant_id=? AND run_id=?", (self.tenant_id, run_id))}
            context = self.db._object(self._run_row(run_id)["vars_json"], {})
            tries = int((context.get("_auto_retries") or {}).get(stage_id, 0) or 0)
            return {**clear_messages.failure_facts(
                self.store, self.tenant_id, definition=line["definition"],
                context=context, statuses=statuses, stage_id=stage_id,
                error=error, automation_id=str(self.run_origin(run_id).get("automation_id") or "")),
                **({"tries": "once" if tries == 1 else f"{tries} times"} if tries else {})}
        except Exception:
            return {}

    def _job_findings(self, error: str, limit: int) -> str:
        """What the failed job reported, for the stage that corrects it. A problem here never stops the recovery."""
        from app.services import clear_messages

        try:
            return clear_messages.job_findings(clear_messages.job_result(self.store, self.tenant_id, error), limit)
        except Exception:
            return ""

    def restarted_as(self, run_id: str, *, db: sqlite3.Connection | None = None) -> str:
        """The run that replaced this one, or ""."""
        if db is None:
            with self.db._connection() as own:
                return self.restarted_as(run_id, db=own)
        row = db.execute(
            "SELECT detail_json FROM line_run_events WHERE tenant_id=? AND run_id=? AND event_type=? ORDER BY id DESC LIMIT 1",
            (self.tenant_id, run_id, RESTARTED_EVENT)).fetchone()
        return str(self.db._object(row["detail_json"], {}).get("new_run_id") or "") if row else ""

    def _claim_restart(self, db: sqlite3.Connection, run_id: str, new_run_id: str, actor: dict[str, Any]) -> None:
        """Inside the transaction that creates the new run, so that two restarts cannot both succeed."""
        old = db.execute("SELECT status,line_id FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
        if old is None:
            raise PlatformNotFoundError("Production line run was not found.")
        earlier = self.restarted_as(run_id, db=db)
        if earlier:
            raise RunRestartedError(f"This run was already started again, as run {earlier[:12]}. Look at that one instead.")
        if str(old["status"]) != "failed":
            raise PlatformConflictError(f"The run is no longer failed (it is {old['status']}); nothing was changed.")
        self.db._event(db, run_id=run_id, line_id=str(old["line_id"]), event_type=RESTARTED_EVENT,
                       actor_id=str(actor.get("user_id") or ""), detail={"new_run_id": new_run_id})

    def close_failed(self, run_id: str, *, actor_id: str = "") -> dict[str, Any]:
        """Close a failed run as cancelled; the owner decided not to repair it."""
        with self.db._connection() as db, db:
            changed = db.execute(
                f"UPDATE line_runs SET status='cancelled',{CLEAR_RUN_HOLD_SQL},updated_at=? WHERE tenant_id=? AND id=? AND status='failed'",
                (time.time(), self.tenant_id, run_id),
            ).rowcount
        if changed != 1:
            raise PlatformConflictError("Only a failed run can be closed this way.")
        self._event(run_id, "run.cancelled", detail={"from": "failed"}, actor_id=actor_id)
        return self.get_run(run_id)

    def _stage(self, run_id: str, stage_id: str) -> dict[str, Any]:
        line = self.db.get_line(self._run_row(run_id)["line_id"])
        return next((stage for stage in line["definition"]["stages"] if stage["id"] == stage_id), {})

    def _stage_item_rows(self, run_id: str, stage_id: str, *, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=?"
        values: list[Any] = [self.tenant_id, run_id, stage_id]
        if statuses:
            query += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
            values.extend(statuses)
        query += " ORDER BY item_index"
        with self.db._connection() as db:
            rows = db.execute(query, values).fetchall()
        return [{
            "item_index": int(row["item_index"]), "status": str(row["status"]),
            "input": self.db._object(row["input_json"], None),
            "output": self.db._object(row["output_json"], None), "error": str(row["error"]),
            "attempts": int(row["attempts"]), "started_at": row["started_at"], "ended_at": row["ended_at"],
            "runner_key": str(row["runner_key"] or ""), "runner_phase": str(row["runner_phase"] or "start"),
            "runner_payload": self.db._object(row["runner_payload_json"], {}),
        } for row in rows]

    def _stage_item_update(
        self, run_id: str, stage_id: str, item_index: int, *, status: str,
        output: Any = None, keep_output: bool = False, error: str = "",
        runner_key: str | None = None, runner_phase: str | None = None,
        runner_payload: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        terminal = status in {"succeeded", "failed", "skipped", "cancelled"}
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT output_json,started_at FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=? AND item_index=?",
                (self.tenant_id, run_id, stage_id, item_index),
            ).fetchone()
            if old is None:
                db.rollback()
                raise PlatformNotFoundError("Stage item was not found.")
            encoded = str(old["output_json"] or "null") if keep_output else json.dumps(
                output, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True,
            )
            if len(encoded.encode("utf-8")) > _MAX_JSON_BYTES:
                db.rollback()
                raise PlatformValidationError("Stage item output exceeds the 64 KiB limit.")
            payload_json = _encode(runner_payload, "Stage item operation arguments") if runner_payload is not None else None
            started = old["started_at"] or (now if status in {"running", "waiting"} else None)
            db.execute(
                """UPDATE line_stage_items SET status=?,output_json=?,error=?,started_at=?,ended_at=?,
                   runner_key=COALESCE(?,runner_key),runner_phase=COALESCE(?,runner_phase),
                   runner_payload_json=COALESCE(?,runner_payload_json)
                   WHERE tenant_id=? AND run_id=? AND stage_id=? AND item_index=?""",
                (status, encoded, str(error or "")[:1000], started, now if terminal else None,
                 runner_key, runner_phase, payload_json, self.tenant_id, run_id, stage_id, item_index),
            )
            db.commit()

    def _claim_stage_item(self, run_id: str, stage_id: str, *, concurrency: int) -> dict[str, Any] | None:
        """Claim the next queued item, or None: nothing is queued, the run is held, or enough items are active."""
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT held_at FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
            active = db.execute(
                "SELECT COUNT(*) FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=? AND status IN ('running','waiting')",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()[0]
            if run is None or run["held_at"] is not None or int(active) >= concurrency:
                db.rollback()
                return None
            row = db.execute(
                "SELECT item_index,input_json,attempts FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=? AND status='queued' ORDER BY item_index LIMIT 1",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()
            if row is None:
                db.commit()
                return None
            now = time.time()
            changed = db.execute(
                "UPDATE line_stage_items SET status='running',attempts=attempts+1,started_at=?,ended_at=NULL,error='' WHERE tenant_id=? AND run_id=? AND stage_id=? AND item_index=? AND status='queued'",
                (now, self.tenant_id, run_id, stage_id, int(row["item_index"])),
            ).rowcount
            db.commit()
        if not changed:
            return None
        return {
            "item_index": int(row["item_index"]),
            "input": self.db._object(row["input_json"], None),
            "attempts": int(row["attempts"] or 0) + 1,
        }

    @staticmethod
    def _for_each_operation_stage(stage: dict[str, Any]) -> dict[str, Any]:
        result = dict(stage)
        result["kind"] = str(stage.get("operation_kind") or "operation")
        result["args_template"] = stage.get("input", stage.get("args_template", {}))
        return result

    def _item_context(self, run_id: str, stage_id: str, item_index: int) -> dict[str, Any]:
        row = self._run_row(run_id)
        context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        with self.db._connection() as db:
            item = db.execute(
                "SELECT input_json FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=? AND item_index=?",
                (self.tenant_id, run_id, stage_id, item_index),
            ).fetchone()
        if item is None:
            raise PlatformNotFoundError("Stage item was not found.")
        return {**context, "item": self.db._object(item["input_json"], None), "item_index": item_index}

    def _template_context(self, run_id: str, context: dict[str, Any], value: Any) -> dict[str, Any]:
        stages = dict(context.get("stages") or {})
        changed = False
        for path in _template_paths(value):
            parts = path.removesuffix("?").split(".")
            if len(parts) < 3 or parts[0] != "stages" or parts[2] not in {"items", "failed"}:
                continue
            source_id, key = parts[1], parts[2]
            source_stage = self._stage(run_id, source_id)
            if source_stage.get("kind") != "for_each":
                continue
            rows = self._stage_item_rows(run_id, source_id)
            selected = [row for row in rows if row["status"] == ("succeeded" if key == "items" else "failed")]
            if key == "items":
                materialized = [row["output"] for row in selected]
            else:
                materialized = [{"index": row["item_index"], "input": row["input"], "error": row["error"]} for row in selected]
            _encode(materialized, "Stage item template results")
            record = dict(stages.get(source_id) or {})
            record[key] = materialized
            stages[source_id] = record
            changed = True
        return {**context, "stages": stages} if changed else context

    def _for_each_counts(self, run_id: str, stage_id: str) -> dict[str, int]:
        rows = self._stage_item_rows(run_id, stage_id)
        return {
            "total": len(rows),
            "succeeded": sum(row["status"] == "succeeded" for row in rows),
            "failed": sum(row["status"] == "failed" for row in rows),
            "skipped": sum(row["status"] in {"skipped", "cancelled"} for row in rows),
        }

    def _for_each_output(self, run_id: str, stage_id: str) -> dict[str, Any]:
        return {**self._for_each_counts(run_id, stage_id), "results_ref": f"{run_id}:{stage_id}"}

    def _start_for_each(self, run_id: str, stage: dict[str, Any], *, actor: Any = None) -> None:
        stage_id = str(stage["id"])
        rows = self._stage_item_rows(run_id, stage_id)
        if not rows:
            run = self._run_row(run_id)
            context = self.db._object(run["vars_json"], {"vars": {}, "stages": {}})
            resolved = _resolve(stage["items"], self._template_context(run_id, context, stage["items"]))
            if not isinstance(resolved, list):
                raise PlatformValidationError("for_each items must resolve to a list.")
            if len(resolved) > int(stage.get("max_items", 100)):
                raise PlatformValidationError(f"for_each received {len(resolved)} items; max_items is {int(stage.get('max_items', 100))}.")
            with self.db._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                for index, item in enumerate(resolved):
                    db.execute(
                        "INSERT OR IGNORE INTO line_stage_items(tenant_id,run_id,stage_id,item_index,status,input_json) VALUES(?,?,?,?,'queued',?)",
                        (self.tenant_id, run_id, stage_id, index, _encode(item, "Stage item input")),
                    )
                db.commit()
        self._stage_update(run_id, stage_id, status="running", output=self._for_each_output(run_id, stage_id))
        self._set_run(run_id, status="running", current_stage=stage_id)
        self._dispatch_for_each(run_id, stage, actor=actor)

    def _dispatch_for_each(self, run_id: str, stage: dict[str, Any], *, actor: Any = None) -> None:
        if self._run_row(run_id)["status"] in {"cancelled", "failed"}:
            return
        stage_id = str(stage["id"])
        rows = self._stage_item_rows(run_id, stage_id)
        if stage.get("on_item_error", "continue") == "stop" and any(row["status"] == "failed" for row in rows):
            for row in rows:
                if row["status"] == "queued":
                    self._stage_item_update(run_id, stage_id, row["item_index"], status="skipped", keep_output=True)
            rows = self._stage_item_rows(run_id, stage_id)
        active = sum(row["status"] in {"running", "waiting"} for row in rows)
        concurrency = min(int(stage.get("concurrency", 1)), _MAX_FOR_EACH_CONCURRENCY)
        operation_stage = self._for_each_operation_stage(stage)
        while active < concurrency:
            item = self._claim_stage_item(run_id, stage_id, concurrency=concurrency)
            if item is None:
                break
            active += 1
            try:
                self._schedule_stage(
                    run_id, operation_stage, actor=actor, item_index=item["item_index"],
                    retry=int(item.get("attempts") or 1) > 1,
                )
            except Exception as exc:
                self._stage_item_update(
                    run_id, stage_id, item["item_index"], status="failed", error=str(exc), keep_output=True,
                )
                self._event(run_id, "stage.item_failed", stage_id=stage_id,
                            detail={"index": item["item_index"], "error": str(exc)[:500]})
                active -= 1
                if stage.get("on_item_error", "continue") == "stop":
                    for queued in self._stage_item_rows(run_id, stage_id, statuses=("queued",)):
                        self._stage_item_update(run_id, stage_id, queued["item_index"], status="skipped", keep_output=True)
                    break
        self._refresh_for_each(run_id, stage, actor=actor)

    def _refresh_for_each(self, run_id: str, stage: dict[str, Any], *, actor: Any = None) -> None:
        stage_id = str(stage["id"])
        rows = self._stage_item_rows(run_id, stage_id)
        summary = self._for_each_output(run_id, stage_id)
        queued = any(row["status"] == "queued" for row in rows)
        active = any(row["status"] == "running" for row in rows)
        waiting = any(row["status"] == "waiting" for row in rows)
        failed = summary["failed"] > 0
        if queued or active or waiting:
            status = "waiting" if waiting and not active else "running"
            self._stage_update(run_id, stage_id, status=status, output=summary)
            self._set_run(run_id, status=status, current_stage=stage_id)
            return
        if (failed or summary["skipped"] > 0) and stage.get("on_item_error", "continue") == "stop":
            message = "for_each stopped after an item failed."
            item_errors = [row["error"] for row in rows if row["status"] == "failed" and row["error"]]
            recovery_error = "\n".join(item_errors) if stage.get("on_content_failure") and item_errors else message
            guard_status = "running"
            if isinstance(stage.get("on_content_failure"), dict):
                current_status = self.retry_snapshot(run_id, stage_id)["stage_status"]
                guard_status = current_status if current_status in {"running", "waiting"} else None
            if self._try_content_recovery(
                run_id, stage, recovery_error, result=summary, guard_stage_status=guard_status,
            ):
                return
            message = self._content_recovery_failure_message(run_id, stage, message)
            self._stage_update(run_id, stage_id, status="failed", output=summary, error=message)
            self._set_run(run_id, status="failed", current_stage=stage_id)
            self._event(run_id, "stage.failed", stage_id=stage_id, detail={"error": message})
            return
        # "ignore" makes the whole stage optional: the run goes on without any result from it.
        if (failed and summary["succeeded"] == 0 and summary["skipped"] == 0
                and stage.get("on_item_error", "continue") != "ignore"):
            message = "for_each failed because every item failed."
            item_errors = [row["error"] for row in rows if row["status"] == "failed" and row["error"]]
            recovery_error = "\n".join(item_errors) if stage.get("on_content_failure") and item_errors else message
            guard_status = "running"
            if isinstance(stage.get("on_content_failure"), dict):
                current_status = self.retry_snapshot(run_id, stage_id)["stage_status"]
                guard_status = current_status if current_status in {"running", "waiting"} else None
            if self._try_content_recovery(
                run_id, stage, recovery_error, result=summary, guard_stage_status=guard_status,
            ):
                return
            message = self._content_recovery_failure_message(run_id, stage, message)
            self._stage_update(run_id, stage_id, status="failed", output=summary, error=message)
            self._set_run(run_id, status="failed", current_stage=stage_id)
            self._event(run_id, "stage.failed", stage_id=stage_id, detail={"error": message})
            return
        status = "done_with_errors" if failed else "done"
        self._stage_update(run_id, stage_id, status=status, output=summary)
        self._merge_stage_output(run_id, stage_id, summary)
        self._event(run_id, "stage.done_with_errors" if failed else "stage.done", stage_id=stage_id, detail=summary)
        if failed and not isinstance(stage.get("on_content_failure"), dict):
            self._notify_spent_tries(run_id, stage, rows)
        self._advance(run_id, actor=actor)

    @staticmethod
    def _items_by_request(stage: dict[str, Any], rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Group for_each items that ask for exactly the same thing.

        A stage that puts the item's position into its arguments (other than the idempotency key)
        asks for something different each time, so none of its items belong together.
        """
        arguments = [{key: value for key, value in template.items() if key != "idempotency_key"}
                     if isinstance(template, dict) else template
                     for template in (stage.get("args_template"), stage.get("input"))]
        by_position = "item_index" in json.dumps(arguments, ensure_ascii=False, default=str)
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            key = str(row["item_index"]) if by_position else json.dumps(
                row["input"], sort_keys=True, ensure_ascii=False, default=str)
            groups.setdefault(key, []).append(row)
        return list(groups.values())

    def item_has_twin(self, run_id: str, stage_id: str, item_index: int) -> bool:
        """True when another item of this stage has the same input as this one."""
        groups = self._items_by_request(self._stage(run_id, stage_id), self._stage_item_rows(run_id, stage_id))
        return any(len(group) > 1 and any(row["item_index"] == item_index for row in group) for group in groups)

    def _only_spare_tries_failed(self, run_id: str, stage_id: str) -> bool:
        """True when items failed, but every failed one has a twin with the same input that succeeded."""
        rows = self._stage_item_rows(run_id, stage_id)
        groups = [group for group in self._items_by_request(self._stage(run_id, stage_id), rows)
                  if any(row["status"] == "failed" for row in group)]
        return bool(groups) and all(any(row["status"] == "succeeded" for row in group) for group in groups)

    def _notify_spent_tries(self, run_id: str, stage: dict[str, Any], rows: list[dict[str, Any]]) -> None:
        """Report, once, each repeated request whose tries all failed while the stage itself went on.

        A single failed item is reported when it fails, and a failed stage reports itself.
        """
        spent = [group for group in self._items_by_request(stage, rows)
                 if len(group) > 1 and all(row["status"] == "failed" for row in group)]
        if not spent:
            return
        project_id = str(self._run_row(run_id)["project_id"] or "")
        if not project_id:
            return
        stage_id = str(stage["id"])
        line_name = str(self.db.get_line(str(self._run_row(run_id)["line_id"]))["name"])

        def send() -> None:
            from app.services.clear_messages import stage_name
            from app.services.notification_gateway import send_notification
            from app.services.run_failure_channel import explain_failure, readable_error

            for group in spent:
                error = next((str(row["error"]) for row in reversed(group) if row["error"]), "No error text was stored.")
                try:
                    asyncio.run(send_notification(
                        tenant_id=self.tenant_id, project_id=project_id, event_class="integration_failure",
                        title="⚠️ The run goes on, but one part is missing",
                        body=(f"Line: {line_name}\nStep: {stage_name(stage)}\n"
                              f"What happened: all {len(group)} tries of the same request failed. {explain_failure(error)[0]}\n"
                              "What to do: nothing now. The run went on without it.\n"
                              f"Technical details: {readable_error(error)}"),
                        intent="IMMEDIATE", actor="system",
                        dedupe_key=f"line-item-tries:{run_id}:{stage_id}:{group[0]['item_index']}",
                        data={"run_id": run_id, "stage_id": stage_id},
                    ))
                except Exception:
                    continue

        threading.Thread(target=send, name=f"line-tries-{run_id[:8]}", daemon=True).start()

    def stage_items(self, run_id: str, stage_id: str, *, status_filter: str = "all") -> dict[str, Any]:
        self._run_row(run_id)
        stage = self._stage(run_id, stage_id)
        if stage.get("kind") != "for_each":
            raise PlatformNotFoundError("Stage items were not found.")
        if status_filter not in {"all", "failed", "succeeded"}:
            raise PlatformValidationError("Stage item status filter must be all, failed, or succeeded.")
        rows = self._stage_item_rows(run_id, stage_id)
        if status_filter != "all":
            rows = [row for row in rows if row["status"] == status_filter]
        run_row = self._run_row(run_id)
        actor = self.db._object(run_row["actor_json"], {})
        items = []
        for row in rows:
            output = row["output"]
            if isinstance(output, dict):
                from app.services.review_media import attach_review_media
                media = attach_review_media(
                    [output], tenant_id=self.tenant_id, project_id=str(run_row["project_id"] or ""),
                    actor=actor, run_id=run_id, store=self.store,
                )
                if media:
                    output = media[0]
            items.append({key: row[key] for key in (
                "item_index", "status", "input", "output", "error", "attempts", "started_at", "ended_at",
            )})
            items[-1]["output"] = output
        return {**self._for_each_output(run_id, stage_id), "items": items}

    def retry_failed_items(self, run_id: str, stage_id: str, *, actor: Any = None, actor_id: str = "") -> dict[str, Any]:
        run = self.get_run(run_id)
        self._refuse_while_held(run, "retry the failed items")
        stage = self._stage(run_id, stage_id)
        stage_run = next((row for row in run["stages"] if row["stage_id"] == stage_id), None)
        if stage.get("kind") != "for_each" or stage_run is None or stage_run["status"] not in {"failed", "done_with_errors"}:
            raise PlatformConflictError("Only failed items in a completed for_each stage can be retried.")
        if run["status"] not in {"failed", "done_with_errors"}:
            raise PlatformConflictError("Failed items can be retried after the run finishes.")
        if not any(row["status"] == "failed" for row in self._stage_item_rows(run_id, stage_id)):
            raise PlatformConflictError("This stage has no failed items to retry.")
        self._require_current_decision(run, stage_id)
        self._ask_later_decisions_again(run, stage_id, actor_id=actor_id)
        with self.db._connection() as db, db:
            db.execute(
                "UPDATE line_stage_items SET status='queued',error='',ended_at=NULL WHERE tenant_id=? AND run_id=? AND stage_id=? AND status='failed'",
                (self.tenant_id, run_id, stage_id),
            )
        self._stage_update(run_id, stage_id, status="running", output=self._for_each_output(run_id, stage_id), error="")
        self._set_run(run_id, status="running", current_stage=stage_id)
        self._event(run_id, "stage.failed_items_retry_requested", stage_id=stage_id, detail={}, actor_id=actor_id)
        self._dispatch_for_each(run_id, stage, actor=actor)
        return self.get_run(run_id)

    def _handle_for_each_update(self, run_id: str, stage: dict[str, Any], update: dict[str, Any]) -> None:
        stage_id = str(stage["id"])
        item_index = int((update.get("metadata") or {}).get("item_index"))
        metadata = update.get("metadata") if isinstance(update.get("metadata"), dict) else {}
        phase = str(metadata.get("phase") or "start")
        result = update.get("result") if isinstance(update.get("result"), dict) else {}
        status = str(update.get("status") or "")
        if status in {"queued", "waiting", "succeeded"}:
            try:
                _encode(result, "Stage item output")
            except PlatformValidationError as exc:
                status = "failed"
                result = {}
                update = {**update, "error": str(exc)}
        item = next((row for row in self._stage_item_rows(run_id, stage_id) if row["item_index"] == item_index), None)
        if item is None or item["status"] in {"succeeded", "failed", "skipped", "cancelled"}:
            return
        polling = stage.get("operation_kind") == "async_operation" and phase.startswith("poll")
        if status == "queued" and polling and self._item_wait_exceeded(run_id, stage, item, update):
            pass
        elif status == "queued":
            self._stage_item_update(run_id, stage_id, item_index, status="running", output=result)
        elif status == "waiting":
            self._stage_item_update(run_id, stage_id, item_index, status="waiting", output=result)
            asked = self._asked(self.get_run(run_id), stage_id, result)
            if asked is not None:
                self._set_run(run_id, context=asked)
            self._event(run_id, "stage.item_waiting", stage_id=stage_id, detail={"index": item_index})
        elif status == "failed":
            error = str(update.get("error") or result.get("error") or "Operation failed.")
            self._stage_item_update(run_id, stage_id, item_index, status="failed", output=result, error=error)
            self._event(run_id, "stage.item_failed", stage_id=stage_id,
                        detail={"index": item_index, "error": error[:500]})
        elif status == "succeeded":
            if stage.get("operation_kind") == "async_operation" and phase == "start":
                self._stage_item_update(run_id, stage_id, item_index, status="running", output=result)
                item_context = self._item_context(run_id, stage_id, item_index)
                item_context = {**item_context, "stages": {**dict(item_context.get("stages") or {}), stage_id: {"output": result}}}
                status_path = str(stage.get("async_ref_path") or "")
                reference: Any = result if status_path else None
                for part in status_path.split(".") if status_path else []:
                    reference = reference.get(part) if isinstance(reference, dict) else None
                poll_args = _resolve(stage.get("status_args_template", {}), item_context)
                if reference is not None:
                    poll_args = dict(poll_args) if isinstance(poll_args, dict) else {}
                    if not poll_args:
                        poll_args[str(stage.get("status_ref_field") or "ref")] = reference
                if reference is not None or poll_args:
                    self._schedule_stage(
                        run_id, self._for_each_operation_stage(stage), phase="poll", payload=poll_args,
                        item_index=item_index,
                    )
                    return
            if stage.get("operation_kind") == "async_operation" and phase.startswith("poll"):
                result_status = str(result.get("status") or "").lower()
                if result_status in {"queued", "pending", "accepted", "processing", "running"}:
                    if self._item_wait_exceeded(run_id, stage, item, update):
                        self._dispatch_for_each(run_id, stage)
                        return
                    previous = int(phase.split("-", 1)[1]) if "-" in phase and phase.split("-", 1)[1].isdigit() else 0
                    payload = item.get("runner_payload") if isinstance(item.get("runner_payload"), dict) else {}
                    operation_stage = self._for_each_operation_stage(stage)
                    self._schedule_stage(
                        run_id, operation_stage, phase=f"poll-{previous + 1}",
                        payload=payload, item_index=item_index,
                        delay_seconds=_next_poll_delay(operation_stage, previous + 1),
                    )
                    return
            self._stage_item_update(run_id, stage_id, item_index, status="succeeded", output=result)
            self._event(run_id, "stage.item_succeeded", stage_id=stage_id, detail={"index": item_index})
        self._dispatch_for_each(run_id, stage)

    def _item_wait_exceeded(self, run_id: str, stage: dict[str, Any], item: dict[str, Any],
                            update: dict[str, Any]) -> bool:
        """Fail an item whose job is still running past the stage's wait limit. True when it was failed."""
        limit = _max_wait_seconds(stage)
        try:
            waited = time.time() - float(item.get("started_at"))
        except (TypeError, ValueError):
            return False
        if limit <= 0 or waited <= limit:
            return False
        stage_id, item_index = str(stage["id"]), int(item["item_index"])
        if str(update.get("status") or "") == "queued" and update.get("run_key"):
            from app.services.line_runner import cancel_run

            cancel_run(str(update["run_key"]), tenant_id=self.tenant_id, store=self.store)
        error = str(_wait_limit_error(waited, limit))
        self._stage_item_update(run_id, stage_id, item_index, status="failed", keep_output=True, error=error)
        self._event(run_id, "stage.item_failed", stage_id=stage_id,
                    detail={"index": item_index, "error": error[:500], "reason": "max_wait"})
        return True

    def _advance(self, run_id: str, *, actor: Any = None) -> None:
        """Start the next stage, or finish the run. A held run starts nothing; its release calls this again.

        Safe to call more than once: the next stage is claimed by exactly one caller.
        """
        row = self._run_row(run_id)
        if row["status"] in {"cancelled", "failed", "done", "done_with_errors"}:
            return
        line = self.db.get_line(str(row["line_id"]))
        # A held run is checked against its line's revision when it goes on, not while it stands still.
        if (row["held_at"] is None and int(row["line_version"] or 0)
                and int(line["version"]) != int(row["line_version"])):
            self._set_run(run_id, status="failed", current_stage="")
            self._event(run_id, "run.workflow_revision_changed", detail={
                "pinned_version": int(row["line_version"]), "current_version": int(line["version"]),
            })
            return
        context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        stages = line["definition"]["stages"]
        stage_runs = self.get_run(run_id)["stages"]
        completed = {item["stage_id"] for item in stage_runs if item["status"] in {"done", "done_with_errors", "skipped"}}
        next_stage = next((stage for stage in stages if stage["id"] not in completed), None)
        if next_stage is None:
            # A stage whose failed items were only spare tries has everything it asked for.
            partial = any(item["status"] == "done_with_errors"
                          and not self._only_spare_tries_failed(run_id, item["stage_id"]) for item in stage_runs)
            final_status = "done_with_errors" if partial else "done"
            if self._set_run(run_id, status=final_status, current_stage="", only_if_active=True):
                self._event(run_id, "run.done_with_errors" if partial else "run.done", detail={})
            return
        stage_id, kind = str(next_stage["id"]), str(next_stage["kind"])
        if not self._claim_next_stage(run_id, stage_id):
            return
        if kind in {"operation", "stepped_operation", "async_operation"}:
            if self._left_for_the_reviewer(stages, context, next_stage):
                reason = "The reviewer publishes on these platforms by hand."
                self._stage_update(run_id, stage_id, status="skipped", output={"reason": reason})
                self._event(run_id, "stage.skipped", stage_id=stage_id, detail={"reason": reason})
                self._advance(run_id, actor=actor)
                return
            try:
                self._schedule_stage(run_id, next_stage, actor=actor)
            except Exception as exc:
                self._fail_stage(run_id, stage_id, exc, retry=True)
        elif kind == "for_each":
            try:
                self._start_for_each(run_id, next_stage, actor=actor)
            except Exception as exc:
                self._fail_stage(run_id, stage_id, exc)
        elif kind == "map":
            try:
                items = _resolve(next_stage["items"], self._template_context(run_id, context, next_stage["items"]))
                output = _apply_map(next_stage, items)
                self._stage_update(run_id, stage_id, status="done", output=output)
                self._merge_stage_output(run_id, stage_id, output)
                self._event(run_id, "stage.done", stage_id=stage_id, detail={"items": len(output["items"])})
                self._advance(run_id, actor=actor)
            except Exception as exc:
                self._fail_stage(run_id, stage_id, exc)
        elif kind in {"gate:choice", "gate:review"}:
            try:
                key = "options_template" if kind == "gate:choice" else "items_template"
                items = _resolve(next_stage[key], self._template_context(run_id, context, next_stage[key]))
                if not isinstance(items, list):
                    raise PlatformValidationError("Gate items must resolve to a list.")
                if kind == "gate:review" and next_stage.get("item_review"):
                    normalized_items = []
                    for index, value in enumerate(items):
                        item = dict(value) if isinstance(value, dict) else {"value": value}
                        item.setdefault("id", str(index))
                        normalized_items.append(item)
                    items = normalized_items
                if kind == "gate:review":
                    from app.services.review_media import attach_review_media

                    items = attach_review_media(
                        items, tenant_id=self.tenant_id, project_id=str(row["project_id"] or ""),
                        actor=actor, run_id=run_id, store=self.store,
                    )
                self._stage_update(run_id, stage_id, status="waiting", output={"items": items})
                self._set_run(run_id, status="waiting",
                              context=decision_scope.with_question(context, line["definition"], stage_id))
                self._event(run_id, "stage.waiting", stage_id=stage_id, detail={"kind": kind, "items": items})
                if kind == "gate:choice" and (not items or row["project_id"]):
                    self._send_choice(run_id, stage_id, items)
                elif kind == "gate:review" and row["project_id"]:
                    line_definition = self.db.get_line(str(row["line_id"]))["definition"]
                    if line_definition.get("review_by", "dashboard") == "telegram":
                        self._send_telegram_review(run_id, stage_id, items)
            except Exception as exc:
                self._fail_stage(run_id, stage_id, exc)
            else:
                self.close_replaced(run_id)
        elif kind == "condition":
            condition = next_stage["when"]
            try:
                actual = _path_value(self._template_context(run_id, context, condition["path"]), str(condition["path"]))
                matched = actual == condition.get("equals") if "equals" in condition else bool(actual) == bool(condition.get("truthy", True))
            except PlatformValidationError:
                matched = False
            action = condition.get("action", "skip")
            if matched:
                self._stage_update(run_id, stage_id, status="done", output={"matched": True})
            elif action == "stop":
                output = {"matched": False, "stopped": True}
                self._stage_update(run_id, stage_id, status="done", output=output)
                self._end_if_decided(run_id, next_stage, output)
                return
            else:
                self._stage_update(run_id, stage_id, status="skipped", output={"matched": False})
            self._advance(run_id, actor=actor)
        elif kind == "notify":
            try:
                message = str(_resolve(next_stage.get("message_template", ""), self._template_context(run_id, context, next_stage.get("message_template", ""))))
            except Exception as exc:
                self._fail_stage(run_id, stage_id, exc)
                return
            self._event(run_id, "notification", stage_id=stage_id, detail={"message": message})
            project_id = str(row["project_id"] or "")
            from app.services.application_logging import log_event
            log_event(
                level="info", category="line", source="lynewright.production_line",
                message=message,
                details={"line_id": str(row["line_id"]), "run_id": run_id,
                         "stage_id": stage_id},
                project_id=project_id or None, tenant_id=self.tenant_id,
            )
            if project_id:
                try:
                    from app.services.notification_gateway import send_notification
                    asyncio.run(send_notification(tenant_id=self.tenant_id, project_id=project_id,
                        event_class="operator_update", title=str(next_stage.get("title") or line["name"]),
                        body=message, intent="IMMEDIATE", dedupe_key=f"line:{run_id}:{stage_id}", actor="system"))
                except Exception:
                    pass
            self._stage_update(run_id, stage_id, status="done", output={"message": message})
            self._advance(run_id, actor=actor)

    def _stage_update(self, run_id: str, stage_id: str, *, status: str, output: Any = None, error: str = "",
                      runner_key: str | None = None, runner_phase: str | None = None,
                      runner_payload: dict[str, Any] | None = None, increment: bool = False) -> None:
        now = time.time()
        with self.db._connection() as db, db:
            old = db.execute("SELECT started_at,attempts,progress_json FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?", (self.tenant_id, run_id, stage_id)).fetchone()
            started = old["started_at"] or now
            attempts = int(old["attempts"] or 0) + int(increment)
            ended = now if status in {"done", "done_with_errors", "failed", "skipped", "cancelled"} else None
            duration = max(0, now - float(started)) if ended is not None else None
            output_ref = str(output.get("output_ref") or output.get("ref") or "") if isinstance(output, dict) else ""
            payload_json = _encode(runner_payload, "Stage operation arguments") if runner_payload is not None else None
            progress = output.get("progress") if isinstance(output, dict) else None
            progress_json = _encode(progress, "Stage progress") if isinstance(progress, dict) else old["progress_json"]
            db.execute("UPDATE line_stage_runs SET status=?,attempts=?,started_at=?,ended_at=?,duration_s=?,output_json=?,progress_json=?,error=?,runner_key=COALESCE(?,runner_key),runner_phase=COALESCE(?,runner_phase),runner_payload_json=COALESCE(?,runner_payload_json),output_ref=COALESCE(NULLIF(?,''),output_ref) WHERE tenant_id=? AND run_id=? AND stage_id=?",
                       (status, attempts, started, ended, duration, _encode(output or {}, "Stage output"), progress_json, error[:1000], runner_key, runner_phase, payload_json, output_ref, self.tenant_id, run_id, stage_id))

    def _stage_runner(self, run_id: str, stage_id: str) -> dict[str, Any] | None:
        with self.db._connection() as db:
            row = db.execute(
                "SELECT runner_key,runner_phase,runner_payload_json,started_at FROM line_stage_runs"
                " WHERE tenant_id=? AND run_id=? AND stage_id=?",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()
        return dict(row) if row else None

    def _content_recovery_failure_message(self, run_id: str, stage: dict[str, Any], error: str) -> str:
        stage_id = str(stage.get("id") or "")
        recovery = stage.get("on_content_failure")
        if not isinstance(recovery, dict):
            return error
        context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
        counts = context.get("content_recovery_attempts")
        count = counts.get(stage_id, 0) if isinstance(counts, dict) else 0
        budget = recovery.get("max")
        if (isinstance(count, bool) or not isinstance(count, int) or isinstance(budget, bool)
                or not isinstance(budget, int) or count < budget):
            return error
        return f"Content recovery attempts used: {count}/{budget}. {error}"

    def _try_content_recovery(
        self, run_id: str, stage: dict[str, Any], error: str, result: Any = None,
        *, runner_key: str | None = None, guard_stage_status: str | None = None,
    ) -> bool:
        recovery = stage.get("on_content_failure")
        if not isinstance(recovery, dict):
            return False
        from app.services.run_failure_channel import is_technical_failure

        if is_technical_failure(error):
            return False
        stage_id = str(stage["id"])
        rerun_from = str(recovery["rerun_from"])
        budget = int(recovery["max"])
        failure = str(error or "Operation failed.")
        note = str(recovery["note"])
        line = self.db.get_line(self._run_row(run_id)["line_id"])
        stages = list(line["definition"]["stages"])
        order = [str(item["id"]) for item in stages]
        if rerun_from not in order or stage_id not in order or order.index(rerun_from) > order.index(stage_id):
            return False
        recovery_path = order[order.index(rerun_from):order.index(stage_id) + 1]
        stage_kinds = {str(item["id"]): str(item.get("kind") or "") for item in stages}
        if any(stage_kinds.get(sid, "").startswith("gate:") for sid in recovery_path):
            return False
        expected_status = str(self._run_row(run_id)["status"])
        if expected_status not in {"running", "waiting"}:
            return False
        rerun = [sid for sid in order[order.index(rerun_from):] if not stage_kinds.get(sid, "").startswith("gate:")]
        previous_context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
        counts = dict(previous_context.get("content_recovery_attempts") or {})
        count = counts.get(stage_id, 0)
        if isinstance(count, bool) or not isinstance(count, int) or count >= budget:
            return False
        count += 1
        counts[stage_id] = count
        context = dict(previous_context)
        context["content_recovery_attempts"] = counts
        run_vars = dict(context.get("vars") or {})
        existing_recovery = run_vars.get("recovery")
        recovery_vars = dict(existing_recovery) if isinstance(existing_recovery, dict) else {}
        label = "\n\nPrevious failure: "
        # A list stage keeps its joined item errors: one item's output would hide the others.
        room = max(1000, 2000 - len(label) - len(note))
        findings = self._job_findings(failure, room) if stage.get("kind") != "for_each" else ""
        failure_text = findings or failure[:1000]
        if findings and len(findings) + 2 + len(failure) <= room:
            failure_text = f"{findings}\n\n{failure}"
        recovery_vars[stage_id] = (note[: max(0, 2000 - len(label) - len(failure_text))] + label + failure_text)[:2000]
        run_vars["recovery"] = recovery_vars
        context["vars"] = run_vars
        context["stages"] = {
            key: value for key, value in dict(context.get("stages") or {}).items() if key not in rerun
        }
        previous = dict(context.get("review_previous") or {})
        for sid in rerun:
            previous.pop(sid, None)
        context["review_previous"] = previous
        reruns = dict(context.get("review_reruns") or {})
        for sid in rerun:
            reruns[sid] = int(reruns.get(sid, 0) or 0) + 1
        context["review_reruns"] = reruns
        for field in ("_poll_counts", "_poll_payloads"):
            values = dict(context.get(field) or {})
            for sid in rerun:
                values.pop(sid, None)
            context[field] = values
        _tries_from_now(context, rerun, new_inputs=True)
        generations = dict(context.get("_content_recovery_generations") or {})
        for sid in rerun:
            generations[sid] = int(generations.get(sid, 0) or 0) + 1
        context["_content_recovery_generations"] = generations
        detail = {
            "error": failure[:1000], "attempt": count, "of": budget, "rerun_from": rerun_from,
        }
        try:
            self._reset_rerun_stages(
                run_id, stage_ids=rerun, context=context, expected_status=expected_status,
                expected_stage=stage_id, conflict_message="The failed stage changed before content recovery started.",
                clear_runner_keys=True, guard_stage_id=stage_id,
                guard_stage_status=guard_stage_status, guard_runner_key=runner_key,
                new_current_stage=rerun_from,
                event={"type": "stage.content_recovery", "stage_id": stage_id, "detail": detail},
            )
        except PlatformConflictError:
            # Another callback already claimed this failure, or the run moved on.
            return True
        except PlatformValidationError:
            # The pinned definition changed or a gate would be reset; fail normally.
            return False
        self._advance(run_id)
        return True

    def _reset_rerun_stages(
        self, run_id: str, *, stage_ids: list[str], context: dict[str, Any],
        expected_status: str, expected_stage: str, conflict_message: str,
        clear_runner_keys: bool = False, guard_stage_id: str = "",
        guard_stage_status: str | None = None, guard_runner_key: str | None = None,
        event: dict[str, Any] | None = None, outputs: dict[str, Any] | None = None,
        new_current_stage: str | None = None,
    ) -> None:
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute(
                "SELECT line_id,line_version FROM line_runs WHERE tenant_id=? AND id=? AND status=? AND current_stage=?",
                (self.tenant_id, run_id, expected_status, expected_stage),
            ).fetchone()
            if run is None:
                db.rollback()
                raise PlatformConflictError(conflict_message)
            if clear_runner_keys:
                line = db.execute(
                    "SELECT definition_json,version FROM production_lines WHERE tenant_id=? AND id=?",
                    (self.tenant_id, str(run["line_id"])),
                ).fetchone()
                if line is None or int(line["version"]) != int(run["line_version"] or 0):
                    db.rollback()
                    raise PlatformValidationError("The workflow revision changed before content recovery started.")
                definition_stages = self.db._object(line["definition_json"], {}).get("stages", [])
                stage_kinds = {
                    str(item["id"]): str(item.get("kind") or "")
                    for item in definition_stages if isinstance(item, dict) and item.get("id")
                }
                if any(stage_kinds.get(sid, "").startswith("gate:") for sid in stage_ids):
                    db.rollback()
                    raise PlatformValidationError("content recovery cannot cross a review gate")
                if new_current_stage is not None:
                    definition_order = [str(item["id"]) for item in definition_stages if isinstance(item, dict) and item.get("id")]
                    if (new_current_stage not in definition_order or expected_stage not in definition_order
                            or definition_order.index(new_current_stage) > definition_order.index(expected_stage)):
                        db.rollback()
                        raise PlatformValidationError("The workflow revision changed before content recovery started.")
                    interval = definition_order[
                        definition_order.index(new_current_stage):definition_order.index(expected_stage) + 1
                    ]
                    if any(stage_kinds.get(sid, "").startswith("gate:") for sid in interval):
                        db.rollback()
                        raise PlatformValidationError("content recovery cannot cross a review gate")
            if guard_stage_id:
                current_stage = db.execute(
                    "SELECT status,runner_key FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                    (self.tenant_id, run_id, guard_stage_id),
                ).fetchone()
                if (current_stage is None or
                        (guard_stage_status is not None and str(current_stage["status"]) != guard_stage_status) or
                        (guard_runner_key is not None and str(current_stage["runner_key"] or "") != guard_runner_key)):
                    db.rollback()
                    raise PlatformConflictError(conflict_message)
            if new_current_stage is None:
                changed = db.execute(
                    "UPDATE line_runs SET status='running',vars_json=?,updated_at=? "
                    "WHERE tenant_id=? AND id=? AND status=? AND current_stage=?",
                    (_encode(context, "Run context"), time.time(), self.tenant_id, run_id, expected_status, expected_stage),
                ).rowcount
            else:
                changed = db.execute(
                    "UPDATE line_runs SET status='running',current_stage=?,vars_json=?,updated_at=? "
                    "WHERE tenant_id=? AND id=? AND status=? AND current_stage=?",
                    (new_current_stage, _encode(context, "Run context"), time.time(),
                     self.tenant_id, run_id, expected_status, expected_stage),
                ).rowcount
            if changed != 1:
                db.rollback()
                raise PlatformConflictError(conflict_message)
            for sid in stage_ids:
                db.execute("DELETE FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=?",
                           (self.tenant_id, run_id, sid))
                runner_reset = (
                    ",runner_key='',runner_phase='start',runner_payload_json='{}',started_at=NULL,progress_json='{}',output_ref=''"
                    if clear_runner_keys else ""
                )
                db.execute(
                    "UPDATE line_stage_runs SET status='queued',output_json='{}',error='',ended_at=NULL,duration_s=NULL"
                    + runner_reset + " WHERE tenant_id=? AND run_id=? AND stage_id=?",
                    (self.tenant_id, run_id, sid),
                )
            for sid, output in (outputs or {}).items():
                if sid in stage_ids:
                    continue
                db.execute(
                    "UPDATE line_stage_runs SET output_json=? WHERE tenant_id=? AND run_id=? AND stage_id=?",
                    (_encode(output, "Stage output"), self.tenant_id, run_id, sid),
                )
            if event:
                self.db._event(
                    db, run_id=run_id, line_id=str(run["line_id"]), event_type=str(event["type"]),
                    stage_id=str(event["stage_id"]), detail=event.get("detail") or {},
                )
            db.commit()

    def _fail_stage(self, run_id: str, stage_id: str, error: BaseException, *, retry: bool = False) -> None:
        """Fail the stage; with ``retry`` a passing technical fault first gets its automatic tries."""
        stage = self._stage(run_id, stage_id)
        message = str(error)[:1000] or type(error).__name__
        if retry and self._auto_retry(run_id, stage, message):
            return
        if isinstance(stage.get("on_content_failure"), dict):
            snapshot = self.retry_snapshot(run_id, stage_id)
            guard_status = snapshot["stage_status"] if snapshot["stage_status"] in {"queued", "running"} else None
            runner_key = snapshot["runner_key"] if guard_status == "running" and snapshot["runner_key"] else None
            if self._try_content_recovery(
                run_id, stage, message, runner_key=runner_key, guard_stage_status=guard_status,
            ):
                return
        message = self._content_recovery_failure_message(run_id, stage, message)
        self._stage_update(run_id, stage_id, status="failed", error=message)
        self._set_run(run_id, status="failed", current_stage=stage_id)
        self._event(run_id, "stage.failed", stage_id=stage_id, detail={"error": message})

    def _event(self, run_id: str, event_type: str, *, stage_id: str = "", detail: Any, actor_id: str = "") -> None:
        row = self._run_row(run_id)
        with self.db._connection() as db, db:
            self.db._event(db, run_id=run_id, line_id=str(row["line_id"]), event_type=event_type,
                           stage_id=stage_id, detail=detail, actor_id=actor_id)

    def _schedule_stage(self, run_id: str, stage: dict[str, Any], *, actor: Any = None, phase: str = "start", payload: dict[str, Any] | None = None, resume: bool = False, retry: bool = False, item_index: int | None = None, revision_pin: dict[str, Any] | None = None, delay_seconds: float = 0.0) -> dict[str, Any]:
        from app.services import line_runner
        row = self._run_row(run_id)
        if phase == "start" and not resume:
            self._require_current_decision(row, str(stage["id"]))
        context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        if item_index is not None:
            context = self._item_context(run_id, str(stage["id"]), int(item_index))
        kind = str(stage["kind"])
        if phase.startswith("poll"):
            op_spec = stage["status_operation"]
            contract, operation = str(op_spec["contract"]), str(op_spec["operation"])
            operation_id = str(op_spec.get("operation_id") or "")
            status_template = stage.get("status_args_template", {})
            args = payload if payload is not None else _resolve(status_template, self._template_context(run_id, context, status_template))
        else:
            contract, operation = str(stage["contract"]), str(stage["operation"])
            operation_id = str(stage.get("operation_id") or "")
            args_template = stage.get("args_template", {})
            args = payload if payload is not None else _resolve(args_template, self._template_context(run_id, context, args_template))
        if isinstance(args, dict) and isinstance(stage.get("args_defaults"), dict) and phase == "start":
            args = {**dict(stage["args_defaults"]), **args}
        if isinstance(args, str) and phase == "start":
            args = _resolve(args, context)
        if not isinstance(args, dict):
            raise PlatformValidationError("Resolved operation arguments must be an object.")
        if phase == "start" and publish_platforms.stage_services(stage):
            args = self._only_chosen_platforms(row, context, stage, args)
        operation_actor = self._operation_actor(
            contract, operation, run_id, project_id=str(row["project_id"] or ""),
            operation_id=operation_id,
        )
        if not operation_id:
            from app.services.integration_operations import build_tenant_operation_catalog
            from app.services.platform_capabilities import CapabilityActor

            authority = CapabilityActor(
                client_id="line-operation-resolver", name="Production line operation resolver",
                client_type="automation", permission_mode="full", granted_capabilities=frozenset(),
            )
            resolved = build_tenant_operation_catalog(self.tenant_id).resolve_operation(
                authority, project_id=str(row["project_id"] or ""), contract=contract, operation=operation,
            )
            operation_id = str(resolved["operation_id"])
        else:
            from app.services.integration_operations import build_tenant_operation_catalog
            from app.services.platform_capabilities import CapabilityActor

            authority = CapabilityActor(
                client_id="line-operation-resolver", name="Production line operation resolver",
                client_type="automation", permission_mode="full", granted_capabilities=frozenset(),
            )
            resolved = build_tenant_operation_catalog(self.tenant_id).resolve_operation(
                authority, project_id=str(row["project_id"] or ""), operation_id=operation_id,
                contract=contract, operation=operation,
            )
        descriptor = resolved["descriptor"]
        if phase == "start":
            connection = resolved["entry"].get("connection") or {}
            source_transport = str(resolved["entry"].get("transport") or "")
            internal = bool(
                str(connection.get("origin_kind") or "") == "internal_endpoint"
                or source_transport in {"service", "native_runtime"}
            )
            args_template = line_corrections.template_in_use(
                stage.get("args_template", {}), lambda part: _resolve(part, context))
            args = _wire_media_arguments(
                args, args_template, descriptor.get("input_schema"),
                tenant_id=self.tenant_id, project_id=str(row["project_id"] or ""),
                run_id=run_id, stage_id=str(stage["id"]), actor=operation_actor,
                internal=internal, timeout_seconds=float(stage.get("timeout_seconds", 30)),
            )
        rerun_count = int((context.get("review_reruns") or {}).get(str(stage["id"]), 0) or 0)
        if (phase == "start" and rerun_count and item_index is None and payload is None and not retry
                and stage.get("reuse_unchanged", True) is not False):
            reused = self._reuse_unchanged(run_id, stage, context)
            if reused is not None:
                return reused
        if phase == "start" and rerun_count and item_index is None:
            from app.services import review_edits

            args = review_edits.inject_feedback(
                args, review_edits.feedback_for(context, str(stage["id"])), descriptor.get("input_schema"),
            )
            if payload is None:
                # A review-driven re-run is new work with new inputs: never replay the cached answer,
                # and never reuse an executor reference the remote side already holds (HTTP 409).
                args = fresh_references(args, f"-rv{rerun_count}")
        elif (phase == "start" and rerun_count and item_index is not None
              and (context.get("_content_recovery_generations") or {}).get(str(stage["id"]))):
            args = fresh_references(args, f"-rv{rerun_count}")
        if retry and phase == "start" and self._operation_accepts_retry(contract, operation):
            # A stepped operation may keep its own run state; once failed it
            # stays failed unless told this is a retry (otherwise
            # Retry replays the operation\'s stored failure).
            args = {**args, "retry": True}
        item_scope = f":{item_index}" if item_index is not None else ""
        scope = f"line:{run_id}:{stage['id']}{item_scope}:{phase}"
        if rerun_count:
            scope += f":rv{rerun_count}"
        if revision_pin and revision_pin.get("repair_plan_id"):
            scope += ":source-repair:" + str(revision_pin["repair_plan_id"])
        run_key = line_runner.run_key_for(contract, operation, args, scope=scope)
        # The line owns operation grants; an external chooser only supplies a
        # decision and must not widen the automation actor's capabilities.
        if item_index is None:
            self._stage_update(run_id, str(stage["id"]), status="running", runner_key=run_key,
                               runner_phase=phase, runner_payload=args, increment=phase == "start")
        else:
            self._stage_item_update(run_id, str(stage["id"]), int(item_index), status="running",
                                    keep_output=True, runner_key=run_key, runner_phase=phase,
                                    runner_payload=args)
        self._set_run(run_id, status="running", current_stage=str(stage["id"]))
        queued = line_runner.schedule_step(contract, operation, args, run_key=run_key, project_id=str(row["project_id"] or ""),
            actor=operation_actor, tenant_id=self.tenant_id, store=self.store, resume=resume, retry=retry,
            **({"notify_failure": False}
               if item_index is not None and isinstance(stage.get("on_content_failure"), dict) else {}),
            **({"delay_seconds": float(delay_seconds)} if delay_seconds and float(delay_seconds) > 0 else {}),
            metadata={"line_run_id": run_id, "stage_id": str(stage["id"]), "phase": phase,
                      "operation_catalog_id": operation_id,
                      # Only a stage's own pace travels with the step; it is fixed for the run's line version.
                      **({"poll_pacing": _poll_overrides(stage)}
                         if phase.startswith("poll") and _poll_overrides(stage) else {}),
                      **({"source_revision_pin": dict(revision_pin)} if revision_pin else {}),
                      **({"workflow_revision_pin": {
                          "line_version": int(row["line_version"] or 0),
                          "owner_client_id": str((self.db._object(row["actor_json"], {}) or {}).get("client_id") or ""),
                      }} if revision_pin else {}),
                      **({"item_index": int(item_index)} if item_index is not None else {}),
                      **({"sent_once": True} if kind != "async_operation" and publish_platforms.publishes(stage) else {}),
                      "stage_timeout_seconds": float(stage.get("timeout_seconds", 30)),
                      "stop_after_one": kind == "operation" or (kind == "async_operation" and phase == "start")})
        try:
            self._event(run_id, "stage.queued", stage_id=str(stage["id"]), detail={"operation": f"{contract}.{operation}", "phase": phase})
        except sqlite3.OperationalError:
            pass  # the step is in the queue; a missing note is no reason to queue it a second time
        outcome = queued.get("retry_outcome") if isinstance(queued, dict) else None
        return {"run_key": run_key, "status": "queued", **({"retry_outcome": outcome} if outcome else {})}

    _REUSABLE_KINDS = frozenset({"operation", "stepped_operation", "async_operation"})

    def _auto_retry(self, run_id: str, stage: dict[str, Any], error: str, result: Any = None) -> bool:
        """Try a technical failure again by itself: ``auto_retry`` times, default 1, after growing pauses.

        Returns True when another try was queued; the run then never shows as failed
        and no failure message is sent. Content and validation errors are never retried.
        """
        from app.services.run_failure_channel import has_waited_in_line, is_technical_failure

        stage_id = str(stage.get("id") or "")  # empty when an edit of the line took the stage out
        budget = stage.get("auto_retry", 1)
        if (not stage_id or str(stage.get("kind")) not in self._REUSABLE_KINDS or not budget
                or not is_technical_failure(error)):
            return False
        if has_waited_in_line(error):
            return False
        context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
        used = dict(context.get("_auto_retries") or {})
        count = int(used.get(stage_id, 0) or 0)
        if count >= int(budget):
            return False
        order = self._auto_retry_order(run_id, stage, error)
        if not order:
            return False
        saved = self._stage_runner(run_id, stage_id) or {}
        # While the run is held only checking on an already submitted job goes on, so its result is
        # not lost; any other retry is new work and waits for the release.
        checks_again = (order == (False,) and str(saved.get("runner_phase") or "").startswith("poll")
                        and not run_failure_channel.job_has_ended(error))
        pause = _auto_retry_pause(count)
        if not checks_again:
            if publish_platforms.publishes(stage):
                pause = max(pause, publish_platforms.SETTLE_SECONDS + 30)
            began = max(float(saved.get("started_at") or 0),
                        float((context.get("_auto_retry_since") or {}).get(stage_id) or 0))
            if count and began and self._too_late_for_auto_retry(run_id, began, pause):
                return False
            if self._defer_auto_retry(run_id, stage_id, error, result):
                return True
        used[stage_id] = count + 1
        context["_auto_retries"] = used
        self._set_run(run_id, context=context)
        self._stage_update(run_id, stage_id, status="failed", error=error[:1000], output=result if result else None)
        self._event(run_id, "stage.auto_retry", stage_id=stage_id,
                    detail={"attempt": count + 1, "of": int(budget), "wait_seconds": pause,
                            "next_try_at": time.time() + pause, "error": error[:300]})
        for new_attempt in order:
            try:
                self.retry_stage(run_id, stage_id, new_attempt=new_attempt, actor_id="auto-retry", during_hold=True,
                                 delay_seconds=pause, **({} if new_attempt else {"keep_wait_clock": True}))
                return True
            except PlatformValidationError:
                continue  # no idempotency key to refresh: an ordinary retry instead
            except Exception:
                break
        return False

    def _too_late_for_auto_retry(self, run_id: str, began: float, pause: float) -> bool:
        """A step that needs long for every try stops trying in time for the lines that wait behind it.

        Time on hold does not count, and checking on a job that still works is not limited here.
        """
        from app.config import get_settings

        limit, now = get_settings().line_auto_retry_max_seconds, time.time()
        return bool(limit) and now - began - self.held_seconds(run_id, began, now) + pause > limit

    def _auto_retry_order(self, run_id: str, stage: dict[str, Any], error: str) -> tuple[bool, ...]:
        """Which kinds of retry to try, in order: a fresh attempt (True) or the same one again (False).

        The same attempt goes first whenever the earlier one may still be alive or
        may already have taken effect, so nothing is submitted or published twice:
        a job that was submitted and only failed while being checked on is checked
        on again (``retry_stage`` starts it afresh when the job itself is over), and
        an attempt whose outcome was never recorded (the process stopped under it)
        is repeated under its original idempotency key. Publishing is only ever
        repeated under its own key, and not at all when it cannot be asked what it
        already posted and the request may have arrived.
        """
        from app.services.run_failure_channel import is_unsettled_attempt, never_arrived

        stage_id = str(stage["id"])
        if publish_platforms.publishes(stage):
            return (False,) if str(stage.get("kind")) == "async_operation" or never_arrived(error) else ()
        if str(stage.get("kind")) == "async_operation":
            saved = self._stage_runner(run_id, stage_id) or {}
            context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
            if (str(saved.get("runner_phase") or "").startswith("poll")
                    and isinstance((context.get("_poll_payloads") or {}).get(stage_id), dict)):
                return (False,)
        if is_unsettled_attempt(error):
            return (False, True)
        return (True, False)

    def _poll_wait_exceeded(self, run_id: str, stage: dict[str, Any]) -> PlatformOperationError | None:
        """The error to fail with when an async stage has waited for its job past its limit.

        The clock starts when status checks begin (``_poll_started_at`` in the run
        context) and starts again on a manual Retry. A stage with no recorded start
        (a run from before this limit existed) is never overdue; its clock starts
        with its next check.
        """
        limit = _max_wait_seconds(stage)
        if limit <= 0:
            return None
        context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
        try:
            waited = time.time() - float((context.get("_poll_started_at") or {}).get(str(stage["id"])))
        except (TypeError, ValueError):
            return None
        return _wait_limit_error(waited, limit) if waited > limit else None

    def _stage_input_hash(self, run_id: str, stage_id: str, context: dict[str, Any]) -> str:
        """Hash of what a stage would be called with: operation, resolved arguments, reviewer notes."""
        import hashlib

        from app.services import review_edits

        try:
            stage = self._stage(run_id, stage_id)
            if str(stage.get("kind")) not in self._REUSABLE_KINDS:
                return ""
            template = stage.get("args_template", {})
            args = _resolve(template, self._template_context(run_id, context, template))
            if isinstance(args, dict) and isinstance(stage.get("args_defaults"), dict):
                args = {**dict(stage["args_defaults"]), **args}
            body = json.dumps({
                "contract": stage.get("contract"), "operation": stage.get("operation"),
                "operation_id": stage.get("operation_id") or "", "args": args,
                "feedback": review_edits.feedback_for(context, stage_id),
            }, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            return ""
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def _reuse_unchanged(self, run_id: str, stage: dict[str, Any], context: dict[str, Any]) -> dict[str, Any] | None:
        """During a review re-run, keep a stage's last output when its inputs did not change."""
        stage_id = str(stage["id"])
        previous = (context.get("review_previous") or {}).get(stage_id)
        if not isinstance(previous, dict) or not previous.get("hash"):
            return None
        digest = self._stage_input_hash(run_id, stage_id, context)
        if not digest or digest != previous["hash"]:
            return None
        output = previous.get("output")
        self._stage_update(run_id, stage_id, status="done", output=output)
        self._merge_stage_output(run_id, stage_id, output)
        self._event(run_id, "stage.reused", stage_id=stage_id,
                    detail={"reason": "inputs unchanged since the last successful run"})
        self._advance(run_id)
        return {"run_key": "", "status": "reused"}

    @staticmethod
    def _operation_accepts_retry(contract: str, operation: str) -> bool:
        try:
            from app.services.operator_dispatch import discover_contract_operations
            from app.services.integration_host import contributions
            declared = next((item for c, o, item in discover_contract_operations(contributions) if c == contract and o == operation), {})
        except Exception:
            return False
        properties = declared.get("properties") if isinstance(declared, dict) else None
        return isinstance(properties, dict) and "retry" in properties

    def _connected_operation(self, stage: dict[str, Any], project_id: str) -> dict[str, Any]:
        """What a connected tool declares about the operation this stage runs."""
        from app.services.integration_operations import build_tenant_operation_catalog
        from app.services.platform_capabilities import CapabilityActor

        authority = CapabilityActor(
            client_id="line-operation-resolver", name="Production line operation resolver",
            client_type="automation", permission_mode="full", granted_capabilities=frozenset(),
        )
        return build_tenant_operation_catalog(self.tenant_id).resolve_operation(
            authority, project_id=project_id, operation_id=str(stage.get("operation_id") or ""),
            contract=str(stage.get("contract") or ""), operation=str(stage.get("operation") or ""),
        )["descriptor"]

    def _operation_actor(
        self, contract: str, operation: str, run_id: str, *,
        project_id: str = "", operation_id: str = "",
    ) -> Any:
        from app.services.integration_operations import build_tenant_operation_catalog
        from app.services.platform_capabilities import CapabilityActor

        catalogue = build_tenant_operation_catalog(self.tenant_id)
        authority = CapabilityActor(
            client_id="line-operation-resolver", name="Production line operation resolver",
            client_type="automation", permission_mode="full", granted_capabilities=frozenset(),
        )
        resolved = catalogue.resolve_operation(
            authority, project_id=project_id, operation_id=operation_id,
            contract=contract, operation=operation,
        )
        descriptor = resolved["descriptor"]
        grants = {str(descriptor.get("capability") or "operation:invoke")}
        try:
            integration = catalogue.management.integrations.get(str(descriptor.get("integration_id") or ""))
            grants.update(str(value) for value in integration.get("requested_capabilities") or [])
        except Exception:
            pass
        return CapabilityActor(
            client_id=f"line:{run_id}", name="Production line", client_type="automation",
            permission_mode="restricted", granted_capabilities=frozenset(grants),
        )

    def _retry_stage_pinned(
        self, run_id: str, stage_id: str, *, actor: Any, actor_id: str,
        expected_attempts: int, expected_line_version: int, operation_id: str,
        connection_revision: int, runtime_id: str, integration_id: str, connection_id: str,
        operation_revision: str, expected_runner_key: str, repair_plan_id: str,
        expected_project_id: str, expected_owner_client_id: str,
    ) -> dict[str, Any]:
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT * FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
            if run is None or str(run["status"]) != "failed":
                db.rollback()
                raise PlatformConflictError("Only the failed workflow run pinned to this repair can resume.")
            if run["held_at"] is not None:
                db.rollback()
                raise PlatformConflictError(
                    f"This run is held: {run['hold_reason']}. Release it with runs.release (run_id {run_id}) first.")
            actor_data = self.db._object(run["actor_json"], {})
            owner = actor_data.get("client_id") if isinstance(actor_data, dict) else ""
            line = db.execute("SELECT * FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, run["line_id"])).fetchone()
            if (line is None or not bool(line["enabled"]) or str(run["project_id"]) != expected_project_id
                    or str(owner or "") != expected_owner_client_id
                    or int(run["line_version"] or 0) != int(expected_line_version)
                    or int(line["version"]) != int(expected_line_version)):
                db.rollback()
                raise PlatformConflictError("Workflow revision or project changed after resume was prepared.")
            definition = self.db._object(line["definition_json"], {})
            stage = next((item for item in definition.get("stages", []) if item.get("id") == stage_id), None)
            current = db.execute(
                "SELECT status,attempts,runner_key,runner_phase FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()
            if (stage is None or stage.get("kind") != "operation" or str(stage.get("operation_id") or "") != operation_id
                    or current is None or current["status"] != "failed" or int(current["attempts"]) != int(expected_attempts)
                    or str(current["runner_phase"] or "start") != "start" or not current["runner_key"]
                    or str(current["runner_key"]) != expected_runner_key):
                db.rollback()
                raise PlatformConflictError("Failed workflow stage changed or is not a single operation at its original start phase.")
            changed = db.execute(
                "UPDATE line_stage_runs SET status='queued',error='',ended_at=NULL WHERE tenant_id=? AND run_id=? AND stage_id=? AND status='failed' AND attempts=?",
                (self.tenant_id, run_id, stage_id, int(expected_attempts)),
            ).rowcount
            if changed != 1:
                db.rollback()
                raise PlatformConflictError("Another repair already claimed this workflow stage.")
            db.execute("UPDATE line_runs SET status='running',current_stage=?,updated_at=? WHERE tenant_id=? AND id=? AND status='failed'",
                       (stage_id, time.time(), self.tenant_id, run_id))
            self.db._event(db, run_id=run_id, line_id=str(run["line_id"]), event_type="stage.retry_requested",
                           stage_id=stage_id, actor_id=actor_id, detail={"new_attempt": False, "m3_promotion": True})
            db.commit()
        revision_pin = {"runtime_id": runtime_id, "connection_revision": int(connection_revision),
                        "integration_id": integration_id, "connection_id": connection_id,
                        "operation_revision": operation_revision, "repair_plan_id": repair_plan_id}
        try:
            self._schedule_stage(run_id, stage, actor=actor, retry=True, revision_pin=revision_pin)
        except Exception as exc:
            # A queue error can occur after a durable worker claim. Keep the stage claimed;
            # reconciliation must inspect it before anyone can dispatch another attempt.
            self._event(run_id, "stage.retry_dispatch_uncertain", stage_id=stage_id,
                        detail={"error_code": type(exc).__name__}, actor_id=actor_id)
        return self.get_run(run_id)

    def retry_stage(
        self, run_id: str, stage_id: str, *, actor: Any = None, actor_id: str = "",
        new_attempt: bool = False, expected_attempts: int | None = None,
        expected_line_version: int | None = None, operation_id: str = "",
        connection_revision: int | None = None, runtime_id: str = "",
        integration_id: str = "", connection_id: str = "", operation_revision: str = "", expected_runner_key: str = "",
        repair_plan_id: str = "", expected_project_id: str = "", expected_owner_client_id: str = "",
        keep_wait_clock: bool = False, during_hold: bool = False, delay_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """Run a failed stage again, after ``delay_seconds``. Refused while the run is held, except for the
        engine's own ``during_hold`` retries, which only finish a stage that was already in flight.

        A job that is over is not asked again, it is started again: as a fresh attempt where the stage has an
        idempotency key, and under its own key when it publishes, so it goes on with what it already posted.
        Any other retry goes on with the last attempt, under the key that one had.
        """
        if not isinstance(new_attempt,bool):
            raise PlatformValidationError("new_attempt must be a boolean.")
        pinned = (expected_attempts, expected_line_version, connection_revision)
        if any(value is not None for value in pinned) or any((runtime_id, operation_id, integration_id,
                connection_id, operation_revision, expected_runner_key, repair_plan_id)):
            if (new_attempt or any(value is None for value in pinned) or not operation_id or not integration_id or not connection_id or not operation_revision
                    or not expected_runner_key or not re.fullmatch(r"ocp_[a-f0-9]{24}", repair_plan_id)
                    or not expected_project_id or not expected_owner_client_id
                    or int(expected_attempts) < 0 or int(expected_line_version) < 1 or int(connection_revision) < 1):
                raise PlatformValidationError("Pinned source resumes require the exact failed attempt, workflow and connection revisions.")
            return self._retry_stage_pinned(
                run_id, stage_id, actor=actor, actor_id=actor_id,
                expected_attempts=int(expected_attempts), expected_line_version=int(expected_line_version),
                operation_id=operation_id, connection_revision=int(connection_revision), runtime_id=str(runtime_id),
                integration_id=str(integration_id), connection_id=str(connection_id), operation_revision=operation_revision,
                expected_runner_key=str(expected_runner_key), repair_plan_id=repair_plan_id,
                expected_project_id=expected_project_id, expected_owner_client_id=expected_owner_client_id,
            )
        run = self.get_run(run_id)
        if not during_hold:
            self._refuse_while_held(run, "retry the stage")
            _tries_from_now(run["context"], [stage_id])
        self._require_current_decision(run, stage_id)
        item = next((entry for entry in run["stages"] if entry["stage_id"] == stage_id), None)
        stage = self._stage(run_id, stage_id)
        payload = None
        job_over = (stage.get("kind") == "async_operation" and item is not None and item["status"] == "failed"
                    and run_failure_channel.job_has_ended(item.get("error")))
        if new_attempt or (job_over and not publish_platforms.publishes(stage)):
            if stage.get("kind") not in {"operation","async_operation","stepped_operation"}:
                raise PlatformConflictError("A new attempt requires an operation, async_operation or stepped_operation stage.")
            if item is None or item["status"]!="failed":
                raise PlatformConflictError(
                    f"A new attempt requires a failed stage; {stage_id} is {item['status'] if item else 'not started'}."
                )
            template=stage.get("args_template",{})
            payload=_resolve(template,self._template_context(run_id,run["context"],template))
            if not isinstance(payload,dict):
                raise PlatformValidationError("New-attempt arguments must resolve to an object.")
            payload={**stage.get("args_defaults",{}),**payload}
            if "idempotency_key" in payload:
                new_attempt = True
                attempt_tag = uuid.uuid4().hex
                payload = _as_attempt(payload, attempt_tag)
                run["context"].setdefault("_attempt_tags", {})[stage_id] = attempt_tag
            elif new_attempt:
                raise PlatformValidationError("This stage does not declare a retryable idempotency key.")
            else:
                payload = None
        if stage.get("kind") == "for_each" and item is not None and item["status"] in {"failed", "done_with_errors"}:
            if item["status"] == "done_with_errors" and run["status"] != "done_with_errors":
                raise PlatformConflictError("A partially completed run must finish before the whole stage is retried.")
            self._ask_later_decisions_again(run, stage_id, actor_id=actor_id)
            with self.db._connection() as db, db:
                db.execute("DELETE FROM line_stage_items WHERE tenant_id=? AND run_id=? AND stage_id=?", (self.tenant_id, run_id, stage_id))
            self._stage_update(run_id, stage_id, status="queued", output={}, error="")
            self._set_run(run_id, status="running", current_stage=stage_id)
            self._event(run_id, "stage.retry_requested", stage_id=stage_id, detail={}, actor_id=actor_id)
            self._start_for_each(run_id, stage, actor=actor)
            return self.get_run(run_id)
        if item is None or item["status"] != "failed":
            raise PlatformConflictError("Only a failed stage can be retried.")
        if stage.get("kind") not in self._REUSABLE_KINDS:
            # A decision, notice or data stage has no queued operation to resume: enter it again.
            if not stage.get("kind"):
                raise PlatformConflictError("This stage is no longer part of the line; it cannot be retried.")
            if str(stage.get("kind")).startswith("gate:"):
                self._close_gate_prompt(run_id, stage)
            self._stage_update(run_id, stage_id, status="queued", error="")
            self._set_run(run_id, status="running", current_stage=stage_id)
            self._event(run_id, "stage.retry_requested", stage_id=stage_id,
                        detail={"new_attempt": False, "phase": "enter"}, actor_id=actor_id)
            self._advance(run_id, actor=actor)
            return self.get_run(run_id)
        phase, resume_payload = "start", payload
        last_tag = "" if new_attempt else (run["context"].get("_attempt_tags") or {}).get(stage_id)
        if last_tag:
            template = stage.get("args_template", {})
            resume_payload = _as_attempt(
                {**stage.get("args_defaults", {}), **_resolve(template, self._template_context(run_id, run["context"], template))},
                str(last_tag))
        if not new_attempt and not job_over and stage.get("kind") == "async_operation":
            saved = self._stage_runner(run_id, stage_id) or {}
            poll_payload = (run["context"].get("_poll_payloads") or {}).get(stage_id)
            if str(saved.get("runner_phase") or "").startswith("poll") and isinstance(poll_payload, dict):
                # The job was submitted; only checking on it failed. Resume polling that job
                # instead of submitting again.
                count = int((run["context"].get("_poll_counts") or {}).get(stage_id, 0)) + 1
                context = run["context"]
                context.setdefault("_poll_counts", {})[stage_id] = count
                if not keep_wait_clock:
                    # A person asked to keep waiting: the wait limit counts from now.
                    context.setdefault("_poll_started_at", {})[stage_id] = time.time()
                phase, resume_payload = f"poll-{count}", poll_payload
        self._stage_update(run_id, stage_id, status="queued", error="")
        self._set_run(run_id, status="running", current_stage=stage_id, context=run["context"])
        self._event(run_id, "stage.retry_requested", stage_id=stage_id,
                    detail={"new_attempt": new_attempt, "phase": phase}, actor_id=actor_id)
        scheduled = self._schedule_stage(run_id, stage, actor=actor, retry=True, payload=resume_payload, phase=phase,
                                         **({"delay_seconds": delay_seconds} if delay_seconds else {}))
        outcome = str((scheduled or {}).get("retry_outcome") or "") if isinstance(scheduled, (dict, type(None))) else ""
        if outcome.startswith("already_"):
            self._event(run_id, "stage.retry_noop", stage_id=stage_id,
                        detail={"reason": f"The queued step is {outcome[8:]}; it was left to finish.",
                                "run_key": scheduled.get("run_key")}, actor_id=actor_id)
        return self.get_run(run_id)

    def continue_run(
        self, run_id: str, *, value: dict[str, Any] | None = None, actor: Any = None,
        actor_id: str = "", decision_source: str = "dashboard",
    ) -> dict[str, Any]:
        if value is not None and not isinstance(value, dict):
            raise PlatformValidationError("Continuation value must be an object.")
        run = self.get_run(run_id)
        if run["status"] != "waiting" or not run["current_stage"]:
            raise PlatformConflictError("Run is not waiting for input or was already chosen.")
        stage_id = run["current_stage"]
        stage = self._stage(run_id, stage_id)
        entry = next(item for item in run["stages"] if item["stage_id"] == stage_id)
        if stage["kind"] == "gate:review":
            line = self.db.get_line(str(run["line_id"]))
            policy = str(line["definition"].get("review_by", "dashboard"))
            allowed_sources = {
                "dashboard": {"dashboard"},
                "dashboard_or_assistant": {"dashboard", "assistant"},
                "telegram": {"telegram"},
            }.get(policy, {"dashboard"})
            if decision_source not in allowed_sources:
                raise PlatformConflictError(
                    "This review gate can only be decided through its configured review channel."
                )
        if stage["kind"] == "for_each":
            waiting = self._stage_item_rows(run_id, stage_id, statuses=("waiting",))
            if not waiting:
                raise PlatformConflictError("No stage item is waiting for input.")
            item = waiting[0]
            item_index = int(item["item_index"])
            self._stage_item_update(run_id, stage_id, item_index, status="running", keep_output=True)
            self._set_run(run_id, status="running", current_stage=stage_id)
            operation_stage = self._for_each_operation_stage(stage)
            self._schedule_stage(
                run_id, operation_stage, actor=actor, phase=str(item["runner_phase"] or "start"),
                payload=item["runner_payload"], resume=True, item_index=item_index,
            )
        elif stage["kind"] in {"gate:choice", "gate:review"}:
            if stage["kind"] == "gate:review" and stage.get("on_reject") == "redo":
                redone = self._review_redo(run, stage, entry, dict(value or {}), actor=actor, actor_id=actor_id)
                if redone is not None:
                    return redone
            output = dict(value or {})
            if stage["kind"] == "gate:review" and stage.get("item_review"):
                source_items = entry.get("output", {}).get("items", [])
                source_by_id = {
                    str(item.get("id") or index): item
                    for index, item in enumerate(source_items) if isinstance(item, dict)
                } if isinstance(source_items, list) else {}
                decisions = output.get("items") if isinstance(output.get("items"), list) else []
                approved, rejected = [], []
                for index, decision in enumerate(decisions):
                    if not isinstance(decision, dict):
                        continue
                    item_id = str(decision.get("id") or index)
                    item = dict(source_by_id.get(item_id) or {"id": item_id})
                    item["decision"] = str(decision.get("decision") or "approved")
                    if decision.get("reason"):
                        item["reason"] = str(decision["reason"])
                    (rejected if item["decision"].lower() in {"refused", "rejected"} else approved).append(item)
                output["approved"], output["rejected"] = approved, rejected
            selected = output.get("choice")
            if isinstance(selected, dict):
                output = {**selected, **output}
            with self.db._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                changed_run = db.execute(
                    "UPDATE line_runs SET status='running',updated_at=? WHERE tenant_id=? AND id=? AND status='waiting' AND current_stage=?",
                    (time.time(), self.tenant_id, run_id, stage_id),
                ).rowcount
                changed_stage = db.execute(
                    "UPDATE line_stage_runs SET status='done',ended_at=?,output_json=? WHERE tenant_id=? AND run_id=? AND stage_id=? AND status='waiting'",
                    (time.time(), _encode(output, "Stage output"), self.tenant_id, run_id, stage_id),
                ).rowcount if changed_run else 0
                if not changed_run or not changed_stage:
                    db.rollback()
                    raise PlatformConflictError("Run is not waiting for input or was already chosen.")
                db.commit()
            self._merge_stage_output(run_id, stage_id, output)
            self._event(run_id, "stage.continued", stage_id=stage_id, detail=output, actor_id=actor_id)
            if self._end_if_decided(run_id, stage, output, actor_id=actor_id):
                return self.get_run(run_id)
            self._advance(run_id, actor=actor)
        elif (saved := self._stage_runner(run_id, stage_id)) and saved.get("runner_key"):
            self._event(run_id, "stage.continued", stage_id=stage_id, detail={}, actor_id=actor_id)
            phase = str(saved.get("runner_phase") or "start")
            payload = self.db._object(saved.get("runner_payload_json"), {})
            self._schedule_stage(run_id, stage, actor=actor, phase=phase, payload=payload, resume=True)
        else:
            raise PlatformConflictError("Waiting stage cannot be continued.")
        return self.get_run(run_id)

    def _end_if_decided(self, run_id: str, stage: dict[str, Any], output: dict[str, Any], *, actor_id: str = "") -> bool:
        """End the run when its finished stage decided so: a stop condition, or a review that was refused."""
        stage_id, kind = str(stage.get("id") or ""), str(stage.get("kind") or "")
        if kind == "condition" and output.get("stopped") is True:
            self._set_run(run_id, status="done")
            self._event(run_id, "run.stopped", stage_id=stage_id, detail={})
            return True
        items = output.get("items")
        refused = isinstance(items, list) and any(
            isinstance(item, dict) and str(item.get("decision") or "").strip().lower() in {"refused", "rejected"}
            for item in items)
        if kind == "gate:review" and (output.get("approved") is False or (not stage.get("item_review") and refused)):
            self._set_run(run_id, status="rejected", current_stage=stage_id)
            self._event(run_id, "run.rejected", stage_id=stage_id,
                        detail={"reason": "review gate refused"}, actor_id=actor_id)
            return True
        return False

    def go_on(self, run_id: str, *, actor: Any = None) -> None:
        """Take up a run that stands between two stages, or that was created and never began.

        The process stopped there, or the database was busy. The finished stage's result is handed on if that
        was still missing, and what it decided still counts: a stop or a refusal never starts the next stage.
        """
        run = self.get_run(run_id)
        stage_id = run["current_stage"]
        ended = next((item for item in run["stages"] if item["stage_id"] == stage_id), None)
        if ended is not None and ended["status"] in {"done", "done_with_errors"}:
            stage = self._stage(run_id, stage_id)
            if (stage.get("kind") not in {"condition", "notify"}
                    and ((run["context"].get("stages") or {}).get(stage_id) or {}).get("output") != ended["output"]):
                self._merge_stage_output(run_id, stage_id, ended["output"])
            if self._end_if_decided(run_id, stage, ended["output"]):
                return
        self._advance(run_id, actor=actor)

    def _review_redo(self, run: dict[str, Any], gate: dict[str, Any], entry: dict[str, Any],
                     value: dict[str, Any], *, actor: Any, actor_id: str) -> dict[str, Any] | None:
        """``on_reject: redo``: re-run the producers of refused items instead of ending the run.

        Returns None (the caller ends or continues the run as before) when nothing was
        refused, a refusal carries no reason, the round cap is reached, or no producer is known.
        """
        import copy

        from app.services import review_edits

        gate_id = str(gate["id"])
        items = (entry.get("output") or {}).get("items") or []
        items = items if isinstance(items, list) else []
        ids = [str(item.get("id") or index) if isinstance(item, dict) else str(index) for index, item in enumerate(items)]
        refusals: list[tuple[int | None, str]] = []
        decisions = value.get("items") if isinstance(value.get("items"), list) else []
        for index, decision in enumerate(decisions):
            if not isinstance(decision, dict):
                continue
            if str(decision.get("decision") or "").strip().lower() not in {"refused", "rejected"}:
                continue
            item_id = str(decision.get("id") or index)
            refusals.append((ids.index(item_id) if item_id in ids else None, str(decision.get("reason") or "").strip()))
        if not refusals and value.get("approved") is False:
            refusals.append((None, str(value.get("reason") or value.get("feedback") or "").strip()))
        if not refusals or any(not reason for _, reason in refusals):
            return None
        context = copy.deepcopy(run.get("context") or {"vars": {}, "stages": {}})
        rounds = dict(context.get("review_redo_rounds") or {})
        done = int(rounds.get(gate_id, 0) or 0)
        limit = int(gate.get("max_redo_rounds", 3))
        if done >= limit:
            self._event(run["id"], "review.redo_exhausted", stage_id=gate_id,
                        detail={"rounds": done, "max_redo_rounds": limit}, actor_id=actor_id)
            return None
        line = self.db.get_line(str(run["line_id"]))
        stages = list(line["definition"]["stages"])
        order = [str(stage["id"]) for stage in stages]
        kinds = {str(stage["id"]): str(stage.get("kind", "")) for stage in stages}
        specs = review_edits.item_specs(gate, items)
        targets: dict[str, list[str]] = {}
        for index, reason in refusals:
            raw = items[index] if index is not None and index < len(items) else {}
            target = (raw.get("redo_stage") if isinstance(raw, dict) else None) or gate.get("redo_stage")
            if not target and index is not None and index < len(specs):
                target = specs[index]["source_stage"]
            if not target and specs:
                target = specs[0]["source_stage"]
            target = str(target or "")
            if target not in order or order.index(target) >= order.index(gate_id) or kinds[target].startswith("gate:"):
                return None
            targets.setdefault(target, []).append(reason)
        rerun_set: set[str] = set(targets)
        for target in targets:
            rerun_set.update(review_edits.dependents(stages, target, until=gate_id))
        rerun = sorted(rerun_set, key=order.index)
        bucket = context.setdefault("review_feedback", {})
        for target, reasons in targets.items():
            bucket[target] = (list(bucket.get(target) or []) + reasons)[-5:]
        latest = "; ".join(reason for reasons in targets.values() for reason in reasons)
        context.setdefault("vars", {})["review_feedback"] = latest
        rounds[gate_id] = done + 1
        context["review_redo_rounds"] = rounds
        summary = f"Round {done + 1} of {limit}: redoing {', '.join(targets)} because: {latest}"
        versions = context.setdefault("review_versions", {})
        for target in targets:
            versions[target] = int(versions.get(target, 1)) + 1
        context.setdefault("review_last_change", {})[gate_id] = {
            "kind": "redo", "target": ", ".join(targets), "version": rounds[gate_id], "summary": summary[:1500],
        }
        return self.rerun_from_review(
            run["id"], gate_id, rerun=rerun, context=context, actor=actor, actor_id=actor_id,
            detail={"kind": "redo", "round": done + 1, "max_redo_rounds": limit, "targets": list(targets),
                    "message": summary[:900]},
        )

    def rerun_from_review(
        self, run_id: str, gate_id: str, *, rerun: list[str], context: dict[str, Any], actor: Any = None,
        actor_id: str = "", detail: dict[str, Any] | None = None, choice_session_id: str = "",
        outputs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Leave a waiting review gate to re-run ``rerun`` (and the gate) with an updated context.

        ``outputs`` are new versions of finished stages (an edit or choice); their
        stage rows are rewritten too, so the run view shows the edited version.
        Single winner against Approve/Reject: the run must still be waiting at
        ``gate_id``; the transition is one transaction.
        """
        stage_ids = [sid for sid in rerun if sid != gate_id] + [gate_id]
        previous_context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
        previous = dict(context.get("review_previous") or {})
        for sid in rerun:
            if sid == gate_id:
                continue
            old_output = (dict(previous_context.get("stages") or {}).get(sid) or {}).get("output")
            digest = self._stage_input_hash(run_id, sid, previous_context)
            if old_output is not None and digest:
                previous[sid] = {"hash": digest, "output": old_output}
            else:
                previous.pop(sid, None)
        context = {**context, "review_previous": previous}
        reruns = dict(context.get("review_reruns") or {})
        for sid in rerun:
            reruns[sid] = int(reruns.get(sid, 0) or 0) + 1
        context = {**context, "review_reruns": reruns}
        context["stages"] = {key: value for key, value in dict(context.get("stages") or {}).items()
                             if key not in stage_ids}
        _tries_from_now(context, stage_ids, new_inputs=True)
        self._reset_rerun_stages(
            run_id, stage_ids=stage_ids, context=context, expected_status="waiting", expected_stage=gate_id,
            conflict_message="This review is no longer waiting; nothing was changed.", outputs=outputs,
        )
        if choice_session_id:
            try:
                from app.services import choice_channel

                choice_channel.supersede(choice_session_id)
            except Exception:
                pass
        self._event(run_id, "review.changed", stage_id=gate_id,
                    detail={**(detail or {}), "rerun": list(rerun)}, actor_id=actor_id)
        self._advance(run_id, actor=actor)
        return self.get_run(run_id)

    def _send_choice(self, run_id: str, stage_id: str, items: list[Any]) -> None:
        row = self._run_row(run_id)
        if not items:
            self._event(run_id, "choice.telegram_skipped", stage_id=stage_id,
                        detail={"reason": "no_options", "count": 0})
            return
        stage = self._stage(run_id, stage_id)
        options_limit = int(stage.get("options_limit", 8))
        from app.services import choice_channel

        line = self.db.get_line(str(row["line_id"]))
        options = []
        for index, raw in enumerate(items[:options_limit]):
            item = raw if isinstance(raw, dict) else {"value": raw}
            label = item.get("label") or item.get("title") or item.get("name") or f"Option {index + 1}"
            options.append({"key": item, "label": str(label)})
        actions = self._choice_actions(run_id, stage)
        from app.services import clear_messages

        about = clear_messages.run_subject(line["definition"], self.db._object(row["vars_json"], {}))
        text = "\n".join([f"👉 Choose one: {clear_messages.stage_name(stage)}", f"Line: {line['name']}",
                          *self._correction_lines(run_id)])
        text += "\n\nWhat it is for: the run is waiting, and it goes on with the option you tap."
        last_change = (self.db._object(row["vars_json"], {}).get("review_last_change") or {}).get(stage_id)
        if isinstance(last_change, dict) and last_change.get("summary"):
            text += f"\n\nAsked again, because this changed:\n{str(last_change['summary'])[:900]}"
        text += self._answer_time_text(stage)
        if actions:
            # Numbered, so a "Drop 2" button names its option without repeating a long label.
            text += "\n\n" + "\n".join(f"{index}. {option['label']}" for index, option in enumerate(options, start=1))
            if actions.get("dropped"):
                text += f"\n\nDropped so far: {actions['dropped']}."
        submit = {"contract": "lynewright.production.lines", "operation": "continue",
                  "payload": {"line_run_id": run_id}, **({"_about": about} if about else {})}
        if actions:
            submit["choice_actions"] = {key: value for key, value in actions.items() if key != "dropped"}
        result = choice_channel.request_choice(
            tenant_id=self.tenant_id, project_id=str(row["project_id"]),
            set_key=self._gate_set_key(run_id, stage), title=line["name"],
            text=text, options=options, submit=submit, allow_none=False,
        )
        self._event(run_id, "choice.telegram_requested", stage_id=stage_id,
                    detail={"session_id": result.get("session_id"), "status": result.get("status")})

    @staticmethod
    def _answer_time_text(stage: dict[str, Any]) -> str:
        from app.config import get_settings

        expires = _stage_seconds(stage, "expires_after_seconds", get_settings().line_gate_expires_after_seconds)
        return f"\nTime to answer: {_duration_text(expires)}. After that the run stops." if expires > 0 else ""

    # ---- choice actions: drop an option for good, or ask for new options

    def _choice_actions(self, run_id: str, stage: dict[str, Any]) -> dict[str, Any]:
        """Buttons a choice offers beside its options (empty when it offers none)."""
        actions: dict[str, Any] = {}
        context = self.db._object(self._run_row(run_id)["vars_json"], {"vars": {}, "stages": {}})
        gate_id = str(stage["id"])
        drop = stage.get("drop")
        if drop:
            actions["drop"] = str((drop if isinstance(drop, dict) else {}).get("label") or "Drop")
            dropped = ((context.get("vars") or {}).get("choice_dropped") or {}).get(gate_id) or []
            labels = [str(item.get("label") or "") if isinstance(item, dict) else str(item) for item in dropped]
            if labels:
                actions["dropped"] = "; ".join(label for label in labels if label)[:600]
        regenerate = stage.get("regenerate")
        if isinstance(regenerate, dict):
            done = int((context.get("choice_regenerate_rounds") or {}).get(gate_id, 0) or 0)
            limit = int(regenerate.get("max", 3))
            if done < limit:
                actions["regenerate"] = f"{regenerate.get('label') or 'New options'} ({done + 1}/{limit})"
        return actions

    @staticmethod
    def _option_record(item: Any, keep_fields: list[str]) -> dict[str, Any]:
        item = item if isinstance(item, dict) else {"value": item}
        record = {field: item[field] for field in keep_fields if field in item}
        if not record:
            record = {"label": str(item.get("label") or item.get("title") or item.get("name") or item.get("value") or "")}
        return record

    def _waiting_choice(self, run_id: str) -> tuple[dict[str, Any], dict[str, Any], list[Any]]:
        run = self.get_run(run_id)
        stage_id = str(run.get("current_stage") or "")
        if run["status"] != "waiting" or not stage_id:
            raise PlatformConflictError("This choice is no longer waiting; nothing was changed.")
        stage = self._stage(run_id, stage_id)
        if str(stage.get("kind")) != "gate:choice":
            raise PlatformConflictError("This run is not waiting at a choice.")
        entry = next(item for item in run["stages"] if item["stage_id"] == stage_id)
        items = (entry.get("output") or {}).get("items")
        return run, stage, list(items) if isinstance(items, list) else []

    def choice_drop(self, run_id: str, index: int, *, actor: Any = None, actor_id: str = "",
                    choice_session_id: str = "") -> dict[str, Any]:
        """Remove one option of a waiting choice for good.

        The option leaves this choice at once and is recorded in ``run.vars.choice_dropped.<gate id>``
        (its ``keep_fields``), where a rule's ``{{history_all.vars.choice_dropped.<gate id>}}`` finds it
        in later runs. The remaining options are sent again; when none remain and the gate can
        ``regenerate``, new options are asked for.
        """
        run, stage, items = self._waiting_choice(run_id)
        gate_id = str(stage["id"])
        drop = stage.get("drop")
        if not drop:
            raise PlatformConflictError("This choice does not allow dropping options.")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(items):
            raise PlatformValidationError("Unknown option.")
        keep = list((drop if isinstance(drop, dict) else {}).get("keep_fields") or ["label"])
        record = self._option_record(items[index], keep)
        remaining = items[:index] + items[index + 1:]
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT vars_json FROM line_runs WHERE tenant_id=? AND id=? AND status='waiting' AND current_stage=?",
                (self.tenant_id, run_id, gate_id),
            ).fetchone()
            stored = db.execute(
                "SELECT output_json FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=? AND status='waiting'",
                (self.tenant_id, run_id, gate_id),
            ).fetchone()
            current = self.db._object(stored["output_json"], {}) if stored is not None else {}
            if row is None or stored is None or current.get("items") != items:
                db.rollback()
                raise PlatformConflictError("This choice changed before the drop; nothing was changed.")
            context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
            run_vars = dict(context.get("vars") or {})
            dropped = dict(run_vars.get("choice_dropped") or {})
            dropped[gate_id] = [*list(dropped.get(gate_id) or []), record][-50:]
            run_vars["choice_dropped"] = dropped
            context["vars"] = run_vars
            output = {**current, "items": remaining, "dropped": dropped[gate_id]}
            db.execute("UPDATE line_runs SET vars_json=?,updated_at=? WHERE tenant_id=? AND id=?",
                       (_encode(context, "Run context"), time.time(), self.tenant_id, run_id))
            db.execute("UPDATE line_stage_runs SET output_json=? WHERE tenant_id=? AND run_id=? AND stage_id=?",
                       (_encode(output, "Stage output"), self.tenant_id, run_id, gate_id))
            db.commit()
        self._event(run_id, "choice.dropped", stage_id=gate_id,
                    detail={"option": record, "remaining": len(remaining)}, actor_id=actor_id)
        self._close_choice_session(run_id, stage, choice_session_id)
        if not remaining and isinstance(stage.get("regenerate"), dict) and "regenerate" in self._choice_actions(run_id, stage):
            return self.choice_regenerate(run_id, actor=actor, actor_id=actor_id)
        row = self._run_row(run_id)
        if row["project_id"]:
            self._send_choice(run_id, gate_id, remaining)
        return self.get_run(run_id)

    def choice_regenerate(self, run_id: str, *, actor: Any = None, actor_id: str = "",
                          choice_session_id: str = "") -> dict[str, Any]:
        """Ask the gate's ``regenerate.rerun_from`` stage for new options.

        The options shown so far (and the ones dropped) reach that stage as reviewer notes, so a
        re-run cannot offer them again; at most ``regenerate.max`` times per choice.
        """
        import copy

        from app.services import review_edits

        run, stage, items = self._waiting_choice(run_id)
        gate_id = str(stage["id"])
        spec = stage.get("regenerate")
        if not isinstance(spec, dict):
            raise PlatformConflictError("This choice does not offer new options.")
        context = copy.deepcopy(run.get("context") or {"vars": {}, "stages": {}})
        rounds = dict(context.get("choice_regenerate_rounds") or {})
        done = int(rounds.get(gate_id, 0) or 0)
        limit = int(spec.get("max", 3))
        if done >= limit:
            raise PlatformConflictError(f"New options were already asked for {done} time(s), the most this choice allows.")
        rerun_from = str(spec["rerun_from"])
        stages = list(self.db.get_line(str(run["line_id"]))["definition"]["stages"])
        rerun = [rerun_from, *review_edits.dependents(stages, rerun_from, until=gate_id)]
        drop = stage.get("drop")
        keep = list((drop if isinstance(drop, dict) else {}).get("keep_fields") or ["label"])
        shown = [self._option_record(item, keep) for item in items]
        dropped = list(((context.get("vars") or {}).get("choice_dropped") or {}).get(gate_id) or [])
        excluded = json.dumps([*shown, *dropped], ensure_ascii=False)[:3000]
        note = ("The person asked for completely new options. Do not offer any of these again, not even "
                f"the same subject in other words: {excluded}")
        bucket = context.setdefault("review_feedback", {})
        bucket[rerun_from] = (list(bucket.get(rerun_from) or []) + [note])[-5:]
        rounds[gate_id] = done + 1
        context["choice_regenerate_rounds"] = rounds
        return self.rerun_from_review(
            run_id, gate_id, rerun=rerun, context=context, actor=actor, actor_id=actor_id,
            choice_session_id=choice_session_id,
            detail={"kind": "regenerate", "round": done + 1, "max": limit, "rerun_from": rerun_from,
                    "excluded": len(shown) + len(dropped)},
        )

    def _close_choice_session(self, run_id: str, stage: dict[str, Any], choice_session_id: str) -> None:
        try:
            from app.services import choice_channel

            if choice_session_id:
                choice_channel.supersede(choice_session_id)
            row = self._run_row(run_id)
            if row["project_id"]:
                choice_channel.supersede_live(tenant_id=self.tenant_id, project_id=str(row["project_id"]),
                                              set_key=self._gate_set_key(run_id, stage))
        except Exception:
            pass

    def _send_telegram_review(self, run_id: str, stage_id: str, items: list[Any]) -> None:
        """Send a single Telegram-bound decision for a review gate."""
        row = self._run_row(run_id)
        line = self.db.get_line(str(row["line_id"]))
        stage = self._stage(run_id, stage_id)
        from app.services import clear_messages

        context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        about = clear_messages.run_subject(line["definition"], context)
        after, services = self._until_next_decision(line["definition"]["stages"], stage_id, context)
        refused = ("the refused parts are made again, with your reason." if stage.get("on_reject") == "redo"
                   else "the run stops here. This item is not published.")
        summary = [f"👀 Your OK is needed: {clear_messages.stage_name(stage)}", f"Line: {line['name']}",
                   *([f"About: {about}"] if about else []), *self._correction_lines(run_id), "",
                   "✅ If you approve: " + clear_messages.after_approval(
                       after, asks_platforms=len(services) > 1 and self._asks_platforms(stage)),
                   f"❌ If you reject: {refused}" + self._answer_time_text(stage)]
        media_refs: list[dict[str, Any]] = []
        for index, raw in enumerate(items[:12], start=1):
            item = raw if isinstance(raw, dict) else {"value": raw}
            label = str(item.get("label") or item.get("title") or item.get("name") or f"Item {index}").strip()
            caption = str(item.get("caption") or item.get("description") or "").strip()
            summary.append(f"\n{index}. {label[:240]}")
            if caption:
                summary.append(caption[:500])
            previews = item.get("media_previews") if isinstance(item.get("media_previews"), list) else []
            for preview in previews[:3]:
                if isinstance(preview, dict) and preview.get("media_id"):
                    if len(media_refs) < 8:
                        media_refs.append({
                            "media_id": preview["media_id"],
                            "content_type": preview.get("content_type") or "",
                            "name": preview.get("name") or "Preview",
                            "url": preview.get("url") or "",
                        })
                    summary.append(f"Attached preview: {preview.get('name') or 'Preview'}")
                elif isinstance(preview, dict) and preview.get("url"):
                    summary.append(f"{preview.get('name') or 'Preview'}: {preview['url']}")
        if len(items) > 12:
            summary.append(f"\n… plus {len(items) - 12} more items. Open the run in Lynewright to inspect the full list.")
        last_change = (context.get("review_last_change") or {}).get(stage_id)
        if isinstance(last_change, dict) and last_change.get("summary"):
            version = f" (version {last_change['version']} of {last_change.get('target')})" if last_change.get("version") else ""
            summary.append(f"\nChanged since last review{version}:\n{str(last_change['summary'])[:900]}")
        from app.services import review_edits

        review_choices = review_edits.choice_options(stage, context)[:8]
        if review_choices:
            current = [o["label"] for o in review_choices if o.get("current")]
            summary.append("\nIn use now: " + (", ".join(current) if current else "the original text") + ".")
            summary.append("Choices (tap one to use it instead):")
            for option in review_choices:
                mark = " ✓ (in use)" if option.get("current") else ""
                summary.append(f"{option['label']}{mark}: {option['text'][:300]}")
        summary.append("\nTo change something, tap Edit or reply to this message (e.g. replace OLD with NEW).")
        try:
            text_parts = review_edits.readable_parts(
                items, tenant_id=self.tenant_id, project_id=str(row["project_id"]), store=self.store,
            )
        except Exception as exc:  # the files are still attached
            text_parts = []
            self._event(run_id, "review.text_parts_skipped", stage_id=stage_id,
                        detail={"error": f"{type(exc).__name__}: {exc}"[:300]})
        all_ids = [str(item.get("id") or index) if isinstance(item, dict) else str(index)
                   for index, item in enumerate(items)]
        approve: dict[str, Any] = {"approved": True}
        reject: dict[str, Any] = {"approved": False}
        if stage.get("item_review"):
            approve["items"] = [{"id": item_id, "decision": "approved"} for item_id in all_ids]
            reject["items"] = [{"id": item_id, "decision": "rejected"} for item_id in all_ids]
        from app.services import choice_channel

        result = choice_channel.request_choice(
            tenant_id=self.tenant_id, project_id=str(row["project_id"]),
            set_key=self._gate_set_key(run_id, stage), title=line["name"],
            text="\n".join(summary)[:3500],
            options=[
                {"key": approve, "label": "Approve"},
                {"key": reject, "label": "Reject"},
            ],
            submit={"contract": "lynewright.production.lines", "operation": "continue",
                    "payload": {"line_run_id": run_id}, "telegram_review": True, "review_edits": True,
                    **({"_about": about} if about else {}),
                    "_review_choices": [{"item": o["item"], "option": o["option"], "label": o["label"]}
                                        for o in review_choices if not o.get("current")],
                    "_text_parts": text_parts},
            allow_none=False, media_refs=media_refs,
        )
        self._event(run_id, "review.telegram_requested", stage_id=stage_id,
                    detail={"session_id": result.get("session_id"), "status": result.get("status")})

    # ---- which platforms an approved result goes out on by itself

    def publish_question(self, run_id: str) -> list[str]:
        """The platforms to ask the reviewer about before the approval counts; empty when there is no question.

        Asked for a review that is followed by publishing to at least two platforms. A run that stops
        before publishing (a rehearsal), a later review, ``ask_platforms: false`` on the review stage or
        ``LYNEWRIGHT_LINE_ASK_PUBLISH_PLATFORMS=false`` mean no question here.
        """
        row = self._run_row(run_id)
        gate_id = str(row["current_stage"] or "")
        stages = self.db.get_line(str(row["line_id"]))["definition"]["stages"]
        position = next((index for index, stage in enumerate(stages) if str(stage["id"]) == gate_id), None)
        if (row["status"] != "waiting" or position is None or stages[position].get("kind") != "gate:review"
                or not self._asks_platforms(stages[position])):
            return []
        context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        services = self._until_next_decision(stages, gate_id, context)[1]
        return services if len(services) > 1 else []

    @staticmethod
    def _asks_platforms(gate: dict[str, Any]) -> bool:
        from app.config import get_settings

        return gate.get("ask_platforms", True) is not False and get_settings().line_ask_publish_platforms

    def _until_next_decision(self, stages: list[dict[str, Any]], gate_id: str,
                             context: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        """The stages an approval of ``gate_id`` sets free, and the platforms they publish to."""
        position = next((index for index, stage in enumerate(stages) if str(stage["id"]) == gate_id), len(stages))
        after: list[dict[str, Any]] = []
        services: list[str] = []
        for stage in stages[position + 1:]:
            if stage.get("kind") == "gate:review" or self._stops_here(context, stage):
                break
            if str(stage["id"]) in (context.get(decision_scope.ALREADY_OUT) or []):
                continue
            after.append(stage)
            services += [item for item in publish_platforms.stage_services(stage) if item not in services]
        return after, services

    @staticmethod
    def _stops_here(context: dict[str, Any], stage: dict[str, Any]) -> bool:
        """Whether a condition on the run's own variables will end the run at this stage."""
        condition = stage.get("when") or {}
        path = str(condition.get("path") or "")
        if stage.get("kind") != "condition" or condition.get("action") != "stop" or not path.startswith("run.vars."):
            return False
        try:
            actual = _path_value(context, path)
        except PlatformValidationError:
            return True
        return not (actual == condition.get("equals") if "equals" in condition
                    else bool(actual) == bool(condition.get("truthy", True)))

    @staticmethod
    def _left_for_the_reviewer(stages: list[dict[str, Any]], context: dict[str, Any], stage: dict[str, Any]) -> bool:
        services = publish_platforms.stage_services(stage)
        chosen = publish_platforms.chosen_before(stages, context, str(stage["id"])) if services else None
        return chosen is not None and not set(services) & set(chosen)

    def _only_chosen_platforms(self, row: sqlite3.Row, context: dict[str, Any], stage: dict[str, Any],
                               args: dict[str, Any]) -> dict[str, Any]:
        """Narrow a publishing stage to the reviewer's platforms, on its first start and on every retry."""
        stages = self.db.get_line(str(row["line_id"]))["definition"]["stages"]
        chosen = publish_platforms.chosen_before(stages, context, str(stage["id"]))
        if chosen is None:
            return args
        services = [item for item in args.get("services") or [] if item in chosen]
        if not services:
            raise PlatformValidationError("The reviewer chose to publish on these platforms by hand.")
        return {**args, "services": services}

    # ---- decision stages that wait for a person: delivery, reminder, expiry

    @staticmethod
    def _gate_set_key(run_id: str, stage: dict[str, Any]) -> str:
        prefix = "production-line" if str(stage.get("kind")) == "gate:choice" else "production-line-review"
        return f"{prefix}:{run_id}:{stage['id']}"

    def _gate_channel(self, row: sqlite3.Row, stage: dict[str, Any], items: list[Any]) -> str:
        """How this decision reaches a person: ``chat`` (a tracked chat prompt), ``notice`` or ``none``."""
        if not row["project_id"]:
            return "none"
        kind = str(stage.get("kind"))
        if kind == "gate:choice":
            return "chat" if items else "notice"
        review_by = self.db.get_line(str(row["line_id"]))["definition"].get("review_by", "dashboard")
        return "chat" if review_by == "telegram" else "notice"

    def _close_gate_prompt(self, run_id: str, stage: dict[str, Any]) -> None:
        """Best effort: retire the chat prompt of a decision stage that stopped waiting."""
        try:
            from app.services import choice_channel

            row = self._run_row(run_id)
            if row["project_id"]:
                choice_channel.supersede_live(
                    tenant_id=self.tenant_id, project_id=str(row["project_id"]),
                    set_key=self._gate_set_key(run_id, stage),
                )
        except Exception:
            pass

    def fail_waiting_gate(self, run_id: str, stage_id: str, message: str) -> bool:
        """Fail a decision stage that is still waiting; False when a decision got there first.

        Single winner against a decision: the run must still be waiting at this
        stage, checked and claimed in one transaction, exactly like ``continue_run``.
        A held run is left alone: nobody can be late while the run stands still.
        """
        stage = self._stage(run_id, stage_id)
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute(
                "UPDATE line_runs SET status='running',updated_at=? WHERE tenant_id=? AND id=? AND status='waiting' AND current_stage=? AND held_at IS NULL",
                (time.time(), self.tenant_id, run_id, stage_id),
            ).rowcount and db.execute(
                "UPDATE line_stage_runs SET status='running' WHERE tenant_id=? AND run_id=? AND stage_id=? AND status='waiting'",
                (self.tenant_id, run_id, stage_id),
            ).rowcount
            if not claimed:
                db.rollback()
                return False
            db.commit()
        self._close_gate_prompt(run_id, stage)
        self._fail_stage(run_id, stage_id, PlatformOperationError(message))
        return True

    def _gate_wait_facts(self, run_id: str, stage_id: str) -> dict[str, Any]:
        """When this stage last began waiting, and what was sent about it since."""
        with self.db._connection() as db:
            rows = db.execute(
                "SELECT event_type,created_at,detail_json FROM line_run_events WHERE tenant_id=? AND run_id=? AND stage_id=? "
                "AND event_type IN ('stage.waiting','gate.reminder_sent','gate.delivery_retried') ORDER BY id",
                (self.tenant_id, run_id, stage_id),
            ).fetchall()
        since: float | None = None
        reminders: list[float] = []
        deliveries: list[float] = []
        last_call: float | None = None
        for row in rows:
            if row["event_type"] == "stage.waiting":
                since, reminders, deliveries, last_call = float(row["created_at"]), [], [], None
            elif row["event_type"] == "gate.reminder_sent":
                if self.db._object(row["detail_json"], {}).get("before_expiry"):
                    last_call = float(row["created_at"])
                else:
                    reminders.append(float(row["created_at"]))
            else:
                deliveries.append(float(row["created_at"]))
        return {"since": since, "reminders": reminders, "deliveries": deliveries, "last_call": last_call}

    def supervise_gate(self, run_id: str, stage_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """One supervision pass over a run waiting at a decision stage.

        In order: expire it (``expires_after_seconds``), send its prompt again when
        no live prompt exists (bounded, with backoff; then fail it visibly), remind once
        shortly before it expires (setting ``line_gate_remind_before_expiry_seconds``), or
        remind (``remind_after_seconds``; 0 on a stage turns both kinds of reminder off for it).
        A reminder never answers the request or moves its deadline.
        Returns what was done, or None when nothing was due.
        Nothing is due while the run is held, and time spent on hold counts for no limit.
        """
        from app.config import get_settings

        row = self._run_row(run_id)
        stage = self._stage(run_id, stage_id)
        kind = str(stage.get("kind") or "")
        if (row["status"] != "waiting" or str(row["current_stage"]) != stage_id or not kind.startswith("gate:")
                or row["held_at"] is not None):
            return None
        if self._closed_by_newer(run_id):
            return {"action": "replaced"}
        settings = get_settings()
        now = time.time() if now is None else float(now)
        facts = self._gate_wait_facts(run_id, stage_id)
        since = facts["since"] if facts["since"] is not None else float(row["updated_at"])
        waited = max(0.0, now - since - self.held_seconds(run_id, since, now))
        expires = _stage_seconds(stage, "expires_after_seconds", settings.line_gate_expires_after_seconds)
        if expires > 0 and waited >= expires:
            failed = self.fail_waiting_gate(
                run_id, stage_id,
                f"No decision was made within {_duration_text(expires)} (expires_after_seconds); "
                "the request expired. Retry asks again.",
            )
            return {"action": "expired"} if failed else None
        with self.db._connection() as db:
            stored = db.execute(
                "SELECT output_json FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                (self.tenant_id, run_id, stage_id),
            ).fetchone()
        output = self.db._object(stored["output_json"], {}) if stored is not None else {}
        items = output.get("items") if isinstance(output, dict) and isinstance(output.get("items"), list) else []
        channel = self._gate_channel(row, stage, items)
        session: dict[str, Any] | None = None
        if channel == "chat":
            from app.services import choice_channel

            session = choice_channel.latest_session(
                tenant_id=self.tenant_id, project_id=str(row["project_id"]), set_key=self._gate_set_key(run_id, stage),
            )
            if kind == "gate:choice" and session is not None and session.get("status") == "no_chat":
                # No chat is linked to the project: this choice is made on the dashboard, so it
                # keeps waiting and is only announced again as a notice.
                channel, session = "notice", None
            elif session is None or not session.get("live"):
                return self._redeliver_gate(run_id, stage, items, session, facts, since=since, now=now)
            elif session.get("status") != "open":
                return None  # being delivered; the delivery sweep finishes or fails it
        if channel == "none":
            return None
        remind_after = _stage_seconds(stage, "remind_after_seconds", settings.line_gate_remind_after_seconds)
        sent = len(facts["reminders"])
        last = facts["reminders"][-1] if facts["reminders"] else since
        if facts["last_call"] is not None:
            return None  # the last reminder before the deadline is out; nothing more is sent about this request
        # At most half of the whole time, so a short deadline is not announced right after the request.
        lead = min(float(settings.line_gate_remind_before_expiry_seconds), expires / 2)
        if lead > 0 and stage.get("remind_after_seconds") != 0 and expires - waited <= lead:
            if facts["reminders"] and now - last < lead:
                return None  # reminded only a moment ago
            left = expires - waited
            self._event(run_id, "gate.reminder_sent", stage_id=stage_id,
                        detail={"before_expiry": True, "channel": channel, "seconds_left": int(left)})
            self._send_gate_reminder(row, stage, session, waited=waited, number=sent + 1, since=since, left=left)
            return {"action": "reminded", "before_expiry": True, "seconds_left": int(left)}
        if remind_after <= 0 or sent >= int(settings.line_gate_remind_limit) \
                or now - last - self.held_seconds(run_id, last, now) < remind_after:
            return None
        self._event(run_id, "gate.reminder_sent", stage_id=stage_id,
                    detail={"number": sent + 1, "channel": channel, "waited_seconds": int(waited)})
        self._send_gate_reminder(row, stage, session, waited=waited, number=sent + 1, since=since)
        return {"action": "reminded", "number": sent + 1}

    def _redeliver_gate(self, run_id: str, stage: dict[str, Any], items: list[Any], session: dict[str, Any] | None,
                        facts: dict[str, Any], *, since: float, now: float) -> dict[str, Any] | None:
        """A waiting decision has no live chat prompt: send it again, or fail the stage when that keeps failing."""
        from app.config import get_settings

        settings = get_settings()
        stage_id = str(stage["id"])
        attempts = len(facts["deliveries"])
        previous = str((session or {}).get("status") or "missing")
        reason = str((session or {}).get("detail") or "") or {
            "missing": "no decision request was sent",
        }.get(previous, f"the last decision request ended as {previous}")
        if attempts >= int(settings.line_gate_delivery_retry_limit):
            if not settings.line_gate_fail_when_undelivered:
                return None
            failed = self.fail_waiting_gate(
                run_id, stage_id,
                f"The decision request could not be delivered ({reason[:300]}); "
                f"sending it again was tried {attempts} time(s). Check the linked chat, then Retry sends it again.",
            )
            return {"action": "failed_undelivered", "attempts": attempts} if failed else None
        if attempts == 0:
            due = since + float(settings.line_gate_delivery_grace_seconds)
        else:
            try:
                backoff = float(settings.line_gate_delivery_retry_initial_seconds) * (
                    max(1.0, float(settings.line_gate_delivery_retry_multiplier)) ** (attempts - 1))
            except OverflowError:
                backoff = float(settings.line_gate_delivery_retry_max_seconds)
            due = facts["deliveries"][-1] + min(backoff, float(settings.line_gate_delivery_retry_max_seconds))
        if now < due:
            return None
        # Recorded first, so a crash while sending still counts as an attempt.
        self._event(run_id, "gate.delivery_retried", stage_id=stage_id,
                    detail={"attempt": attempts + 1, "of": int(settings.line_gate_delivery_retry_limit),
                            "previous": previous, "reason": reason[:300]})
        try:
            if str(stage.get("kind")) == "gate:choice":
                self._send_choice(run_id, stage_id, items)
            else:
                self._send_telegram_review(run_id, stage_id, items)
        except Exception as exc:
            self._event(run_id, "gate.delivery_error", stage_id=stage_id,
                        detail={"error": f"{type(exc).__name__}: {exc}"[:300]})
        return {"action": "redelivered", "attempt": attempts + 1}

    def _send_gate_reminder(self, row: sqlite3.Row, stage: dict[str, Any], session: dict[str, Any] | None, *,
                            waited: float, number: int, since: float, left: float | None = None) -> None:
        """Announce a still-pending decision again, on the channel that carried it. Never raises.

        ``left``: this is the last reminder, sent that many seconds before the request expires.
        """
        run_id, stage_id = str(row["id"]), str(stage["id"])
        tenant_id, project_id = self.tenant_id, str(row["project_id"] or "")
        try:
            line_name = str(self.db.get_line(str(row["line_id"]))["name"])
        except Exception:
            line_name = ""
        label = str(stage.get("label") or stage.get("title") or stage_id)
        text = (f"⏰ Reminder: {line_name or 'A run'} is still waiting for your decision at {label} "
                f"({_duration_text(waited)} so far).")
        session_id = str((session or {}).get("id") or "")
        about = ""
        try:
            if session_id:
                from app.services import choice_channel

                about = str(((choice_channel.get_session(session_id) or {}).get("submit") or {}).get("_about") or "")
        except Exception:
            pass
        if left is None:
            limit_text = self._answer_time_text(stage).replace("Time to answer:", "Time to answer in total:")
        else:
            from app.services.clear_messages import stage_name

            text = f"⏰ Last reminder: {line_name or 'a run'} still waits for your answer at {stage_name(stage)}."
            limit_text = f"\nTime left: {_duration_text(left)}. Without an answer the run stops."
        text += (f"\nAbout: {about}" if about else "") + limit_text
        from app.config import get_settings

        base = get_settings().public_url.rstrip("/")
        where = f"{base}/reviews" if str(stage.get("kind")) == "gate:review" else f"{base}/runs/{run_id}"

        def send() -> None:
            try:
                if session_id:
                    from app.services import choice_channel

                    asyncio.run(choice_channel.send_reminder(
                        session_id, text=text + " Use the buttons on the earlier message."))
                    return
                from app.services.notification_gateway import send_notification

                asyncio.run(send_notification(
                    tenant_id=tenant_id, project_id=project_id, event_class="review_waiting",
                    title="Decision still waiting", body=f"{text}\n{where}", intent="IMMEDIATE",
                    dedupe_key=f"line-gate-reminder:{run_id}:{stage_id}:{int(since)}:"
                               f"{number if left is None else 'before-expiry'}", actor="system",
                ))
            except Exception:
                pass

        threading.Thread(target=send, name=f"line-remind-{run_id[:8]}", daemon=True).start()

    def cancel(self, run_id: str, *, actor_id: str = "") -> dict[str, Any]:
        row = self._run_row(run_id)
        if row["status"] in {"done", "done_with_errors", "failed", "rejected", "cancelled", "canceled"}:
            raise PlatformConflictError("Run is already terminal.")
        if row["current_stage"]:
            stage_id = str(row["current_stage"])
            current_stage = self._stage(run_id, stage_id)
            if current_stage.get("kind") == "for_each":
                from app.services.line_runner import cancel_run
                for item in self._stage_item_rows(run_id, stage_id):
                    if item["status"] in {"running", "waiting"} and item["runner_key"]:
                        cancel_run(item["runner_key"], tenant_id=self.tenant_id, store=self.store)
                    if item["status"] in {"queued", "running", "waiting"}:
                        self._stage_item_update(run_id, stage_id, item["item_index"], status="cancelled", keep_output=True)
            else:
                active = self._stage_runner(run_id, stage_id)
                if active and active.get("runner_key"):
                    from app.services.line_runner import cancel_run

                    cancel_run(str(active["runner_key"]), tenant_id=self.tenant_id, store=self.store)
        self._set_run(run_id, status="cancelled")
        # A held run stands still after a finished stage: keep that stage's result (a new run can continue from it).
        if row["current_stage"] and self._stage_status(run_id, str(row["current_stage"])) not in _FINISHED_STAGE:
            self._stage_update(run_id, str(row["current_stage"]), status="cancelled")
        self._event(run_id, "run.cancelled", detail={}, actor_id=actor_id)
        return self.get_run(run_id)

    def skip_stage(self, run_id: str, stage_id: str, *, reason: str, actor: Any = None, actor_id: str = "") -> dict[str, Any]:
        if not reason.strip():
            raise PlatformValidationError("A reason is required to skip a stage.")
        run = self.get_run(run_id)
        if run["status"] not in {"running", "waiting"} or run["current_stage"] != stage_id:
            raise PlatformConflictError("Only the current stage can be skipped.")
        if self._stage_status(run_id, stage_id) in _FINISHED_STAGE:
            raise PlatformConflictError(
                "This stage already finished; the next one has not started yet."
                + (f" {held_explanation(run)}" if run["held"] else ""))
        active = self._stage_runner(run_id, stage_id)
        if active and active.get("runner_key"):
            from app.services.line_runner import cancel_run

            cancel_run(str(active["runner_key"]), tenant_id=self.tenant_id, store=self.store)
        self._stage_update(run_id, stage_id, status="skipped", output={"reason": reason.strip()})
        self._event(run_id, "stage.skipped", stage_id=stage_id, detail={"reason": reason.strip()}, actor_id=actor_id)
        self._advance(run_id, actor=actor)
        return self.get_run(run_id)

    def _stage_status(self, run_id: str, stage_id: str) -> str:
        with self.db._connection() as db:
            row = db.execute("SELECT status FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                             (self.tenant_id, run_id, stage_id)).fetchone()
        return str(row["status"]) if row is not None else ""

    def _finish_failed_stage(self, run_id: str, stage: dict[str, Any], error: str, result: Any) -> None:
        """The stage failed for good: nothing retries or recovers it any more."""
        stage_id = str(stage.get("id") or self._run_row(run_id)["current_stage"])  # an edit can remove a stage
        error = self._content_recovery_failure_message(run_id, stage, error)
        self._stage_update(run_id, stage_id, status="failed", error=error, output=result)
        self._set_run(run_id, status="failed", current_stage=stage_id)
        self._event(run_id, "stage.failed", stage_id=stage_id, detail={"error": error})

    def _merge_stage_output(self, run_id: str, stage_id: str, output: Any) -> None:
        row = self._run_row(run_id)
        context = self.db._object(row["vars_json"], {"vars": {}, "stages": {}})
        context.setdefault("stages", {})[stage_id] = {"output": output}
        self._set_run(run_id, context=context)


def handle_runner_update(run: dict[str, Any], *, store: PlatformStore | None = None) -> None:
    """Apply a persisted queue update to its owning line stage."""
    metadata = run.get("metadata") or {}
    run_id, stage_id = str(metadata.get("line_run_id") or ""), str(metadata.get("stage_id") or "")
    if not run_id or not stage_id:
        return
    engine = ProductionLineEngine(
        **({"store": store} if store is not None else {}),
        tenant_id=str(run.get("tenant_id") or DEFAULT_TENANT_ID),
    )
    try:
        current = engine.get_run(run_id)
    except PlatformNotFoundError:
        return
    if current["status"] == "cancelled":
        return
    status = str(run.get("status") or "")
    stage = engine._stage(run_id, stage_id)
    stage_run = next((item for item in current["stages"] if item["stage_id"] == stage_id), None)
    if stage_run is None or stage_run["status"] in {"done", "done_with_errors", "failed", "skipped", "cancelled"}:
        return
    if current["current_stage"] != stage_id:
        return
    generations = current["context"].get("_content_recovery_generations") or {}
    if generations.get(stage_id):
        incoming_key = str(run.get("run_key") or "")
        if metadata.get("item_index") is not None:
            item_index = int(metadata["item_index"])
            item_run = next((item for item in engine._stage_item_rows(run_id, stage_id)
                             if item["item_index"] == item_index), None)
            if item_run is None or str(item_run.get("runner_key") or "") != incoming_key:
                return
        else:
            saved = engine._stage_runner(run_id, stage_id) or {}
            if not incoming_key or str(saved.get("runner_key") or "") != incoming_key:
                return
    if status == "queued" and run.get("waiting_in_line"):
        # The step was turned away before it started and asks again later. Say so once, not at every try.
        if run["waiting_in_line"] == "first":
            index = metadata.get("item_index")
            engine._event(run_id, "stage.progress", stage_id=stage_id, detail={
                "waiting_in_line": str(run.get("error") or "")[:500],
                **({} if index is None else {"index": int(index)})})
        return
    if metadata.get("item_index") is not None:
        if stage.get("kind") == "for_each":
            engine._handle_for_each_update(run_id, stage, run)
        return
    phase = str(metadata.get("phase") or "start")
    result = _compact_result(run.get("result")) if isinstance(run.get("result"), dict) else {}
    if status == "queued":
        engine._stage_update(run_id, stage_id, status="running", output=result, runner_key=str(run.get("run_key") or ""))
        engine._merge_stage_output(run_id, stage_id, result)
        engine._event(run_id, "stage.progress", stage_id=stage_id, detail={"result": result})
        if str(stage.get("kind")) == "async_operation" and phase.startswith("poll"):
            # The same status check is asked again by the queue itself: the wait limit still applies.
            overdue = engine._poll_wait_exceeded(run_id, stage)
            if overdue is not None:
                if run.get("run_key"):
                    from app.services.line_runner import cancel_run

                    cancel_run(str(run["run_key"]), tenant_id=engine.tenant_id, store=engine.store)
                engine._fail_stage(run_id, stage_id, overdue)
        return
    if status == "waiting":
        engine._stage_update(run_id, stage_id, status="waiting", output=result, runner_key=str(run.get("run_key") or ""))
        engine._set_run(run_id, status="waiting", current_stage=stage_id, context=engine._asked(current, stage_id, result))
        engine._event(run_id, "stage.waiting", stage_id=stage_id, detail=result)
        return
    if status == "failed":
        error = str(run.get("error") or "Operation failed.")
        if engine._auto_retry(run_id, stage, error, result):
            return
        guard_status = str(stage_run.get("status") or "")
        if engine._try_content_recovery(
            run_id, stage, error, result, runner_key=str(run.get("run_key") or ""),
            guard_stage_status=guard_status if guard_status in {"running", "waiting"} else None,
        ):
            return
        engine._finish_failed_stage(run_id, stage, error, result)
        return
    if status != "succeeded":
        return
    if str(stage.get("kind")) == "async_operation" and phase == "start":
        engine._merge_stage_output(run_id, stage_id, result)
        current = engine.get_run(run_id)
        status_path = str(stage.get("async_ref_path") or "")
        reference = result if status_path else None
        for part in status_path.split(".") if status_path else []:
            reference = reference.get(part) if isinstance(reference, dict) else None
        poll_args = _resolve(stage.get("status_args_template", {}), current["context"])
        if reference is not None:
            poll_args = dict(poll_args) if isinstance(poll_args, dict) else {}
            if not poll_args:
                ref_field = str(stage.get("status_ref_field") or "ref")
                poll_args[ref_field] = reference
        if reference is not None or poll_args:
            if isinstance(poll_args, dict):
                context, check = current["context"], "poll"
                if (context.get("_poll_payloads") or {}).get(stage_id) == poll_args:
                    # The same job is followed again: a check under an earlier name would only
                    # give back that check's old answer.
                    count = int((context.get("_poll_counts") or {}).get(stage_id, 0)) + 1
                    context.setdefault("_poll_counts", {})[stage_id] = count
                    check = f"poll-{count}"
                context.setdefault("_poll_payloads", {})[stage_id] = poll_args
                context.setdefault("_poll_started_at", {})[stage_id] = time.time()
                engine._set_run(run_id, context=context)
                try:
                    engine._schedule_stage(run_id, stage, phase=check, payload=poll_args)
                except Exception as exc:
                    from app.services.line_runner import _database_was_busy

                    if _database_was_busy(exc):
                        raise  # the job works: the stall watchdog applies this result again and follows it
                    engine._fail_stage(run_id, stage_id, exc)
                return
    if str(stage.get("kind")) == "async_operation" and phase.startswith("poll"):
        result_status = str(result.get("status") or "").lower()
        if result_status in {"queued", "pending", "accepted", "processing", "running"}:
            overdue = engine._poll_wait_exceeded(run_id, stage)
            if overdue is not None:
                # Not an automatic retry: that would only resume the same wait.
                engine._fail_stage(run_id, stage_id, overdue)
                return
            context = engine.get_run(run_id)["context"]
            count = int(context.setdefault("_poll_counts", {}).get(stage_id, 0)) + 1
            context["_poll_counts"][stage_id] = count
            context.setdefault("_poll_started_at", {}).setdefault(stage_id, time.time())
            engine._set_run(run_id, context=context)
            poll_payload = context.get("_poll_payloads", {}).get(stage_id, {})
            engine._schedule_stage(run_id, stage, phase=f"poll-{count}", payload=poll_payload,
                                   delay_seconds=_next_poll_delay(stage, count))
            return
    engine._stage_update(run_id, stage_id, status="done", output=result)
    engine._merge_stage_output(run_id, stage_id, result)
    engine._event(run_id, "stage.done", stage_id=stage_id, detail={"result": result})
    engine._advance(run_id)


__all__ = ["ProductionLineEngine", "ProductionLineStore", "handle_runner_update", "validate_definition"]
