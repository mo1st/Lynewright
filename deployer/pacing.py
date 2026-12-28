"""How often the host workers talk to the API. Every number is an environment setting.

A worker asks the API to hold its claim until there is work (``wait_seconds``).
An API that predates this ignores the field and answers at once; the worker
notices the early empty answer and keeps the short poll it always used, so
either side can be released first.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error


def seconds(name: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.environ.get(name, "").strip() or default))
    except ValueError:
        return float(default)


def claim_wait_seconds() -> float:
    """Longest wait asked of the API; 0 keeps plain short polling."""
    return seconds("LYNEWRIGHT_WORKER_CLAIM_WAIT_SECONDS", 15)


def claim_timeout_margin_seconds() -> float:
    """Extra HTTP timeout on top of the wait, so a held claim is never cut short."""
    return seconds("LYNEWRIGHT_WORKER_CLAIM_TIMEOUT_MARGIN_SECONDS", 15, minimum=1)


def claim_reprobe_seconds() -> float:
    """After an API refused the wait field, how long before offering it again."""
    return seconds("LYNEWRIGHT_WORKER_CLAIM_REPROBE_SECONDS", 300)


def poll_seconds() -> float:
    """Pause between looks when the API answered at once with nothing."""
    return seconds("LYNEWRIGHT_WORKER_POLL_SECONDS", 3, minimum=0.1)


def relay_poll_seconds() -> float:
    return seconds("LYNEWRIGHT_SOURCE_RELAY_POLL_SECONDS", 1, minimum=0.1)


def steady_check_seconds() -> float:
    """How often a healthy, unchanged runtime is re-verified with the API."""
    return seconds("LYNEWRIGHT_WORKER_STEADY_CHECK_SECONDS", 15)


def check_attention_seconds() -> float:
    """How long container checks may keep failing (Podman timing out or erroring)
    before the worker reports recoverable attention; 0 turns the time limit off."""
    return seconds("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_SECONDS", 600)


def check_attention_failures() -> int:
    """How many consecutive failed container checks lead to that report; 0 turns the count off."""
    return int(seconds("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES", 20))


def runtime_sync_seconds() -> float:
    return seconds("LYNEWRIGHT_SOURCE_RUNTIME_SYNC_SECONDS", 10, minimum=1)


def build_capabilities_refresh_seconds() -> float:
    return seconds("LYNEWRIGHT_SOURCE_CAPABILITIES_REFRESH_SECONDS", 30)


def runtime_capabilities_refresh_seconds() -> float:
    return seconds("LYNEWRIGHT_SOURCE_RUNTIME_CAPABILITIES_REFRESH_SECONDS", 15)


def pause(duration: float, stopping) -> None:
    """Sleep in short slices so a stop request is honoured promptly."""
    deadline = time.monotonic() + max(0.0, duration)
    while not stopping():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


def fingerprint(report: dict, *, ignore: tuple[str, ...] = ()) -> str:
    kept = {key: value for key, value in report.items() if key not in ignore}
    return hashlib.sha256(json.dumps(kept, sort_keys=True, default=str).encode()).hexdigest()


class Refresh:
    """Send a report when it changed, otherwise only once per interval."""

    def __init__(self) -> None:
        self.last = None
        self.at = 0.0

    def due(self, value: str, interval: float) -> bool:
        return value != self.last or time.monotonic() - self.at >= interval

    def sent(self, value: str) -> None:
        self.last, self.at = value, time.monotonic()

    def remaining(self, interval: float) -> float:
        return max(0.0, self.at + interval - time.monotonic())


class WaitingClaim:
    """One claim endpoint, asked with a server-side wait when the API supports it.

    ``post(path, payload, timeout)`` performs the request. Nothing is retried
    here except the single plain claim that follows a refused wait field.
    """

    def __init__(self, post, path: str, *, poll, base_timeout: float) -> None:
        self.post, self.path, self.poll, self.base_timeout = post, path, poll, base_timeout
        self.plain_until = 0.0
        self.elapsed = 0.0

    def wait_for(self, limit: float | None = None) -> float:
        wait = claim_wait_seconds()
        if time.monotonic() < self.plain_until:
            return 0.0
        if limit is not None:
            wait = min(wait, max(0.0, limit))
        return round(wait, 3)

    def ask(self, limit: float | None = None) -> dict:
        wait = self.wait_for(limit)
        started = time.monotonic()
        try:
            if wait <= 0:
                return self.post(self.path, {}, self.base_timeout)
            try:
                return self.post(self.path, {"wait_seconds": wait},
                                 max(self.base_timeout, wait + claim_timeout_margin_seconds()))
            except urllib.error.HTTPError as exc:
                if exc.code not in {400, 422}:
                    raise
                # This API rejects the field: ask the way it understands, and
                # offer the wait again later in case the API was updated.
                self.plain_until = time.monotonic() + claim_reprobe_seconds()
                return self.post(self.path, {}, self.base_timeout)
        finally:
            self.elapsed = time.monotonic() - started

    def rest(self) -> float:
        """Pause owed before the next look: none after a claim the API held,
        the usual short poll after one it answered at once."""
        return max(0.0, self.poll() - self.elapsed)
