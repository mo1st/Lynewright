from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.services.vps_access.redaction import redact_text


MAX_SPOOL_BYTES = 20 * 1024 * 1024
MAX_LOG_LINES = 500
MAX_LOG_LINE_CHARS = 500
_SERVICE = re.compile(r"^(?:_collector|[A-Za-z0-9_.@:-]{1,128})$")
_JSON_LOG_FIELDS = frozenset({
    "ts", "time", "level", "logger", "event", "msg", "message", "status",
    "status_code", "method", "route", "duration_ms", "error_code",
})
_JOURNAL_FIELDS = frozenset({"__REALTIME_TIMESTAMP", "PRIORITY", "MESSAGE"})
_INSPECT_LABELS = frozenset({"com.docker.compose.project", "com.docker.compose.service"})
_SYSTEMD_FIELDS = frozenset({
    "ActiveState", "SubState", "Result", "ExecMainStatus", "NRestarts", "ActiveEnterTimestamp",
})
_SUSPICIOUS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("long_secret", re.compile(r"(?<![A-Za-z0-9])[A-Fa-f0-9]{32,}(?![A-Za-z0-9])|(?<![A-Za-z0-9])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9])")),
    ("credential", re.compile(r"(?i)\b(?:key|token|secret|password|authorization|cookie|set-cookie)\b\s*(?:[:=]\s*|\s+)(?!\[REDACTED(?::[^\]]+)?\])\S+")),
    ("url_query", re.compile(r"(?i)\bhttps?://[^\s?#]+\?[^\s#]*")),
    ("pem", re.compile(r"-----BEGIN\s+[A-Z0-9 ]*-----")),
    ("email", re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")),
)


def _fail_closed(text: str) -> str | None:
    for reason, pattern in _SUSPICIOUS:
        if pattern.search(text):
            return reason
    return None


def _safe_log_text(value: str) -> str:
    value = redact_text(value)[0]
    reason = _fail_closed(value)
    return f"[withheld: {reason}]" if reason else value


def sanitize_log_line(line: str) -> str:
    """Keep only approved JSON log keys and withhold uncertain lines."""
    if not isinstance(line, str):
        raise TypeError("log line must be text")
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        result = _safe_log_text(line)
    else:
        if not isinstance(value, dict):
            result = "[withheld: invalid_json]"
        else:
            clean: dict[str, Any] = {}
            withheld = None
            for key, item in value.items():
                if key not in _JSON_LOG_FIELDS:
                    continue
                if isinstance(item, str):
                    if key == "route":
                        item = item.split("?", 1)[0]
                    item = _safe_log_text(item)
                    if item.startswith("[withheld:"):
                        withheld = item
                        break
                elif item is not None and type(item) not in {bool, int, float}:
                    raise ValueError("unsupported log field type")
                clean[key] = item
            result = withheld or json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
            if withheld is None:
                reason = _fail_closed(result)
                if reason:
                    result = f"[withheld: {reason}]"
    return result[:MAX_LOG_LINE_CHARS]


def sanitize_logs(lines: Iterable[str], *, limit: int = MAX_LOG_LINES) -> dict[str, Any]:
    try:
        size = min(max(limit, 0), MAX_LOG_LINES)
        selected = list(lines)[-size:] if size else []
        return {"withheld": False, "lines": [sanitize_log_line(line) for line in selected]}
    except Exception:
        return {"withheld": True, "reason": "sanitizer_error"}


def sanitize_journal_line(line: str) -> dict[str, Any]:
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("journal row must be an object")
    selected = {key: value[key] for key in _JOURNAL_FIELDS if key in value}
    if any(item is not None and type(item) not in {str, int, float, bool} for item in selected.values()):
        raise ValueError("journal field has an unsupported type")
    if "MESSAGE" in selected:
        selected["MESSAGE"] = sanitize_log_line(str(selected["MESSAGE"]))
    return selected


def sanitize_spooled_log_line(line: str) -> str:
    if not isinstance(line, str):
        raise ValueError("invalid spool log line")
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return sanitize_log_line(line)
    if isinstance(value, dict) and set(value) <= _JOURNAL_FIELDS and _JOURNAL_FIELDS & set(value):
        selected = sanitize_journal_line(line)
        message = selected.get("MESSAGE")
        if isinstance(message, str) and message.startswith("[withheld:"):
            return message
        return json.dumps(selected, ensure_ascii=False, separators=(",", ":"))[:MAX_LOG_LINE_CHARS]
    return sanitize_log_line(line)


def sanitize_inspect(raw: Any) -> dict[str, Any]:
    if isinstance(raw, list):
        if len(raw) != 1:
            raise ValueError("inspect must contain one container")
        raw = raw[0]
    if not isinstance(raw, dict):
        raise ValueError("inspect must be an object")
    state = raw.get("State") if isinstance(raw.get("State"), dict) else {}
    health = state.get("Health") if isinstance(state.get("Health"), dict) else {}
    labels = raw.get("Config", {}).get("Labels", {}) if isinstance(raw.get("Config"), dict) else {}
    labels = labels if isinstance(labels, dict) else {}
    image_id = raw.get("Image")
    if isinstance(image_id, str) and not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", image_id):
        image_id = None
    result = {
        "Name": raw.get("Name") if isinstance(raw.get("Name"), str) else None,
        "State": {
            "Status": state.get("Status") if isinstance(state.get("Status"), str) else None,
            "Running": state.get("Running") if type(state.get("Running")) is bool else None,
            "Health": {"Status": health.get("Status")} if isinstance(health.get("Status"), str) else {},
            "StartedAt": state.get("StartedAt") if isinstance(state.get("StartedAt"), str) else None,
            "ExitCode": state.get("ExitCode") if type(state.get("ExitCode")) is int else None,
        },
        "RestartCount": raw.get("RestartCount") if type(raw.get("RestartCount")) is int else None,
        "ImageName": raw.get("ImageName") if isinstance(raw.get("ImageName"), str) else None,
        "Image": image_id,
        "Labels": {key: labels[key] for key in _INSPECT_LABELS if isinstance(labels.get(key), str)},
    }
    for key in ("Name", "ImageName"):
        if result[key] is not None:
            result[key] = redact_text(result[key][:500])[0]
    for key in ("Status", "StartedAt"):
        if result["State"][key] is not None:
            result["State"][key] = redact_text(result["State"][key][:500])[0]
    if result["State"]["Health"].get("Status") is not None:
        result["State"]["Health"]["Status"] = redact_text(result["State"]["Health"]["Status"][:500])[0]
    result["Labels"] = {key: redact_text(value[:500])[0] for key, value in result["Labels"].items()}
    return result


def sanitize_systemd(values: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in _SYSTEMD_FIELDS:
        if key not in values:
            continue
        value = values[key]
        if isinstance(value, str) and "\x00" not in value:
            result[key] = redact_text(value[:500])[0]
        elif type(value) is int:
            result[key] = value
    return result


def validate_inspect_record(value: Any) -> dict[str, Any]:
    allowed = {"Name", "State", "RestartCount", "ImageName", "Image", "Labels"}
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("invalid inspect snapshot")
    source_state = value.get("State", {})
    if not isinstance(source_state, dict) or set(source_state) - {"Status", "Running", "Health", "StartedAt", "ExitCode"}:
        raise ValueError("invalid state snapshot")
    source_health = source_state.get("Health", {})
    if not isinstance(source_health, dict) or set(source_health) - {"Status"}:
        raise ValueError("invalid health snapshot")
    for key in ("Status", "StartedAt"):
        field = source_state.get(key)
        if field is not None and not isinstance(field, str):
            raise ValueError("invalid state text")
    if source_state.get("Running") is not None and type(source_state["Running"]) is not bool:
        raise ValueError("invalid state running flag")
    if source_state.get("ExitCode") is not None and type(source_state["ExitCode"]) is not int:
        raise ValueError("invalid state exit code")
    if source_health.get("Status") is not None and not isinstance(source_health["Status"], str):
        raise ValueError("invalid health status")
    labels = value.get("Labels", {})
    if not isinstance(labels, dict) or set(labels) - _INSPECT_LABELS or any(not isinstance(item, str) for item in labels.values()):
        raise ValueError("invalid label snapshot")
    for key in ("Name", "ImageName"):
        if value.get(key) is not None and not isinstance(value[key], str):
            raise ValueError("invalid inspect text")
    image = value.get("Image")
    if image is not None and (not isinstance(image, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", image)):
        raise ValueError("invalid image digest")
    restart_count = value.get("RestartCount")
    if restart_count is not None and type(restart_count) is not int:
        raise ValueError("invalid inspect restart count")
    result = dict(value)
    state = dict(source_state)
    health = dict(source_health)
    for key in ("Status", "StartedAt"):
        if state.get(key) is not None:
            state[key] = redact_text(state[key][:500])[0]
    if health.get("Status") is not None:
        health["Status"] = redact_text(health["Status"][:500])[0]
    result["State"] = dict(state)
    result["State"]["Health"] = dict(health)
    result["Labels"] = {key: redact_text(item[:500])[0] for key, item in labels.items()}
    for key in ("Name", "ImageName"):
        if isinstance(result.get(key), str):
            result[key] = redact_text(result[key][:500])[0]
    return result


def validate_resources(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - {"cpu_load", "memory", "stats"}:
        raise ValueError("invalid resource snapshot")
    load = value.get("cpu_load")
    if load is not None and (not isinstance(load, list) or len(load) != 3 or any(type(item) not in {int, float} for item in load)):
        raise ValueError("invalid load snapshot")
    memory = value.get("memory")
    if not isinstance(memory, dict) or set(memory) - {"total_bytes", "available_bytes"}:
        raise ValueError("invalid memory snapshot")
    if any(item is not None and (type(item) is not int or item < 0) for item in memory.values()):
        raise ValueError("invalid memory values")
    stats = value.get("stats", [])
    if not isinstance(stats, list):
        raise ValueError("invalid stats snapshot")
    allowed_stats = {"name", "cpu_percent", "memory_usage", "memory_limit", "pids"}
    clean_stats: list[dict[str, Any]] = []
    for row in stats:
        if not isinstance(row, dict) or set(row) - allowed_stats:
            raise ValueError("invalid stats row")
        for key in ("name", "cpu_percent", "memory_usage", "memory_limit"):
            if key in row and not isinstance(row[key], str):
                raise ValueError("invalid stats text")
        if row.get("pids") is not None and (type(row["pids"]) is not int or row["pids"] < 0):
            raise ValueError("invalid stats pids")
        if len(clean_stats) < 500:
            clean_stats.append({
                key: redact_text(item[:500])[0] if isinstance(item, str) else item
                for key, item in row.items()
            })
    return {"cpu_load": load, "memory": memory, "stats": clean_stats}


def parse_stats(raw: Any) -> list[dict[str, Any]]:
    value = json.loads(raw) if isinstance(raw, str) else raw
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("stats must be JSON objects")
    rows = []
    for row in value:
        name = row.get("Name", row.get("name"))
        if not isinstance(name, str):
            continue
        mem = row.get("MemUsage", row.get("Mem", row.get("mem_usage", "")))
        usage, separator, limit = str(mem or "").partition("/")
        cpu = row.get("CPU %", row.get("CPUPerc", row.get("cpu_percent", "")))
        pids = row.get("PIDs", row.get("Pids", row.get("pids")))
        rows.append({
            "name": redact_text(name)[0],
            "cpu_percent": redact_text(str(cpu or ""))[0],
            "memory_usage": usage.strip(),
            "memory_limit": limit.strip() if separator else str(row.get("MemLimit", "")),
            "pids": int(pids) if str(pids).isdigit() else None,
        })
    return rows


DEFAULT_SPOOL_STALE_SECONDS = 900
MIN_SPOOL_STALE_SECONDS = 120
MAX_SPOOL_STALE_SECONDS = 3600
_COLLECTOR_TIMEOUT_SECONDS = 180


def _read_snapshot_record(spool_dir: str | os.PathLike[str], service: str) -> dict[str, Any]:
    if not isinstance(service, str) or not _SERVICE.fullmatch(service):
        raise ValueError("invalid service name")
    path = Path(spool_dir) / "v1" / f"{service}.json"
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("invalid spool file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_SPOOL_BYTES
                or (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError("invalid spool file")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            record = json.load(stream)
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(record, dict) or record.get("schema") != 1:
        raise ValueError("invalid spool schema")
    return record


def _parse_timestamp(value: Any) -> tuple[float, str] | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        timestamp = parsed.timestamp()
        canonical = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, TypeError, ValueError):
        return None
    return timestamp, canonical


def _stale_after_seconds() -> int:
    try:
        value = int(os.environ.get("LYNEWRIGHT_VPS_SPOOL_STALE_SECONDS", "900"))
    except (TypeError, ValueError):
        return DEFAULT_SPOOL_STALE_SECONDS
    return min(MAX_SPOOL_STALE_SECONDS, max(MIN_SPOOL_STALE_SECONDS, value))


def spool_freshness(
    spool_dir: str | os.PathLike[str], now: float | None = None, stale_after: int | None = None,
) -> dict[str, Any]:
    current = time.time() if now is None else float(now)
    threshold = _stale_after_seconds() if stale_after is None else min(
        MAX_SPOOL_STALE_SECONDS, max(MIN_SPOOL_STALE_SECONDS, int(stale_after)),
    )
    root = Path(spool_dir) / "v1"
    snapshot_timestamp: float | None = None
    try:
        host = _read_snapshot_record(spool_dir, "host")
        parsed = _parse_timestamp(host.get("generated_at"))
        if parsed is not None:
            snapshot_timestamp = parsed[0]
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        pass
    if snapshot_timestamp is None:
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if not entry.name.endswith(".json") or entry.name == "_collector.json":
                        continue
                    service = entry.name[:-5]
                    if not _SERVICE.fullmatch(service) or not entry.is_file(follow_symlinks=False):
                        continue
                    try:
                        record = _read_snapshot_record(spool_dir, service)
                        parsed = _parse_timestamp(record.get("generated_at"))
                    except (OSError, ValueError, json.JSONDecodeError):
                        continue
                    if parsed is not None and (snapshot_timestamp is None or parsed[0] > snapshot_timestamp):
                        snapshot_timestamp = parsed[0]
        except OSError:
            pass
    snapshot_age = max(0, int(current - snapshot_timestamp)) if snapshot_timestamp is not None else threshold + 1

    started_at: str | None = None
    finished_at: str | None = None
    started_ts: float | None = None
    finished_ts: float | None = None
    try:
        collector = _read_snapshot_record(spool_dir, "_collector")
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        collector = {}
    started = _parse_timestamp(collector.get("run_started_at"))
    finished = _parse_timestamp(collector.get("run_finished_at"))
    if started is not None:
        started_ts, started_at = started
    if finished is not None:
        finished_ts, finished_at = finished

    if started_ts is None and finished_ts is None:
        state = "unknown"
    elif started_ts is not None and (finished_ts is None or started_ts > finished_ts):
        # A run is in progress, or died without its finish record (e.g. OOM-killed). Judge it
        # by how long it has been running, not by the gap to the previous finish: the timer
        # leaves ~300 s between runs, so that gap is always larger than the 180 s timeout.
        overdue = current - started_ts > _COLLECTOR_TIMEOUT_SECONDS
        old_finish = finished_ts is not None and current - finished_ts > threshold
        state = "failing" if overdue or old_finish else "running"
    else:
        state = "failing" if current - finished_ts > threshold else "ok"

    freshness = {
        "snapshot_age_seconds": snapshot_age,
        "stale_after_seconds": threshold,
        "collector_last_started_at": started_at,
        "collector_last_finished_at": finished_at,
        "collector_state": state,
    }
    if len(json.dumps(freshness, separators=(",", ":")).encode("utf-8")) > 512:
        freshness["collector_last_started_at"] = None
        freshness["collector_last_finished_at"] = None
    return freshness


class SpoolStaleError(TimeoutError):
    def __init__(self, detail: dict[str, Any]) -> None:
        self.detail = detail
        super().__init__("spool_stale")


def load_snapshot(
    spool_dir: str | os.PathLike[str], service: str, *, now: float | None = None,
) -> dict[str, Any]:
    record = _read_snapshot_record(spool_dir, service)
    generated = record.get("generated_at")
    parsed = _parse_timestamp(generated)
    if parsed is None:
        raise ValueError("missing spool timestamp")
    current = time.time() if now is None else float(now)
    threshold = _stale_after_seconds()
    snapshot_age = max(0, int(current - parsed[0]))
    freshness = spool_freshness(spool_dir, current, threshold)
    freshness["snapshot_age_seconds"] = snapshot_age
    record["freshness"] = freshness
    if snapshot_age > threshold:
        raise SpoolStaleError(freshness)
    return record


def write_snapshot(
    spool_dir: str | os.PathLike[str], service: str, record: dict[str, Any], *,
    now: float | None = None, max_bytes: int = MAX_SPOOL_BYTES,
) -> int:
    if not isinstance(service, str) or not _SERVICE.fullmatch(service):
        raise ValueError("invalid service name")
    root = Path(spool_dir) / "v1"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{service}.json"
    generated = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).isoformat().replace("+00:00", "Z")
    document = {**record, "schema": 1, "service": service, "generated_at": generated}
    payload = (json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    current_size = sum(
        entry.stat(follow_symlinks=False).st_size
        for entry in os.scandir(root)
        if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)
    )
    old_size = path.stat().st_size if path.exists() and path.is_file() else 0
    if current_size - old_size + len(payload) > max_bytes:
        document = {"schema": 1, "service": service, "generated_at": generated,
                    "withheld": True, "reason": "spool_size_limit"}
        payload = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
        if current_size - old_size + len(payload) > max_bytes:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return 0
    fd, temporary = tempfile.mkstemp(prefix=f".{service}.", suffix=".tmp", dir=root)
    try:
        os.fchmod(fd, 0o640)
        with os.fdopen(fd, "wb", closefd=True) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            if os.name != "nt":
                raise
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return len(payload)
