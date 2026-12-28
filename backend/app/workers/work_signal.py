"""In-process wake-up for the job worker.

The worker polls its queues less often while nothing is queued. Code that adds
work in this same process calls ``signal_work()`` so the worker looks at once;
work added by another process is still found by the next (slower) poll.
"""
from __future__ import annotations

import threading
import time

_work = threading.Event()


def signal_work() -> None:
    _work.set()


def wait_for_work(stop: threading.Event | None, delay: float, *, slice_seconds: float = 0.25) -> bool:
    """Wait up to ``delay`` seconds; return True as soon as work was signalled."""
    deadline = time.monotonic() + max(0.0, float(delay))
    while True:
        remaining = deadline - time.monotonic()
        if _work.wait(max(0.0, min(slice_seconds, remaining))):
            _work.clear()
            return True
        if remaining <= slice_seconds or (stop is not None and stop.is_set()):
            return False


class IdlePacer:
    """Poll interval that lengthens while idle and snaps back when there is work."""

    def __init__(self, base_seconds: float, max_seconds: float, multiplier: float) -> None:
        self.base = max(0.1, float(base_seconds))
        self.maximum = max(self.base, float(max_seconds))
        self.multiplier = max(1.0, float(multiplier))
        self.current = self.base

    def busy(self) -> float:
        self.current = self.base
        return self.current

    def idle(self) -> float:
        delay = self.current
        self.current = min(self.maximum, self.current * self.multiplier)
        return delay
