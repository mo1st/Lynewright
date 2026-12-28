from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

from app.services.vps_access.audit import AuditLog
from app.services.vps_access.guard import AccessDenied, PathGuard
from app.services.vps_access.policy import AccessPolicy, DEFAULT_DENY_GLOBS, ProjectPolicy
from app.services.vps_access.read_tools import VpsReadTools, subprocess_runner
from app.services.vps_access.spool import write_snapshot


def _tools(
    root: Path,
    *,
    runner=None,
    now=lambda: 100.0,
    max_read_bytes: int = 12,
    max_search_results: int = 10,
    log_source: str = "journal",
) -> tuple[VpsReadTools, sqlite3.Connection]:
    project = ProjectPolicy(
        "sample",
        str(root),
        True,
        ("api.service",),
        ("api.service",),
        (),
        max_read_bytes=max_read_bytes,
        max_search_results=max_search_results,
        log_source=log_source,
    )
    guard = PathGuard(AccessPolicy({"sample": project}, DEFAULT_DENY_GLOBS, ()))
    db = sqlite3.connect(":memory:")
    audit = AuditLog(db, now=now)
    return VpsReadTools(guard, audit, runner=runner or subprocess_runner, now=now), db


def test_projects_list_exposes_only_project_relative_root_label(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    tools, _db = _tools(root)
    result = tools.projects_list("operator")
    assert result["projects"] == [{"project_id": "sample", "root_label": ".", "writable": True}]
    assert str(root) not in json.dumps(result)


def test_files_list_hides_denied_entries_and_counts_them(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("hidden", encoding="utf-8")
    (root / "visible.txt").write_text("visible", encoding="utf-8")
    tools, _db = _tools(root)
    result = tools.files_list("operator", "sample")
    assert [item["name"] for item in result["files"]] == ["visible.txt"]
    assert result["hidden_count"] == 1


def test_files_read_truncates_text_but_hashes_whole_file(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    body = b"prefix password=secret-value and the rest"
    (root / "sample.txt").write_bytes(body)
    tools, _db = _tools(root, max_read_bytes=32)
    result = tools.files_read("operator", "sample", "sample.txt")
    import hashlib

    assert result["sha256"] == hashlib.sha256(body).hexdigest()
    assert result["size_bytes"] == len(body)
    assert result["truncated"] is True
    assert len(result["text"].encode("utf-8")) <= 32
    assert "secret-value" not in result["text"]
    assert "[REDACTED:key]" in result["text"]


def test_binary_read_returns_metadata_only(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "image.bin").write_bytes(b"\x89PNG\r\n\x00binary")
    tools, _db = _tools(root)
    result = tools.files_read("operator", "sample", "image.bin")
    assert result["binary"] is True
    assert "text" not in result
    assert result["sha256"]


def test_search_caps_results_and_redacts_snippets(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.txt").write_text("needle token=hiddenSearchSecret\n", encoding="utf-8")
    (root / "b.txt").write_text("needle token=hiddenSearchSecret\n", encoding="utf-8")
    tools, _db = _tools(root, max_search_results=1)
    result = tools.files_search("operator", "sample", "needle", limit=1)
    assert len(result["results"]) == 1
    assert result["truncated"] is True
    assert "hiddenSearchSecret" not in json.dumps(result)
    assert "[REDACTED:key]" in result["results"][0]["snippet"]


def test_search_rate_limit_is_audited(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    tools, db = _tools(root, now=lambda: 100.0)
    for _ in range(10):
        tools.files_search("operator", "sample", "missing", limit=10)
    with pytest.raises(AccessDenied) as error:
        tools.files_search("operator", "sample", "missing", limit=10)
    assert error.value.code == "rate_limited"
    rows = db.execute("SELECT outcome FROM vps_audit ORDER BY sequence").fetchall()
    assert len(rows) == 11
    assert rows[-1][0] == "denied"


def test_logs_tail_allows_only_configured_service_and_uses_argv(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> str:
        assert isinstance(argv, list)
        calls.append(argv)
        return "password=hiddenLogSecret\nBearer hiddenBearerSecret123\n"

    tools, db = _tools(root, runner=runner)
    result = tools.logs_tail("operator", "sample", "api.service", lines=2)
    assert calls == [[
        "journalctl", "--user", "-u", "api.service", "-n", "2", "--no-pager", "-o", "short-iso",
    ]]
    assert "hiddenLogSecret" not in result["lines"]
    assert "hiddenBearerSecret123" not in result["lines"]

    with pytest.raises(AccessDenied):
        tools.logs_tail("operator", "sample", "unlisted.service")
    rows = db.execute("SELECT outcome FROM vps_audit ORDER BY sequence").fetchall()
    assert [row[0] for row in rows] == ["success", "denied"]


def test_default_runner_never_enables_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.vps_access import read_tools

    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append((argv, kwargs))
        return SimpleNamespace(stdout="ok")

    monkeypatch.setattr(read_tools.subprocess, "run", fake_run)
    assert subprocess_runner(["journalctl", "--user"]) == "ok"
    assert isinstance(calls[0][0], list)
    assert calls[0][1].get("shell", False) is False


def test_services_inspect_and_resources_snapshot_use_allowlisted_commands(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    calls: list[list[str]] = []

    def runner(argv: Sequence[str]) -> str:
        assert isinstance(argv, list)
        calls.append(argv)
        if argv[0] == "systemctl":
            return "ActiveState=active\nActiveEnterTimestamp=Today\nSubState=running\n"
        return json.dumps([{"MemUsage": "1.5MiB / 4GiB"}])

    tools, _db = _tools(root, runner=runner)
    inspected = tools.services_inspect("operator", "sample", "api.service")
    snapshot = tools.resources_snapshot("operator")
    assert inspected["state"] == "active"
    assert inspected["active_since"] == "Today"
    assert calls[0][:3] == ["systemctl", "--user", "show"]
    assert calls[1] == ["podman", "stats", "--no-stream", "--format", "json"]
    assert snapshot["containers"]["count"] == 1
    assert snapshot["containers"]["memory_bytes"] == 1_572_864
    json.dumps(snapshot)


def _spool_fixture(spool: Path, now: float) -> None:
    import datetime

    iso = lambda value: datetime.datetime.fromtimestamp(
        value, datetime.timezone.utc,
    ).isoformat().replace("+00:00", "Z")
    write_snapshot(spool, "api.service", {
        "logs": {"withheld": False, "lines": ["ready"]},
        "inspect": {"Name": "/api.service", "State": {"Status": "active"}},
        "systemd": {"ActiveState": "active"},
    }, now=now)
    write_snapshot(spool, "host", {
        "resources": {"cpu_load": [0.1, 0.2, 0.3],
                      "memory": {"total_bytes": 1000, "available_bytes": 400},
                      "stats": []},
    }, now=now)
    write_snapshot(spool, "_collector", {
        "run_started_at": iso(now - 10), "run_finished_at": iso(now), "result": "ok",
        "pid_hash": "must-not-escape",
    }, now=now)


def test_spool_backed_reads_include_freshness(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    tools, _db = _tools(root, now=lambda: 100.0, log_source="spool")
    spool = tmp_path / "spool"
    _spool_fixture(spool, 100.0)
    tools.spool_dir = str(spool)

    logs = tools.logs_tail("operator", "sample", "api.service")
    inspected = tools.services_inspect("operator", "sample", "api.service")
    resources = tools.resources_snapshot("operator")

    assert logs["freshness"]["collector_state"] == "ok"
    assert inspected["freshness"]["collector_state"] == "ok"
    assert resources["freshness"]["collector_state"] == "ok"
    assert resources["freshness"]["snapshot_age_seconds"] == 0


def test_spool_stale_error_carries_freshness_detail(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    now = 20_000.0
    tools, _db = _tools(root, now=lambda: now, log_source="spool")
    spool = tmp_path / "spool"
    old = now - 1000
    _spool_fixture(spool, old)
    tools.spool_dir = str(spool)

    with pytest.raises(AccessDenied) as error:
        tools.logs_tail("operator", "sample", "api.service")

    assert error.value.code == "spool_stale"
    assert error.value.detail["snapshot_age_seconds"] == 1000
    assert error.value.detail["collector_state"] == "failing"
