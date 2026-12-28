"""Environment configuration and server-derived authorization scope."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path


def _integer(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default


def _number(name: str, default: float, *, minimum: float = 0.0, maximum: float | None = None) -> float:
    """Read a finite decimal setting; anything unreadable falls back to the default."""
    try:
        value = float(os.getenv(name, str(default)).strip())
    except ValueError:
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    value = max(minimum, value)
    return value if maximum is None else min(maximum, value)


def _csv(name: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in os.getenv(name, "").split(",") if item.strip())


# The executor has a single worker thread (see app.py); this is not a tunable.
IMPLEMENTED_CONCURRENT_JOBS = 1


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    project_id: str
    integration_id: str


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    bearer_token: str
    scope: Scope
    allowed_images: tuple[str, ...]
    max_cpu_millis: int
    max_memory_bytes: int
    max_processes: int
    max_workspace_bytes: int
    max_log_bytes: int
    max_wall_time_seconds: int
    max_output_files: int
    max_output_file_bytes: int
    max_output_total_bytes: int
    max_pending_jobs: int
    max_concurrent_jobs: int
    max_reserved_workspace_bytes: int
    max_reserved_memory_bytes: int
    max_artifact_storage_bytes: int
    claim_lease_seconds: int
    poll_seconds: float
    max_input_file_bytes: int = 20_000_000
    max_input_total_bytes: int = 64_000_000
    max_input_storage_bytes: int = 2_000_000_000
    max_input_storage_files: int = 4096
    capture_tail_bytes: int = 3000
    # --- Resilience settings. Every one is optional; the defaults below are
    # --- what an existing install gets with an unchanged environment file.
    # Swap a job may use beyond its memory limit (--memory-swap = memory +
    # allowance). 0 = no swap at all; -1 = do not pass the flag (Podman default).
    memory_swap_allowance_bytes: int = 0
    # Batch profile for every job container. 0 = do not pass the flag.
    job_cpu_shares: int = 256
    job_oom_score_adj: int = 500
    # How often a running job is polled (podman exec/inspect, cancellation,
    # deadline) and which share of the claim lease may elapse before renewal.
    job_poll_seconds: float = 2.0
    lease_renew_fraction: float = 0.25
    # Grace between TERM and KILL, and between KILL and freezing the sandbox.
    task_term_grace_seconds: float = 2.0
    task_kill_grace_seconds: float = 2.0
    # A job that never started fails after waiting this long. 0 = no limit.
    max_queue_wait_seconds: int = 21_600
    # Host admission before a queued job starts. Memory: MemAvailable must
    # cover the job's memory limit plus this reserve (-1 = skip the check).
    # Disk: free bytes on the data directory (0 = skip the check).
    host_memory_reserve_bytes: int = 268_435_456
    min_free_disk_bytes: int = 1_000_000_000
    admission_recheck_seconds: float = 15.0
    # Acknowledged exports older than this are pruned by the worker itself
    # (0 = never; the operator CLI keeps working either way).
    acknowledged_artifact_ttl_seconds: int = 604_800
    artifact_prune_interval_seconds: float = 3600.0
    # When a submit would exceed the artifact cap, acknowledged exports at
    # least this old are pruned first (-1 = never prune on submit).
    artifact_pressure_min_age_seconds: int = 300
    cleanup_sweep_interval_seconds: float = 10.0
    # Sandbox of an indeterminate job is removed after this long; the journal
    # record stays. 0 = keep the sandbox until an operator removes it.
    indeterminate_sandbox_ttl_seconds: int = 86_400
    # Runtime-enforced upper bound on a sandbox's life (podman --timeout =
    # job wall time + this margin), independent of the executor process.
    # 0 = do not pass the flag.
    sandbox_lifetime_margin_seconds: int = 600

    @classmethod
    def from_env(cls) -> "Settings":
        raw_data_dir = Path(os.getenv("LYNEWRIGHT_EXECUTOR_DATA_DIR", "/var/lib/lynewright-executor")).expanduser()
        if not raw_data_dir.is_absolute():
            raise RuntimeError("LYNEWRIGHT_EXECUTOR_DATA_DIR must be an absolute path.")
        raw_scope = Scope(
            tenant_id=os.getenv("LYNEWRIGHT_EXECUTOR_TENANT_ID", "").strip(),
            project_id=os.getenv("LYNEWRIGHT_EXECUTOR_PROJECT_ID", "").strip(),
            integration_id=os.getenv("LYNEWRIGHT_EXECUTOR_INTEGRATION_ID", "").strip(),
        )
        token = os.getenv("LYNEWRIGHT_EXECUTOR_BEARER_TOKEN", "").strip()
        if not token or len(token) < 32:
            raise RuntimeError("LYNEWRIGHT_EXECUTOR_BEARER_TOKEN must contain at least 32 characters.")
        if not all((raw_scope.tenant_id, raw_scope.project_id, raw_scope.integration_id)):
            raise RuntimeError("Executor tenant, project, and integration scope must be configured by the operator.")
        images = _csv("LYNEWRIGHT_EXECUTOR_ALLOWED_IMAGES")
        if not images:
            raise RuntimeError("At least one digest-pinned image is required in LYNEWRIGHT_EXECUTOR_ALLOWED_IMAGES.")
        # One worker thread processes jobs strictly one at a time. A larger
        # LYNEWRIGHT_EXECUTOR_MAX_CONCURRENT_JOBS never started a second job;
        # it is clamped so capabilities and admission report what really runs.
        requested_concurrency = _integer("LYNEWRIGHT_EXECUTOR_MAX_CONCURRENT_JOBS", IMPLEMENTED_CONCURRENT_JOBS)
        if requested_concurrency > IMPLEMENTED_CONCURRENT_JOBS:
            logging.getLogger("lynewright.executor").warning(
                "LYNEWRIGHT_EXECUTOR_MAX_CONCURRENT_JOBS=%s is not implemented; jobs run one at a time.",
                requested_concurrency,
            )
        return cls(
            data_dir=raw_data_dir,
            bearer_token=token,
            scope=raw_scope,
            allowed_images=images,
            max_cpu_millis=_integer("LYNEWRIGHT_EXECUTOR_MAX_CPU_MILLIS", 2000),
            max_memory_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_MEMORY_BYTES", 2_147_483_648),
            max_processes=_integer("LYNEWRIGHT_EXECUTOR_MAX_PROCESSES", 256),
            max_workspace_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_WORKSPACE_BYTES", 500_000_000),
            max_log_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_LOG_BYTES", 5_000_000, minimum=0),
            max_wall_time_seconds=_integer("LYNEWRIGHT_EXECUTOR_MAX_WALL_TIME_SECONDS", 3600),
            max_output_files=_integer("LYNEWRIGHT_EXECUTOR_MAX_OUTPUT_FILES", 32),
            max_output_file_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_OUTPUT_FILE_BYTES", 100_000_000),
            max_output_total_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_OUTPUT_TOTAL_BYTES", 250_000_000),
            max_pending_jobs=_integer("LYNEWRIGHT_EXECUTOR_MAX_PENDING_JOBS", 64),
            max_concurrent_jobs=min(requested_concurrency, IMPLEMENTED_CONCURRENT_JOBS),
            max_reserved_workspace_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_RESERVED_WORKSPACE_BYTES", 2_000_000_000),
            max_reserved_memory_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_RESERVED_MEMORY_BYTES", 4_294_967_296),
            max_artifact_storage_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_ARTIFACT_STORAGE_BYTES", 10_000_000_000),
            claim_lease_seconds=_integer("LYNEWRIGHT_EXECUTOR_CLAIM_LEASE_SECONDS", 60),
            poll_seconds=float(os.getenv("LYNEWRIGHT_EXECUTOR_POLL_SECONDS", "0.5")),
            max_input_file_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_INPUT_FILE_BYTES", 20_000_000),
            max_input_total_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_INPUT_TOTAL_BYTES", 64_000_000),
            max_input_storage_bytes=_integer("LYNEWRIGHT_EXECUTOR_MAX_INPUT_STORAGE_BYTES", 2_000_000_000),
            max_input_storage_files=_integer("LYNEWRIGHT_EXECUTOR_MAX_INPUT_STORAGE_FILES", 4096),
            capture_tail_bytes=min(8000, _integer("LYNEWRIGHT_EXECUTOR_CAPTURE_TAIL_BYTES", 3000, minimum=0)),
            memory_swap_allowance_bytes=_integer("LYNEWRIGHT_EXECUTOR_MEMORY_SWAP_ALLOWANCE_BYTES", 0, minimum=-1),
            job_cpu_shares=_integer("LYNEWRIGHT_EXECUTOR_JOB_CPU_SHARES", 256, minimum=0),
            job_oom_score_adj=min(1000, _integer("LYNEWRIGHT_EXECUTOR_JOB_OOM_SCORE_ADJ", 500, minimum=0)),
            job_poll_seconds=_number("LYNEWRIGHT_EXECUTOR_JOB_POLL_SECONDS", 2.0, minimum=0.05),
            lease_renew_fraction=_number("LYNEWRIGHT_EXECUTOR_LEASE_RENEW_FRACTION", 0.25, minimum=0.05, maximum=0.8),
            task_term_grace_seconds=_number("LYNEWRIGHT_EXECUTOR_TASK_TERM_GRACE_SECONDS", 2.0, minimum=0.0),
            task_kill_grace_seconds=_number("LYNEWRIGHT_EXECUTOR_TASK_KILL_GRACE_SECONDS", 2.0, minimum=0.0),
            max_queue_wait_seconds=_integer("LYNEWRIGHT_EXECUTOR_MAX_QUEUE_WAIT_SECONDS", 21_600, minimum=0),
            host_memory_reserve_bytes=_integer("LYNEWRIGHT_EXECUTOR_HOST_MEMORY_RESERVE_BYTES", 268_435_456, minimum=-1),
            min_free_disk_bytes=_integer("LYNEWRIGHT_EXECUTOR_MIN_FREE_DISK_BYTES", 1_000_000_000, minimum=0),
            admission_recheck_seconds=_number("LYNEWRIGHT_EXECUTOR_ADMISSION_RECHECK_SECONDS", 15.0, minimum=1.0),
            acknowledged_artifact_ttl_seconds=_integer("LYNEWRIGHT_EXECUTOR_ACKNOWLEDGED_ARTIFACT_TTL_SECONDS", 604_800, minimum=0),
            artifact_prune_interval_seconds=_number("LYNEWRIGHT_EXECUTOR_ARTIFACT_PRUNE_INTERVAL_SECONDS", 3600.0, minimum=1.0),
            artifact_pressure_min_age_seconds=_integer("LYNEWRIGHT_EXECUTOR_ARTIFACT_PRESSURE_MIN_AGE_SECONDS", 300, minimum=-1),
            cleanup_sweep_interval_seconds=_number("LYNEWRIGHT_EXECUTOR_CLEANUP_SWEEP_INTERVAL_SECONDS", 10.0, minimum=1.0),
            indeterminate_sandbox_ttl_seconds=_integer("LYNEWRIGHT_EXECUTOR_INDETERMINATE_SANDBOX_TTL_SECONDS", 86_400, minimum=0),
            sandbox_lifetime_margin_seconds=_integer("LYNEWRIGHT_EXECUTOR_SANDBOX_LIFETIME_MARGIN_SECONDS", 600, minimum=0),
        )

