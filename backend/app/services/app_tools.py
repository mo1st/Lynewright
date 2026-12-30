"""Assistant tools for apps and ideas: apps.* and ideas.*.

An assistant may look at a program, write its files and propose how it runs. A person decides whether
it is built and started, and whether an app is deleted. The answers are short and end with the next step.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

from app.services.apps import ANSWERS, Apps
from app.services.credential_access import acts_for_server_admin
from app.services.mcp_human_approval import current_human_approval
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformConflictError, PlatformOperationError, PlatformValidationError

APP_APPROVAL_TOOL_NAMES = frozenset({"apps.approve", "apps.delete", "apps.call", "ideas.accept"})
APP_TOOL_NAMES = APP_APPROVAL_TOOL_NAMES | {
    "apps.languages", "apps.list", "apps.get", "apps.create", "apps.change_plan", "apps.read_files", "apps.write_files",
    "apps.start", "apps.stop", "apps.restart", "apps.rollback", "apps.logs", "apps.call", "apps.connect", "apps.open",
    "ideas.start", "ideas.get", "ideas.answer",
}
# These carry whole files, so they may be larger than an ordinary call.
APP_FILE_TOOL_NAMES = frozenset({"apps.create", "apps.write_files"})
_NEXT = {
    "draft": "Answer the open questions with apps.change_plan.",
    "waiting_for_approval": "Tell the person what the app is and may reach, then call apps.approve with version_id, plan_sha256 and source_sha256 of next_version.",
    "queued": "Read apps.get again in a minute.", "building": "Building takes minutes. Read apps.get again in a minute.",
    "starting": "Read apps.get again in a moment.", "running": "Use apps.open for the page, apps.call for a request, or apps.connect to use it in lines.",
    "failed": "Read error and log_tail, repair with apps.write_files or apps.change_plan, then ask for approval again.",
    "stopped": "apps.start starts it again.", "unhealthy": "Read apps.logs.", "waiting_to_restart": "Read apps.logs.",
}


def _scope(actor: CapabilityActor, args: dict[str, Any]) -> tuple[str, str]:
    from app.services.assistant_tools import _project

    return _project(actor, str(args.get("project_id") or ""))


def needs_a_person(name: str, arguments: dict[str, Any]) -> bool:
    """A request that only reads needs nobody. It must not look like reading either: no content, and no header that names another kind."""
    if name != "apps.call":
        return name in APP_APPROVAL_TOOL_NAMES
    headers = arguments.get("headers") if isinstance(arguments.get("headers"), dict) else {}
    return (str(arguments.get("method") or "GET").upper() not in {"GET", "HEAD"} or arguments.get("body") is not None
            or any("method" in str(key).lower() for key in headers))


def _call_subject(apps: Apps, app_id: str, project_id: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Exactly this request to exactly this version, with the app. A command app also with what its commands do now."""
    app = apps.get(app_id, project_id=project_id)
    current = next((item for item in app["versions"] if item["in_use"]), None)
    if current is None:
        raise PlatformConflictError(f"{app['name']} was not started yet.")

    def digest(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")).hexdigest()

    path, query = str(arguments.get("path") or "/"), arguments.get("query") or {}
    return {
        "app_id": app["id"], "version_id": current["id"], "method": str(arguments.get("method") or "GET").upper(),
        "path": path + (f"{'&' if '?' in path else '?'}{urlencode(query, doseq=True)}" if query else ""),
        "body_sha256": digest(arguments.get("body")), "headers_sha256": digest(arguments.get("headers") or {}),
        **({"commands_sha256": digest(current["commands"])} if app["kind"] == "command" else {}),
    }, app


def _started_words(app: dict[str, Any], path: str) -> list[str]:
    """For a request that starts a command: everything that it starts, and whether that is still what was approved."""
    from execution_contracts.apps import AppCommand, AppPlan

    from app.services.apps_words import command_words, cut

    current = next((item for item in app["versions"] if item["in_use"]), None)
    # Read as the computer reads it (``command_jobs``): ``//jobs/show/`` starts ``show`` too.
    parts = [unquote(part) for part in urlsplit(path).path.strip("/").split("/")]
    if current is None or app["kind"] != "command" or parts[0] != "jobs" or len(parts) != 2:
        return []
    name = parts[1]
    found = next((item for item in current["commands"] if item.get("id") == name and item.get("enabled", True)), None)
    if found is None:
        return ["Starts: nothing that is known. The app has no such command now."]
    words = command_words(AppPlan.model_validate(current["plan"]), AppCommand.model_validate(found))
    return [f"Starts: {cut(words, 1500)}",
            *(["⚠️ This command was changed or added after this version of the app was approved."] if name in current["changed_commands"] else [])]


def call_lines(app: dict[str, Any], subject: dict[str, Any], arguments: dict[str, Any]) -> list[str]:
    """The request as a person can judge it. What was left out is counted."""
    from app.services.apps_words import cut, fitted

    body, headers = arguments.get("body"), arguments.get("headers") or {}
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False) if body is not None else ""
    return [f"App: {cut(app['name'], 80)}", f"Request: {subject['method']} {cut(subject['path'], 600)}", *_started_words(app, subject["path"]),
            f"Content: {cut(' '.join(text.split()), 1200) if text else 'none'}",
            *([f"Headers: {fitted((f'{key}: {value}' for key, value in sorted(headers.items())), separator='; ')}"] if headers else [])]


def approval_request(store: Any, actor: CapabilityActor, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """(project_id, subject, prompt) from the state of this moment. Refuses what could not be done after a yes."""
    if name not in APP_APPROVAL_TOOL_NAMES:
        raise PlatformValidationError("Not an approval tool of apps.")
    tenant_id, project_id = _scope(actor, arguments)
    if name == "ideas.accept":
        from app.services import ideas

        subject, lines = ideas.approval_request(store, tenant_id=tenant_id, project_id=project_id, idea_id=str(arguments.get("idea_id") or ""))
        return project_id, subject, "\n".join(["Accept this idea?", "", *lines])
    apps, app_id = Apps(store, tenant_id=tenant_id, server_admin=acts_for_server_admin(store, actor)), str(arguments.get("app_id") or "")
    if name == "apps.call":
        subject, app = _call_subject(apps, app_id, project_id, arguments)
        return project_id, subject, "\n".join(["Send this request to an app?", "", *call_lines(app, subject, arguments), "",
                                               f"Content hash: {subject['body_sha256']}"])
    if name == "apps.delete":
        app = apps.get(app_id, project_id=project_id)
        subject = {"app_id": app["id"], "name": app["name"], "remove_data": bool(arguments.get("remove_data"))}
        return project_id, subject, "\n".join(["Delete this app?", "", *delete_lines(app, subject["remove_data"])])
    found = apps.approval(app_id, project_id=project_id, version_id=str(arguments.get("version_id") or ""),
                          plan_hash=str(arguments.get("plan_sha256") or ""), source_hash=str(arguments.get("source_sha256") or ""))
    return project_id, found["subject"], "\n".join([
        "Build and start this app?", "", *approve_lines(found), "",
        f"Plan: {found['subject']['plan_sha256']}", f"Files: {found['subject']['source_sha256']}"])


def approve_lines(found: dict[str, Any]) -> list[str]:
    """What a person reads before a yes: the server's own facts first, what others wrote after them."""
    from app.services.clear_messages import short

    return [
        f"App: {short(found['name'], 80)}{f' (version {found["number"]})' if found['number'] > 1 else ''}",
        f"From: {short(found['source'], 200)}", f"Runs on: {short(found['runs_on'], 100)}", "",
        *(f"• {short(line, 400)}" for line in found["facts"]),
        *(f"⚠️ {short(line, 300)}" for line in found["warnings"][:4]),
        *([f"⚠️ {len(found['warnings']) - 4} more notes are on the page of the app."] if len(found["warnings"]) > 4 else []),
        *(["", f"What it is (written by its author or the assistant): {short(found['about'], 400)}"] if found["about"] else []),
    ]


def delete_lines(app: dict[str, Any], remove_data: bool) -> list[str]:
    from app.services.clear_messages import short

    return [f"App: {short(app['name'], 80)}", f"Now: {short(app['state_text'], 200)}", "",
            "Its stored data is deleted too and cannot be restored." if remove_data else "Its stored data stays on the computer that ran it.",
            *(["Lines that use it stop working."] if app["integration_id"] else [])]


def _approved_by(name: str, subject: dict[str, Any]) -> str:
    approval = current_human_approval()
    if not approval or approval.get("decision") != "approve":
        raise PlatformOperationError("A person has to approve this in the assistant's app or in Telegram.")
    if approval.get("approval_subject") != subject:
        raise PlatformConflictError("The app changed while the approval was open. Look at it again and ask again.")
    # The approval form of an app names the connection it came through. The yes itself is a person's.
    return f"person ({approval.get('approved_by') or 'approval'})"


def _short(app: dict[str, Any]) -> dict[str, Any]:
    """One app without what an assistant does not need every time."""
    newest = app["versions"][0]
    shown = [item for item in app["versions"] if item is newest or item["in_use"]]
    keys = {"id", "slug", "name", "about", "source", "state", "state_text", "kind", "language", "helper", "open_mode", "can_open", "integration_id",
            "connection_outdated", "current_version", "next_version"}
    state = newest["state"] if app["next_version"] else app["state"]
    return {key: value for key, value in app.items() if key in keys} | {
        "versions": [{key: value for key, value in item.items() if value not in ("", None, [], {}) and key != "command_lines"
                      and not (key == "log_tail" and item["state"] != "failed")} for item in shown],
        "older_versions": [{"id": item["id"], "number": item["number"], "can_start": item["can_start"]} for item in app["versions"] if item not in shown],
        "events": app["events"][:8], "next": _NEXT.get(state, ""),
    }


def register_app_tools(runtime: Any) -> None:
    from app.services.assistant_tools import _actor_label, _tool

    def service(actor: CapabilityActor, args: dict[str, Any]) -> tuple[Apps, dict[str, str]]:
        tenant_id, project_id = _scope(actor, args)
        return Apps(runtime.store, tenant_id=tenant_id), {"project_id": project_id}

    def for_admin(actor: CapabilityActor, args: dict[str, Any]) -> tuple[Apps, dict[str, str]]:
        """For a plan and its approval: the assistant of a server administrator may name each stored credential.

        Starting is not among them. An assistant alone must not let another computer have credentials.
        """
        tenant_id, project_id = _scope(actor, args)
        return Apps(runtime.store, tenant_id=tenant_id, server_admin=acts_for_server_admin(runtime.store, actor)), {"project_id": project_id}

    def languages(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        return {"languages": service(actor, args)[0].languages()}

    def listed(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        keys = ("id", "name", "about", "state", "state_text", "kind", "language", "integration_id", "can_open")
        helpers = apps.helpers(**project)
        return {"apps": [{key: item[key] for key in keys} for item in apps.list(**project)["apps"]],
                "ready_to_run": helpers["ready"], **({"message": helpers["message"]} if helpers["message"] else {})}

    def get(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return _short(apps.get(args["app_id"], **project))

    def create(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return _short(apps.create(name=args["name"], about=args.get("about") or "", source=args["source"], actor=_actor_label(actor), **project))

    def change_plan(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = for_admin(actor, args)
        return _short(apps.change_plan(args["app_id"], changes=args.get("changes"), answers=args.get("answers"), commands=args.get("commands"),
                                       actor=_actor_label(actor), by_assistant=True, **project))

    def read_files(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        if not args.get("paths"):
            found = apps.read_files(args["app_id"], paths=[], version_id=args.get("version_id") or "", **project)
            return {key: value for key, value in found.items() if key not in {"files", "left_out"}}
        found = apps.read_files(args["app_id"], paths=args["paths"], version_id=args.get("version_id") or "", **project)
        return {key: value for key, value in found.items() if key != "list"}

    def write_files(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return _short(apps.write_files(args["app_id"], files=args["files"], actor=_actor_label(actor), **project))

    def approve(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        project_id, subject, _ = approval_request(runtime.store, actor, "apps.approve", args)
        by = _approved_by("apps.approve", subject)
        apps, _project = for_admin(actor, args)
        return _short(apps.approve(subject["app_id"], project_id=project_id, version_id=subject["version_id"], plan_hash=subject["plan_sha256"],
                                   source_hash=subject["source_sha256"], commands_hash=subject["commands_sha256"], helper_id=subject["helper_id"], actor=by))

    def delete(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        project_id, subject, _ = approval_request(runtime.store, actor, "apps.delete", args)
        by = _approved_by("apps.delete", subject)
        return service(actor, args)[0].delete(subject["app_id"], project_id=project_id, remove_data=subject["remove_data"], actor=by)

    def run(action: str) -> Any:
        def act(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
            apps, project = service(actor, args)
            return _short(getattr(apps, action)(args["app_id"], actor=_actor_label(actor), **project))
        return act

    def rollback(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return _short(apps.rollback(args["app_id"], version_id=args["version_id"], actor=_actor_label(actor), **project))

    def logs(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return apps.logs(args["app_id"], lines=args.get("lines") or 100, **project)

    def call(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        if needs_a_person("apps.call", args):
            _approved_by("apps.call", approval_request(runtime.store, actor, "apps.call", args)[1])
        apps, project = service(actor, args)
        return apps.call(args["app_id"], method=args.get("method") or "GET", path=args.get("path") or "/", query=args.get("query"),
                         headers=args.get("headers"), body=args.get("body"), timeout_seconds=args.get("timeout_seconds"), **project)

    def connect(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return apps.connect(args["app_id"], actor=_actor_label(actor), **project)

    def opened(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        apps, project = service(actor, args)
        return apps.open(args["app_id"], actor=_actor_label(actor), **project) | {
            "next": "Give this address to the person now. It works once and only for a short time."}

    project = {"project_id": {"type": "string", "description": "Optional. Leave out for your default project; assistant.context lists yours."}}
    app_id = {"app_id": {"type": "string", "pattern": "^app_[a-f0-9]{24}$", "description": "App ID from apps.list."}}
    version_id = {"type": "string", "pattern": "^apv_[a-f0-9]{24}$", "description": "Version ID from apps.get."}
    digest = {"type": "string", "pattern": "^[a-f0-9]{64}$"}

    def schema(required: tuple[str, ...] = (), **properties: Any) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False, "required": list(required), "properties": {**project, **properties}}

    of_app = schema(("app_id",), **app_id)
    source = {"type": "object", "additionalProperties": False, "required": ["kind"], "properties": {
        "kind": {"type": "string", "enum": ["github", "starter", "files"]},
        "url": {"type": "string", "maxLength": 2048, "description": "github: address of a public repository."},
        "ref": {"type": "string", "maxLength": 200, "description": "github: branch, tag or commit; default: the main branch."},
        "id": {"type": "string", "maxLength": 80, "description": "starter: its ID."},
        "answers": {"type": "object", "description": "starter: answers to its questions."},
        "files": {"type": "object", "maxProperties": 400, "additionalProperties": {"type": "string"}, "description": "files: {path: text}."},
    }, "description": "Where the program comes from: a public GitHub repository, a starter of Lynewright, or files that you write."}

    look, prepare, deploy = "integrations:discover", "connections:request-setup", "integrations:deploy"
    for name, capability, description, handler, inputs, read_only, destructive in (
        ("apps.languages", look, "Programming languages that Lynewright can build and run as an app.", languages, schema(), True, False),
        ("apps.list", look, "Apps of the project: programs that Lynewright runs in their own containers. Also says whether a computer is ready to run one.",
         listed, schema(), True, False),
        ("apps.get", look, "One app: its state, plan, versions, last events and the next sensible step. Building goes on in the background; call this again to follow it.",
         get, of_app, True, False),
        ("apps.create", prepare, "Make an app from a public GitHub repository, a starter, or files that you write. Finds the language and proposes a plan: how it is built, "
         "what it may reach and its limits. Nothing is built or started before a person approves (apps.approve). A web program must listen on 0.0.0.0 and the port in PORT.",
         create, schema(("name", "source"), name={"type": "string", "minLength": 1, "maxLength": 80, "description": "Name people see."},
                        about={"type": "string", "maxLength": 2000, "description": "What it does, in one or two plain sentences."}, source=source), False, False),
        ("apps.change_plan", prepare, "Change parts of the plan of an app (for example hosts, environment, secrets, limits, argv, port), answer its open questions, or set the "
         "commands of a command-line app. Passwords and keys belong into secrets as {name, credential_ref}, never into environment. A changed plan and changed commands need "
         "a new approval; the running version stays as it is until then.",
         change_plan, schema(("app_id",), **app_id, changes={"type": "object", "maxProperties": 32, "description": "Parts of the plan as in apps.get, for example {\"hosts\": [\"api.example.com\"]}."},
                             answers={"type": "object", "additionalProperties": False, "properties": {key: {} for key in sorted(ANSWERS)},
                                      "description": "Answers to the questions of the version, by their field."},
                             commands={"type": "array", "maxItems": 64, "items": {"type": "object"}, "description": "The complete new list of commands, in the form of apps.get."}), False, False),
        ("apps.read_files", prepare, "Without paths: the list of source files of an app. With paths: their text.", read_files,
         schema(("app_id",), **app_id, version_id=version_id, paths={"type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 1024}, "description": "Files to read."}), True, False),
        ("apps.write_files", prepare, "Change, add or remove source files of an app. Send each file with its complete new text, or null to remove it. "
         "This makes a new draft that needs approval; the running version stays until the new one works.", write_files,
         schema(("app_id", "files"), **app_id, files={"type": "object", "minProperties": 1, "maxProperties": 400, "additionalProperties": {"type": ["string", "null"]},
                                                      "description": "{path: complete new text, or null}."}), False, False),
        ("apps.approve", "integrations:approve-deployment", "Ask a person to approve building and starting exactly this version of an app: this plan and these files. "
         "You cannot approve it yourself. After the yes it is built, tested and started, and it replaces the running version only when it works.", approve,
         schema(("app_id", "version_id", "plan_sha256", "source_sha256"), **app_id, version_id=version_id,
                plan_sha256=digest | {"description": "plan_sha256 of this version, from apps.get."},
                source_sha256=digest | {"description": "source_sha256 of this version, from apps.get."}), False, True),
        ("apps.start", deploy, "Start an approved app that is stopped.", run("start"), of_app, False, False),
        ("apps.stop", deploy, "Stop an app. Its data and versions stay.", run("stop"), of_app, False, True),
        ("apps.restart", deploy, "Restart a running app. Requests that it works on at that moment are lost.", run("restart"), of_app, False, True),
        ("apps.rollback", deploy, "Go back to an earlier version that a person approved before.", rollback,
         schema(("app_id", "version_id"), **app_id, version_id=version_id), False, True),
        ("apps.delete", deploy, "Ask a person to approve deleting an app. Its stored data stays unless remove_data is true.", delete,
         schema(("app_id",), **app_id, remove_data={"type": "boolean", "default": False, "description": "true also deletes everything the app stored."}), False, True),
        ("apps.logs", prepare, "The last lines that an app wrote.", logs,
         schema(("app_id",), **app_id, lines={"type": "integer", "minimum": 1, "maximum": 2000, "default": 100, "description": "How many of the last lines."}), True, False),
        ("apps.call", deploy, "Send one HTTP request to a running app of this project, for example to test it. It reaches only the app itself. "
         "GET and HEAD without a body run at once; every other request changes something, so a person approves exactly this request first. "
         "A request that got no answer may still have worked; do not repeat it blindly.", call,
         schema(("app_id",), **app_id, method={"type": "string", "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"], "default": "GET", "description": "What kind of request; GET only reads."},
                path={"type": "string", "maxLength": 4096, "pattern": "^/", "default": "/", "description": "Address inside the app, for example /api/items."},
                query={"type": "object", "maxProperties": 64, "description": "Values for the address, as {name: value}."},
                headers={"type": "object", "maxProperties": 24, "additionalProperties": {"type": "string", "maxLength": 4000}, "description": "Extra headers. Never put a stored password here."},
                body={"description": "Text, or a JSON value."},
                timeout_seconds={"type": "integer", "minimum": 1, "maximum": 300, "description": "How long to wait for the answer."}), False, True),
        ("apps.connect", deploy, "Make a running app a tool for lines and assistants: finds its OpenAPI or MCP description, or the commands of a command-line app. "
         "Each operation still needs the usual approval of a person. After a new version, says what changed.", connect, of_app, False, False),
        ("apps.open", deploy, "A web address that opens the page of a running app once.", opened, of_app, False, False),
    ):
        _tool(runtime, name, capability, description, handler, inputs, read_only=read_only, destructive=destructive)
    _register_idea_tools(runtime, schema)


def _register_idea_tools(runtime: Any, schema: Any) -> None:
    from app.services.assistant_tools import _actor_label, _tool

    def service(actor: CapabilityActor, args: dict[str, Any]) -> tuple[Any, dict[str, str]]:
        from app.services import ideas

        tenant_id, project_id = _scope(actor, args)
        return ideas.Ideas(runtime.store, tenant_id=tenant_id), {"project_id": project_id}

    def start(actor: CapabilityActor, args: dict[str, Any]) -> Any:
        ideas, project = service(actor, args)
        return ideas.start(text=args["text"], starter=args.get("starter") or "", answers=args.get("answers"), actor=_actor_label(actor), **project)

    def get(actor: CapabilityActor, args: dict[str, Any]) -> Any:
        ideas, project = service(actor, args)
        return ideas.get(args["idea_id"], **project)

    def answer(actor: CapabilityActor, args: dict[str, Any]) -> Any:
        ideas, project = service(actor, args)
        return ideas.answer(args["idea_id"], answers=args["answers"], actor=_actor_label(actor), **project)

    def accept(actor: CapabilityActor, args: dict[str, Any]) -> Any:
        _, subject, _ = approval_request(runtime.store, actor, "ideas.accept", args)
        by = _approved_by("ideas.accept", subject)
        ideas, project = service(actor, args)
        return ideas.accept(args["idea_id"], proposal_sha256=subject["proposal_sha256"], source_sha256=subject["source_sha256"], actor=by, **project)

    idea = {"idea_id": {"type": "string", "pattern": "^idea_[a-z0-9]{8,64}$", "description": "Idea ID from ideas.start."}}
    for name, capability, description, handler, inputs, read_only, destructive in (
        ("ideas.start", "connections:request-setup", "Turn one sentence of a person (\"I want customers to book a time\") into a proposal in plain words, or into questions for them. "
         "Nothing is built yet.", start, schema(("text",), text={"type": "string", "minLength": 3, "maxLength": 4000, "description": "The wish in the person's own words."},
         starter={"type": "string", "maxLength": 80, "description": "Optional: the ready-made product that fits, by its ID from an earlier answer."},
         answers={"type": "object", "maxProperties": 64, "description": "Optional, with starter: {question id: answer}."}), False, False),
        ("ideas.get", "integrations:discover", "One idea: its proposal, questions, checks and what comes next.", get, schema(("idea_id",), **idea), True, False),
        ("ideas.answer", "connections:request-setup", "Give the person's answers to the questions of an idea.", answer,
         schema(("idea_id", "answers"), **idea, answers={"type": "object", "maxProperties": 64, "description": "{question id: answer}. {\"starter\": id} chooses another suggestion."}), False, False),
        ("ideas.accept", "integrations:approve-deployment", "Ask a person to accept the proposal of an idea, so that it is built and started. You cannot accept it yourself.",
         accept, schema(("idea_id",), **idea), False, True),
    ):
        _tool(runtime, name, capability, description, handler, inputs, read_only=read_only, destructive=destructive)
