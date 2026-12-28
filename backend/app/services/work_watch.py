"""Wake waiting callers when the shared database changes.

Workers used to ask "anything for me?" every few seconds. A claim may now wait
on the server instead: the request parks on the event loop (no pool thread is
held) and is woken when a commit, from this process or any other process using
the same database file, leaves work for that caller.

One watcher thread per database file samples ``PRAGMA data_version`` on a
persistent read-only connection. When the value moves it runs each distinct
probe once and wakes only the waiters whose own pending work changed, so
unrelated writes cost a few tiny reads rather than one claim per waiter. The
thread exists only while somebody is waiting.

Nothing here decides what may be claimed: a woken waiter runs the ordinary
claim, with all of its checks, exactly as a polling worker would.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Iterator

from starlette.concurrency import run_in_threadpool

from app.config import get_settings


@dataclass(frozen=True)
class Probe:
    """A read-only query listing pending work as rows of ``(key, token)``.

    ``key`` names the waiter the work is for and ``token`` changes whenever that
    waiter's pending set changes. A probe may report more than a claim would
    hand out, never less; it is only a hint to look.
    """
    sql: str


def pending_probe(*selects: str) -> Probe:
    """Combine selects of ``(key, token)`` rows into one probe, one row per key."""
    return Probe("SELECT key,group_concat(token) FROM (" + " UNION ALL ".join(
        f"SELECT key,token FROM ({select})" for select in selects) + ") GROUP BY key")


class _Subscriber:
    __slots__ = ("probe", "key", "loop", "event", "seen")

    def __init__(self, probe: Probe, key: str, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        self.probe, self.key, self.loop, self.event, self.seen = probe, key, loop, event, None


class ChangeWatcher:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._kick = threading.Event()
        self._subscribers: set[_Subscriber] = set()
        self._listeners = 0
        self._generation = 0
        self._dirty = False
        self._thread: threading.Thread | None = None

    # -- registration (any thread) -------------------------------------------------
    def _retain_locked(self) -> None:
        # A newcomer may have missed a commit made just before it arrived, so the
        # next pass always looks once on its behalf.
        self._dirty = True
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="work-watch", daemon=True)
            self._thread.start()
        self._kick.set()

    def subscribe(self, probe: Probe, key: str, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> _Subscriber:
        subscriber = _Subscriber(probe, key, loop, event)
        with self._lock:
            self._subscribers.add(subscriber)
            self._retain_locked()
        return subscriber

    def unsubscribe(self, subscriber: _Subscriber) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def retain(self) -> None:
        with self._lock:
            self._listeners += 1
            self._retain_locked()

    def release(self) -> None:
        with self._lock:
            self._listeners = max(0, self._listeners - 1)

    def mark(self) -> int:
        with self._lock:
            return self._generation

    def wait(self, mark: int, timeout: float) -> bool:
        """Block until something changed after ``mark`` or ``timeout`` passed."""
        with self._changed:
            return self._changed.wait_for(lambda: self._generation != mark, max(0.0, timeout))

    def signal(self) -> None:
        """A commit made in this process: do not wait for the next sample."""
        with self._changed:
            if self._thread is None:
                return
            self._dirty = True
            self._generation += 1
            self._changed.notify_all()
        self._kick.set()

    # -- watcher thread ------------------------------------------------------------
    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1.0,
                             isolation_level=None, check_same_thread=False)
        db.execute("PRAGMA query_only=ON")
        return db

    @staticmethod
    def _tokens(db: sqlite3.Connection, probe: Probe) -> dict[str, str]:
        try:
            return {str(key): str(token) for key, token in db.execute(probe.sql).fetchall() if token}
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return {}  # Nothing was ever queued in a table that does not exist yet.
            raise

    def _publish(self, tokens: dict[Probe, dict[str, str]] | None) -> None:
        with self._changed:
            self._generation += 1
            self._changed.notify_all()
            for subscriber in self._subscribers:
                if tokens is None:
                    wake = True  # The database could not be read: let every waiter look for itself.
                else:
                    found = tokens.get(subscriber.probe)
                    token = found.get(subscriber.key, "") if found is not None else ""
                    wake = bool(token) and token != subscriber.seen
                    if wake:
                        subscriber.seen = token
                if wake:
                    try:
                        subscriber.loop.call_soon_threadsafe(subscriber.event.set)
                    except RuntimeError:
                        pass  # Its event loop is gone; the waiter no longer exists.

    def _run(self) -> None:
        interval = get_settings().work_watch_interval_seconds
        db: sqlite3.Connection | None = None
        last: Any = None
        try:
            while True:
                self._kick.clear()
                with self._lock:
                    if not self._subscribers and not self._listeners:
                        self._thread = None
                        return
                    dirty, self._dirty = self._dirty, False
                    probes = {subscriber.probe for subscriber in self._subscribers}
                try:
                    if db is None:
                        db = self._open()
                    version = db.execute("PRAGMA data_version").fetchone()[0]
                    if dirty or version != last:
                        last = version
                        self._publish({probe: self._tokens(db, probe) for probe in probes})
                except sqlite3.Error:
                    if db is not None:
                        try: db.close()
                        except sqlite3.Error: pass
                    db, last = None, None
                    self._publish(None)
                self._kick.wait(interval)
        finally:
            if db is not None:
                try: db.close()
                except sqlite3.Error: pass


_WATCHERS: dict[str, ChangeWatcher] = {}
_WATCHERS_LOCK = threading.Lock()
_waiting = 0


def watcher_for(store: Any) -> ChangeWatcher | None:
    """The watcher of the store's database file; None when it has no file to watch."""
    if getattr(store, "_connection_factory", None) is not None:
        return None
    from app.database import get_db_path
    path = get_db_path().resolve()
    with _WATCHERS_LOCK:
        watcher = _WATCHERS.get(str(path))
        if watcher is None:
            watcher = _WATCHERS[str(path)] = ChangeWatcher(path)
        return watcher


def signal_change(store: Any) -> None:
    """Tell waiters in this process that a commit just happened."""
    watcher = watcher_for(store)
    if watcher is not None:
        watcher.signal()


def waiting_claims() -> int:
    return _waiting


def _admit(limit: int) -> bool:
    global _waiting
    with _WATCHERS_LOCK:
        if _waiting >= limit:
            return False
        _waiting += 1
        return True


def _leave() -> None:
    global _waiting
    with _WATCHERS_LOCK:
        _waiting = max(0, _waiting - 1)


async def _gone(disconnected: Callable[[], Any] | None) -> bool:
    if disconnected is None:
        return False
    try:
        return bool(await disconnected())
    except Exception:
        return False


async def claim_with_wait(store: Any, *, probe: Probe, key: str, wait_seconds: float,
                          claim: Callable[[], Any], ready: Callable[[Any], bool] = bool,
                          refresh_on_timeout: bool = False,
                          disconnected: Callable[[], Any] | None = None,
                          revalidate: Callable[[], Any] | None = None) -> Any:
    """Run ``claim`` now; if it has nothing, wait for work without holding a pool thread.

    ``claim`` is the ordinary synchronous claim and only ever runs in the thread
    pool, for as long as it actually takes. Without a wait, without a database
    file to watch, or when too many requests already wait, this is one plain claim.
    ``revalidate`` repeats the caller's admission check before any claim made
    after waiting, so a caller whose access ended meanwhile is refused, not served.
    """
    settings = get_settings()
    wait = min(max(0.0, float(wait_seconds or 0)), settings.worker_claim_wait_max_seconds)
    watcher = watcher_for(store) if wait > 0 else None
    if watcher is None or not _admit(settings.worker_claim_max_waiters):
        return await run_in_threadpool(claim)
    def again() -> Any:
        if revalidate is not None:
            revalidate()
        return claim()

    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    # Subscribe before the first look so work committed in between still wakes us.
    subscriber = watcher.subscribe(probe, key, loop, event)
    try:
        deadline = loop.time() + wait
        result = await run_in_threadpool(claim)
        while not ready(result):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except asyncio.TimeoutError:
                break
            event.clear()
            if await _gone(disconnected):
                return result  # Never take work for a caller that already hung up.
            result = await run_in_threadpool(again)
        else:
            return result
        if refresh_on_timeout and not await _gone(disconnected):
            result = await run_in_threadpool(again)
        return result
    finally:
        watcher.unsubscribe(subscriber)
        _leave()


class _Listener:
    def __init__(self, watcher: ChangeWatcher | None, interval: float) -> None:
        self._watcher, self._interval = watcher, interval

    def mark(self) -> int:
        return self._watcher.mark() if self._watcher is not None else 0

    def wait(self, mark: int, timeout: float) -> bool:
        if self._watcher is None:
            time.sleep(max(0.0, min(timeout, self._interval)))
            return True
        return self._watcher.wait(mark, timeout)


@contextmanager
def change_listener(store: Any) -> Iterator[_Listener]:
    """For a blocking caller that re-reads the database until its answer arrives.

    Take ``mark()`` before reading and ``wait(mark, timeout)`` after: the wait
    ends as soon as the database changed since the mark. A store without a
    database file falls back to a short sleep.
    """
    watcher = watcher_for(store)
    if watcher is None:
        yield _Listener(None, get_settings().work_watch_interval_seconds)
        return
    watcher.retain()
    try:
        yield _Listener(watcher, 0.0)
    finally:
        watcher.release()
