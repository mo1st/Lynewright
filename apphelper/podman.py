# SPDX-License-Identifier: AGPL-3.0-or-later
"""The only place that calls Podman.

Two kinds of trouble are kept apart. ``PodmanFailed``: Podman answered and said no. ``PodmanUnknown``:
there was no answer in time; nothing was learned, so nobody may conclude that a container is gone.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, IO

LABEL = "lynewright.app-helper"  # which helper made it
LABEL_ROLE = "lynewright.app-role"  # app | gate | build | job | work | data | test
LABEL_APP = "lynewright.app-id"
LABEL_VERSION = "lynewright.app-version"
LABEL_PLAN = "lynewright.app-plan"
MAX_TEXT = 8_000_000


class PodmanFailed(RuntimeError):
    def __init__(self, text: str, code: int):
        super().__init__(text.strip()[-2000:] or f"Podman ended with {code}.")
        self.code = code


class PodmanUnknown(RuntimeError):
    """No answer in time. The state is unknown, never gone."""


class Stopped(RuntimeError):
    """The work was cancelled or ran into a limit; ``reason`` is a sentence for the person."""

    def __init__(self, reason: str, code: str = "cancelled"):
        super().__init__(reason)
        self.code = code


def _environment() -> dict[str, str]:
    keep = {name: value for name, value in os.environ.items()
            if not name.startswith("LYNEWRIGHT_") and not name.upper().endswith("_PROXY")
            and name not in {"PYTHONPATH", "PYTHONHOME", "CONTAINER_HOST", "CONTAINER_CONNECTION"}}
    keep.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    if hasattr(os, "getuid"):
        keep.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return keep


def end_process(process: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError):
        pass


def limits_missing(host: dict) -> set[str]:
    """What this user may not limit. Inside a service Podman only names what the service itself uses, so the user's own part of the system counts too."""
    allowed = set(host.get("cgroupControllers") or [])
    if hasattr(os, "getuid"):
        try:
            place = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/cgroup.controllers")
            allowed |= set(place.read_text(encoding="ascii").split())
        except OSError:
            pass
    return {"cpu", "memory", "pids"} - allowed


class Podman:
    def __init__(self, program: str = "podman", *, helper: str, timeout: float = 60, together: int = 6):
        self.program, self.helper, self.timeout = program, helper, timeout
        # Short questions only. Long builds and pulls do not take a place, so they never delay a stop.
        self.slots = threading.BoundedSemaphore(together)
        self.long: set[subprocess.Popen] = set()

    # --- running -----------------------------------------------------------------------------

    def run(self, *arguments: str, timeout: float | None = None, stdin: bytes | IO[bytes] | None = None,
            environment: dict[str, str] | None = None) -> bytes:
        """A short command. Returns what it wrote."""
        limit = self.timeout if timeout is None else timeout
        with self.slots:
            process = subprocess.Popen(
                [self.program, *arguments], stdin=subprocess.PIPE if isinstance(stdin, bytes) else stdin or subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**_environment(), **(environment or {})},
                start_new_session=os.name == "posix")
            try:
                out, err = process.communicate(stdin if isinstance(stdin, bytes) else None, timeout=limit)
            except subprocess.TimeoutExpired:
                end_process(process)
                process.communicate()
                raise PodmanUnknown(f"Podman did not answer within {int(limit)} seconds ({arguments[0]}).") from None
        if process.returncode:
            raise PodmanFailed((err or out).decode("utf-8", "replace"), process.returncode)
        return out[:MAX_TEXT]

    def text(self, *arguments: str, **options: Any) -> str:
        return self.run(*arguments, **options).decode("utf-8", "replace").strip()

    def stream(self, arguments: list[str], *, sink: Callable[[bytes], None], timeout: float,
               stdin: IO[bytes] | None = None, watch: Callable[[], None] = lambda: None,
               environment: dict[str, str] | None = None) -> int:
        """A long command. Its output goes to ``sink``; ``watch`` is called twice a second and may raise."""
        process = subprocess.Popen([self.program, *arguments], stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, env={**_environment(), **(environment or {})},
                                   start_new_session=os.name == "posix")

        self.long.add(process)

        def read() -> None:
            while chunk := process.stdout.read1(65_536):  # type: ignore[union-attr]
                sink(chunk)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        until = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if time.monotonic() > until:
                    raise Stopped("The time for this step is over.", "time_over")
                watch()
                try:
                    process.wait(0.5)
                except subprocess.TimeoutExpired:
                    pass
        except BaseException:
            end_process(process)
            process.wait()
            raise
        finally:
            self.long.discard(process)
        reader.join(5)
        return process.returncode

    def pour(self, source: list[str], target: list[str], *, timeout: float, watch: Callable[[], None] = lambda: None) -> None:
        """Sends the output of one command into another, without a copy on the disk."""
        first = subprocess.Popen([self.program, *source], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=_environment(), start_new_session=True)
        second = subprocess.Popen([self.program, *target], stdin=first.stdout, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, env=_environment(), start_new_session=True)
        first.stdout.close()  # type: ignore[union-attr]
        until = time.monotonic() + timeout
        try:
            while first.poll() is None or second.poll() is None:
                if time.monotonic() > until:
                    raise Stopped("The time for this step is over.", "time_over")
                watch()
                time.sleep(0.2)
        except BaseException:
            end_process(first)
            end_process(second)
            first.wait()
            second.wait()
            raise
        for process in (first, second):
            said = process.stderr.read().decode("utf-8", "replace")  # type: ignore[union-attr]
            process.stderr.close()  # type: ignore[union-attr]
            if process.returncode:
                raise PodmanFailed(said, process.returncode)

    # --- what exists ---------------------------------------------------------------------------

    def labels(self, role: str, *, app: str = "", version: str = "", plan: str = "") -> list[str]:
        values = {LABEL: self.helper, LABEL_ROLE: role, LABEL_APP: app, LABEL_VERSION: version, LABEL_PLAN: plan}
        return [f"--label={name}={value}" for name, value in values.items() if value]

    def _json(self, *arguments: str) -> list[dict]:
        return json.loads(self.run(*arguments) or b"[]") or []

    def containers(self, role: str = "") -> dict[str, dict]:
        """Our containers by name. Raises when Podman gives no clear answer."""
        filters = [f"--filter=label={LABEL}={self.helper}"] + ([f"--filter=label={LABEL_ROLE}={role}"] if role else [])
        return {item["Names"][0]: item for item in self._json("ps", "--all", "--format=json", *filters)}

    def container(self, name: str) -> dict | None:
        return self._inspect("container", name)

    def image(self, name: str) -> dict | None:
        return self._inspect("image", name)

    def _inspect(self, kind: str, name: str) -> dict | None:
        try:
            self.run(kind, "exists", name)
        except PodmanFailed as exc:
            if exc.code == 1:
                return None
            raise
        return self._json(kind, "inspect", "--format=json", name)[0]

    def ours(self, kind: str) -> list[dict]:
        """Volumes, networks, images or secrets with our label: name, labels."""
        found = []
        if kind == "secret":
            for item in self._json("secret", "ls", "--format=json") if self._secret_json() else self._secrets():
                labels = (item.get("Spec") or {}).get("Labels") or {}
                if labels.get(LABEL) == self.helper:
                    found.append({"name": item["Spec"]["Name"], "labels": labels})
            return found
        rows = self._json(kind, "ls", "--format=json", f"--filter=label={LABEL}={self.helper}")
        for item in rows:
            name = item.get("Id") if kind == "image" else item.get("Name") or item.get("name")
            labels = item.get("Labels") or item.get("labels") or {}
            if labels.get(LABEL) == self.helper:
                found.append({"name": name, "labels": labels, "created": item.get("Created") or item.get("CreatedAt")})
        return found

    @staticmethod
    def _secret_json() -> bool:
        return False  # ``secret ls --format json`` has no labels in 4.9; ``secret inspect`` has them.

    def _secrets(self) -> list[dict]:
        names = self.text("secret", "ls", "--format={{.Name}}").split()
        mine = [name for name in names if "-sec-" in name]
        return self._json("secret", "inspect", *mine) if mine else []

    # --- removing: only what carries our label ----------------------------------------------------

    def remove_container(self, name: str, *, seconds: int = 0) -> bool:
        """True when it is gone afterwards. A container of somebody else is never touched."""
        found = self.container(name)
        if found is None:
            return True
        if (found.get("Config", {}).get("Labels") or {}).get(LABEL) != self.helper:
            raise PodmanFailed(f"{name} belongs to something else.", 125)
        self.run("rm", "--force", f"--time={seconds}", "--volumes", found["Id"], timeout=self.timeout + seconds)
        return True

    def _remove(self, kind: str, name: str, *options: str) -> bool:
        try:
            self.run(kind, "rm", *options, name)
            return True
        except PodmanFailed as exc:
            return exc.code == 1

    def remove_network(self, name: str) -> bool:
        return self._remove("network", name)

    def remove_volume(self, name: str) -> bool:
        return self._remove("volume", name)

    def remove_secret(self, name: str) -> bool:
        return self._remove("secret", name)

    def remove_image(self, name: str) -> bool:
        """Never by force: an image that is still in use stays."""
        return self._remove("image", name)

    # --- facts about the computer -------------------------------------------------------------------

    def info(self) -> dict:
        return json.loads(self.run("info", "--format=json"))

    def used_mb(self, volume: str) -> int:
        """Space of a volume on the disk. The files can belong to other user numbers, so Podman looks."""
        place = self.text("volume", "inspect", "--format={{.Mountpoint}}", volume)
        try:
            text = self.text("unshare", "du", "-skx", place)
        except PodmanFailed as exc:
            # ``du`` complains when a file disappears while it counts; the sum is still there.
            text = next((line for line in str(exc).splitlines() if line.split("\t")[0].isdigit()), "")
            if not text:
                raise
        return int(text.splitlines()[-1].split()[0]) // 1024


def memory_over(state: dict) -> bool:
    """Whether the kernel ended a program for its memory. Podman 4.9 often misses it and only shows the kill."""
    return bool(state.get("OOMKilled")) or state.get("ExitCode") == 137


def cgroup_use(path: str, base: Path = Path("/sys/fs/cgroup")) -> tuple[int, int] | None:
    """Memory in bytes and processor time in microseconds of a running container."""
    if not path:
        return None
    folder = base / path.lstrip("/")
    for place in (folder / "container", folder):
        try:
            memory = int((place / "memory.current").read_text())
            stats = dict(line.split() for line in (place / "memory.stat").read_text().splitlines())
            processor = dict(line.split() for line in (place / "cpu.stat").read_text().splitlines())
            return max(0, memory - int(stats.get("inactive_file", 0))), int(processor["usage_usec"])
        except (OSError, ValueError, KeyError):
            continue
    return None
