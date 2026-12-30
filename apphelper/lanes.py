# SPDX-License-Identifier: AGPL-3.0-or-later
"""One thing at a time for each app, many apps at the same time."""
from __future__ import annotations

import threading
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Callable


class Lanes:
    def __init__(self, together: int, name: str):
        self.pool = ThreadPoolExecutor(together, thread_name_prefix=name)
        self.waiting: dict[str, deque] = {}
        self.lock = threading.Lock()

    def busy(self, key: str) -> bool:
        with self.lock:
            return key in self.waiting

    def followed(self, key: str) -> bool:
        """Whether something else waits behind the present work of this app."""
        with self.lock:
            return len(self.waiting.get(key, ())) > 1

    def add(self, key: str, work: Callable[[], None], *, only_if_free: bool = False) -> bool:
        with self.lock:
            if key in self.waiting:
                if only_if_free:
                    return False
                self.waiting[key].append(work)
                return True
            self.waiting[key] = deque([work])
        try:
            self.pool.submit(self._run, key)
        except RuntimeError:  # The helper is ending.
            with self.lock:
                self.waiting.pop(key, None)
            return False
        return True

    def _run(self, key: str) -> None:
        while True:
            with self.lock:
                if not self.waiting[key]:
                    del self.waiting[key]
                    return
                work = self.waiting[key][0]
            try:
                work()
            except Exception:  # noqa: BLE001 - one app must never stop the others
                traceback.print_exc()
            with self.lock:
                self.waiting[key].popleft()

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)
