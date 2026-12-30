# SPDX-License-Identifier: AGPL-3.0-or-later
"""What this computer has, and what is promised to apps, builds and jobs."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.parse import quote, quote_plus

from .config import Settings


class NoRoom(RuntimeError):
    def __init__(self, text: str, code: str):
        super().__init__(text)
        self.code = code


def computer_memory_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 1024


class Capacity:
    """Memory is promised before something starts, so the limits together never ask for more than there is."""

    def __init__(self, settings: Settings, folder: Path, *, memory_mb: int | None = None, cpus: int | None = None):
        self.settings, self.folder = settings, folder
        have = computer_memory_mb() if memory_mb is None else memory_mb
        self.memory_mb = settings.memory_mb or max(256, min(have * 3 // 4, have - 512))
        self.cpus = cpus or os.cpu_count() or 1
        self.cpu_millis = settings.cpu_millis or self.cpus * 1000
        self.promised: dict[str, int] = {}
        self.changed = threading.Condition()

    @property
    def used_mb(self) -> int:
        with self.changed:
            return sum(self.promised.values())

    @property
    def build_cpu_millis(self) -> int:
        return min(self.settings.build_cpu_millis or max(1000, self.cpu_millis - 1000), self.cpu_millis)

    def fits(self, memory_mb: int) -> bool:
        return self.used_mb + memory_mb <= self.memory_mb

    def take(self, name: str, memory_mb: int, what: str) -> None:
        """At once, or ``NoRoom``."""
        with self.changed:
            others = sum(value for key, value in self.promised.items() if key != name)
            if others + memory_mb > self.memory_mb:
                raise NoRoom(f"{what} needs {memory_mb} MB of memory, but only {max(0, self.memory_mb - others)} of {self.memory_mb} MB are free. "
                             "Stop another app or give this one less memory.", "no_memory_left")
            self.promised[name] = memory_mb

    def _held_by_apps(self, name: str) -> int:
        """Builds and jobs give their memory back soon; running apps do not."""
        with self.changed:
            return sum(value for key, value in self.promised.items() if key != name and key.startswith(("app:", "new:")))

    def wait(self, name: str, memory_mb: int, what: str, watch: Callable[[], None], *, patience: float = 30) -> None:
        """Waits for builds and jobs to end. ``watch`` is called every second and may raise.

        When the running apps alone leave too little, waiting does not help: after ``patience`` seconds it says so.
        """
        if memory_mb > self.memory_mb:
            raise NoRoom(f"{what} needs {memory_mb} MB of memory, but apps on this computer may use {self.memory_mb} MB together. "
                         "Lower the memory of the build or use a larger computer.", "no_memory_left")
        blocked_since = None
        while True:
            try:
                return self.take(name, memory_mb, what)
            except NoRoom:
                if self._held_by_apps(name) + memory_mb <= self.memory_mb:
                    blocked_since = None
                else:
                    blocked_since = blocked_since or time.monotonic()
                    if time.monotonic() - blocked_since >= patience:
                        raise
                with self.changed:
                    self.changed.wait(1)
                watch()

    def promise(self, name: str, memory_mb: int) -> None:
        """For something that already runs: it has the memory in any case."""
        with self.changed:
            self.promised[name] = memory_mb

    def give_back(self, name: str) -> None:
        with self.changed:
            self.promised.pop(name, None)
            self.changed.notify_all()

    def disk_free_mb(self) -> int:
        return shutil.disk_usage(self.folder).free // 1_048_576

    def check_disk(self, needed_mb: int, what: str) -> None:
        free, reserve = self.disk_free_mb(), self.settings.disk_reserve_mb
        if free < needed_mb + reserve:
            raise NoRoom(f"{what} may need {needed_mb} MB of disk space and {reserve} MB stay reserved, but only {free} MB are free. "
                         "Free some space or lower the disk limit of the build.", "disk_full")


class Tail:
    """Keeps the end of a long output, without colours and without known secrets."""

    def __init__(self, size: int = 200_000):
        self.size, self.data, self.lock, self.changed_at = size, bytearray(), threading.Lock(), 0.0

    def add(self, chunk: bytes | str) -> None:
        with self.lock:
            self.data += chunk.encode() if isinstance(chunk, str) else chunk
            if len(self.data) > self.size:
                del self.data[:-self.size]
            self.changed_at = time.monotonic()

    def text(self, limit: int = 16_000, hidden: list[str] | None = None) -> str:
        with self.lock:
            raw = bytes(self.data)
        return clean(raw, hidden or [], limit)


def clean(raw: bytes | str, hidden: list[str], limit: int = 16_000) -> str:
    """Readable text: secrets first, then colours and control signs, then the end that fits."""
    text = hide(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw, hidden)
    text = re.sub(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])", "", text)
    text = re.sub(r"[^\n]*\r(?!\n)", "", text.replace("\r\n", "\n"))
    text = "".join(char for char in text if char in "\n\t" or (char.isprintable()))
    return hide(text, hidden)[-limit:]


def hide(text: str, hidden: list[str]) -> str:
    """Removes known secret values, also in the forms in which programs usually print them."""
    forms: set[str] = set()
    for value in hidden:
        if not value:
            continue
        forms.update({value, quote(value, safe=""), quote_plus(value), json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]})
        lines = [line.strip() for line in value.splitlines()]
        if len(lines) > 1:
            forms.update(line for line in lines if len(line) >= 6)
        if len(value) >= 6:
            forms.add(base64.b64encode(value.encode()).decode().rstrip("="))
    for form in sorted((form for form in forms if form), key=len, reverse=True):
        text = text.replace(form, "[hidden]")
    return text
