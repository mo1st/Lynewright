"""The one Podman executable all managed lifecycle code runs.

Default: the distribution's ``/usr/bin/podman``. A host may instead pin a separately installed
runtime in the root-owned ``/etc/lynewright-managed/container-runtime.json``. The pin names an
absolute root-owned executable and its exact SHA-256; every directory above it must be root-owned
and not group/world-writable. Any mismatch refuses rather than falling back.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat

DEFAULT = "/usr/bin/podman"
PIN = Path("/etc/lynewright-managed/container-runtime.json")
PROTOCOL = "lynewright.container-runtime.v1"


def _root_owned(path: Path, *, executable: bool) -> os.stat_result:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or (executable and (not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111))
            or (not executable and not stat.S_ISREG(info.st_mode))):
        raise ValueError("Pinned container runtime ownership unverified")
    for directory in path.parents:
        parent = directory.stat()
        if parent.st_uid != 0 or parent.st_mode & 0o022:
            raise ValueError("Pinned container runtime ownership unverified")
    return info


def podman_path(pin: Path = PIN) -> str:
    if os.name != "posix" or not pin.exists():
        return DEFAULT
    _root_owned(pin, executable=False)
    raw = pin.read_bytes()
    try:
        record = json.loads(raw)
        if (not isinstance(record, dict) or set(record) != {"protocol", "podman", "sha256"} or record["protocol"] != PROTOCOL
                or not isinstance(record["podman"], str) or not record["podman"].startswith("/")
                or not re.fullmatch(r"[A-Za-z0-9/._-]{2,256}", record["podman"])
                or not isinstance(record["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Pinned container runtime unavailable") from None
    executable = Path(record["podman"])
    if executable.resolve() != executable:
        raise ValueError("Pinned container runtime unavailable")
    _root_owned(executable, executable=True)
    if hashlib.sha256(executable.read_bytes()).hexdigest() != record["sha256"]:
        raise ValueError("Pinned container runtime changed")
    return str(executable)


_SKIP = {"", "off", "none"}


def batch_flags(memory_bytes: int | None = None, environ=None) -> list[str]:
    """Scheduling flags for a container a worker is about to create.

    Worker-launched containers are batch work next to the host's own services:
    a CPU weight below the default lets those services win under contention,
    and the swap allowance bounds memory+swap to the container's memory limit
    plus that allowance. Each flag is skipped with ``off`` (or an unusable
    value); nothing here touches a container that already exists.
    """
    environ = os.environ if environ is None else environ
    flags = []
    shares = str(environ.get("LYNEWRIGHT_CONTAINER_CPU_SHARES", "512")).strip().lower()
    if shares not in _SKIP and shares.isdigit() and 2 <= int(shares) <= 262144:
        flags.append("--cpu-shares=" + str(int(shares)))
    allowance = str(environ.get("LYNEWRIGHT_CONTAINER_SWAP_ALLOWANCE_BYTES", "0")).strip().lower()
    if memory_bytes and allowance not in _SKIP and allowance.isdigit():
        flags.append("--memory-swap=" + str(int(memory_bytes) + int(allowance)))
    return flags


PROBE_MEMORY_BYTES = 134_217_728


def probe_batch_flags(run) -> bool:
    """True when this host starts a container with the configured flags.

    ``run(flags, memory_bytes)`` starts one throwaway container and raises if it
    fails. A host that cannot apply the flags keeps creating containers exactly
    as before instead of failing approved work.
    """
    flags = batch_flags(PROBE_MEMORY_BYTES)
    if not flags:
        return False
    try:
        run(flags, PROBE_MEMORY_BYTES)
    except Exception:
        print("Container priority flags are not usable on this host; containers start without them.", flush=True)
        return False
    return True
