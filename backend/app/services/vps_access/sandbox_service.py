"""Runs a project's own tests on a copy, in a separate account that has no network and no project folder.

Test code may have been written by an assistant and nobody has approved it yet, so it must not run inside the
writer. systemd starts one fresh instance per request (Accept=yes) and removes everything it started afterwards.
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from typing import Any, Callable

from app.services.vps_access.command_runner import run_bounded
from app.services.vps_access.guard import AccessDenied
from app.services.vps_access.policy import AccessPolicy, load_policy
from app.services.vps_access.redaction import redact_text
from app.services.vps_access.wire import activated_socket, call, parse, public_error, request_id, serve_one

MAX_REQUEST_BYTES = 4 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_OUTPUT = 64 * 1024
COMMAND_SECONDS = 300
RUN_SECONDS = 900
OPERATIONS = {"run": ({"project", "kind", "snapshot"}, set())}
ISOLATED_NOTE = "Commands ran on a private copy, in a separate account without network access."
_SNAPSHOT = re.compile(r"^vpsp_[0-9a-f]{24}(?:-health)?$")


def network_is_isolated(proc_net: str = "/proc/self/net") -> bool:
    """True only when this process can see no route that leaves the machine. Unknown counts as not isolated."""
    try:
        with open(os.path.join(proc_net, "route"), encoding="ascii") as source:
            if any(line.split()[0] != "lo" for line in source.read().splitlines()[1:] if line.strip()):
                return False
        try:
            with open(os.path.join(proc_net, "ipv6_route"), encoding="ascii") as source:
                return all(line.split()[-1] == "lo" for line in source.read().splitlines() if line.strip())
        except FileNotFoundError:
            return True  # IPv6 is disabled.
    except (OSError, UnicodeError, IndexError):
        return False


def _limits() -> None:
    import resource

    for kind, size in ((resource.RLIMIT_CPU, COMMAND_SECONDS), (resource.RLIMIT_NPROC, 256),
                       (resource.RLIMIT_FSIZE, 256 * 1024**2), (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(kind, (size, size))


def _copy_snapshot(source: str, target: str) -> None:
    os.mkdir(target, 0o700)
    for name in os.listdir(source):
        path, copy = os.path.join(source, name), os.path.join(target, name)
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            _copy_snapshot(path, copy)
        elif stat.S_ISREG(info.st_mode):
            shutil.copyfile(path, copy, follow_symlinks=False)
            os.chmod(copy, 0o700 if info.st_mode & 0o100 else 0o600)
        else:
            raise AccessDenied("invalid_snapshot")


class SandboxServer:
    def __init__(self, policy: AccessPolicy, *, snapshot_root: str, work_root: str | None = None,
                 isolated: Callable[[], bool] = network_is_isolated, run: Callable[..., Any] = run_bounded,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.policy, self.snapshot_root, self.work_root = policy, snapshot_root, work_root
        self.isolated, self.run, self.clock = isolated, run, clock

    def handle(self, raw: bytes, _uid: int = 0, _pid: int = 0) -> dict[str, Any]:
        base = {"v": 1, "id": request_id(raw)}
        try:
            args = parse(raw, OPERATIONS, actor=False)["args"]
            return {**base, "ok": True, "code": "ok", "data": self._evidence(**args)}
        except Exception as exc:
            code, message = public_error(exc)
            logging.warning("sandbox request refused: %s", code)
            return {**base, "ok": False, "code": code, "message": message}

    def _evidence(self, project: str, kind: str, snapshot: str) -> dict[str, Any]:
        found = self.policy.projects.get(project) if isinstance(project, str) else None
        if found is None:
            raise AccessDenied("unknown_project")
        if not isinstance(snapshot, str) or not _SNAPSHOT.fullmatch(snapshot):
            raise AccessDenied("invalid_snapshot")
        if kind not in {"test", "health_check"}:
            raise AccessDenied("invalid_request")
        commands = found.test_commands if kind == "test" else ((found.health_check,) if found.health_check else ())
        source = os.path.join(self.snapshot_root, snapshot)
        if not stat.S_ISDIR(os.lstat(source).st_mode):
            raise AccessDenied("invalid_snapshot")
        if not self.isolated():
            raise AccessDenied("sandbox_not_isolated", "The test sandbox can reach a network, so nothing was run.")
        results: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="lw-test-", dir=self.work_root) as work:
            copy = os.path.join(work, "project")
            _copy_snapshot(source, copy)
            deadline = self.clock() + RUN_SECONDS
            for command in commands:
                results.append(self._one(list(command), copy, min(COMMAND_SECONDS, deadline - self.clock())))
                if not results[-1]["passed"]:
                    break
        return {"commands": results, "network_isolated": True, "isolation_note": ISOLATED_NOTE}

    def _one(self, argv: list[str], cwd: str, timeout: float) -> dict[str, Any]:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": cwd, "LANG": "C.UTF-8"}
        result: dict[str, Any] = {"argv": argv, "returncode": None, "passed": False}
        output = ""
        try:
            done = self.run(argv, cwd=cwd, env=env, timeout=max(1.0, timeout),
                            preexec_fn=_limits if os.name == "posix" else None)
            output = done.stdout + done.stderr
            result.update(returncode=int(done.returncode), passed=int(done.returncode) == 0)
        except subprocess.TimeoutExpired as exc:
            output, result["error"] = str(exc.output or "") + str(exc.stderr or ""), "timeout"
        except OSError as exc:
            result["error"] = type(exc).__name__
        safe = redact_text(output)[0].encode("utf-8")
        result.update(output=safe[:MAX_OUTPUT].decode("utf-8", "ignore"), output_truncated=len(safe) > MAX_OUTPUT)
        return result


def sandbox_client(socket_path: str) -> Callable[..., dict[str, Any]]:
    """The ``sandbox`` callable for PatchService. The answer is rebuilt field by field: test code produced it."""
    def run(*, project: str, kind: str, snapshot: str) -> dict[str, Any]:
        response = call(socket_path, {"op": "run", "args": {"project": project, "kind": kind, "snapshot": snapshot}},
                        max_request=MAX_REQUEST_BYTES, max_response=MAX_RESPONSE_BYTES, timeout=RUN_SECONDS + 60,
                        unavailable="sandbox_unavailable")
        if response.get("ok") is not True:
            raise AccessDenied(str(response.get("code") or "sandbox_unavailable")[:80])
        data = response["data"]
        commands = []
        for item in data["commands"][:20]:
            returncode = item.get("returncode")
            row = {"argv": [str(arg) for arg in item["argv"]],
                   "returncode": returncode if type(returncode) is int else None,
                   "passed": item.get("passed") is True and returncode == 0,
                   "output": redact_text(str(item.get("output") or ""))[0].encode("utf-8", "replace")[:MAX_OUTPUT].decode("utf-8", "ignore"),
                   "output_truncated": item.get("output_truncated") is True}
            if item.get("error"):
                row["error"] = str(item["error"])[:80]
            commands.append(row)
        isolated = data.get("network_isolated") is True
        return {"commands": commands, "network_isolated": isolated,
                "isolation_note": ISOLATED_NOTE if isolated else "The sandbox did not confirm network isolation."}
    return run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", required=True)
    parser.add_argument("--snapshot-dir", required=True)
    parser.add_argument("--allow-peer-uid", type=int, action="append", required=True)
    args = parser.parse_args(argv)
    server = SandboxServer(load_policy(args.policy), snapshot_root=args.snapshot_dir)
    connection: socket.socket = activated_socket()
    with connection:
        serve_one(connection, server.handle, allow_peer_uids=set(args.allow_peer_uid),
                  max_request=MAX_REQUEST_BYTES, max_response=MAX_RESPONSE_BYTES)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
