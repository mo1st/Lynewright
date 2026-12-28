"""File access for the writer that stays inside one folder even while that folder is being changed.

On Linux every path component is opened with O_NOFOLLOW from the project root, and the last step uses the opened
folder, so replacing a folder with a link between a check and a write cannot move the write somewhere else.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import PurePosixPath
from typing import Iterator

TEMPORARY_PREFIX = ".vps-patch-"
_ANCHORED = sys.platform.startswith("linux") and os.path.isdir("/proc/self/fd")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_COMMON = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)


class StaleBaseError(ValueError):
    pass


class UnsyncedWriteError(OSError):
    """The new file is already in place, but the disk did not confirm it."""


def digest(data: bytes | None) -> str:
    return "absent" if data is None else hashlib.sha256(data).hexdigest()


@contextmanager
def folder_of(root: str, relative: str, *, create: bool = False) -> Iterator[tuple[str, str]]:
    """Yield (folder path, file name) for a path that contains no links below ``root``."""
    parts = PurePosixPath(relative).parts
    if not parts or any(part in {"", ".", "..", "/"} for part in parts):
        raise ValueError("Patch path is outside the project.")
    if not _ANCHORED:
        folder = os.path.join(root, *parts[:-1])
        if create:
            os.makedirs(folder, exist_ok=True)
        yield folder, parts[-1]
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW | _COMMON
    current = os.open(root, flags)
    try:
        for part in parts[:-1]:
            try:
                following = os.open(part, flags, dir_fd=current)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o755, dir_fd=current)
                following = os.open(part, flags, dir_fd=current)
                os.fchmod(following, 0o755)
            os.close(current)
            current = following
        yield f"/proc/self/fd/{current}", parts[-1]
    finally:
        os.close(current)


def _read(path: str, maximum: int) -> tuple[bytes, os.stat_result]:
    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _COMMON | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Patch targets must be regular files.")
        if info.st_nlink > 1:
            raise ValueError("Hard-linked files cannot be patched.")
        if info.st_size > maximum:
            raise ValueError(f"Current file exceeds the {maximum // 1024} KiB patch limit.")
        data = source.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError(f"Current file exceeds the {maximum // 1024} KiB patch limit.")
        return data, info


def read_file(root: str, relative: str, maximum: int) -> tuple[bytes | None, os.stat_result | None]:
    try:
        with folder_of(root, relative) as (folder, name):
            return _read(os.path.join(folder, name), maximum)
    except FileNotFoundError:
        return None, None


def check_owner(info: os.stat_result | None) -> None:
    """Replacing a file also replaces its owner, so only this account's own files are accepted."""
    if info is not None and hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise ValueError("The file belongs to another account; the writer cannot keep its owner.")


def replace_file(root: str, relative: str, data: bytes, mode: int, *, expected: str, maximum: int) -> None:
    """Atomically replace one file if its current content still has the ``expected`` hash."""
    with folder_of(root, relative, create=True) as (folder, name):
        target = os.path.join(folder, name)
        temporary = os.path.join(folder, TEMPORARY_PREFIX + secrets.token_hex(8))
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _COMMON, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(data)
                output.flush()
                try:
                    current, info = _read(target, maximum)
                except FileNotFoundError:
                    current, info = None, None
                check_owner(info)
                if hasattr(os, "fchown") and info is not None and os.fstat(output.fileno()).st_gid != info.st_gid:
                    os.fchown(output.fileno(), -1, info.st_gid)
                if hasattr(os, "fchmod"):
                    os.fchmod(output.fileno(), mode & 0o777)
                else:
                    os.chmod(temporary, mode & 0o777)
                os.fsync(output.fileno())
            if digest(current) != expected:
                raise StaleBaseError("A file changed before it could be replaced.")
            os.replace(temporary, target)
            try:
                sync_folder(folder)
            except OSError as exc:
                raise UnsyncedWriteError() from exc
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)


def remove_file(root: str, relative: str, *, expected: str, maximum: int) -> None:
    with folder_of(root, relative) as (folder, name):
        target = os.path.join(folder, name)
        if digest(_read(target, maximum)[0]) != expected:
            raise StaleBaseError("A file changed before it could be removed.")
        os.unlink(target)
        sync_folder(folder)


def remove_leftovers(root: str, relative: str) -> None:
    """Delete temporary files that a crash left beside one target."""
    try:
        with folder_of(root, relative) as (folder, _name):
            for name in os.listdir(folder):
                if name.startswith(TEMPORARY_PREFIX):
                    os.unlink(os.path.join(folder, name))
    except OSError:
        pass


def sync_folder(folder: str) -> None:
    if _ANCHORED:
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | _COMMON)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
