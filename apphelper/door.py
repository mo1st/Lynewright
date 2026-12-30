# SPDX-License-Identifier: AGPL-3.0-or-later
"""Talks to an app through the door of its gate: a Unix socket that only this helper can reach."""
from __future__ import annotations

import http.client
import socket
import threading
import time
from pathlib import Path
from typing import Callable


class DoorClosed(OSError):
    """The app does not accept connections now."""


class Limit:
    """One time limit for a whole request. Ends the connection when the time is over, or as soon as ``stop`` says so.

    The limit of a socket only counts for each single read. A program that sends a little again and again, or one
    "100 Continue" after the other, would hold its caller for good.
    """

    def __init__(self, seconds: float, stop: Callable[[], bool] | None = None):
        self.until, self.stop, self.ended = time.monotonic() + seconds, stop, False
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.connection: socket.socket | None = None

    def __enter__(self) -> Limit:
        threading.Thread(target=self._watch, daemon=True, name="limit").start()
        return self

    def __exit__(self, *_fault) -> None:
        self.done.set()  # The thread ends at once.

    @property
    def over(self) -> bool:
        return self.ended or time.monotonic() >= self.until

    def hold(self, connection: socket.socket) -> None:
        with self.lock:
            self.connection = connection
        if self.over:
            self._end()

    def _watch(self) -> None:
        while True:
            left = max(0.0, self.until - time.monotonic())
            if self.done.wait(min(left, 0.25) if self.stop else left):
                return
            if time.monotonic() >= self.until or self.stop and self.stop():
                self.ended = True
                return self._end()

    def _end(self) -> None:
        with self.lock:
            try:
                if self.connection:
                    self.connection.shutdown(socket.SHUT_RDWR)  # Wakes the thread that waits for it.
            except OSError:
                pass


def dial(door: str | Path, timeout: float) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    try:
        connection.connect(str(door))
    except OSError:
        connection.close()
        raise
    return connection


def connect(door: str | Path, timeout: float, limit: Limit | None = None) -> socket.socket:
    """A connection to the port of the app. Nothing was sent to the app when this fails. ``TimeoutError`` when its gate says nothing."""
    try:
        connection = dial(door, timeout)
    except OSError as exc:
        raise DoorClosed(f"The app cannot be reached: {exc}") from None
    try:
        if limit:
            limit.hold(connection)
        if connection.recv(1) != b"+":
            raise DoorClosed("The app does not accept connections.")
        return connection
    except (DoorClosed, TimeoutError):
        connection.close()
        raise
    except OSError as exc:
        connection.close()
        raise DoorClosed(f"The app cannot be reached: {exc}") from None


class DoorConnection(http.client.HTTPConnection):
    def __init__(self, door: str | Path, timeout: float, limit: Limit | None = None):
        super().__init__("localhost", timeout=timeout)
        self.door, self.limit = door, limit

    def connect(self) -> None:
        self.sock = connect(self.door, self.timeout or 30, self.limit)


def healthy(door: str | Path, path: str, port: int, timeout: float = 10, stop: Callable[[], bool] | None = None) -> tuple[bool, str]:
    """Whether the app answers within ``timeout`` seconds, and if not, why. ``stop`` ends the question early."""
    with Limit(timeout, stop) as limit:
        try:
            if not path:
                connect(door, timeout, limit).close()
                return True, ""
            connection = DoorConnection(door, timeout, limit)
            try:
                connection.request("GET", path if path.startswith("/") else "/" + path, headers={
                    "Host": f"localhost:{port}", "User-Agent": "lynewright-app-helper", "Connection": "close"})
                status = connection.getresponse().status
            finally:
                connection.close()
            if limit.over:  # A head that we cut off ourselves can look complete.
                raise TimeoutError
            return (200 <= status < 400), f"The health check of {path} was answered with {status}."
        except (OSError, http.client.HTTPException) as exc:
            if isinstance(exc, DoorClosed) and not limit.over:
                return False, f"Nothing listens on port {port}."
            return False, "The program did not answer the health check in time."
