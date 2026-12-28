"""Checks what an assistant sends to a tool, and says in one sentence where each argument comes from.

Both work from the JSON Schema that every tool already declares, so a new tool gets them for free.
The transport used to drop unknown names and pass wrong values on in silence: a misspelled
``variables`` started a line without any input.
"""
from __future__ import annotations

import difflib
import json
from typing import Any

from app.services.platform_services import PlatformValidationError

_TYPE_WORDS = {
    "string": "text", "integer": "a whole number", "number": "a number", "boolean": "true or false",
    "object": "an object", "array": "a list", "null": "null",
}
_TRUE, _FALSE = {"true", "t", "yes", "y", "on", "1"}, {"false", "f", "no", "n", "off", "0"}
_MAX_PROBLEMS = 3
# These tools check the inside of this argument themselves and list every problem at once.
_CHECKED_BY_THE_TOOL = {"automation.preflight": frozenset({"definition"})}
# These tools look in every project of the connection. Assistants still like to send a project; it changes nothing.
_FOR_EVERY_PROJECT = ("corrections.", "creations.")


def _types(schema: Any) -> tuple[str, ...]:
    kind = schema.get("type") if isinstance(schema, dict) else None
    return tuple(kind) if isinstance(kind, list) else (kind,) if isinstance(kind, str) else ()


def _coerce(value: Any, schema: Any) -> Any:
    """Accept what clients commonly send for a typed argument: JSON as text, "5", "true", 5.0."""
    types = _types(schema)
    if not types or (isinstance(value, str) and "string" in types):
        return value
    if isinstance(value, str):
        text = value.strip()
        if "boolean" in types and text.casefold() in _TRUE | _FALSE:
            return text.casefold() in _TRUE
        try:
            parsed = json.loads(text)
        except ValueError:
            return value
        return value if isinstance(parsed, (str, bool)) else _coerce(parsed, schema)
    if "boolean" in types and isinstance(value, int) and value in (0, 1):
        return bool(value)
    if "integer" in types and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _clean(value: Any, schema: Any) -> Any:
    """Coerce, and leave out optional fields sent as null, at every level the schema describes."""
    value = _coerce(value, schema)
    if isinstance(value, list) and isinstance(schema, dict) and isinstance(schema.get("items"), dict):
        return [_clean(item, schema["items"]) for item in value]
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(value, dict) or not isinstance(properties, dict):
        return value
    required = set(schema.get("required") or ())
    result = {}
    for key, item in value.items():
        field = properties.get(key)
        if isinstance(field, dict):
            item = _clean(item, field)
            if item is None and key not in required and _types(field) and "null" not in _types(field):
                continue
        result[key] = item
    return result


def _place(path: Any) -> str:
    text = ""
    for part in path:
        text += f"[{part}]" if isinstance(part, int) else f".{part}" if text else str(part)
    return text


def _quoted(names: Any) -> str:
    return ", ".join(repr(str(name)[:60]) for name in names)


def _unknown(names: list[str], allowed: list[str], where: str = "") -> str:
    text = f"Unknown {'argument' if not where else 'field'} {_quoted(names)}" + (f" in {where}" if where else "") + "."
    close = [match for name in names for match in difflib.get_close_matches(str(name), allowed, 1, 0.5)]
    if close:
        text += f" Did you mean {_quoted(dict.fromkeys(close))}?"
    return text + (f" Allowed: {', '.join(allowed)}." if allowed else " This tool takes no arguments." if not where else "")


def _sentence(error: Any, properties: dict[str, Any]) -> str:
    """One problem in plain words. It never repeats the value: it could be a secret."""
    path = list(error.absolute_path)
    place = f"'{_place(path)}'" if path else "The call"
    rule, wanted, value = error.validator, error.validator_value, error.instance
    if rule == "required":
        missing = [name for name in wanted if name not in value]
        where = f" in {_place(path)}" if path else ""
        text = f"Missing {'argument' if not path else 'field'} {_quoted(missing)}{where}."
        hints = [str((properties.get(name) or {}).get("description") or "") for name in missing] if not path else []
        return " ".join([text, *[hint for hint in hints if 0 < len(hint) <= 200]])
    if rule == "additionalProperties":
        allowed = list((error.schema.get("properties") or {}))
        return _unknown([name for name in value if name not in allowed], allowed, _place(path))
    if rule == "enum":
        return f"{place} must be one of: {', '.join(str(item) for item in wanted)}."
    if rule == "type":
        kinds = wanted if isinstance(wanted, list) else [wanted]
        return f"{place} must be {' or '.join(_TYPE_WORDS.get(kind, str(kind)) for kind in kinds)}."
    if rule in {"minimum", "maximum"}:
        return f"{place} must be {'at least' if rule == 'minimum' else 'at most'} {wanted}."
    if rule in {"minLength", "maxLength"}:
        if rule == "minLength" and not value:
            return f"{place} must not be empty."
        return f"{place} must have {'at least' if rule == 'minLength' else 'at most'} {wanted} characters; it has {len(value)}."
    if rule in {"minItems", "maxItems", "minProperties", "maxProperties"}:
        return f"{place} must have {'at least' if rule.startswith('min') else 'at most'} {wanted} entries; it has {len(value)}."
    if rule == "pattern":
        hint = str((properties.get(path[0]) or {}).get("description") or "") if len(path) == 1 else ""
        return f"{place} has the wrong form; it must match {wanted}." + (f" {hint}" if 0 < len(hint) <= 200 else "")
    if rule in {"oneOf", "anyOf"} and all(set(item) == {"required"} for item in wanted if isinstance(item, dict)):
        names = [" + ".join(item["required"]) for item in wanted]
        return f"{place} needs {'exactly' if rule == 'oneOf' else 'at least'} one of: {', '.join(names)}."
    return f"{place} is not in a form this tool accepts."


def check_arguments(name: str, schema: Any, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """The arguments a tool may be called with, or a refusal that lists what is allowed."""
    given = dict(arguments or {})
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(schema, dict) or (not isinstance(properties, dict) and schema.get("additionalProperties") is not False):
        return given
    properties = properties if isinstance(properties, dict) else {}
    required = set(schema.get("required") or ())
    if name.startswith(_FOR_EVERY_PROJECT) and "project_id" not in properties:
        given.pop("project_id", None)
    if schema.get("additionalProperties") is False:
        unknown = [key for key in given if key not in properties]
        if unknown:
            raise PlatformValidationError(f"{name}: {_unknown(unknown, list(properties))} Nothing was done.")
    from jsonschema import Draft202012Validator

    shallow = {key: ({"type": properties[key].get("type", "object")} if key in _CHECKED_BY_THE_TOOL.get(name, ()) else value)
               for key, value in properties.items()}
    checked = {**schema, "properties": shallow}
    given = _clean(given, checked)
    for key in [key for key, value in given.items() if value == "" and key not in required and key in shallow]:
        if not Draft202012Validator(shallow[key]).is_valid(""):
            del given[key]  # Clients also send "" for an optional argument they do not use.
    errors = sorted(Draft202012Validator(checked).iter_errors(given), key=lambda item: [str(part) for part in item.absolute_path])
    if errors:
        problems = list(dict.fromkeys(_sentence(error, properties) for error in errors))
        more = f" {len(problems) - _MAX_PROBLEMS} more problems." if len(problems) > _MAX_PROBLEMS else ""
        raise PlatformValidationError(f"{name}: {' '.join(problems[:_MAX_PROBLEMS])}{more} Nothing was done.")
    return given


# One short sentence for each argument that its tool leaves undescribed, most of all where an id comes from.
# "tool.name:argument" wins over the plain argument name. A description in the tool's own schema always wins.
_HELP = {
    "project_id": "Optional. Leave out for your default project; assistant.context lists yours.",
    "run_id": "Run ID (job_id) from runs.start or runs.list.",
    "line_id": "Line ID from lines.list.",
    "stage_id": "Stage ID from runs.get or lines.get.",
    "target_line_id": "ID of the enabled line to use from now on, from lines.list.",
    "automation_id": "Rule ID (oam_...) from automation.list_rules.",
    "plan_id": "Plan ID (apl_...) from automation.plan.",
    "revision": "Exact revision number you read last.",
    "expected_revision": "Current revision you read; refused when it has changed since.",
    "plan_hash": "plan_hash of exactly this revision, from the plan.",
    "verbose": "true adds all stage outputs and the full history (large).",
    "vars": "Inputs of the line as {name: value}; lines.get lists them.",
    "status": "Only items with this status.",
    "limit": "How many to return at most.",
    "offset": "How many to skip; for the next page.",
    "query": "Words to search for.",
    "decision": "Your suggestion only; a person decides.",
    "reason": "Why; needed for a rejection.",
    "objective": "What the line should achieve, in one or two sentences.",
    "line_name": "Name people see for the line.",
    "new_attempt": "true really runs the step again and may repeat its effects.",
    "continue_from_run_id": "Failed or cancelled run whose finished stages are reused.",
    "continue_from_stage": "First stage to run again; default: its first unfinished one.",
    "include_active": "true also holds the runs the line has now.",
    "release_runs": "false keeps the runs this hold stopped on hold.",
    "stage_offset": "Failed stages to skip; for the next page.",
    "attention_offset": "Attention records to skip; for the next page.",
    "page_size": "Failed stages per page.",
    "action_name": "Repair to prepare; repairs.inspect shows what is wrong.",
    "job_id": "Job ID returned by the call that queued it.",
    "runtime_id": "Runtime ID (srt_...) from source_runtimes.list.",
    "integration_id": "Integration ID from operations.search or the search tool of its kind.",
    "connection_id": "Connection ID of that integration.",
    "verification_id": "Check ID (sck_...) from source_runtimes.verify_candidate.",
    "deployment_id": "Deployment ID returned when it was prepared.",
    "draft_id": "Draft ID (drf_...) from integrations.list_drafts.",
    "worker_id": "Worker ID (dw_...) from deployments.workers.",
    "build_id": "Build ID (bld_...) from source_builds.list.",
    "intent_hash": "intent_hash of exactly what was prepared.",
    "summary_hash": "summary_hash of exactly what was prepared.",
    "request_id": "Request ID from integrations.prepare_install.",
    "installation_id": "Installation ID (install_...) from integrations.install_status.",
    "cleanup_hash": "cleanup_hash from source_storage.plan_cleanup.",
    "operation_id": "Exact operation ID from operations.search.",
    "arguments": "Arguments that match the operation's input schema.",
    "workspace_id": "Workspace ID from the list tool of this group.",
    "path": "File path inside the workspace.",
    "prefix": "Only paths that start with this.",
    "source_root": "Folder inside the source; default: its top.",
    "target_platform": "Linux platform of the worker, from deployments.workers.",
    "changes": "Files to change, each with the sha256 it has now.",
    "name": "Name people see.",
    "url": "Public web address.",
    "sort": "Order of the results.",
    "source_kind": "What the address or text is.",
    "text": "Pasted API documentation; only for pasted_docs.",
    "credential_refs": "Names of saved credentials; never the values.",
    "internal_endpoint_ref": "Name of an endpoint an administrator set up.",
    "ai_assisted": "true lets a configured AI model draft it; default false.",
    "draft_json": "The complete new draft data.",
    "version": "Exact version from the search result.",
    "reference": "Image name with tag or digest.",
    "base_image": "Runner image pinned by digest.",
    "environment": "Settings of the container as {NAME: value}; no secrets.",
    "hosting": "Network and companion settings; see the tool text.",
    "options": "Build settings; entrypoint is needed.",
    "checks": "One to three read-only calls with the exact values expected.",
    "base_revision": "Revision the changes start from.",
    "change_id": "Change ID from the prepare step.",
    "change_hash": "change_hash from workspace.prepare.",
    "idempotency_key": "Any unique text; repeat it to retry without doing it twice.",
    "mode": "What to do; see the tool text.",
    "project": "Server project name from vps.projects.list.",
    "service": "Service name from vps.patch.list or the server's policy.",
    "lines": "How many of the last lines.",
    "length": "How many bytes to read.",
    "action": "What to do with the service.",
    "prepared_id": "ID from the prepare step.",
    "patch_id": "prepared_id or change_id of the patch.",
    "action_id": "ID from vps.service.prepare_action.",
    "upload_id": "Upload ID from media.upload_begin.",
    "media_id": "File ID from runs.artifacts or an upload.",
    "sha256": "sha256 of the bytes, in lower-case hex.",
    "expected_sha256": "sha256 the file must have.",
    "size": "Size of the whole file in bytes.",
    "content_type": "File type, for example video/mp4.",
    "transport": "How the bytes are sent; https for large files.",
    "client_put": "true when you can upload to a web address yourself.",
    "content_base64": "This part of the file in base64.",
    "brand_id": "Brand of the accounts; default: the main brand.",
    "content_id": "Content ID from social.publish.prepare.",
    "variant_id": "Variant of the content; default: the main one.",
    "entry_id": "Publication entry ID from social.publish.status.",
    "account_key": "Account key from social.accounts.list.",
    "platforms": "Platforms to publish on.",
    "package": "Texts and files to publish; see its fields.",
    "automation.preflight:plan_id": "Plan to revise; leave out for a new plan.",
    "automation.preflight:expected_revision": "The plan's current revision; needed with plan_id.",
    "operations.search:query": "What the operation should do, for example 'send email'.",
    "runs.list:line_id": "Only runs of this line, from lines.list.",
    "runs.artifacts:stage_id": "Only files of this stage.",
    "reviews.get:stage_id": "Optional; refuses if the run waits elsewhere.",
    "repairs.prepare:stage_id": "Failed stage, from repairs.inspect or runs.get.",
    "repairs.prepare:job_id": "Failed job ID (job_...) from repairs.inspect.",
    "repairs.prepare:deployment_id": "Source deployment ID (srd_...) from source_runtimes.deployment.",
    "integrations.probe_draft:operation_id": "Operation ID inside this draft, from integrations.get_draft.",
    "vps.files.list:prefix": "Folder or start of the path.",
    "vps.files.read:path": "Path inside the server project, from vps.files.list.",
    "vps.files.read:offset": "First byte to read.",
    "vps.patch.rollback:change_id": "change_id from vps.patch.list.",
    "workspace.list_files:revision": "Revision from workspace.get.",
    "corrections.open:run_id": "Run ID from this tool's own list; leave out to see the list.",
    "corrections.words:run_id": "Run ID from corrections.open.",
    "corrections.change:run_id": "Run ID from corrections.open or corrections.look.",
    "corrections.look:run_id": "Run ID from corrections.change, creations.make or runs.start.",
    "corrections.words:search": "Words to search for; all of them must fit.",
    "creations.open:kind": "Kind from this tool's own list; leave out to see the list.",
    "creations.make:kind": "Kind from creations.open.",
}
for _tool_name in ("repairs.get", "repairs.apply", "repairs.approve"):
    _HELP[f"{_tool_name}:plan_id"] = "Repair plan ID (ocp_...) from repairs.prepare or repairs.list."
for _tool_name in ("workspace.read", "workspace.search"):
    _HELP[f"{_tool_name}:revision"] = "Revision from workspace.get."


def describe_arguments(name: str, schema: Any) -> Any:
    """The same schema with a short description for every argument that has none."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return schema
    described = {}
    for key, value in properties.items():
        text = _HELP.get(f"{name}:{key}") or _HELP.get(key)
        described[key] = {**value, "description": text} if isinstance(value, dict) and text and not value.get("description") else value
    return {**schema, "properties": described}


__all__ = ["check_arguments", "describe_arguments"]
