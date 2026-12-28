"""The only unit that may talk to the service manager. It runs one approved action per connection.

It takes no command from its caller. It rebuilds every argv from its own copy of the root-owned policy, compares the
result with what the person approved, checks the approval again, and refuses an action id it has already run.
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import re
import socket
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

from app.services.vps_access.approvals import ApprovalGate, configured_key
from app.services.vps_access.audit import AuditLog
from app.services.vps_access.command_runner import run_bounded
from app.services.vps_access.guard import AccessDenied
from app.services.vps_access.policy import AccessPolicy, load_policy
from app.services.vps_access.redaction import redact_text
from app.services.vps_access.service_actions import ACTION_TTL_SECONDS, current_image, execute_plan, service_subject
from app.services.vps_access.wire import activated_socket, call, parse, public_error, request_id, serve_one

MAX_REQUEST_BYTES = 128 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
COMMAND_SECONDS = 120
RUN_SECONDS = 900
OPERATIONS = {"inspect_image": ({"project", "service"}, set()), "run": ({"subject", "approval"}, set())}
_ACTION_ID = re.compile(r"^vpsa_[0-9a-f]{24}$")
_CHANGE_ID = re.compile(r"^(?:vpsc_[0-9a-f]{24})?$")


class ActionsServer:
    def __init__(self, policy: AccessPolicy, db: sqlite3.Connection, *, key: bytes | None = None,
                 run: Callable[..., Any] = run_bounded, now: Callable[[], float] = time.time,
                 settle_seconds: float = 5, sleep: Callable[[float], None] = time.sleep) -> None:
        self.policy, self.db, self.run, self.now = policy, db, run, now
        self.settle_seconds, self.sleep = settle_seconds, sleep
        self.audit = AuditLog(db, now=now)
        self.gate = ApprovalGate(db, key=key, now=now)
        db.execute("CREATE TABLE IF NOT EXISTS vps_actions_run (action_id TEXT PRIMARY KEY, started_at REAL NOT NULL)")

    def _command(self, argv: list[str]) -> dict[str, Any]:
        env = {key: os.environ[key] for key in (
            "PATH", "HOME", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "CONTAINER_HOST") if key in os.environ}
        try:
            done = self.run(argv, cwd="/", env=env, timeout=COMMAND_SECONDS)
            return {"argv": argv, "returncode": int(done.returncode), "stdout": redact_text(done.stdout)[0],
                    "stderr": redact_text(done.stderr)[0], "passed": int(done.returncode) == 0}
        except Exception as exc:
            return {"argv": argv, "returncode": None, "stdout": "", "stderr": "", "passed": False,
                    "error": type(exc).__name__}

    def handle(self, raw: bytes, uid: int = 0, pid: int = 0) -> dict[str, Any]:
        base = {"v": 1, "id": request_id(raw)}
        operation, project, target = "invalid", "*", ""
        try:
            request = parse(raw, OPERATIONS, actor=False)
            operation, args = request["op"], request["args"]
            if operation == "inspect_image":
                found = self._project(args["project"])
                project, target = found.project_id, str(args["service"])[:128]
                if args["service"] not in found.managed_services:
                    raise AccessDenied("service_not_allowed")
                data: dict[str, Any] = {"image": current_image(args["service"], self._command)}
            else:
                subject = args["subject"]
                found = self._project(subject.get("project") if isinstance(subject, dict) else None)
                project, target = found.project_id, str(subject.get("action_id"))[:128]
                data = self._approved(found, subject, args["approval"])
            code, message = "ok", ""
        except Exception as exc:
            code, message = public_error(exc)
            data = {}
        self.audit.record(actor=f"peer_uid:{uid}", tool="vps.actions." + operation, project_id=project, target=target,
                          outcome=code, detail={"peer_pid": pid, "success": data.get("success"),
                                                "recovered": data.get("recovered")})
        logging.info("audit head sequence=%s hash=%s", *self.audit.head())
        return {**base, "ok": code == "ok", "code": code, "message": message, "data": data if code == "ok" else None}

    def _project(self, project_id: Any):
        found = self.policy.projects.get(project_id) if isinstance(project_id, str) else None
        if found is None:
            raise AccessDenied("unknown_project")
        return found

    def _approved(self, project: Any, subject: dict[str, Any], approval: Any) -> dict[str, Any]:
        action_id, prepared_at = subject.get("action_id"), subject.get("prepared_at")
        if (not isinstance(action_id, str) or not _ACTION_ID.fullmatch(action_id)
                or type(prepared_at) not in {int, float} or not math.isfinite(prepared_at)
                or not isinstance(subject.get("last_change_id"), str) or not _CHANGE_ID.fullmatch(subject["last_change_id"])
                or not all(isinstance(subject.get(key), str) for key in ("service", "action", "previous_image", "prepared_by"))):
            raise AccessDenied("invalid_request")
        expected = service_subject(project, {
            "action_id": action_id, "service": subject["service"], "action": subject["action"],
            "params": subject.get("params"), "previous_image": subject["previous_image"],
            "last_change_id": subject["last_change_id"], "prepared_by": subject["prepared_by"],
            "prepared_at": prepared_at, "expires_at": prepared_at + ACTION_TTL_SECONDS,
        })
        if expected != subject:
            raise AccessDenied("policy_changed", "The approved action does not match this server's policy.")
        checked = self.gate.check(scope="vps.service.apply_approved_action:" + action_id, subject=expected,
                                  approval=approval, required=project.approval == "human")
        try:
            with self.db:
                self.db.execute("INSERT INTO vps_actions_run VALUES(?,?)", (action_id, float(self.now())))
        except sqlite3.IntegrityError as exc:
            raise AccessDenied("action_already_used") from exc
        self.gate.spend(checked)
        self.audit.record(actor=checked["approved_by"], tool="vps.actions.run", project_id=project.project_id,
                          target=action_id, outcome="starting", detail={
                              "service": expected["service"], "action": expected["action"],
                              "decision_id": checked["decision_id"], "content_hash": expected["content_hash"]})
        return execute_plan(expected, self._command, settle_seconds=self.settle_seconds, sleep=self.sleep)


def actions_client(socket_path: str) -> tuple[Callable[..., dict[str, Any]], Callable[[str, str], str]]:
    """The ``executor`` and ``inspector`` callables for ServiceActions."""
    def send(operation: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
        response = call(socket_path, {"op": operation, "args": args}, max_request=MAX_REQUEST_BYTES,
                        max_response=MAX_RESPONSE_BYTES, timeout=timeout, unavailable="actions_unavailable")
        if response.get("ok") is not True:
            raise AccessDenied(str(response.get("code") or "actions_unavailable")[:80], str(response.get("message") or ""))
        return response["data"]

    def execute(*, subject: dict[str, Any], approval: dict[str, Any]) -> dict[str, Any]:
        return send("run", {"subject": subject, "approval": approval}, RUN_SECONDS + 60)

    def inspect(project: str, service: str) -> str:
        return str(send("inspect_image", {"project": project, "service": service}, 60)["image"])

    return execute, inspect


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", required=True)
    parser.add_argument("--allow-peer-uid", type=int, action="append", required=True)
    parser.add_argument("--settle-seconds", type=float, default=5)
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        raise RuntimeError("the action unit must not run as root")
    path = Path(os.environ["STATE_DIRECTORY"]) / "actions.sqlite3"
    db = sqlite3.connect(path, timeout=10)
    os.chmod(path, 0o600)
    server = ActionsServer(load_policy(args.policy), db, settle_seconds=min(60.0, max(0.0, args.settle_seconds)),
                           key=configured_key())
    connection: socket.socket = activated_socket()
    with connection:
        serve_one(connection, server.handle, allow_peer_uids=set(args.allow_peer_uid),
                  max_request=MAX_REQUEST_BYTES, max_response=MAX_RESPONSE_BYTES)
    db.close()
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
