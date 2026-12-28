"""Start one policy command with bounded time and output, and leave no process behind."""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
from types import SimpleNamespace
from typing import Any, Callable

HALF = 30 * 1024


def _bounded(stream: Any) -> str:
    size = stream.seek(0, os.SEEK_END)
    stream.seek(0)
    if size <= 2 * HALF:
        return stream.read().decode("utf-8", "replace")
    head = stream.read(HALF)
    stream.seek(size - HALF)
    return (head.decode("utf-8", "replace") + f"\n[{size - 2 * HALF} bytes left out]\n"
            + stream.read(HALF).decode("utf-8", "replace"))


def run_bounded(argv: list[str], *, cwd: str, env: dict[str, str], timeout: float,
                preexec_fn: Callable[[], None] | None = None) -> SimpleNamespace:
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                   shell=False, close_fds=True, start_new_session=True, preexec_fn=preexec_fn)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(process.pid)
            process.wait()
            raise subprocess.TimeoutExpired(argv, timeout, output=_bounded(stdout), stderr=_bounded(stderr)) from None
        finally:
            _kill_group(process.pid)
        return SimpleNamespace(returncode=process.returncode, stdout=_bounded(stdout), stderr=_bounded(stderr))


def _kill_group(group: int) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
