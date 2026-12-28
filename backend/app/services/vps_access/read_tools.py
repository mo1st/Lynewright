from __future__ import annotations

import codecs
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Any, Callable, Sequence

from app.services.vps_access.audit import AuditLog
from app.services.vps_access.guard import AccessDenied, PathGuard
from app.services.vps_access.policy import ProjectPolicy
from app.services.vps_access.redaction import redact_text
from app.services.vps_access.spool import (
    load_snapshot, sanitize_spooled_log_line, sanitize_systemd, spool_freshness, validate_inspect_record, validate_resources,
)


_SEARCH_FILE_BYTES = 1_048_576
_SEARCH_BUDGET_SECONDS = 5.0
_SERVICE_NAME = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
_MEMORY_VALUE = re.compile(r"^\s*([\d.]+)\s*([A-Za-z]+)")


def subprocess_runner(argv: Sequence[str]) -> str:
    """Run a fixed argv without a shell and return stdout."""
    result = subprocess.run(
        list(argv), capture_output=True, text=True, check=True, timeout=15,
    )
    return result.stdout


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _require_index(value: int, name: str, *, maximum: int | None = None) -> int:
    if type(value) is not int or value < 0 or (maximum is not None and value > maximum):
        raise ValueError(f"{name} is out of range.")
    return value


def _memory_bytes(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if not isinstance(value, str):
        return None
    match = _MEMORY_VALUE.match(value)
    if match is None:
        return None
    number = float(match.group(1))
    unit = match.group(2).upper()
    factors = {
        "B": 1, "KB": 1000, "KIB": 1024, "MB": 1_000_000,
        "MIB": 1_048_576, "GB": 1_000_000_000, "GIB": 1_073_741_824,
        "TB": 1_000_000_000_000, "TIB": 1_099_511_627_776,
    }
    factor = factors.get(unit)
    return int(number * factor) if factor is not None else None


def _stats_rows(output: str) -> list[dict[str, Any]]:
    if not output.strip():
        return []
    try:
        value = json.loads(output)
    except json.JSONDecodeError:
        value = [json.loads(line) for line in output.splitlines() if line.strip()]
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError("Podman stats returned an unexpected JSON shape.")
    return value


def _container_memory(row: dict[str, Any]) -> int | None:
    value = row.get("MemUsage", row.get("Mem"))
    if isinstance(value, str) and "/" in value:
        value = value.split("/", 1)[0].strip()
    return _memory_bytes(value)


class VpsReadTools:
    def __init__(
        self,
        guard: PathGuard,
        audit: AuditLog,
        *,
        runner: Callable[[Sequence[str]], Any] = subprocess_runner,
        now: Callable[[], float] = time.time,
        spool_dir: str = "/srv/lw-ro/spool",
    ) -> None:
        self.guard = guard
        self.audit = audit
        self.runner = runner
        self.now = now
        self.spool_dir = spool_dir
        self._search_times: dict[str, deque[float]] = {}
        self._search_lock = threading.Lock()

    def _audited(
        self,
        actor: str,
        tool: str,
        project_id: str,
        target: str,
        action: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        outcome = "success"
        detail: dict[str, Any] = {}
        try:
            return action()
        except AccessDenied as exc:
            outcome = "denied"
            detail = {"code": exc.code}
            raise
        except Exception as exc:
            outcome = "error"
            detail = {"error": type(exc).__name__}
            raise
        finally:
            self.audit.record(
                actor=actor, tool=tool, project_id=project_id, target=target,
                outcome=outcome, detail=detail,
            )

    @staticmethod
    def _entry_path(prefix: str, name: str) -> str:
        parent = prefix.strip("/\\")
        return f"{parent}/{name}" if parent else name

    @staticmethod
    def _safe_text(value: str) -> str:
        return redact_text(value)[0]

    @staticmethod
    def _service_allowed(project: ProjectPolicy, service: str, allowed: tuple[str, ...]) -> None:
        if not isinstance(service, str) or not _SERVICE_NAME.fullmatch(service) or service not in allowed:
            raise AccessDenied("denied_file", "Service is not allowlisted.")

    def _spool(self, service: str) -> dict[str, Any]:
        try:
            record = load_snapshot(self.spool_dir, service, now=float(self.now()))
        except TimeoutError as exc:
            freshness = getattr(exc, "detail", None) or spool_freshness(self.spool_dir, float(self.now()))
            raise AccessDenied("spool_stale", detail=freshness) from exc
        except FileNotFoundError as exc:
            freshness = spool_freshness(self.spool_dir, float(self.now()))
            raise AccessDenied("spool_unavailable", detail=freshness) from exc
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise AccessDenied("spool_invalid") from exc
        if record.get("withheld"):
            raise AccessDenied("spool_withheld")
        return record

    def projects_list(self, actor: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            return {
                "projects": [
                    {"project_id": project.project_id, "root_label": ".", "writable": project.writable}
                    for project in sorted(self.guard.policy.projects.values(), key=lambda item: item.project_id)
                ]
            }
        return self._audited(actor, "vps.projects.list", "*", ".", action)

    def files_list(
        self,
        actor: str,
        project: str,
        prefix: str = "",
        offset: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        target = prefix or "."
        def action() -> dict[str, Any]:
            self.guard.project(project)
            _require_index(offset, "offset", maximum=100_000)
            if type(limit) is not int or not 1 <= limit <= 1000:
                raise ValueError("limit must be between 1 and 1000.")
            directory = self.guard.resolve(project, prefix or ".")
            visible: list[dict[str, Any]] = []
            hidden_count = 0
            with os.scandir(directory) as entries:
                for entry in entries:
                    relative = self._entry_path(prefix, entry.name)
                    try:
                        resolved = self.guard.resolve(project, relative)
                        info = os.stat(resolved)
                        if os.path.isdir(resolved):
                            kind, size = "directory", None
                        elif os.path.isfile(resolved):
                            kind, size = "file", info.st_size
                        else:
                            hidden_count += 1
                            continue
                        visible.append({
                            "name": self._safe_text(entry.name),
                            "path": self._safe_text(relative),
                            "type": kind,
                            "size_bytes": size,
                            "modified_at": info.st_mtime,
                        })
                    except (AccessDenied, OSError):
                        hidden_count += 1
            visible.sort(key=lambda item: (item["name"].casefold(), item["name"]))
            return {
                "project_id": project,
                "prefix": self._safe_text(prefix),
                "files": visible[offset:offset + limit],
                "offset": offset,
                "limit": limit,
                "total": len(visible),
                "hidden_count": hidden_count,
            }
        return self._audited(actor, "vps.files.list", project, target, action)

    def files_read(
        self,
        actor: str,
        project: str,
        path: str,
        offset: int = 0,
        length: int | None = None,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            selected = self.guard.project(project)
            _require_index(offset, "offset")
            if length is not None:
                _require_index(length, "length")
            limit = min(length if length is not None else selected.max_read_bytes, selected.max_read_bytes)
            digest = hashlib.sha256()
            selected_bytes = bytearray()
            sample = bytearray()
            decoder = codecs.getincrementaldecoder("utf-8")()
            valid_utf8 = True
            binary_nul = False
            size = 0
            with self.guard.open_for_read(project, path) as stream:
                while True:
                    block = stream.read(65_536)
                    if not block:
                        break
                    digest.update(block)
                    if len(sample) < 8192:
                        sample_part = block[:8192 - len(sample)]
                        sample.extend(sample_part)
                        binary_nul = binary_nul or b"\x00" in sample_part
                    if valid_utf8:
                        try:
                            decoder.decode(block, final=False)
                        except UnicodeDecodeError:
                            valid_utf8 = False
                    start, end = size, size + len(block)
                    selected_start = max(offset, start)
                    selected_end = min(offset + limit, end)
                    if selected_start < selected_end:
                        selected_bytes.extend(block[selected_start - start:selected_end - start])
                    size = end
                if valid_utf8:
                    try:
                        decoder.decode(b"", final=True)
                    except UnicodeDecodeError:
                        valid_utf8 = False
            truncated = offset > 0 or offset + len(selected_bytes) < size
            base = {
                "project_id": project,
                "path": self._safe_text(path),
                "sha256": digest.hexdigest(),
                "size_bytes": size,
                "offset": offset,
                "truncated": truncated,
            }
            if binary_nul or not valid_utf8:
                return {**base, "binary": True, "redactions": 0}
            text, redactions = redact_text(selected_bytes.decode("utf-8", errors="replace"))
            encoded = text.encode("utf-8")
            if len(encoded) > selected.max_read_bytes:
                text = encoded[:selected.max_read_bytes].decode("utf-8", errors="ignore")
                base["truncated"] = True
            return {**base, "binary": False, "text": text, "redactions": redactions}
        return self._audited(actor, "vps.files.read", project, path, action)

    def _take_search_token(self, actor: str) -> None:
        at = float(self.now())
        with self._search_lock:
            times = self._search_times.setdefault(str(actor), deque())
            while times and at - times[0] >= 60:
                times.popleft()
            if len(times) >= 10:
                raise AccessDenied("rate_limited", "Search rate limit exceeded.")
            times.append(at)

    def files_search(
        self,
        actor: str,
        project: str,
        query: str,
        prefix: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        target = prefix or "."
        def action() -> dict[str, Any]:
            selected = self.guard.project(project)
            if not isinstance(query, str) or not query or len(query) > 256 or "\x00" in query:
                raise ValueError("query must contain 1 to 256 non-null characters.")
            if type(limit) is not int or not 1 <= limit <= selected.max_search_results:
                raise ValueError("limit exceeds the project search-result cap.")
            self._take_search_token(actor)
            start = self.guard.resolve(project, prefix or ".")
            deadline = time.monotonic() + _SEARCH_BUDGET_SECONDS
            query_folded = query.casefold()
            stack: list[tuple[str, str]] = [(start, prefix.strip("/\\"))]
            visited: set[tuple[int, int]] = set()
            results: list[dict[str, Any]] = []
            hidden_count = 0
            skipped_large = 0
            truncated = False
            timed_out = False
            while stack:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                directory, relative_directory = stack.pop()
                try:
                    directory_stat = os.stat(directory)
                    identity = (directory_stat.st_dev, directory_stat.st_ino)
                    if identity in visited:
                        continue
                    visited.add(identity)
                    with os.scandir(directory) as stream:
                        entries = sorted(stream, key=lambda entry: entry.name.casefold(), reverse=True)
                except OSError:
                    hidden_count += 1
                    continue
                for entry in entries:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    relative = self._entry_path(relative_directory, entry.name)
                    try:
                        resolved = self.guard.resolve(project, relative)
                        info = os.stat(resolved)
                    except (AccessDenied, OSError):
                        hidden_count += 1
                        continue
                    if os.path.isdir(resolved):
                        stack.append((resolved, relative))
                        continue
                    if not os.path.isfile(resolved):
                        hidden_count += 1
                        continue
                    if info.st_size > _SEARCH_FILE_BYTES:
                        skipped_large += 1
                        continue
                    try:
                        with self.guard.open_for_read(project, relative) as stream:
                            body = stream.read(_SEARCH_FILE_BYTES + 1)
                    except (AccessDenied, OSError):
                        hidden_count += 1
                        continue
                    if len(body) > _SEARCH_FILE_BYTES:
                        skipped_large += 1
                        continue
                    if b"\x00" in body:
                        continue
                    try:
                        text = body.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    for line_number, line in enumerate(text.splitlines(), 1):
                        index = line.casefold().find(query_folded)
                        if index < 0:
                            continue
                        if len(results) >= limit:
                            truncated = True
                            break
                        left = max(0, index - 160)
                        right = min(len(line), index + len(query) + 160)
                        snippet, redactions = redact_text(line[left:right])
                        results.append({
                            "path": self._safe_text(relative),
                            "line": line_number,
                            "snippet": snippet,
                            "redactions": redactions,
                        })
                    if truncated:
                        break
                if timed_out or truncated:
                    break
            return {
                "project_id": project,
                "prefix": self._safe_text(prefix),
                "results": results,
                "hidden_count": hidden_count,
                "skipped_large": skipped_large,
                "truncated": truncated or timed_out,
                "timed_out": timed_out,
            }
        return self._audited(actor, "vps.files.search", project, target, action)

    def logs_tail(self, actor: str, project: str, service: str, lines: int = 200) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            selected = self.guard.project(project)
            self._service_allowed(selected, service, selected.log_services)
            if type(lines) is not int or not 1 <= lines <= 1000:
                raise ValueError("lines must be between 1 and 1000.")
            if selected.log_source == "spool":
                record = self._spool(service)
                logs = record.get("logs")
                if not isinstance(logs, dict) or logs.get("withheld") is True:
                    raise AccessDenied("spool_withheld")
                stored = logs.get("lines")
                if not isinstance(stored, list) or any(not isinstance(line, str) for line in stored):
                    raise AccessDenied("spool_invalid")
                try:
                    stored = [sanitize_spooled_log_line(line) for line in stored[-500:]]
                except Exception as exc:
                    raise AccessDenied("spool_invalid") from exc
                return {"project_id": project, "service": self._safe_text(service),
                        "lines": stored[-min(lines, 500):], "redactions": 0,
                        "freshness": record["freshness"]}
            if selected.log_source == "journal":
                argv = ["journalctl", "--user", "-u", service, "-n", str(lines), "--no-pager", "-o", "short-iso"]
            elif selected.log_source == "podman":
                argv = ["podman", "logs", "--tail", str(lines), service]
            else:
                raise ValueError("Unsupported log source.")
            output = _text(self.runner(argv))
            output_lines = output.splitlines()
            if len(output_lines) > lines:
                output = "\n".join(output_lines[-lines:])
            output, redactions = redact_text(output)
            return {"project_id": project, "service": self._safe_text(service), "lines": output, "redactions": redactions}
        return self._audited(actor, "vps.logs.tail", project, service, action)

    def services_inspect(self, actor: str, project: str, service: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            selected = self.guard.project(project)
            allowed = tuple(dict.fromkeys((*selected.managed_services, *selected.log_services)))
            self._service_allowed(selected, service, allowed)
            if selected.log_source == "spool":
                record = self._spool(service)
                inspect = record.get("inspect")
                systemd = record.get("systemd")
                if inspect is not None and not isinstance(inspect, dict):
                    raise AccessDenied("spool_invalid")
                if systemd is not None and not isinstance(systemd, dict):
                    raise AccessDenied("spool_invalid")
                if isinstance(inspect, dict) and inspect.get("withheld") is True:
                    raise AccessDenied("spool_withheld")
                try:
                    inspect = validate_inspect_record(inspect or {})
                    systemd = sanitize_systemd(systemd or {})
                except Exception as exc:
                    raise AccessDenied("spool_invalid") from exc
                return {"project_id": project, "service": self._safe_text(service),
                        "inspect": inspect or {}, "systemd": systemd or {},
                        "freshness": record["freshness"]}
            if selected.log_source == "journal":
                argv = [
                    "systemctl", "--user", "show", service,
                    "--property=ActiveState,ActiveEnterTimestamp,SubState",
                ]
                values: dict[str, str] = {}
                for line in _text(self.runner(argv)).splitlines():
                    key, separator, value = line.partition("=")
                    if separator:
                        values[key] = value
                state = values.get("ActiveState", "unknown")
                return {
                    "project_id": project,
                    "service": self._safe_text(service),
                    "state": state,
                    "active_since": values.get("ActiveEnterTimestamp") or None,
                    "image_digest": None,
                    "health": values.get("SubState") or state,
                }
            if selected.log_source == "podman":
                output = _text(self.runner(["podman", "inspect", "--format", "{{json .}}", service]))
                value = json.loads(output)
                if isinstance(value, list):
                    value = value[0] if value else {}
                if not isinstance(value, dict):
                    raise ValueError("Podman inspect returned an unexpected JSON shape.")
                state_data = value.get("State") if isinstance(value.get("State"), dict) else {}
                return {
                    "project_id": project,
                    "service": self._safe_text(service),
                    "state": state_data.get("Status", "unknown"),
                    "active_since": state_data.get("StartedAt") or None,
                    "image_digest": value.get("Image"),
                    "health": (state_data.get("Health") or {}).get("Status")
                    if isinstance(state_data.get("Health"), dict) else None,
                }
            raise ValueError("Unsupported service inspection source.")
        return self._audited(actor, "vps.services.inspect", project, service, action)

    def resources_snapshot(self, actor: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            if all(project.log_source == "spool" for project in self.guard.policy.projects.values()):
                host = self._spool("host")
                resources = host.get("resources")
                if not isinstance(resources, dict):
                    raise AccessDenied("spool_invalid")
                try:
                    result = validate_resources(resources)
                    result["freshness"] = host["freshness"]
                    return result
                except Exception as exc:
                    raise AccessDenied("spool_invalid") from exc
            load: list[float] | None = None
            try:
                load = list(os.getloadavg())
            except (AttributeError, OSError):
                try:
                    with open("/proc/loadavg", "r", encoding="ascii") as stream:
                        load = [float(part) for part in stream.read().split()[:3]]
                except (OSError, ValueError):
                    pass

            memory: dict[str, int | None] = {
                "total_bytes": None,
                "available_bytes": None,
                "swap_total_bytes": None,
                "swap_free_bytes": None,
            }
            try:
                values: dict[str, int] = {}
                with open("/proc/meminfo", "r", encoding="ascii") as stream:
                    for line in stream:
                        key, _, raw_value = line.partition(":")
                        parts = raw_value.strip().split()
                        if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"} and parts:
                            values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1].lower() == "kb" else 1)
                memory = {
                    "total_bytes": values.get("MemTotal"),
                    "available_bytes": values.get("MemAvailable"),
                    "swap_total_bytes": values.get("SwapTotal"),
                    "swap_free_bytes": values.get("SwapFree"),
                }
            except (OSError, ValueError):
                pass

            disks: list[dict[str, Any]] = []
            for project in sorted(self.guard.policy.projects.values(), key=lambda item: item.project_id):
                try:
                    root = os.path.realpath(project.root)
                    if hasattr(os, "statvfs"):
                        stats = os.statvfs(root)
                        free_bytes = stats.f_bavail * stats.f_frsize
                    else:
                        free_bytes = shutil.disk_usage(root).free
                except OSError:
                    free_bytes = None
                disks.append({"project_id": project.project_id, "free_bytes": free_bytes})

            containers: dict[str, Any] = {"available": True, "count": None, "memory_bytes": None}
            try:
                rows = _stats_rows(_text(self.runner(["podman", "stats", "--no-stream", "--format", "json"])))
                usages = [_container_memory(row) for row in rows]
                containers.update({
                    "count": len(rows),
                    "memory_bytes": sum(value for value in usages if value is not None)
                    if all(value is not None for value in usages) else None,
                })
            except Exception:
                containers["available"] = False
            return {"cpu_load": load, "memory": memory, "disks": disks, "containers": containers}
        return self._audited(actor, "vps.resources.snapshot", "*", "system", action)
