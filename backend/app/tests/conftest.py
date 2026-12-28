import os

# Storage-quota tests are written against the original 512 MB / 5 GB fixture limits;
# production defaults are higher and configurable.
os.environ.setdefault("LYNEWRIGHT_SOURCE_STORAGE_PER_PROJECT_BYTES", "512000000")
os.environ.setdefault("LYNEWRIGHT_SOURCE_STORAGE_PER_TENANT_BYTES", "5000000000")

# Loaded before any test replaces log_event: a first import during such a test would keep the
# replacement in the middleware for every later test.
import app.middleware.request_logging  # noqa: E402,F401

import threading  # noqa: E402

import pytest  # noqa: E402

_MESSAGE_THREADS = ("line-notify-", "line-remind-", "line-tries-", "line-held-")


@pytest.fixture(autouse=True)
def _finish_message_threads(monkeypatch):
    """Let a test's own message threads end before the next test starts.

    The engine sends messages from short-lived threads. One that outlives its test would call
    whatever the next test put in place of send_notification. Asking for monkeypatch makes this
    run before the replacements of this test are taken away.
    """
    yield
    for thread in threading.enumerate():
        if thread.name.startswith(_MESSAGE_THREADS):
            thread.join(timeout=5)
