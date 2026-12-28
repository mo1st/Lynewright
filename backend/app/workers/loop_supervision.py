"""Keep in-process background loops alive and make their liveness observable.

Any loop registered here is restarted with backoff when it ends with an error,
and reports a beat on every pass so a stopped loop is visible from outside the
process instead of hiding behind a healthy-looking container.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Awaitable, Callable

from app.config import get_settings
from app.services.application_logging import clear_loop_failures, log_loop_failure
from app.workers.worker_backoff import WorkerBackoff

_CATEGORY = "background_loop"
_lock = threading.Lock()
_beats: dict[str, dict[str, float]] = {}


def record_loop_beat(name: str, *, interval_seconds: float) -> None:
    """Note that ``name`` completed a pass; ``interval_seconds`` is its normal period."""
    with _lock:
        entry = _beats.setdefault(name, {"restarts": 0.0})
        entry["last_beat"] = time.monotonic()
        entry["interval_seconds"] = max(0.1, float(interval_seconds))


def forget_loop(name: str) -> None:
    with _lock:
        _beats.pop(name, None)


def loop_liveness() -> dict[str, Any]:
    """Age of every registered loop's last pass, judged against its own period."""
    stale_after_ticks = float(get_settings().background_loop_stale_after_ticks)
    now = time.monotonic()
    loops: dict[str, Any] = {}
    with _lock:
        snapshot = {name: dict(entry) for name, entry in _beats.items()}
    for name, entry in sorted(snapshot.items()):
        last = entry.get("last_beat")
        interval = float(entry.get("interval_seconds") or 0)
        age = None if last is None else max(0.0, now - float(last))
        allowed = interval * stale_after_ticks if interval else None
        alive = age is not None and allowed is not None and age <= allowed
        loops[name] = {
            "alive": alive,
            "seconds_since_last_pass": None if age is None else round(age, 1),
            "stale_after_seconds": None if allowed is None else round(allowed, 1),
            "restarts": int(entry.get("restarts") or 0),
        }
    return {"alive": all(item["alive"] for item in loops.values()), "loops": loops}


async def keep_running(name: str, start: Callable[[], Awaitable[Any]], *, stop: Callable[[], bool]) -> None:
    """Run ``start()`` until ``stop()`` is true, restarting it with backoff if it fails.

    A clean return while ``stop()`` is false is also treated as an unexpected end:
    these loops are meant to run for the life of the process.
    """
    settings = get_settings()
    backoff = WorkerBackoff(
        settings.background_loop_restart_backoff_initial_seconds,
        settings.background_loop_restart_backoff_max_seconds,
    )
    with _lock:
        _beats.setdefault(name, {"restarts": 0.0})
    while not stop():
        began = time.monotonic()
        try:
            await start()
            if stop():
                return
            failure: BaseException = RuntimeError("The loop ended without being asked to stop.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = exc
        if time.monotonic() - began >= backoff.maximum_seconds:
            # It ran for a while before failing: this is a new problem, not a crash loop.
            backoff.reset()
            clear_loop_failures(category=_CATEGORY, source=name)
        delay = backoff.next_delay()
        with _lock:
            entry = _beats.setdefault(name, {"restarts": 0.0})
            entry["restarts"] = float(entry.get("restarts") or 0) + 1
        log_loop_failure(
            category=_CATEGORY, source=name,
            message="A background loop stopped unexpectedly and is being restarted.",
            exc=failure, tick_seconds=delay,
        )
        await asyncio.sleep(delay)
