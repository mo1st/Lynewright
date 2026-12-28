from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services.vps_access.spool import (
    MAX_LOG_LINE_CHARS, MAX_LOG_LINES, load_snapshot, parse_stats, sanitize_inspect,
    sanitize_journal_line, sanitize_log_line, sanitize_logs, sanitize_systemd,
    _stale_after_seconds, spool_freshness, validate_inspect_record, validate_resources, write_snapshot,
)



def _iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")

def test_json_logs_keep_allowlisted_fields_and_strip_route_query() -> None:
    line = json.dumps({"time": "now", "message": "started", "route": "/api/run?token=secret",
                       "request_headers": {"authorization": "hidden"}})
    result = json.loads(sanitize_log_line(line))
    assert result == {"time": "now", "message": "started", "route": "/api/run"}


@pytest.mark.parametrize("line,reason", [
    ("event=" + "A" * 40, "long_secret"),
    ("user=someone@example.test", "email"),
    ("Authorization: Basic abc123", "credential"),
    ("https://example.test/path?q=secret", "url_query"),
    ("-----BEGIN PRIVATE KEY-----", "pem"),
])
def test_fail_closed_replaces_the_entire_suspicious_line(line: str, reason: str) -> None:
    result = sanitize_log_line(json.dumps({"level": "info", "message": line, "status": "ok"}))
    assert result == f"[withheld: {reason}]"


def test_sanitizer_error_withholds_all_lines_and_caps_count_and_length() -> None:
    assert sanitize_logs([object()]) == {"withheld": True, "reason": "sanitizer_error"}
    result = sanitize_logs(["x" * 501 for _ in range(MAX_LOG_LINES + 1)])
    assert result["withheld"] is False
    assert len(result["lines"]) == MAX_LOG_LINES
    assert all(len(line) <= MAX_LOG_LINE_CHARS for line in result["lines"])


def test_journal_inspect_systemd_and_stats_are_structured_allowlists() -> None:
    journal = sanitize_journal_line(json.dumps({
        "__REALTIME_TIMESTAMP": "123", "PRIORITY": "6", "MESSAGE": "ready",
        "_PID": "987", "CODE_FILE": "/private/source.py",
    }))
    assert journal == {"__REALTIME_TIMESTAMP": "123", "PRIORITY": "6", "MESSAGE": "ready"}

    inspect = sanitize_inspect({
        "Name": "/api", "State": {"Status": "running", "Running": True,
                                    "Health": {"Status": "healthy", "Log": "secret"},
                                    "StartedAt": "now", "ExitCode": 0, "Pid": 1},
        "RestartCount": 2, "ImageName": "registry.example/api:latest", "Image": "a" * 64,
        "Config": {"Labels": {"com.docker.compose.project": "lynewright",
                                "com.docker.compose.service": "api", "private": "secret"}, "Env": ["SECRET=x"]},
        "Mounts": [{"Source": "/private"}],
    })
    assert set(inspect) == {"Name", "State", "RestartCount", "ImageName", "Image", "Labels"}
    assert set(inspect["State"]) == {"Status", "Running", "Health", "StartedAt", "ExitCode"}
    assert inspect["Labels"] == {"com.docker.compose.project": "lynewright", "com.docker.compose.service": "api"}
    assert "Env" not in json.dumps(inspect)
    assert validate_inspect_record(inspect) == inspect

    systemd = sanitize_systemd({"ActiveState": "active", "SubState": "running", "Environment": "secret=x",
                                "ExecMainStatus": "0", "NRestarts": "2"})
    assert systemd == {"ActiveState": "active", "SubState": "running", "ExecMainStatus": "0", "NRestarts": "2"}
    stats = parse_stats(json.dumps([{"Name": "api", "CPU %": "2%", "MemUsage": "3MiB / 4MiB",
                                     "PIDs": "3", "Secrets": "never"}]))
    assert stats == [{"name": "api", "cpu_percent": "2%", "memory_usage": "3MiB",
                      "memory_limit": "4MiB", "pids": 3}]
    assert validate_resources({"cpu_load": [0.1, 0.2, 0.3],
                               "memory": {"total_bytes": 10, "available_bytes": 4}, "stats": stats})["stats"] == stats



def test_podman_54_lowercase_stats_sample_is_parsed() -> None:
    sample = {
        "id": "0123456789ab", "name": "proxy", "cpu_percent": "1.77%",
        "mem_usage": "12.5MB / 4GB", "pids": "13",
    }

    assert parse_stats([sample]) == [{
        "name": "proxy", "cpu_percent": "1.77%", "memory_usage": "12.5MB",
        "memory_limit": "4GB", "pids": 13,
    }]


@pytest.mark.parametrize(("value", "expected"), [
    ("abc", 900), ("50", 120), ("99999", 3600),
])
def test_spool_stale_threshold_environment_is_bounded(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: int,
) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_SPOOL_STALE_SECONDS", value)

    assert _stale_after_seconds() == expected


def test_spool_freshness_reports_success_stale_and_collector_state(tmp_path: Path) -> None:
    now = 20_000
    spool = tmp_path / "fresh"
    write_snapshot(spool, "host", {"resources": {}}, now=now)
    write_snapshot(spool, "_collector", {
        "run_started_at": _iso(now - 10), "run_finished_at": _iso(now),
        "result": "ok", "pid_hash": "must-not-escape",
    }, now=now)

    record = load_snapshot(spool, "host", now=now)
    freshness = record["freshness"]
    assert freshness["snapshot_age_seconds"] == 0
    assert freshness["stale_after_seconds"] == 900
    assert freshness["collector_state"] == "ok"
    assert freshness["collector_last_started_at"] == _iso(now - 10)
    assert freshness["collector_last_finished_at"] == _iso(now)
    assert "pid_hash" not in json.dumps(freshness)
    assert len(json.dumps(freshness, separators=(",", ":")).encode("utf-8")) <= 512

    stale = tmp_path / "stale"
    old = now - 1000
    write_snapshot(stale, "api", {"logs": {"withheld": False, "lines": ["safe"]}}, now=old)
    write_snapshot(stale, "_collector", {
        "run_started_at": _iso(old - 20), "run_finished_at": _iso(old), "result": "ok",
    }, now=old)
    with pytest.raises(TimeoutError, match="spool_stale") as error:
        load_snapshot(stale, "api", now=now)
    assert error.value.detail["snapshot_age_seconds"] == 1000
    assert error.value.detail["collector_state"] == "failing"


# An unfinished run is judged by its elapsed time.
# (start_age, previous_finish_age) -> state; the timer gap between runs is ~300 s.
@pytest.mark.parametrize(("start_age", "finish_age", "expected"), [
    (30, 330, "running"),     # normal run in progress, 300 s after the previous finish
    (0, 400, "running"),      # run just started after a 400 s gap: still normal
    (400, 700, "failing"),    # started 400 s ago and never finished (e.g. OOM-killed)
    (30, 1000, "failing"),    # running now, but the last good finish is older than 900 s
    (30, None, "running"),    # first ever run, in progress
    (200, None, "failing"),   # first ever run, overdue
])
def test_spool_freshness_detects_long_running_collector(
    tmp_path: Path, start_age: int, finish_age: int | None, expected: str,
) -> None:
    now = 30_000
    spool = tmp_path / f"{start_age}-{finish_age}"
    write_snapshot(spool, "host", {"resources": {}}, now=now)
    collector = {"run_started_at": _iso(now - start_age)}
    if finish_age is not None:
        collector["run_finished_at"] = _iso(now - finish_age)
    write_snapshot(spool, "_collector", collector, now=now)

    assert spool_freshness(spool, now, 900)["collector_state"] == expected


def test_missing_collector_is_backward_compatible_and_unknown(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    write_snapshot(spool, "host", {"resources": {}}, now=40_000)

    freshness = spool_freshness(spool, 40_000, 900)

    assert freshness["collector_state"] == "unknown"
    assert freshness["collector_last_started_at"] is None
    assert freshness["collector_last_finished_at"] is None


def test_spooled_metadata_is_type_checked_redacted_and_bounded() -> None:
    inspect = validate_inspect_record({
        "Name": "/api", "State": {"Status": "token=fixture-secret", "Running": True,
            "StartedAt": "x" * 700, "Health": {"Status": "healthy"}, "ExitCode": 0},
        "RestartCount": 1, "ImageName": "api", "Image": "a" * 64,
        "Labels": {"com.docker.compose.project": "lynewright"},
    })
    assert "fixture-secret" not in json.dumps(inspect)
    assert len(inspect["State"]["StartedAt"]) == 500
    with pytest.raises(ValueError, match="running flag"):
        validate_inspect_record({"State": {"Running": "yes"}})

    systemd = sanitize_systemd({"ActiveState": "x" * 700})
    assert len(systemd["ActiveState"]) == 500

    row = {"name": "x" * 700, "cpu_percent": "token=fixture-secret",
           "memory_usage": "1MiB", "memory_limit": "2MiB", "pids": 1}
    result = validate_resources({"cpu_load": [0.1, 0.2, 0.3],
        "memory": {"total_bytes": 10, "available_bytes": 4}, "stats": [row] * 501})
    assert len(result["stats"]) == 500
    assert len(result["stats"][0]["name"]) == 500
    assert "fixture-secret" not in json.dumps(result)


def test_atomic_snapshot_permissions_size_cap_and_staleness(tmp_path: Path) -> None:
    written = write_snapshot(tmp_path / "spool", "api", {"logs": {"withheld": False, "lines": ["ready"]}}, now=100)
    target = tmp_path / "spool" / "v1" / "api.json"
    assert written == target.stat().st_size
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert load_snapshot(tmp_path / "spool", "api", now=200)["logs"]["lines"] == ["ready"]
    with pytest.raises(TimeoutError, match="spool_stale"):
        load_snapshot(tmp_path / "spool", "api", now=1101)

    write_snapshot(tmp_path / "spool", "large", {"payload": "x" * 4096}, max_bytes=1024)
    assert load_snapshot(tmp_path / "spool", "large", now=100)["withheld"] is True


def test_v2_threshold_equals_interval_is_stale(tmp_path: Path) -> None:
    t = 1_000
    spool = tmp_path / "spool"
    write_snapshot(spool, "api", {"logs": {"withheld": False, "lines": ["ready"]}}, now=t)

    record = load_snapshot(spool, "api", now=t + 301)

    assert record["freshness"]["snapshot_age_seconds"] == 301



def test_collector_snapshot_reader_refuses_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "spool" / "v1"
    root.mkdir(parents=True)
    target = tmp_path / "collector.json"
    target.write_text(json.dumps({"schema": 1, "generated_at": _iso(50_000)}), encoding="utf-8")
    try:
        (root / "_collector.json").symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    with pytest.raises((OSError, ValueError)):
        load_snapshot(tmp_path / "spool", "_collector")


def test_snapshot_reader_refuses_symlinks_and_invalid_names(tmp_path: Path) -> None:
    root = tmp_path / "spool" / "v1"
    root.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps({"schema": 1, "generated_at": "2026-01-01T00:00:00Z"}), encoding="utf-8")
    try:
        (root / "api.json").symlink_to(elsewhere)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises((OSError, ValueError)):  # lstat sees the symlink first and refuses it
        load_snapshot(tmp_path / "spool", "api")
    with pytest.raises(ValueError, match="service name"):
        load_snapshot(tmp_path / "spool", "../api")
