"""Lets a second, closed-in process read what strangers wrote: source code, API descriptions and help texts.

Python cannot do anything else while it searches a text, so one hostile file could stop the whole server. The
readers are written so that this does not happen (see tests/test_app_reading_time.py). This is the net below them:
the second process has a time limit and, on Linux, a memory limit, and the server goes on while it works.
Only one text at a time may take longer than a few seconds, so slow ones never hold up all the others.

It is started with its own command line, never as a copy of the server. It gets no passwords, knows no database, and
answers with JSON. One that has answered is used again, so only the first text waits for the start (about a second).
"""
from __future__ import annotations

import json
import logging
import os
import pickle
import subprocess
import sys
import threading
import time
from typing import Any

from app.services.platform_services import PlatformOperationError, PlatformValidationError

# Ordinary projects need less than a second. The largest that is allowed (10,000 files, 50 MB) needs about three on a PC.
SECONDS = 15                    # for one text
QUICK_SECONDS = 5               # after that it needs the one place for slow texts
START_SECONDS = 20
WAIT_SECONDS = 10               # for a free process
MAX_WAITING = 8                 # each one that waits holds a thread of the server
MEMORY_BYTES = 1_000_000_000
PROCESSES = 2
IDLE_SECONDS = 600
MAX_ANSWER_BYTES = 64_000_000
# What the readers themselves may look up. Everything else, such as keys and passwords, stays here.
SETTINGS = ("LYNEWRIGHT_APP_RECIPES_DIR", "LYNEWRIGHT_APP_REGISTRIES")
_KEPT = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL")
_START = "import json, sys; sys.path[:] = json.loads(sys.argv[1]); from app.services.app_reading_child import serve; serve()"
_log = logging.getLogger(__name__)


class _Process:
    def __init__(self) -> None:
        folders = [os.path.abspath(item) for item in sys.path]
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-X", "utf8", "-W", "ignore", "-c", _START, json.dumps(folders)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={name: os.environ[name] for name in _KEPT if name in os.environ})
        self.used = time.monotonic()
        self.crowded = False
        late = threading.Timer(START_SECONDS, self.process.kill)
        late.daemon = True
        late.start()
        try:
            self._read(1)
        except (OSError, EOFError) as exc:
            self.stop()
            raise OSError("The second process did not start.") from exc
        finally:
            late.cancel()

    def alive(self) -> bool:
        return self.process.poll() is None

    def stop(self) -> None:
        self.process.kill()
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass            # what was still to be written to it is gone with it
        self.process.wait()

    def ask(self, job: dict[str, Any], seconds: float) -> dict[str, Any] | None:
        """The answer, or None when it did not come in time or the process ended. ``crowded`` says that another slow text was read."""
        done, slow = threading.Event(), []

        def watch() -> None:
            if done.wait(min(QUICK_SECONDS, seconds)):
                return
            if seconds > QUICK_SECONDS:
                if _slow.acquire(blocking=False):
                    slow.append(True)
                    if done.wait(seconds - QUICK_SECONDS):
                        return
                else:
                    self.crowded = True
            self.process.kill()

        watcher = threading.Thread(target=watch, name="app-reading-watch", daemon=True)
        watcher.start()
        try:
            body = pickle.dumps(job, protocol=pickle.HIGHEST_PROTOCOL)
            self.process.stdin.write(len(body).to_bytes(8, "big") + body)
            self.process.stdin.flush()
            size = int.from_bytes(self._read(8), "big")
            if size > MAX_ANSWER_BYTES:
                return None
            return json.loads(self._read(size))
        except (OSError, EOFError, ValueError, RecursionError):
            return None
        finally:
            done.set()
            watcher.join()
            if slow:
                _slow.release()
            self.used = time.monotonic()

    def _read(self, size: int) -> bytes:
        body = self.process.stdout.read(size)
        if len(body) != size:
            raise EOFError
        return body


_free = threading.BoundedSemaphore(PROCESSES)
_slow = threading.BoundedSemaphore(1)
_waiting = threading.BoundedSemaphore(MAX_WAITING)
_lock = threading.Lock()
_idle: list[_Process] = []
_cleaning = False


def _clean() -> None:
    """Ends processes that nobody needed for a while."""
    global _cleaning
    while True:
        time.sleep(IDLE_SECONDS / 4)
        with _lock:
            old = [item for item in _idle if time.monotonic() - item.used > IDLE_SECONDS]
            _idle[:] = [item for item in _idle if item not in old]
            _cleaning = bool(_idle)
            go_on = _cleaning
        for item in old:
            item.stop()
        if not go_on:
            return


def _give_back(process: _Process) -> None:
    global _cleaning
    with _lock:
        _idle.append(process)
        start, _cleaning = not _cleaning, True
    if start:
        threading.Thread(target=_clean, name="app-reading-clean", daemon=True).start()


def close() -> None:
    """Ends the processes that wait for work."""
    with _lock:
        old, _idle[:] = list(_idle), []
    for item in old:
        item.stop()


def read(what: str, **values: Any) -> Any:
    """Lets the second process do ``what`` (see app_reading_child) and gives back its answer as plain data."""
    if not _free.acquire(blocking=False):
        found = False
        if _waiting.acquire(blocking=False):
            try:
                found = _free.acquire(timeout=WAIT_SECONDS)
            finally:
                _waiting.release()
        if not found:
            raise PlatformOperationError("Lynewright is reading other projects at the moment. Try again in a minute.")
    process: _Process | None = None
    answer = None
    began = time.monotonic()
    try:
        with _lock:
            process = _idle.pop() if _idle else None
        if process is None or not process.alive():
            if process is not None:
                process.stop()
            try:
                process = _Process()
            except OSError as exc:
                process = None
                raise PlatformOperationError("Lynewright could not start the part that reads projects.") from exc
        settings = {name: os.environ[name] for name in SETTINGS if name in os.environ}
        answer = process.ask({"what": what, "values": values, "settings": settings, "seconds": SECONDS, "memory": MEMORY_BYTES}, SECONDS)
    finally:
        if process is not None:
            if answer is None:
                process.stop()
            else:
                _give_back(process)
        _free.release()
    if answer is None and process.crowded:
        raise PlatformOperationError("This takes longer than usual to read, and Lynewright is reading another large project at the moment. Try again in a minute.")
    if answer is None:
        _log.warning("Reading (%s) was stopped after %.1f seconds.", what, time.monotonic() - began)
        raise PlatformValidationError(f"This could not be read within the limits of time ({SECONDS} seconds) and memory. Leave out files that do not belong to the program.")
    if "refused" in answer:
        raise PlatformValidationError(str(answer["refused"])[:2000])
    if "problem" in answer:
        _log.warning("Reading (%s) failed: %s", what, answer["problem"])
        raise PlatformValidationError("This could not be read. One of its files is damaged or has an unusual form.")
    return answer["value"]
