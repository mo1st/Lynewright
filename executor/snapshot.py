"""Trusted host-side reader, run by rootless ``podman unshare``.

Reads a paused container's actual tmpfs through procfs. Never executes image
code, extracts archives, or accepts a task-supplied host filesystem path.
"""
from __future__ import annotations

import os
import stat
import sys
import tarfile


def snapshot(pid: int, start_ticks: str, max_bytes: int) -> None:
    if pid <= 1 or not start_ticks.isdecimal() or max_bytes < 1:
        raise ValueError("Invalid snapshot identity or bound.")
    proc = f"/proc/{pid}"

    def verify_identity() -> None:
        with open(proc + "/stat", encoding="ascii") as handle:
            # comm is parenthesized and can contain spaces and parentheses.
            fields = handle.read().rsplit(")", 1)[1].split()
        if fields[19] != start_ticks or fields[0] not in {"T", "S", "R", "D", "I"}:
            raise ValueError("Snapshot process identity changed.")

    verify_identity()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(proc + "/root", os.O_RDONLY | os.O_DIRECTORY)
    try:
        work = os.open("work", flags, dir_fd=root)
    finally:
        os.close(root)
    count, total = 0, 0

    def walk(directory: int, prefix: str, archive: tarfile.TarFile) -> None:
        nonlocal count, total
        for name in sorted(os.listdir(directory)):
            count += 1
            if count > 4096:
                raise ValueError("Workspace contains too many entries.")
            path = prefix + name
            if len(path) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in path):
                raise ValueError("Invalid workspace path.")
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            entry = tarfile.TarInfo(path)
            entry.mode = 0o600
            if stat.S_ISDIR(info.st_mode):
                entry.type = tarfile.DIRTYPE
                entry.mode = 0o700
                archive.addfile(entry)
                child = os.open(name, flags, dir_fd=directory)
                try:
                    walk(child, path + "/", archive)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                total += info.st_size
                if total > max_bytes:
                    raise ValueError("Workspace exceeds its byte bound.")
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(descriptor, "rb") as incoming:
                    opened = os.fstat(incoming.fileno())
                    if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_nlink) != (
                        info.st_dev, info.st_ino, info.st_size, 1,
                    ):
                        raise ValueError("Workspace file changed during snapshot.")
                    entry.size = opened.st_size
                    archive.addfile(entry, incoming)
            else:
                raise ValueError("Linked or special workspace entries are forbidden.")

    try:
        verify_identity()
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            walk(work, "", archive)
        verify_identity()
    finally:
        os.close(work)


if __name__ == "__main__":
    try:
        snapshot(int(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
    except Exception:
        # Never expose paths, task data or runtime credentials in diagnostics.
        print("Workspace snapshot rejected.", file=sys.stderr)
        raise SystemExit(1)
