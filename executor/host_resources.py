"""Read-only probes of host capacity used for job admission."""
from __future__ import annotations

import shutil
from pathlib import Path


def read_mem_available_bytes(path: str = "/proc/meminfo") -> int | None:
    """MemAvailable in bytes, or None where the kernel does not report it."""
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    fields = line.split()
                    if len(fields) >= 2 and fields[1].isdecimal():
                        return int(fields[1]) * 1024
                    return None
    except OSError:
        return None
    return None


def free_disk_bytes(path: Path) -> int | None:
    """Free bytes on the filesystem holding path, or None if it cannot be read."""
    try:
        return int(shutil.disk_usage(path).free)
    except OSError:
        return None
