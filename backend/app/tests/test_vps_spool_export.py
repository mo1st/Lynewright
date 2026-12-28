from __future__ import annotations

import json
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.services.vps_access.policy import load_policy
from app.services.vps_access.spool import load_snapshot
import tools.vps_spool_export as exporter
from tools.vps_spool_export import SYSTEMD_PROPERTIES, OutputLimitError, export


def _policy(tmp_path: Path, services: list[str]) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"projects": {"fixture": {
        "root": str(root), "environment": "production", "writable": False,
        "log_services": services, "managed_services": [], "test_commands": [], "log_source": "spool",
    }}, "deny_globs": [], "deny_paths": []}), encoding="utf-8")
    return path


def test_exporter_uses_fixed_argv_and_writes_only_filtered_snapshots(tmp_path: Path) -> None:
    policy = load_policy(str(_policy(tmp_path, ["api", "worker.service"])))
    calls = []
    raw_inspect = {
        "Name": "/api", "State": {"Status": "running", "Running": True,
                                    "Health": {"Status": "healthy", "Log": "never"},
                                    "StartedAt": "today", "ExitCode": 0, "Pid": 123},
        "RestartCount": 1, "ImageName": "registry.example/api:1", "Image": "a" * 64,
        "Config": {"Labels": {"com.docker.compose.project": "lynewright",
                                "com.docker.compose.service": "api", "private": "drop"},
                   "Env": ["DATABASE_URL=secret"], "Cmd": ["--token", "secret"]},
        "Mounts": [{"Source": "/home/lynewright/private"}], "HostConfig": {"NetworkMode": "secret"},
    }
    stats = [{"Name": "api", "CPU %": "0.5%", "MemUsage": "4MiB / 64MiB", "PIDs": "2", "Labels": "drop"}]

    def runner(argv):
        calls.append(list(argv))
        if argv == ["podman", "stats", "--no-stream", "--no-reset", "--format", "json", "api"]:
            return json.dumps(stats)
        if argv == ["podman", "logs", "--tail", "500", "--timestamps", "api"]:
            return "2026-11-21T00:00:00Z started\n" + json.dumps({"level": "info", "msg": "ok",
                     "route": "/health?key=private", "extra": "drop"}) + "\n" + "trace " + "A" * 40
        if argv == ["podman", "inspect", "api"]:
            return json.dumps([raw_inspect])
        if argv == ["journalctl", "--user", "-u", "worker.service", "-n", "500", "-o", "json"]:
            return json.dumps({"__REALTIME_TIMESTAMP": "123", "PRIORITY": "6", "MESSAGE": "worker ready",
                               "_PID": "321", "_CMDLINE": "secret"}) + "\n"
        if argv == ["systemctl", "--user", "show", "worker.service", "-p", ",".join(SYSTEMD_PROPERTIES)]:
            return "ActiveState=active\nSubState=running\nNRestarts=0\nEnvironment=SECRET=value\n"
        raise AssertionError(f"unexpected argv: {argv!r}")

    loadavg = tmp_path / "loadavg"
    loadavg.write_text("0.10 0.20 0.30 1/2 3\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 100 kB\nMemAvailable: 40 kB\nSwapTotal: 999 kB\n", encoding="ascii")
    spool = tmp_path / "spool"
    size = export(policy, str(spool), runner=runner, loadavg_path=str(loadavg), meminfo_path=str(meminfo))

    assert size > 0
    assert calls == [
        ["podman", "stats", "--no-stream", "--no-reset", "--format", "json", "api"],
        ["podman", "inspect", "api"],
        ["podman", "logs", "--tail", "500", "--timestamps", "api"],
        ["journalctl", "--user", "-u", "worker.service", "-n", "500", "-o", "json"],
        ["systemctl", "--user", "show", "worker.service", "-p", ",".join(SYSTEMD_PROPERTIES)],
    ]

    api = load_snapshot(spool, "api")
    assert api["inspect"]["Labels"] == {"com.docker.compose.project": "lynewright", "com.docker.compose.service": "api"}
    assert set(api["inspect"]) == {"Name", "State", "RestartCount", "ImageName", "Image", "Labels"}
    assert "Mounts" not in json.dumps(api) and "DATABASE_URL" not in json.dumps(api)
    assert api["logs"]["lines"][1] == '{"level":"info","msg":"ok","route":"/health"}'
    assert api["logs"]["lines"][2] == "[withheld: long_secret]"
    assert api["stats"] == {"name": "api", "cpu_percent": "0.5%", "memory_usage": "4MiB",
                            "memory_limit": "64MiB", "pids": 2}

    worker = load_snapshot(spool, "worker.service")
    journal = json.loads(worker["logs"]["lines"][0])
    assert set(journal) == {"__REALTIME_TIMESTAMP", "PRIORITY", "MESSAGE"}
    assert worker["systemd"] == {"ActiveState": "active", "SubState": "running", "NRestarts": "0"}
    host = load_snapshot(spool, "host")["resources"]
    assert host["cpu_load"] == [0.1, 0.2, 0.3]
    assert host["memory"] == {"total_bytes": 102400, "available_bytes": 40960}



def test_exporter_bounded_runner_withholds_oversized_logs(tmp_path: Path) -> None:
    policy = load_policy(str(_policy(tmp_path, ["api"])))

    def runner(argv):
        if argv[1] in {"stats", "inspect"}:
            return "[]"
        if argv[1] == "logs":
            return (b"x" * 65536 for _ in range(160))
        raise AssertionError(f"unexpected argv: {argv!r}")

    loadavg = tmp_path / "loadavg"
    loadavg.write_text("0 0 0\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 1 kB\nMemAvailable: 1 kB\n", encoding="ascii")

    tracemalloc.start()
    try:
        export(policy, str(tmp_path / "spool"), runner=runner,
               loadavg_path=str(loadavg), meminfo_path=str(meminfo))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    record = load_snapshot(tmp_path / "spool", "api")
    collector = load_snapshot(tmp_path / "spool", "_collector")
    assert record["logs"] == {"withheld": True, "reason": "output_limit"}
    assert collector["result"] == "partial"
    assert peak < 16 * 1024 * 1024


def test_exporter_profile_flag_prints_one_json_line_per_subprocess(tmp_path: Path, capsys) -> None:
    policy = load_policy(str(_policy(tmp_path, ["api"])))
    calls = []

    def runner(argv):
        calls.append(list(argv))
        if argv[1] in {"stats", "inspect"}:
            return "[]"
        if argv[1] == "logs":
            return "ready\n"
        raise AssertionError(f"unexpected argv: {argv!r}")

    export(policy, str(tmp_path / "spool"), runner=runner, profile=True)
    lines = capsys.readouterr().out.splitlines()

    assert len(lines) == len(calls)
    for line, argv in zip(lines, calls):
        item = json.loads(line)
        assert item["argv"] == argv[:2]
        assert isinstance(item["wall_ms"], int)
        assert item["stdout_bytes"] >= 0
        assert "ru_maxrss_delta" in item


def test_exporter_batches_inspect_and_bounds_full_fixture_peak(tmp_path: Path) -> None:
    services = [f"svc{index}" for index in range(14)]
    policy = load_policy(str(_policy(tmp_path, services)))
    calls = []

    def runner(argv):
        calls.append(list(argv))
        if argv[1] == "stats":
            return json.dumps([{
                "name": name, "cpu_percent": "1.77%", "mem_usage": "28.16MB / 8.327GB",
                "pids": "13",
            } for name in services])
        if argv[1] == "inspect":
            def inspect_rows():
                yield "["
                for index, name in enumerate(services):
                    if index:
                        yield ","
                    yield json.dumps({
                        "Name": f"/{name}",
                        "State": {"Status": "running", "Running": True},
                        "Config": {"Labels": {"com.docker.compose.service": name}},
                        "padding": "x" * 150000,
                    }, separators=(",", ":"))
                yield "]"
            return inspect_rows()
        if argv[1] == "logs":
            return ("log " + "x" * 496 + "\n" for _ in range(500))
        raise AssertionError(f"unexpected argv: {argv!r}")

    loadavg = tmp_path / "loadavg"
    loadavg.write_text("0 0 0\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 1 kB\nMemAvailable: 1 kB\n", encoding="ascii")

    tracemalloc.start()
    try:
        export(policy, str(tmp_path / "spool"), runner=runner,
               loadavg_path=str(loadavg), meminfo_path=str(meminfo))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert calls[0] == ["podman", "stats", "--no-stream", "--no-reset", "--format", "json", *sorted(services)]
    assert calls[1] == ["podman", "inspect", *sorted(services)]
    assert sum(call[:2] == ["podman", "inspect"] for call in calls) == 1
    assert peak < 24 * 1024 * 1024


def test_exporter_writes_collector_around_service_and_host_snapshots(tmp_path: Path, monkeypatch) -> None:
    policy = load_policy(str(_policy(tmp_path, ["api"])))
    calls = []
    original_write = exporter.write_snapshot
    fake_times = iter([1000.0, 1001.0, 1002.0, 1003.0])

    def tracked_write(spool_dir, service, record, **kwargs):
        calls.append((service, dict(record), kwargs["now"]))
        return original_write(spool_dir, service, record, **kwargs)

    def runner(argv):
        if argv[1] in {"stats", "inspect"}:
            return "[]"
        if argv[1] == "logs":
            return "ready\n"
        raise AssertionError(f"unexpected argv: {argv!r}")

    monkeypatch.setattr(exporter, "write_snapshot", tracked_write)
    export(policy, str(tmp_path / "spool"), runner=runner, clock=lambda: next(fake_times))

    assert [item[0] for item in calls] == ["_collector", "api", "host", "_collector"]
    assert "run_finished_at" not in calls[0][1]
    assert calls[0][1]["run_started_at"] == exporter._timestamp(calls[0][2])
    assert calls[0][2] < calls[1][2] < calls[2][2] < calls[3][2]
    assert calls[3][1]["run_finished_at"] == exporter._timestamp(calls[3][2])
    assert calls[3][1]["result"] == "ok"


def test_exporter_log_and_collector_snapshots_never_contain_fake_secret(tmp_path: Path) -> None:
    policy = load_policy(str(_policy(tmp_path, ["api"])))
    secret = "EXAMPLESECRET_ABCDEFGHIJKLMNOPQRSTUVWX"
    raw_line = f"token={secret}"

    def runner(argv):
        if argv[1] in {"stats", "inspect"}:
            return "[]"
        if argv[1] == "logs":
            return raw_line + "\n"
        raise AssertionError(f"unexpected argv: {argv!r}")

    export(policy, str(tmp_path / "spool"), runner=runner)
    snapshots = list((tmp_path / "spool" / "v1").glob("*.json"))

    assert snapshots
    for snapshot in snapshots:
        text = snapshot.read_text(encoding="utf-8")
        assert secret not in text
        assert raw_line not in text
        if snapshot.name == "_collector.json":
            assert "token=" not in text


def test_main_accepts_profile_flag_and_passes_it_to_export(tmp_path: Path, monkeypatch) -> None:
    seen = []
    monkeypatch.setattr(exporter, "load_policy", lambda _path: object())
    monkeypatch.setattr(
        exporter, "export",
        lambda policy, spool_dir, profile=False: seen.append((spool_dir, profile)) or 0,
    )

    assert exporter.main(["--policy", "policy.json", "--spool-dir", str(tmp_path), "--profile"]) == 0
    assert seen == [(str(tmp_path), True)]


def test_streaming_process_is_killed_when_output_exceeds_limit() -> None:
    started = time.monotonic()
    with pytest.raises(OutputLimitError, match="output_limit"):
        exporter.run([
            sys.executable, "-c",
            "import sys,time;sys.stdout.write('x'*10485760);sys.stdout.flush();time.sleep(30)",
        ], max_bytes=1024)
    assert time.monotonic() - started < 5


def test_journal_sanitization_failure_withholds_service_lines(tmp_path: Path) -> None:
    policy = load_policy(str(_policy(tmp_path, ["worker.service"])))

    def runner(argv):
        if argv[0] == "podman":
            return "[]"
        if argv[0] == "journalctl":
            return "{bad json\n"
        return "ActiveState=active\n"

    loadavg = tmp_path / "loadavg"
    loadavg.write_text("0 0 0\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 1 kB\nMemAvailable: 1 kB\n", encoding="ascii")
    export(policy, str(tmp_path / "spool"), runner=runner, loadavg_path=str(loadavg), meminfo_path=str(meminfo))
    record = load_snapshot(tmp_path / "spool", "worker.service")
    assert record["logs"] == {"withheld": True, "reason": "sanitizer_error"}


def test_policy_service_names_cannot_create_extra_commands(tmp_path: Path) -> None:
    path = _policy(tmp_path, ["api;touch-bad"])
    with pytest.raises(ValueError, match="invalid service name"):
        load_policy(str(path))


# One missing container must not blank the others.
def test_batched_podman_calls_retry_without_a_missing_container(tmp_path: Path) -> None:
    import subprocess

    policy = load_policy(str(_policy(tmp_path, ["api", "gone", "stopped"])))
    calls = []

    def inspect_record(name: str) -> dict:
        return {"Name": "/" + name, "State": {"Status": "running", "Running": True},
                "Config": {"Labels": {"com.docker.compose.project": "lynewright"}}}

    def runner(argv):
        calls.append(list(argv))
        if argv[:2] == ["podman", "ps"]:
            return "api\trunning\nstopped\texited\nunrelated\trunning\n"
        if argv[:2] == ["podman", "stats"]:
            names = argv[6:]
            if names != ["api"]:
                raise subprocess.CalledProcessError(125, argv)
            return json.dumps([{"name": "api", "cpu_percent": "1.5%", "mem_usage": "2MB / 8GB", "pids": "3"}])
        if argv[:2] == ["podman", "inspect"]:
            names = argv[2:]
            if "gone" in names:
                raise subprocess.CalledProcessError(125, argv)
            return json.dumps([inspect_record(name) for name in names])
        if argv[:2] == ["podman", "logs"]:
            return "2026-11-27T00:00:00Z ok\n"
        raise AssertionError(f"unexpected argv: {argv!r}")

    loadavg = tmp_path / "loadavg"
    loadavg.write_text("0.10 0.20 0.30 1/2 3\n", encoding="ascii")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 100 kB\nMemAvailable: 40 kB\n", encoding="ascii")
    spool = tmp_path / "spool"
    export(policy, str(spool), runner=runner, loadavg_path=str(loadavg), meminfo_path=str(meminfo))

    assert calls[:4] == [
        ["podman", "stats", "--no-stream", "--no-reset", "--format", "json", "api", "gone", "stopped"],
        ["podman", "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
        ["podman", "stats", "--no-stream", "--no-reset", "--format", "json", "api"],
        ["podman", "inspect", "api", "gone", "stopped"],
    ]
    assert calls[4] == ["podman", "inspect", "api", "stopped"]
    assert sum(call[:2] == ["podman", "ps"] for call in calls) == 1
    assert load_snapshot(spool, "api")["stats"]["cpu_percent"] == "1.5%"
    assert load_snapshot(spool, "api")["inspect"]["Labels"]["com.docker.compose.project"] == "lynewright"
    assert load_snapshot(spool, "stopped")["inspect"]["Labels"]["com.docker.compose.project"] == "lynewright"
    assert load_snapshot(spool, "gone")["inspect"] == {}
    collector = load_snapshot(spool, "_collector")
    assert collector["result"] == "partial"
