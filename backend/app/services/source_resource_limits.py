"""Admin-chosen resource limits for source builds and private runtimes.

Each enrolled worker advertises two numbers per limit:

* ``max_*``: the ceiling the worker itself enforces, derived from the host's real
  memory, CPU and disk minus a reserve for Lynewright and the OS;
* ``default_*``: the operator's starting value (from the worker environment).

An administrator picks the *effective* value anywhere between the contract
minimum and the ceiling from Settings > Resource limits. No code or environment
edit is needed to raise or lower a limit. Admission (API) uses the effective
value; the worker still refuses anything above its own ceiling.

This module is deliberately not exposed to MCP clients or the internal
operator: an AI connection must never raise its own resource limits.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from execution_contracts import SourceBuildWorkerCapabilities
from execution_contracts.source_runtime import SourceRuntimeWorkerCapabilities

from app.services.platform_services import PlatformNotFoundError, PlatformStore, PlatformValidationError

GIB = 1_073_741_824
LEGACY_COMPANION_IMAGE_BYTES = GIB


@dataclass(frozen=True)
class LimitField:
    key: str
    lane: str  # "runtime" | "build"
    target: str  # capability attribute the effective value replaces
    default_attr: str
    minimum: int
    unit: str
    label: str
    description: str


FIELDS: tuple[LimitField, ...] = (
    LimitField("runtime_memory_bytes", "runtime", "max_memory_bytes", "default_memory_bytes", 134_217_728, "bytes",
               "Memory per container", "Largest memory limit one private runtime or companion container may request."),
    LimitField("runtime_cpu_millis", "runtime", "max_cpu_millis", "default_cpu_millis", 100, "millicpu",
               "CPU per container", "Largest CPU share one private runtime or companion may request (1000 = one core)."),
    LimitField("runtime_total_memory_bytes", "runtime", "max_total_memory_bytes", "default_total_memory_bytes", 134_217_728, "bytes",
               "Total runtime memory", "Memory reserved by all running private runtimes and companions together."),
    LimitField("runtime_count", "runtime", "max_runtimes", "default_runtimes", 1, "count",
               "Running runtimes", "How many private runtimes may be held at once."),
    LimitField("companion_image_bytes", "runtime", "max_companion_image_bytes", "default_companion_image_bytes", 1_048_576, "bytes",
               "Companion image size", "Largest public container image a companion service may declare."),
    LimitField("build_memory_bytes", "build", "max_memory_bytes", "default_memory_bytes", 134_217_728, "bytes",
               "Build memory", "Memory available to one offline source build."),
    LimitField("build_cpu_millis", "build", "max_cpu_millis", "default_cpu_millis", 100, "millicpu",
               "Build CPU", "CPU share for one offline source build (1000 = one core)."),
    LimitField("build_disk_bytes", "build", "max_build_disk_bytes", "default_build_disk_bytes", 100_000_000, "bytes",
               "Build workspace", "In-memory scratch space for one offline source build. It uses RAM and counts toward build memory."),
    LimitField("build_timeout_seconds", "build", "max_build_timeout_seconds", "default_build_timeout_seconds", 60, "seconds",
               "Build time limit", "Longest a single offline source build may run."),
)
FIELD_BY_KEY = {field.key: field for field in FIELDS}


def schema(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS source_resource_limits(
        tenant_id TEXT NOT NULL, worker_id TEXT NOT NULL, limits_json TEXT NOT NULL,
        updated_at REAL NOT NULL, updated_by TEXT NOT NULL, PRIMARY KEY(tenant_id, worker_id))""")


def stored_limits(db, tenant_id: str, worker_id: str) -> dict[str, int]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_resource_limits'").fetchone():
        return {}
    row = db.execute("SELECT limits_json FROM source_resource_limits WHERE tenant_id=? AND worker_id=?",
                     (tenant_id, worker_id)).fetchone()
    if row is None:
        return {}
    try:
        value = json.loads(row[0])
    except ValueError:
        return {}
    return {key: int(item) for key, item in value.items()
            if key in FIELD_BY_KEY and isinstance(item, int) and not isinstance(item, bool)}


def _ceiling(field: LimitField, caps) -> int:
    value = getattr(caps, field.target, None)
    if field.key == "companion_image_bytes" and not value:
        return LEGACY_COMPANION_IMAGE_BYTES  # older workers did not advertise this
    return int(value or 0)


def _default(field: LimitField, caps) -> int:
    value = getattr(caps, field.default_attr, None)
    ceiling = _ceiling(field, caps)
    # Older workers advertise no defaults: their max_* values were the limits.
    return min(int(value), ceiling) if value else ceiling


def _effective(field: LimitField, caps, chosen: dict[str, int]) -> int:
    ceiling = _ceiling(field, caps)
    value = chosen.get(field.key, _default(field, caps))
    return max(min(value, ceiling), min(field.minimum, ceiling))


def _apply(caps, lane: str, chosen: dict[str, int]):
    update = {field.target: _effective(field, caps, chosen) for field in FIELDS if field.lane == lane}
    return caps.model_copy(update=update)


def effective_runtime_caps(db, tenant_id: str, caps: SourceRuntimeWorkerCapabilities) -> SourceRuntimeWorkerCapabilities:
    """Runtime capabilities with max_* replaced by the admin's effective limits."""
    return _apply(caps, "runtime", stored_limits(db, tenant_id, caps.worker_id))


def effective_build_caps(db, tenant_id: str, caps: SourceBuildWorkerCapabilities) -> SourceBuildWorkerCapabilities:
    """Build capabilities with max_* replaced by the admin's effective limits."""
    return _apply(caps, "build", stored_limits(db, tenant_id, caps.worker_id))


def _reports(db, tenant_id: str, worker_id: str) -> dict[str, Any]:
    reports: dict[str, Any] = {}
    for lane, table, model in (("runtime", "source_runtime_capabilities", SourceRuntimeWorkerCapabilities),
                               ("build", "source_worker_capabilities", SourceBuildWorkerCapabilities)):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        row = db.execute(f"SELECT report_json,received_at FROM {table} WHERE tenant_id=? AND worker_id=?",
                         (tenant_id, worker_id)).fetchone()
        if row is None:
            continue
        try:
            reports[lane] = (model.model_validate_json(row["report_json"]), float(row["received_at"]))
        except ValueError:
            continue
    return reports


class SourceResourceLimits:
    def __init__(self, store: PlatformStore | None = None) -> None:
        self.store = store or PlatformStore()

    def overview(self) -> dict[str, Any]:
        with self.store.connection() as db:
            schema(db)
            workers = db.execute("SELECT id, tenant_id, name, enabled FROM deployment_workers ORDER BY name, id").fetchall() \
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deployment_workers'").fetchone() else []
            items = [self._worker_view(db, dict(row)) for row in workers]
        return {"workers": items, "fields": [
            {"key": f.key, "lane": f.lane, "label": f.label, "description": f.description, "unit": f.unit, "minimum": f.minimum}
            for f in FIELDS]}

    def _worker_view(self, db, worker: dict) -> dict[str, Any]:
        tenant_id, worker_id = worker["tenant_id"], worker["id"]
        reports = _reports(db, tenant_id, worker_id)
        chosen = stored_limits(db, tenant_id, worker_id)
        meta = db.execute("SELECT updated_at, updated_by FROM source_resource_limits WHERE tenant_id=? AND worker_id=?",
                          (tenant_id, worker_id)).fetchone()
        limits = []
        for field in FIELDS:
            report = reports.get(field.lane)
            if report is None:
                limits.append({"key": field.key, "available": False, "configured": chosen.get(field.key)})
                continue
            caps = report[0]
            limits.append({"key": field.key, "available": True, "configured": chosen.get(field.key),
                           "default": _default(field, caps), "ceiling": _ceiling(field, caps),
                           "effective": _effective(field, caps, chosen)})
        host = None
        runtime_usage = None
        any_caps = next((value[0] for value in reports.values()), None)
        if any_caps is not None and getattr(any_caps, "host_memory_bytes", None) is not None:
            host = {"memory_bytes": any_caps.host_memory_bytes, "reserved_memory_bytes": any_caps.host_reserved_memory_bytes,
                    "cpu_millis": any_caps.host_cpu_millis}
        if "runtime" in reports:
            caps = reports["runtime"][0]
            runtime_usage = {"runtimes": caps.retained_runtimes, "reserved_memory_bytes": caps.reserved_memory_bytes}
        return {"worker_id": worker_id, "tenant_id": tenant_id, "name": worker.get("name") or worker_id,
                "enabled": bool(worker.get("enabled")), "host": host, "runtime_usage": runtime_usage,
                "reported_at": {lane: value[1] for lane, value in reports.items()},
                "limits": limits, "updated_at": meta["updated_at"] if meta else None,
                "updated_by": meta["updated_by"] if meta else None}

    def update(self, worker_id: str, values: dict[str, Any], *, actor: str) -> dict[str, Any]:
        if not isinstance(values, dict) or not values:
            raise PlatformValidationError("Provide at least one limit to change.")
        unknown = sorted(set(values) - set(FIELD_BY_KEY))
        if unknown:
            raise PlatformValidationError("Unknown resource limit: " + ", ".join(unknown))
        with self.store.connection() as db, db:
            schema(db)
            worker = db.execute("SELECT id, tenant_id, name, enabled FROM deployment_workers WHERE id=?", (worker_id,)).fetchone()
            if worker is None:
                raise PlatformNotFoundError("Worker was not found.")
            tenant_id = worker["tenant_id"]
            reports = _reports(db, tenant_id, worker_id)
            chosen = stored_limits(db, tenant_id, worker_id)
            for key, raw in values.items():
                field = FIELD_BY_KEY[key]
                if raw is None:
                    chosen.pop(key, None)  # back to the worker default
                    continue
                if not isinstance(raw, int) or isinstance(raw, bool):
                    raise PlatformValidationError(f"{field.label} must be a whole number.")
                if field.lane not in reports:
                    raise PlatformValidationError(f"{field.label} cannot be set until the worker reports its capabilities.")
                ceiling = _ceiling(field, reports[field.lane][0])
                if raw < field.minimum:
                    raise PlatformValidationError(f"{field.label} must be at least {field.minimum} {field.unit}.")
                if raw > ceiling:
                    raise PlatformValidationError(
                        f"{field.label} cannot exceed this host's ceiling of {ceiling} {field.unit}. "
                        "The ceiling follows the server's real memory, CPU and disk minus the host reserve.")
                chosen[key] = raw
            db.execute("INSERT INTO source_resource_limits VALUES(?,?,?,?,?) ON CONFLICT(tenant_id, worker_id) DO UPDATE SET "
                       "limits_json=excluded.limits_json, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                       (tenant_id, worker_id, json.dumps(chosen, sort_keys=True), time.time(), str(actor)[:200]))
            view = self._worker_view(db, dict(worker))
        warnings = []
        usage = view.get("runtime_usage") or {}
        effective = {item["key"]: item.get("effective") for item in view["limits"]}
        if usage.get("runtimes") is not None and effective.get("runtime_count") is not None and usage["runtimes"] > effective["runtime_count"]:
            warnings.append("More runtimes are running than the new limit allows. They keep running; new runtimes wait until enough stop.")
        if usage.get("reserved_memory_bytes") is not None and effective.get("runtime_total_memory_bytes") is not None \
                and usage["reserved_memory_bytes"] > effective["runtime_total_memory_bytes"]:
            warnings.append("Running runtimes already reserve more memory than the new total. They keep running; new runtimes wait until memory is freed.")
        return view | {"warnings": warnings}
