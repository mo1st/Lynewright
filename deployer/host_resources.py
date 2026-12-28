"""Host-derived safety ceilings for source builds and private runtimes.

The worker enforces these ceilings itself. Lynewright's admin resource settings
choose effective limits *within* them, so an operator can raise or lower limits
from the UI without editing code or environment files, while a compromised or
mistaken API setting still cannot ask this host for more than it can spare.

Only ``LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES`` is read from the
environment: the memory kept back for Lynewright itself, its database, other
services and the operating system.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

GIB = 1_073_741_824
PROTOCOL_MAX_CONTAINER_MEMORY = 8 * GIB
PROTOCOL_MAX_TOTAL_MEMORY = 16 * GIB
PROTOCOL_MAX_CPU_MILLIS = 8000
PROTOCOL_MAX_IMAGE_BYTES = 8 * GIB
PROTOCOL_MAX_BUILD_DISK = 10_000_000_000
DEFAULT_RESERVED_MEMORY = 3 * GIB
DISK_HEADROOM = 10_000_000_000


@dataclass(frozen=True)
class HostCeilings:
    host_memory_bytes: int
    reserved_memory_bytes: int
    host_cpu_millis: int
    container_memory_bytes: int
    total_memory_bytes: int
    cpu_millis: int
    companion_image_bytes: int
    build_disk_bytes: int


def _mem_total(meminfo: Path) -> int:
    try:
        for line in meminfo.read_text(encoding="ascii").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def reserved_memory() -> int:
    raw = os.environ.get("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES", str(DEFAULT_RESERVED_MEMORY))
    value = int(raw)
    if value < 512 * 1_048_576:
        raise RuntimeError("LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES must keep at least 512 MiB for the host.")
    return value


def host_ceilings(*, disk_path: Path | None, floor_container_memory: int, floor_total_memory: int,
                  floor_cpu_millis: int, floor_image_bytes: int, floor_build_disk: int,
                  meminfo: Path = Path("/proc/meminfo")) -> HostCeilings:
    """Derive enforced ceilings, never below the operator's configured defaults.

    The floors keep every limit that worked before this feature valid even on a
    host whose memory cannot be read.
    """
    memory = _mem_total(meminfo)
    reserved = reserved_memory()
    spare = max(0, memory - reserved)
    cpu = _cpu_count() * 1000
    try:
        free_disk = shutil.disk_usage(disk_path).free if disk_path is not None else 0
    except OSError:
        free_disk = 0
    spare_disk = max(0, free_disk - DISK_HEADROOM)
    return HostCeilings(
        host_memory_bytes=memory,
        reserved_memory_bytes=reserved,
        host_cpu_millis=cpu,
        container_memory_bytes=max(floor_container_memory, min(PROTOCOL_MAX_CONTAINER_MEMORY, spare)),
        total_memory_bytes=max(floor_total_memory, min(PROTOCOL_MAX_TOTAL_MEMORY, spare)),
        cpu_millis=max(floor_cpu_millis, min(PROTOCOL_MAX_CPU_MILLIS, cpu)),
        # Acquisition needs roughly 2.5x the image in transient disk space.
        companion_image_bytes=max(floor_image_bytes, min(PROTOCOL_MAX_IMAGE_BYTES, int(spare_disk / 2.5))),
        # The build workspace is a tmpfs: its pages are charged to RAM and the
        # build's memory cgroup, so it is bounded by spare memory, not disk.
        build_disk_bytes=max(floor_build_disk, min(PROTOCOL_MAX_BUILD_DISK, spare)),
    )
