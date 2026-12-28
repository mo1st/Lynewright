"""The managed-mode writer: prepares, tests, promotes and rolls back file changes, and hands over service actions.

It is a separate process from the reader, with its own socket and account settings. It never starts a program: tests
run in the sandbox unit and service commands run in the action unit. It has no network, no Podman socket and no user
D-Bus. See deploy/vps-writer/README.md for what each unit can reach.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import shutil
import socket
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from app.services.vps_access.actions_service import actions_client
from app.services.vps_access.approvals import ApprovalGate, configured_key
from app.services.vps_access.audit import AuditLog
from app.services.vps_access.guard import AccessDenied, PathGuard
from app.services.vps_access.patches import PatchService
from app.services.vps_access.policy import AccessPolicy, WRITE_DENY_PATHS, load_policy
from app.services.vps_access.sandbox_service import sandbox_client
from app.services.vps_access.service_actions import ServiceActions
from app.services.vps_access.wire import activated_socket, parse, peer_credentials, public_error, request_id, serve_one

MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
REQUESTS_PER_MINUTE = 60
OPERATIONS: dict[str, tuple[set[str], set[str]]] = {
    "patch.prepare": ({"project", "changes"}, set()),
    "patch.test": ({"prepared_id"}, set()),
    "patch.promote": ({"prepared_id"}, {"approval"}),
    "patch.rollback": ({"change_id"}, {"approval"}),
    "patch.get": ({"patch_id"}, set()),
    "patch.list": (set(), {"project", "limit"}),
    "service.prepare_action": ({"project", "service", "action"}, {"params"}),
    "service.apply_approved_action": ({"action_id"}, {"approval"}),
    "service.get_action": ({"action_id"}, set()),
    "approval.subject": ({"operation", "target"}, set()),
}
AUDIT_DAYS = 365
AUDIT_ROWS = 199_999


def _inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath((root, path)) == root
    except ValueError:
        return False


def protected_policy(policy: AccessPolicy, protected: Iterable[str]) -> AccessPolicy:
    """Add this installation's own files to the deny rules and refuse a policy that would expose them."""
    paths = tuple(dict.fromkeys(os.path.realpath(os.path.abspath(item)) for item in protected if item))
    for project in policy.projects.values():
        if not project.writable:
            continue
        name = repr(project.project_id)
        if not project.writable_paths:
            raise ValueError(f"Writable project {name} must list writable_paths.")
        if not os.path.isdir(project.root):
            raise ValueError(f"Writable project {name} has no readable root folder.")
        for path in (*paths, *(os.path.realpath(item) for item in WRITE_DENY_PATHS)):
            if _inside(path, project.root) or _inside(project.root, path):
                raise ValueError(f"Writable project {name} overlaps a protected location.")
    return replace(policy, deny_paths=tuple(dict.fromkeys((*policy.deny_paths, *paths))))


def _no_programs(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("the writer never starts programs")


class VpsWriterServer:
    def __init__(self, policy: AccessPolicy, *, state_dir: str, snapshot_dir: str,
                 sandbox: Callable[..., dict[str, Any]], executor: Callable[..., dict[str, Any]],
                 inspector: Callable[[str, str], str], allow_peer_uids: set[int] | None = None,
                 protected: Iterable[str] = (), key: bytes | None = None, clock: Callable[[], float] = time.time,
                 max_snapshot_bytes: int = 512 * 1024**2) -> None:
        self.state_dir, self.snapshot_dir = os.path.abspath(state_dir), os.path.abspath(snapshot_dir)
        self.policy = protected_policy(policy, (self.state_dir, self.snapshot_dir, *protected))
        self.guard = PathGuard(self.policy)
        self.sandbox, self.executor, self.inspector = sandbox, executor, inspector
        self.allow_peer_uids, self.key, self.clock = set(allow_peer_uids or ()), key, clock
        self.max_snapshot_bytes = max_snapshot_bytes
        self.db_path = os.path.join(self.state_dir, "writer.sqlite3")
        self._rate_lock, self._rate = threading.Lock(), defaultdict(deque)
        self._files_lock, self._services_lock = threading.Lock(), threading.Lock()
        self._running: dict[str, str] = {}
        self._connections = threading.BoundedSemaphore(8)
        self._recover()

    @contextmanager
    def session(self) -> Iterator[tuple[sqlite3.Connection, AuditLog, PatchService, ServiceActions]]:
        """Each request has its own database connection, so a long test never blocks a status question."""
        db = sqlite3.connect(self.db_path, timeout=20)
        try:
            audit = AuditLog(db, now=self.clock)
            gate = ApprovalGate(db, key=self.key, now=self.clock)
            patches = PatchService(db, self.guard, audit, runner=_no_programs, workdir_root=self.state_dir,
                                   now=self.clock, sandbox=self.sandbox, gate=gate, snapshot_root=self.snapshot_dir,
                                   max_snapshot_bytes=self.max_snapshot_bytes)
            actions = ServiceActions(db, self.guard, audit, runner=_no_programs, now=self.clock, gate=gate,
                                     executor=self.executor, inspector=self.inspector)
            yield db, audit, patches, actions
        finally:
            db.close()

    def _recover(self) -> None:
        with self.session() as (_db, _audit, patches, actions):
            os.chmod(self.db_path, 0o600)
            for item in patches.recover_interrupted():
                logging.warning("interrupted promotion %s: %s", item["prepared_id"], item["state"])
            for action_id in actions.recover_interrupted():
                logging.warning("interrupted service action %s: result unknown", action_id)
        for name in os.listdir(self.snapshot_dir):
            if re.fullmatch(r"vpsp_[0-9a-f]{24}(?:-health)?", name):
                shutil.rmtree(os.path.join(self.snapshot_dir, name), ignore_errors=True)

    def _rate_limit(self, peer_pid: int, client_id: str) -> None:
        current = float(self.clock())
        with self._rate_lock:
            if len(self._rate) > 1000:
                self._rate.clear()
            keys = (f"pid:{peer_pid}", f"client:{client_id}")
            for key in keys:
                values = self._rate[key]
                while values and current - values[0] >= 60:
                    values.popleft()
                if len(values) >= REQUESTS_PER_MINUTE:
                    raise AccessDenied("rate_limited")
            for key in keys:
                self._rate[key].append(current)

    @contextmanager
    def _alone(self, lock: threading.Lock, target: str, operation: str) -> Iterator[None]:
        if not lock.acquire(blocking=False):
            raise AccessDenied("busy", "Another change is running. Read its state and try again after it ends.")
        self._running[target] = operation
        try:
            yield
        finally:
            self._running.pop(target, None)
            lock.release()

    def _dispatch(self, operation: str, args: dict[str, Any], actor: str, patches: PatchService,
                  actions: ServiceActions) -> dict[str, Any]:
        for key, value in args.items():
            if key not in {"changes", "params", "approval", "limit"} and (not isinstance(value, str) or len(value) > 256):
                raise AccessDenied("invalid_request")
        if operation == "patch.prepare":
            return patches.prepare(actor, args["project"], args["changes"])
        if operation == "patch.list":
            result = patches.list(args.get("project", ""), args.get("limit", 20))
            result["projects"] = [{
                "project": item.project_id, "environment": item.environment, "writable": item.writable,
                "writable_paths": list(item.writable_paths), "managed_services": list(item.managed_services),
                "image_updates": sorted(item.recreate_argv), "tests": len(item.test_commands),
                "health_check": bool(item.health_check), "human_approval": item.approval == "human",
            } for item in sorted(self.policy.projects.values(), key=lambda entry: entry.project_id)]
            return result
        if operation == "patch.get":
            found = patches.get(args["patch_id"])
            return {**found, "running": self._running.get(found["prepared_id"]) or self._running.get(found["change_id"])}
        if operation == "service.prepare_action":
            return actions.prepare_action(actor, args["project"], args["service"], args["action"], args.get("params", {}))
        if operation == "service.get_action":
            return {**actions.get(args["action_id"]), "running": self._running.get(args["action_id"])}
        if operation == "approval.subject":
            build = {"patch.promote": patches.promote_subject, "patch.rollback": patches.rollback_subject,
                     "service.apply_approved_action": actions.approval_subject}.get(args["operation"])
            if build is None:
                raise AccessDenied("invalid_request")
            scope, subject = build(args["target"])
            return {"scope": scope, "subject": subject, "signature_required": self.key is not None}
        if operation == "service.apply_approved_action":
            with self._alone(self._services_lock, args["action_id"], operation):
                return actions.apply_approved_action(args["action_id"], approval=args.get("approval"))
        with self._alone(self._files_lock, args.get("prepared_id") or args.get("change_id"), operation):
            if operation == "patch.test":
                return patches.test(args["prepared_id"])
            if operation == "patch.promote":
                return patches.promote(args["prepared_id"], approval=args.get("approval"))
            return patches.rollback(args["change_id"], approval=args.get("approval"))

    @staticmethod
    def _target(args: dict[str, Any]) -> str:
        for key in ("prepared_id", "change_id", "action_id", "patch_id", "target", "service"):
            if isinstance(args.get(key), str):
                return args[key][:128]
        changes = args.get("changes")
        if isinstance(changes, list):
            paths = "\n".join(str(item.get("path")) for item in changes[:20] if isinstance(item, dict))
            return "paths_sha256:" + hashlib.sha256(paths.encode("utf-8", "replace")).hexdigest()
        return ""

    def handle(self, raw: bytes, uid: int = 0, pid: int = 0) -> dict[str, Any]:
        started = time.monotonic()
        base = {"v": 1, "id": request_id(raw)}
        operation, project, target, who, data = "invalid", "*", "", "unknown", None
        with self.session() as (_db, audit, patches, actions):
            try:
                request = parse(raw, OPERATIONS, actor=True)
                operation, args = request["op"], request["args"]
                client = request["actor"]
                who = f"client_id:{client['client_id']};tenant_id:{client['tenant_id']}"
                target = self._target(args)
                project = args["project"] if args.get("project") in self.policy.projects else "*"
                self._rate_limit(pid, client["client_id"])
                data = self._dispatch(operation, args, who, patches, actions)
                code, message = "ok", ""
            except Exception as exc:
                code, message = public_error(exc)
                if code == "internal_error":
                    logging.exception("writer request failed")
            try:
                audit.record(actor=who, tool="vps.writer." + operation, project_id=project, target=target, outcome=code,
                             detail={"peer_uid": uid, "peer_pid": pid, "request_bytes": len(raw),
                                     "duration_ms": int((time.monotonic() - started) * 1000)})
                audit.prune(older_than=float(self.clock()) - AUDIT_DAYS * 86400, keep_rows=AUDIT_ROWS, actor="writer")
                # journald belongs to root, so this line lets an owner detect a rewritten audit database.
                logging.info("audit head sequence=%s hash=%s", *audit.head())
            except Exception:
                logging.exception("writer audit write failed")
                code, message, data = "audit_failed", "The result could not be recorded. Read the current state before acting again.", None
        return {**base, "ok": code == "ok", "code": code, "message": message, "data": data}

    def _serve(self, connection: socket.socket) -> None:
        with connection:
            if not self._connections.acquire(blocking=False):
                return
            try:
                if not serve_one(connection, self.handle, allow_peer_uids=self.allow_peer_uids,
                                 max_request=MAX_REQUEST_BYTES, max_response=MAX_RESPONSE_BYTES):
                    logging.warning("writer refused a peer: uid=%s", peer_credentials(connection)[0])
            except OSError:
                pass  # The caller went away. The change is finished and recorded; it can be read again.
            finally:
                self._connections.release()

    def serve_forever(self, listening: socket.socket) -> None:
        listening.listen(8)
        while True:
            connection, _address = listening.accept()
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", required=True)
    parser.add_argument("--snapshot-dir", required=True)
    parser.add_argument("--sandbox-socket", required=True)
    parser.add_argument("--actions-socket", required=True)
    parser.add_argument("--allow-peer-uid", type=int, action="append", required=True)
    parser.add_argument("--protect", action="append", default=[], help="another path that must never be writable")
    parser.add_argument("--max-snapshot-mib", type=int, default=512)
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        raise RuntimeError("the writer must not run as root")
    if not 1 <= args.max_snapshot_mib <= 102_400:
        parser.error("--max-snapshot-mib is out of range")
    execute, inspect = actions_client(args.actions_socket)
    server = VpsWriterServer(
        load_policy(args.policy), state_dir=os.environ["STATE_DIRECTORY"], snapshot_dir=args.snapshot_dir,
        sandbox=sandbox_client(args.sandbox_socket), executor=execute, inspector=inspect,
        allow_peer_uids=set(args.allow_peer_uid), max_snapshot_bytes=args.max_snapshot_mib * 1024**2,
        protected=(args.policy, str(Path(__file__).resolve().parents[3]), *args.protect),
        key=configured_key())
    with activated_socket() as listening:
        server.serve_forever(listening)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
