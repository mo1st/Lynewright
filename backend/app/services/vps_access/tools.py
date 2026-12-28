"""MCP tools for the isolated VPS reader and, in managed mode only, the separate writer."""
from __future__ import annotations

import os
from typing import Any

from app.services.vps_access.error_texts import explain

_OBJECT = {"type": "object", "additionalProperties": False}
_PROJECT = {"type": "string", "minLength": 1, "maxLength": 128}
_PATH = {"type": "string", "minLength": 1, "maxLength": 2048}
_SERVICE = {"type": "string", "minLength": 1, "maxLength": 128}


def _register(runtime: Any, name: str, description: str, handler: Any, schema: dict[str, Any]) -> None:
    from app.services.social.tools import model_safe
    from app.services.tool_models import CoreToolDefinition

    def safe_handler(actor: Any, args: dict[str, Any]) -> Any:
        try:
            return model_safe(handler(actor, args))
        except Exception as exc:
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            return model_safe({"error": code, "message": explain(code), "environment": None})

    runtime.register_tool(CoreToolDefinition(
        name=name, capability="vps:read", description=description, handler=safe_handler,
        input_schema=schema, read_only=True, destructive=False, risk_class="READ_ONLY",
    ))


MODES = ("readonly", "managed")
_APPROVED_OPERATIONS = {
    "vps.patch.promote": ("patch.promote", "prepared_id"),
    "vps.patch.rollback": ("patch.rollback", "change_id"),
    "vps.service.apply_approved_action": ("service.apply_approved_action", "action_id"),
}
# A person must be able to read all of it. Longer text is refused, never cut.
MAX_APPROVAL_TEXT = 24_000


def vps_mode() -> str:
    mode = os.getenv("LYNEWRIGHT_VPS_MODE", "readonly")
    if mode not in MODES:
        raise RuntimeError("LYNEWRIGHT_VPS_MODE must be unset or 'readonly', or 'managed'.")
    return mode


def _writer_socket() -> str:
    return os.getenv("LYNEWRIGHT_VPS_WRITER_SOCKET", "").strip() if vps_mode() == "managed" else ""


def _identity(actor: Any) -> dict[str, str]:
    return {"client_id": str(getattr(actor, "client_id", "") or "unknown"),
            "tenant_id": str(getattr(actor, "tenant_id", "") or "unknown")}


def _given(args: dict[str, Any]) -> dict[str, Any]:
    """MCP passes an optional argument that the client left out as None. The services only accept real values."""
    return {key: value for key, value in args.items() if value is not None}


def vps_approval_subject(runtime: Any, name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Ask the writer what exactly would happen. The writer checks the same content again when it acts."""
    socket_path = _writer_socket()
    if not socket_path or name not in _APPROVED_OPERATIONS:
        raise ValueError("VPS write tools are disabled in readonly mode.")
    from app.services.vps_access import writer_client

    operation, key = _APPROVED_OPERATIONS[name]
    actor = runtime.current_actor() if hasattr(runtime, "current_actor") else None
    response = writer_client.request(socket_path, "approval.subject", _identity(actor),
                                     {"operation": operation, "target": str(args.get(key) or "")})
    if not response.get("ok"):
        raise ValueError(response.get("message") or f"The server refused this request: {response.get('code')}.")
    data = response["data"]
    return data["scope"], {**data["subject"], "signature_required": data["signature_required"] is True}


def _table(files: list[dict[str, Any]]) -> list[str]:
    return [f"- {item.get('change', 'modify')}: {item['path']}\n    before {item['before_sha256']}\n    after  {item['after_sha256']}"
            for item in files]


def vps_approval_text(subject: dict[str, Any]) -> str:
    """The exact decision in plain text. Values from the project are quoted line by line, never mixed with our text."""
    import json

    from app.services.vps_access.review_text import visible

    def quoted(text: str) -> list[str]:
        return ["| " + line for line in visible(str(text)).rstrip("\n").split("\n")]

    def argv(value: list[str]) -> str:
        return visible(json.dumps(value, ensure_ascii=False))

    lines = [f"Server project: {subject['project']} ({subject['environment']})"]
    if subject["kind"] == "vps.service.apply_approved_action":
        what = "Restart" if subject["action"] == "restart" else "Update the image of"
        lines = [f"{what} service {subject['service']} on the server?", "", *lines, f"Action: {subject['action_id']}",
                 "Commands that will run, in this order:", *(argv(item) for item in subject["commands"]),
                 f"Health check (must answer {subject['healthy_output']}):", argv(subject["health_probe_argv"]),
                 "If it is not healthy:", *(argv(item) for item in subject["recovery_commands"]), subject["recovery"]]
        if subject.get("last_change_id"):
            lines.append(f"Newest file change in this project: {subject['last_change_id']} (it can be rolled back).")
    else:
        promote = subject["kind"] == "vps.patch.promote"
        lines = ["Change these files on the server?" if promote else "Put the old files back on the server?", "", *lines,
                 f"{'Patch' if promote else 'Change'}: {subject['prepared_id' if promote else 'change_id']}",
                 "Files:", *_table(subject["files"]), "Difference:", *quoted(subject["diff"])]
        if subject.get("hidden_values"):
            where = ", ".join(f"{visible(item['path'])}:{item['line']}" for item in subject["hidden_values"])
            lines.append(f"WARNING: new lines whose secret-looking value is hidden above: {where}. "
                         "Refuse if you do not know what they contain.")
        if promote:
            tests = subject["tests"]
            lines.append("Tests passed on a copy" + (", without network access:" if tests["network_isolated"]
                                                     else ", but NETWORK ACCESS WAS NOT BLOCKED:"))
            for item in tests["commands"]:
                lines += [f"{argv(item['argv'])} exit code {item['returncode']}", *quoted(item["output_end"][-300:])]
            check = subject.get("health_check")
            lines.append(f"Health check after the change: {argv(check)}" if check else "Health check after the change: none")
            lines.append(subject["if_it_fails"])
    lines.append(f"Content hash: {subject['content_hash']}")
    text = "\n".join(lines)
    if len(text) > MAX_APPROVAL_TEXT:
        raise ValueError("This change is too long for a person to review in one step. Split it into smaller patches.")
    return text


def _register_writer_tools(runtime: Any, socket_path: str) -> None:
    from app.services.mcp_human_approval import current_human_approval
    from app.services.social.tools import model_safe
    from app.services.tool_models import CoreToolDefinition
    from app.services.vps_access import writer_client

    identifier = {"type": "string", "minLength": 1, "maxLength": 64}
    route = {"project_id": {"type": "string", "maxLength": 128,
                            "description": "Lynewright project whose Telegram reviewer gets the approval request."}}

    def send(actor: Any, operation: str, args: dict[str, Any]) -> Any:
        try:
            response = writer_client.request(socket_path, operation, _identity(actor), args)
        except Exception as exc:
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            return {"error": code, "message": explain(code)}
        if not response.get("ok"):
            code = str(response.get("code") or "writer_unavailable")
            return {"error": code, "message": model_safe(response["message"]) if response.get("message") else explain(code)}
        return model_safe(response["data"])

    def simple(operation: str) -> Any:
        return lambda actor, args: send(actor, operation, _given(args))

    def prepare_action(actor: Any, args: dict[str, Any]) -> Any:
        params = {"image": args["image"]} if args.get("image") else {}
        return send(actor, "service.prepare_action", {
            "project": args["project"], "service": args["service"], "action": args["action"], "params": params})

    def approved(name: str) -> Any:
        operation, key = _APPROVED_OPERATIONS[name]

        def handler(actor: Any, args: dict[str, Any]) -> Any:
            request = {key: args[key]}
            approval = current_human_approval() or {}
            if approval.get("decision") == "approve":
                request["approval"] = {
                    "approved_by": str(approval.get("approved_by") or ""), "scope": str(approval.get("scope") or ""),
                    "decision_id": str(approval.get("decision_id") or ""), "approved_at": approval.get("approved_at"),
                    "content_hash": str((approval.get("approval_subject") or {}).get("content_hash") or ""),
                    **({"signature": str(approval["signature"])} if approval.get("signature") else {})}
            return send(actor, operation, request)
        return handler

    changes = {"type": "array", "minItems": 1, "maxItems": 20, "items": _OBJECT | {
        "required": ["path", "expected_sha256"], "properties": {
            "path": _PATH,
            "expected_sha256": {"type": "string", "pattern": "^(absent|[0-9a-f]{64})$",
                                "description": "sha256 from vps.files.read, or absent for a new file."},
            "new_content": {"type": "string", "description": "The complete new text of the file."},
            "edits": {"type": "array", "minItems": 1, "maxItems": 100, "items": _OBJECT | {
                "required": ["old_text", "new_text"], "properties": {
                    "old_text": {"type": "string", "minLength": 1}, "new_text": {"type": "string"}}},
                "description": "Exact replacements. Each old_text must occur once. Use this instead of new_content "
                               "for existing files, so that hidden secrets stay untouched."}}}}
    tools = [
        ("vps.patch.prepare", "vps:write", "Prepare a file change on the server. Nothing is written to the project. "
         "Give each file's current sha256 and either edits or new_content.", simple("patch.prepare"),
         {"required": ["project", "changes"], "properties": {"project": _PROJECT, "changes": changes}}, "write"),
        ("vps.patch.test", "vps:write", "Run the project's own tests on a private copy with the change applied. "
         "Only the server's policy decides which tests run.", simple("patch.test"),
         {"required": ["prepared_id"], "properties": {"prepared_id": identifier}}, "write"),
        ("vps.patch.promote", "vps:write", "Write a tested change to the real files after a person approves it.",
         approved("vps.patch.promote"),
         {"required": ["prepared_id"], "properties": {"prepared_id": identifier, **route}}, "approved"),
        ("vps.patch.rollback", "vps:write", "Put the old files of a promoted change back after a person approves it.",
         approved("vps.patch.rollback"),
         {"required": ["change_id"], "properties": {"change_id": identifier, **route}}, "approved"),
        ("vps.patch.get", "vps:read", "Read the state, difference and test results of one patch (prepared_id or change_id).",
         simple("patch.get"), {"required": ["patch_id"], "properties": {"patch_id": identifier}}, "read"),
        ("vps.patch.list", "vps:read", "List recent patches, and what this server allows: writable folders and managed services.",
         simple("patch.list"), {"properties": {"project": _PROJECT, "limit": {"type": "integer", "minimum": 1, "maximum": 100}}}, "read"),
        ("vps.service.prepare_action", "vps:service", "Prepare a restart, or an update to an image pinned by digest, of one "
         "allowed service. Nothing runs yet.", prepare_action,
         {"required": ["project", "service", "action"], "properties": {
             "project": _PROJECT, "service": _SERVICE, "action": {"type": "string", "enum": ["restart", "update_image"]},
             "image": {"type": "string", "maxLength": 512, "description": "Only for update_image: name@sha256:digest."}}}, "write"),
        ("vps.service.apply_approved_action", "vps:service", "Run one prepared service action after a person approves it.",
         approved("vps.service.apply_approved_action"),
         {"required": ["action_id"], "properties": {"action_id": identifier, **route}}, "approved"),
        ("vps.service.get_action", "vps:read", "Read the state and result of one service action.",
         simple("service.get_action"), {"required": ["action_id"], "properties": {"action_id": identifier}}, "read"),
    ]
    for name, capability, description, handler, schema, kind in tools:
        runtime.register_tool(CoreToolDefinition(
            name=name, capability=capability, description=description, handler=handler, input_schema=_OBJECT | schema,
            read_only=kind == "read", destructive=kind == "approved",
            risk_class={"read": "READ_ONLY", "write": "SAFE_OPERATION", "approved": "DESTRUCTIVE"}[kind],
        ))


def register_vps_tools(runtime: Any) -> None:
    writer_socket = _writer_socket()
    _register_reader_tools(runtime)
    if writer_socket:
        _register_writer_tools(runtime, writer_socket)


def _register_reader_tools(runtime: Any) -> None:
    socket_path = os.getenv("LYNEWRIGHT_VPS_READER_SOCKET", "").strip()
    if not socket_path:
        return

    from app.services.vps_access.reader_client import request

    def call(actor: Any, operation: str, args: dict[str, Any]) -> Any:
        response = request(socket_path, operation, _identity(actor), _given(args))
        if not response.get("ok"):
            code = str(response.get("code") or "reader_unavailable")
            result = {"error": code, "message": explain(code), "environment": response.get("environment")}
            if "freshness" in response:
                result["freshness"] = response["freshness"]
            return result
        data = response.get("data", {})
        if isinstance(data, dict):
            data.setdefault("environment", response.get("environment"))
        return data

    schemas = [
        ("vps.projects.list", "List allowlisted VPS projects and their environments.", "projects.list", _OBJECT),
        ("vps.files.list", "List names, kinds, and sizes in an allowlisted project.", "files.list",
         _OBJECT | {"required": ["project"], "properties": {"project": _PROJECT,
             "prefix": {"type": "string", "maxLength": 2048}, "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}}),
        ("vps.files.read", "Read bounded text from one allowlisted project file.", "files.read",
         _OBJECT | {"required": ["project", "path"], "properties": {"project": _PROJECT, "path": _PATH,
             "offset": {"type": "integer", "minimum": 0}, "length": {"type": "integer", "minimum": 1}}}),
        ("vps.files.search", "Search text in one allowlisted project.", "files.search",
         _OBJECT | {"required": ["project", "query"], "properties": {"project": _PROJECT,
             "query": {"type": "string", "minLength": 1, "maxLength": 256},
             "prefix": {"type": "string", "maxLength": 2048},
             "limit": {"type": "integer", "minimum": 1, "maximum": 10000}}}),
        ("vps.logs.tail", "Read sanitized logs from an allowlisted service spool.", "logs.tail",
         _OBJECT | {"required": ["project", "service"], "properties": {"project": _PROJECT,
             "service": _SERVICE, "lines": {"type": "integer", "minimum": 1, "maximum": 1000}}}),
        ("vps.services.inspect", "Read allowlisted service metadata from the spool.", "services.inspect",
         _OBJECT | {"required": ["project", "service"], "properties": {"project": _PROJECT, "service": _SERVICE}}),
        ("vps.resources.snapshot", "Read sanitized host resource metadata from the spool.", "resources.snapshot", _OBJECT),
    ]
    for name, description, operation, schema in schemas:
        _register(runtime, name, description,
                  lambda actor, args, op=operation: call(actor, op, args), schema)


__all__ = ["register_vps_tools", "vps_approval_subject", "vps_approval_text", "vps_mode"]
