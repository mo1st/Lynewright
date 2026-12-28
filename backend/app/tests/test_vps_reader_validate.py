from __future__ import annotations

import json
import platform
import socket
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.vps_reader_validate import _entry, _redacted_request, _system_checks, _temporary_reader


def test_evidence_records_hashes_without_storing_contents() -> None:
    canary = "LW-CANARY-PUBLIC"
    entry = _entry("P2", "files.read", {"path": "canary.txt"}, "matching hash", "ok",
                   {"data": {"text": canary}}, True)
    assert set(entry) == {"id", "kind", "request", "expected", "actual_code", "sha256", "bytes", "pass", "ts"}
    assert canary not in json.dumps(entry)
    assert len(entry["sha256"]) == 64
    assert entry["bytes"] > 0


def test_evidence_redacts_host_paths_and_traversal() -> None:
    request = {"path": "/home/lynewright/.ssh/authorized_keys", "paths": ["../../etc/passwd", "safe.txt"]}
    assert _redacted_request(request) == {
        "path": "<redacted-path>", "paths": ["<redacted-path>", "safe.txt"],
    }


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets are unavailable")
def test_temporary_test_mode_reader_checks_environment_and_staleness(monkeypatch) -> None:
    mismatch = _temporary_reader(mismatch=True)
    age_301 = _temporary_reader(mismatch=False)
    import time as clock
    from types import SimpleNamespace
    import tools.vps_reader_validate as reader_validate

    now = clock.time()
    # The helper creates a 301-second-old snapshot; shift its clock by 600 seconds.
    monkeypatch.setattr(reader_validate, "time", SimpleNamespace(time=lambda: now - 600))
    stale = _temporary_reader(mismatch=False)
    assert mismatch["code"] == "environment_mismatch"
    assert age_301["code"] == "ok"
    assert stale["code"] == "spool_stale"
    assert "fixture" not in json.dumps(mismatch.get("data"))


def test_non_linux_system_tests_are_reported_as_not_run(monkeypatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    entries, detail = _system_checks("unused")
    assert {item["id"] for item in entries} == {"N11", "S1", "S2", "S3", "S4", "S5", "S6"}
    assert all(item["actual_code"] == "not_run" and item["pass"] is False for item in entries)
    assert detail["reader_memory_bytes"] is None
    assert detail["spool_size_bytes"] is None
