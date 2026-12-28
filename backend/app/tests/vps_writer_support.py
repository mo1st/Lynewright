"""A real writer, sandbox and action unit on private Unix sockets. Only the service manager is replaced."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

from app.services.vps_access import actions_service, sandbox_service, writer_client, writer_service
from app.services.vps_access.policy import load_policy
from app.services.vps_access.wire import serve_one

LINUX = sys.platform.startswith("linux")
ACTOR = {"client_id": "client-1", "tenant_id": "tenant-1"}
CHECK = [sys.executable, "-c", "compile(open('conf/main.py').read(), 'main.py', 'exec'); print('syntax ok')"]
OLD_IMAGE = "registry.example/team/app@sha256:" + "b" * 64
NEW_IMAGE = "registry.example/team/app@sha256:" + "a" * 64


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class ServiceManager:
    """Stands in for systemctl and podman, and records every argv."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.failing: list[list[str]] = []
        self.probe = {"systemctl": ["active"], "podman": ["running"]}

    def __call__(self, argv, **_kwargs):
        self.calls.append(list(argv))
        if argv in self.failing:
            self.failing.remove(argv)
            return SimpleNamespace(returncode=1, stdout="", stderr="failed")
        text = ""
        if "{{range .RepoDigests}}{{println .}}{{end}}" in argv:
            text = OLD_IMAGE + "\n"
        elif "is-active" in argv or "{{.State.Status}}" in argv:
            answers = self.probe[argv[0]]
            text = (answers.pop(0) if len(answers) > 1 else answers[0]) + "\n"
        return SimpleNamespace(returncode=0, stdout=text, stderr="")


def sha(text: str | bytes) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def policy_document(root: Path, **project) -> dict:
    return {"projects": {"site": {
        "root": str(root), "environment": "production", "writable": True, "writable_paths": ["conf/**", "docs/*.md"],
        "managed_services": ["site-api", "site-web"], "test_commands": [CHECK],
        "restart_argv": {"site-web": ["podman", "restart", "site-web"]},
        "recreate_argv": {"site-web": ["podman", "run", "--detach", "--replace", "--name", "site-web", "{image}"]},
        **project,
    }}}


class Stack:
    def __init__(self, tmp_path: Path, *, key: bytes | None = None, document: dict | None = None,
                 isolated: bool = True, **project) -> None:
        self.root = tmp_path / "project"
        (self.root / "conf").mkdir(parents=True)
        (self.root / "docs").mkdir()
        (self.root / "conf" / "main.py").write_text("value = 1\n", encoding="utf-8")
        (self.root / "conf" / "extra.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        (self.root / "private.txt").write_text("outside the writable folders\n", encoding="utf-8")
        self.policy_file = tmp_path / "policy.json"
        self.document = document or policy_document(self.root, **project)
        self.policy_file.write_text(json.dumps(self.document), encoding="utf-8")
        self.policy = load_policy(str(self.policy_file))
        self.state, self.snapshots = tmp_path / "state", tmp_path / "snapshots"
        self.state.mkdir(), self.snapshots.mkdir()
        self.clock, self.manager, self.key = Clock(), ServiceManager(), key
        # AF_UNIX paths are short, so pytest's own folder cannot hold them.
        self.sockets = Path(tempfile.mkdtemp(prefix="lw-w-", dir="/tmp"))
        self.sandbox = sandbox_service.SandboxServer(
            self.policy, snapshot_root=str(self.snapshots), work_root=str(tmp_path), isolated=lambda: isolated)
        self.actions_db = sqlite3.connect(tmp_path / "actions.sqlite3", check_same_thread=False)
        self.actions = actions_service.ActionsServer(
            self.policy, self.actions_db, key=key, run=self.manager, now=self.clock, settle_seconds=0)
        self._listeners = []
        self.serve("sandbox", lambda c: serve_one(c, self.sandbox.handle, allow_peer_uids={os.getuid()},
                                                  max_request=4096, max_response=8 * 1024 * 1024))
        self.serve("actions", lambda c: serve_one(c, self.actions.handle, allow_peer_uids={os.getuid()},
                                                  max_request=128 * 1024, max_response=4 * 1024 * 1024))
        self.writer = self.start_writer()
        self.serve("writer", lambda c: self.writer._serve(c))

    def start_writer(self) -> writer_service.VpsWriterServer:
        execute, inspect = actions_service.actions_client(self.path("actions"))
        return writer_service.VpsWriterServer(
            self.policy, state_dir=str(self.state), snapshot_dir=str(self.snapshots),
            sandbox=sandbox_service.sandbox_client(self.path("sandbox")), executor=execute, inspector=inspect,
            allow_peer_uids={os.getuid()}, protected=(str(self.policy_file),), key=self.key, clock=self.clock)

    def path(self, name: str) -> str:
        return str(self.sockets / (name + ".sock"))

    def serve(self, name: str, handler) -> None:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.path(name))
        listener.listen(8)
        self._listeners.append(listener)

        def loop() -> None:
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                with connection:
                    try:
                        handler(connection)
                    except OSError:
                        pass
        threading.Thread(target=loop, daemon=True).start()

    def close(self) -> None:
        for listener in self._listeners:
            listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        shutil.rmtree(self.sockets, ignore_errors=True)

    def raw(self, operation: str, args: dict) -> dict:
        """The writer's own answer, without the 60-per-minute limit getting in the way of long tests."""
        self.writer._rate.clear()
        return writer_client.request(self.path("writer"), operation, ACTOR, args)

    def ok(self, operation: str, args: dict) -> dict:
        response = self.raw(operation, args)
        assert response["ok"], response
        return response["data"]

    def refused(self, operation: str, args: dict) -> str:
        response = self.raw(operation, args)
        assert not response["ok"] and response["data"] is None, response
        return response["code"]

    def change(self, path: str = "conf/main.py", new: str = "value = 2\n") -> dict:
        target = self.root / path
        return {"path": path, "new_content": new,
                "expected_sha256": sha(target.read_bytes()) if target.exists() else "absent"}

    def tested(self, *changes: dict) -> str:
        prepared = self.ok("patch.prepare", {"project": "site", "changes": list(changes) or [self.change()]})
        assert self.ok("patch.test", {"prepared_id": prepared["prepared_id"]})["state"] == "tested_pass"
        return prepared["prepared_id"]

    def approval(self, operation: str, target: str, **changed) -> dict:
        data = self.ok("approval.subject", {"operation": operation, "target": target})
        self._decisions = getattr(self, "_decisions", 0) + 1
        return {"approved_by": "telegram:owner", "decision_id": f"decision-{self._decisions}",
                "approved_at": self.clock.now, "scope": data["scope"],
                "content_hash": data["subject"]["content_hash"], **changed}

    def promote(self, prepared_id: str, **changed) -> dict:
        return self.ok("patch.promote", {"prepared_id": prepared_id,
                                         "approval": self.approval("patch.promote", prepared_id, **changed)})
