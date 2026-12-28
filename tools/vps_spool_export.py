from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import selectors
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

try:
    import resource
except ImportError:  # pragma: no cover - exporter runs on Linux
    resource = None

from app.services.vps_access.policy import AccessPolicy, load_policy
from app.services.vps_access.spool import (
    parse_stats, sanitize_inspect, sanitize_journal_line, sanitize_logs,
    sanitize_systemd, write_snapshot,
)


SYSTEMD_PROPERTIES = (
    "ActiveState", "SubState", "Result", "ExecMainStatus", "NRestarts", "ActiveEnterTimestamp",
)
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
_LOG_MAX_BYTES = 2 * 1024 * 1024
_JSON_MAX_BYTES = 8 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024
_COMMAND_TIMEOUT_SECONDS = 30


class OutputLimitError(RuntimeError):
    def __init__(self, stdout_bytes: int) -> None:
        self.stdout_bytes = stdout_bytes
        super().__init__("output_limit")


def _rss_max(who: int) -> int | None:
    if resource is None:
        return None
    try:
        return int(resource.getrusage(who).ru_maxrss)
    except (OSError, ValueError):
        return None


def _rss_bytes(who: int) -> int:
    value = _rss_max(who)
    if value is None:
        return 0
    return value if sys.platform == "darwin" else value * 1024


def _profile_line(argv: Sequence[str], started: float, rss_before: int | None, stdout_bytes: int) -> None:
    rss_after = _rss_max(resource.RUSAGE_CHILDREN) if resource is not None else None
    rss_delta = max(0, rss_after - rss_before) if rss_after is not None and rss_before is not None else None
    print(json.dumps({
        "argv": list(argv[:2]),
        "wall_ms": max(0, int((time.monotonic() - started) * 1000)),
        "stdout_bytes": stdout_bytes,
        "ru_maxrss_delta": rss_delta,
    }, separators=(",", ":")))


def run(
    argv: Sequence[str], *, max_bytes: int = _LOG_MAX_BYTES, profile: bool = False,
) -> str:
    command = list(argv)
    started = time.monotonic()
    rss_before = _rss_max(resource.RUSAGE_CHILDREN) if resource is not None else None
    stdout_bytes = 0
    process: subprocess.Popen[bytes] | None = None
    selector: selectors.BaseSelector | None = None
    output = bytearray()
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        assert process.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        deadline = started + _COMMAND_TIMEOUT_SECONDS
        eof = False
        while not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise subprocess.TimeoutExpired(command, _COMMAND_TIMEOUT_SECONDS)
            events = selector.select(min(remaining, 0.25))
            if not events:
                continue
            chunk = os.read(
                process.stdout.fileno(),
                min(_STREAM_CHUNK_BYTES, max_bytes - len(output) + 1),
            )
            if not chunk:
                selector.unregister(process.stdout)
                eof = True
                continue
            stdout_bytes += len(chunk)
            remaining_bytes = max_bytes - len(output)
            if len(chunk) > remaining_bytes:
                output.extend(chunk[:remaining_bytes])
                process.kill()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise OutputLimitError(stdout_bytes)
            output.extend(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise subprocess.TimeoutExpired(command, _COMMAND_TIMEOUT_SECONDS)
        return_code = process.wait(timeout=remaining)
        if return_code != 0:
            raise subprocess.CalledProcessError(return_code, command)
        return output.decode("utf-8", errors="replace")
    finally:
        if process is not None and process.stdout is not None:
            process.stdout.close()
        if selector is not None:
            selector.close()
        if profile:
            _profile_line(command, started, rss_before, stdout_bytes)


def _iter_output_chunks(value: Any) -> Iterable[bytes]:
    if isinstance(value, str):
        for start in range(0, len(value), _STREAM_CHUNK_BYTES):
            yield value[start:start + _STREAM_CHUNK_BYTES].encode("utf-8", errors="replace")
        return
    if isinstance(value, bytes):
        for start in range(0, len(value), _STREAM_CHUNK_BYTES):
            yield value[start:start + _STREAM_CHUNK_BYTES]
        return
    if hasattr(value, "read"):
        while True:
            chunk = value.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                return
            yield chunk.encode("utf-8", errors="replace") if isinstance(chunk, str) else bytes(chunk)
    else:
        for chunk in value:
            if isinstance(chunk, str):
                yield chunk.encode("utf-8", errors="replace")
            elif isinstance(chunk, bytes):
                yield chunk
            else:
                raise TypeError("runner output must be text or bytes")


def _collect_runner_output(value: Any, max_bytes: int) -> tuple[str, int]:
    output = bytearray()
    stdout_bytes = 0
    for chunk in _iter_output_chunks(value):
        stdout_bytes += len(chunk)
        remaining = max_bytes - len(output)
        if len(chunk) > remaining:
            if remaining > 0:
                output.extend(chunk[:remaining])
            raise OutputLimitError(stdout_bytes)
        output.extend(chunk)
    return output.decode("utf-8", errors="replace"), stdout_bytes


def _run_command(
    argv: Sequence[str], max_bytes: int, runner: Callable[[Sequence[str]], Any] | None, profile: bool,
) -> str:
    if runner is None or runner is run:
        return run(argv, max_bytes=max_bytes, profile=profile)
    command = list(argv)
    started = time.monotonic()
    rss_before = _rss_max(resource.RUSAGE_CHILDREN) if resource is not None else None
    stdout_bytes = 0
    try:
        output, stdout_bytes = _collect_runner_output(runner(command), max_bytes)
        return output
    except OutputLimitError as exc:
        stdout_bytes = exc.stdout_bytes
        raise
    finally:
        if profile:
            _profile_line(command, started, rss_before, stdout_bytes)


def _json_items(raw: str) -> Iterable[Any]:
    decoder = json.JSONDecoder()
    index = 0
    length = len(raw)

    def skip_space(position: int) -> int:
        while position < length and raw[position].isspace():
            position += 1
        return position

    index = skip_space(index)
    if index >= length:
        raise ValueError("empty JSON output")
    if raw[index] != "[":
        value, end = decoder.raw_decode(raw, index)
        if raw[skip_space(end):]:
            raise ValueError("trailing data after JSON output")
        yield value
        return
    index = skip_space(index + 1)
    if index < length and raw[index] == "]":
        if raw[skip_space(index + 1):]:
            raise ValueError("trailing data after JSON output")
        return
    while index < length:
        value, end = decoder.raw_decode(raw, index)
        yield value
        index = skip_space(end)
        if index < length and raw[index] == ",":
            index = skip_space(index + 1)
            continue
        if index < length and raw[index] == "]":
            if raw[skip_space(index + 1):]:
                raise ValueError("trailing data after JSON output")
            return
        raise ValueError("invalid JSON array output")
    raise ValueError("unterminated JSON array output")


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def read_host_resources(*, loadavg_path: str = "/proc/loadavg", meminfo_path: str = "/proc/meminfo") -> dict[str, Any]:
    load: list[float] | None = None
    memory: dict[str, int | None] = {"total_bytes": None, "available_bytes": None}
    try:
        with open(loadavg_path, "r", encoding="ascii") as stream:
            load = [float(value) for value in stream.read().split()[:3]]
        if len(load) != 3:
            load = None
    except (OSError, ValueError):
        pass
    try:
        values: dict[str, int] = {}
        with open(meminfo_path, "r", encoding="ascii") as stream:
            for line in stream:
                key, separator, raw = line.partition(":")
                if not separator or key not in {"MemTotal", "MemAvailable"}:
                    continue
                parts = raw.split()
                if not parts:
                    continue
                values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1].lower() == "kb" else 1)
        memory = {"total_bytes": values.get("MemTotal"), "available_bytes": values.get("MemAvailable")}
    except (OSError, ValueError):
        pass
    return {"cpu_load": load, "memory": memory}


def _last_lines(text: str, limit: int) -> list[str]:
    lines: deque[str] = deque(maxlen=limit)
    start = 0
    for index, char in enumerate(text):
        if char == "\n":
            line = text[start:index]
            lines.append(line[:-1] if line.endswith("\r") else line)
            start = index + 1
    if start < len(text):
        line = text[start:]
        lines.append(line[:-1] if line.endswith("\r") else line)
    return list(lines)


def _service_snapshot(
    service: str,
    runner: Callable[[Sequence[str], int], str],
    stats: dict[str, dict[str, Any]],
    inspects: dict[str, dict[str, Any]],
    inspect_limited: bool,
) -> dict[str, Any]:
    if not _SAFE_NAME.fullmatch(service):
        raise ValueError("invalid policy service name")
    if service.endswith(".service"):
        try:
            raw_lines = _last_lines(
                runner(["journalctl", "--user", "-u", service, "-n", "500", "-o", "json"], _LOG_MAX_BYTES),
                500,
            )
            clean = [
                json.dumps(sanitize_journal_line(line), ensure_ascii=False, separators=(",", ":"))
                for line in raw_lines
            ]
            logs = {"withheld": False, "lines": clean}
        except OutputLimitError:
            logs = {"withheld": True, "reason": "output_limit"}
        except Exception:
            logs = {"withheld": True, "reason": "sanitizer_error"}
        try:
            output = runner(
                ["systemctl", "--user", "show", service, "-p", ",".join(SYSTEMD_PROPERTIES)],
                _LOG_MAX_BYTES,
            )
            values = {}
            for line in _last_lines(output, 500):
                key, separator, value = line.partition("=")
                if separator and key in SYSTEMD_PROPERTIES:
                    values[key] = value
            systemd = sanitize_systemd(values)
        except OutputLimitError:
            systemd = {"withheld": True, "reason": "output_limit"}
        except Exception:
            systemd = {}
        return {"logs": logs, "systemd": systemd, "stats": None}

    try:
        logs = sanitize_logs(_last_lines(
            runner(["podman", "logs", "--tail", "500", "--timestamps", service], _LOG_MAX_BYTES),
            500,
        ))
    except OutputLimitError:
        logs = {"withheld": True, "reason": "output_limit"}
    except Exception:
        logs = {"withheld": True, "reason": "sanitizer_error"}
    inspect = ({"withheld": True, "reason": "output_limit"} if inspect_limited
               else inspects.get(service, {}))
    return {"logs": logs, "inspect": inspect, "stats": stats.get(service)}


def _parse_stats(raw: str, allowed: set[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in _json_items(raw):
        if not isinstance(item, dict):
            raise ValueError("stats must be JSON objects")
        rows = parse_stats([item])
        if rows and rows[0]["name"] in allowed:
            result[rows[0]["name"]] = rows[0]
    return result


def _parse_inspects(raw: str, allowed: set[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in _json_items(raw):
        if not isinstance(item, dict):
            raise ValueError("inspect must be JSON objects")
        name = item.get("Name")
        if not isinstance(name, str):
            continue
        service = name.lstrip("/").split("/")[-1]
        if service in allowed:
            result[service] = sanitize_inspect(item)
    return result


def export(
    policy: AccessPolicy,
    spool_dir: str,
    *,
    runner: Callable[[Sequence[str]], Any] | None = None,
    loadavg_path: str = "/proc/loadavg",
    meminfo_path: str = "/proc/meminfo",
    clock: Callable[[], float] = time.time,
    profile: bool = False,
) -> int:
    names = sorted({service for project in policy.projects.values() for service in project.log_services})
    if any(not _SAFE_NAME.fullmatch(name) for name in names):
        raise ValueError("policy contains an invalid service name")
    containers = [name for name in names if not name.endswith(".service")]
    allowed = set(containers)
    run_started_at = clock()
    started_mono = time.monotonic()
    collector = {"run_started_at": _timestamp(run_started_at),
                 "pid_hash": hashlib.sha256(str(os.getpid()).encode()).hexdigest()}
    total = write_snapshot(spool_dir, "_collector", collector, now=run_started_at)
    state = {"partial": total == 0}
    services_written = 0

    def command(argv: Sequence[str], max_bytes: int) -> str:
        try:
            return _run_command(argv, max_bytes, runner, profile)
        except Exception:
            state["partial"] = True
            raise

    present_cache: dict[bool, list[str]] = {}

    def present(running_only: bool) -> list[str]:
        # One container missing (e.g. recreated during a release) makes a batched podman
        # call exit 125 for all of them. List what exists, then retry with only those.
        if running_only not in present_cache:
            names_states: dict[str, str] = {}
            try:
                listing = command(["podman", "ps", "-a", "--format", "{{.Names}}\t{{.State}}"], _LOG_MAX_BYTES)
                for line in _last_lines(listing, 4096):
                    name, _, container_state = line.partition("\t")
                    names_states[name.strip()] = container_state.strip().lower()
            except Exception:
                names_states = {}
            present_cache[True] = [n for n in containers if names_states.get(n) == "running"]
            present_cache[False] = [n for n in containers if n in names_states]
        return present_cache[running_only]

    def batched(
        argv_prefix: list[str], parse: Callable[[str, set[str]], dict[str, dict[str, Any]]],
        running_only: bool,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        try:
            return parse(command([*argv_prefix, *containers], _JSON_MAX_BYTES), allowed), False
        except OutputLimitError:
            return {}, True
        except subprocess.CalledProcessError:
            retry = present(running_only)
            if not retry or retry == containers:
                return {}, False
        except Exception:
            return {}, False
        try:
            return parse(command([*argv_prefix, *retry], _JSON_MAX_BYTES), allowed), False
        except OutputLimitError:
            return {}, True
        except Exception:
            return {}, False

    try:
        stats: dict[str, dict[str, Any]] = {}
        stats_limited = False
        if containers:
            stats, stats_limited = batched(
                ["podman", "stats", "--no-stream", "--no-reset", "--format", "json"], _parse_stats, True,
            )

        inspects: dict[str, dict[str, Any]] = {}
        inspect_limited = False
        if containers:
            inspects, inspect_limited = batched(["podman", "inspect"], _parse_inspects, False)

        for service in names:
            record = _service_snapshot(service, command, stats, inspects, inspect_limited)
            written = write_snapshot(spool_dir, service, record, now=clock())
            total += written
            if written:
                services_written += 1
            else:
                state["partial"] = True
            del record

        resources = read_host_resources(loadavg_path=loadavg_path, meminfo_path=meminfo_path)
        resources["stats"] = [stats[name] for name in containers if name in stats]
        host_record: dict[str, Any] = {"resources": resources}
        if stats_limited:
            host_record["stats"] = {"withheld": True, "reason": "output_limit"}
        host_written = write_snapshot(spool_dir, "host", host_record, now=clock())
        total += host_written
        if not host_written:
            state["partial"] = True
    except Exception:
        state["partial"] = True
        raise
    finally:
        run_finished_at = clock()
        collector.update({
            "run_finished_at": _timestamp(run_finished_at),
            "result": "partial" if state["partial"] else "ok",
            "services_written": services_written,
            "duration_ms": max(0, int((time.monotonic() - started_mono) * 1000)),
            "peak_rss_bytes": _rss_bytes(resource.RUSAGE_CHILDREN) + _rss_bytes(resource.RUSAGE_SELF)
            if resource is not None else 0,
        })
        total += write_snapshot(spool_dir, "_collector", collector, now=run_finished_at)
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", required=True)
    parser.add_argument("--spool-dir", required=True)
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args(argv)
    policy = load_policy(args.policy)
    export(policy, args.spool_dir, profile=args.profile)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
