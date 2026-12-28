"""Scoped, immutable input blobs; no caller-selected host paths or URLs.

Uploads, input-bearing job admission, and retention share a filesystem lock.
Quota admission includes interrupted partial files. Eviction is operator-owned.
"""
from __future__ import annotations

import hashlib
import ctypes
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from execution_contracts import InputArtifact, canonical_json

from .config import Settings


class InputRejected(ValueError):
    pass


class InputQuotaExceeded(InputRejected):
    pass


class InputStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        scope = settings.scope
        namespace = hashlib.sha256(canonical_json({
            "tenant_id": scope.tenant_id, "project_id": scope.project_id,
            "integration_id": scope.integration_id,
        }).encode()).hexdigest()
        parent = settings.data_dir / "input-blobs"
        self.root = parent / namespace
        if any(path.is_symlink() for path in (settings.data_dir, parent, self.root)):
            raise InputRejected("Input store must not use symbolic links.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(character in str(self.root.resolve()) for character in (",", ":", '"', "\n", "\r")):
            raise InputRejected("Input store path cannot contain mount-option delimiters.")

    @staticmethod
    def validate_runtime() -> None:
        import fcntl  # noqa: F401 -- Linux-only file-lock readiness

        if not hasattr(ctypes.CDLL(None), "renameat2"):
            raise RuntimeError("Input storage requires Linux libc renameat2 with RENAME_NOREPLACE.")

    def _path(self, digest: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise InputRejected("Input digest must be lowercase SHA-256.")
        return self.root / digest

    def resolve(self, artifact: InputArtifact) -> tuple[Path, int]:
        path = self._path(artifact.sha256)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise InputRejected("Input blob is not a private regular file.")
                size = info.st_size
                if size > self.settings.max_input_file_bytes or (artifact.bytes is not None and size != artifact.bytes):
                    raise InputRejected("Input size does not match the reference or file limit.")
                digest = hashlib.sha256()
                read = 0
                while chunk := source.read(1024 * 1024):
                    read += len(chunk)
                    if read > self.settings.max_input_file_bytes:
                        raise InputRejected("Input blob exceeds its file limit.")
                    digest.update(chunk)
                if read != size or digest.hexdigest() != artifact.sha256:
                    raise InputRejected("Input bytes do not match their SHA-256 reference.")
            return path.resolve(), size
        except OSError as exc:
            raise InputRejected("Required input blob is unavailable.") from exc

    def bindings(self, artifacts: list[InputArtifact]) -> list[dict[str, Any]]:
        result = []
        total = 0
        for artifact in artifacts:
            source, size = self.resolve(artifact)
            total += size
            if total > self.settings.max_input_total_bytes:
                raise InputRejected("Input files exceed the per-job byte limit.")
            result.append({"source": str(source), "destination": "/inputs/" + artifact.mount_path,
                           "bytes": size, "sha256": artifact.sha256, "artifact_id": artifact.artifact_id})
        return result

    def begin(self, digest: str, expected_bytes: int) -> "InputUpload":
        path = self._path(digest)
        if not 0 <= expected_bytes <= self.settings.max_input_file_bytes:
            raise InputRejected("Input upload exceeds the per-file limit.")
        lock = self.acquire()
        try:
            existing = path.exists() or path.is_symlink()
            if existing:
                self.resolve(InputArtifact(artifact_id="blob", sha256=digest, bytes=expected_bytes))
            else:
                used = count = 0
                for item in self.root.iterdir():
                    if item.name == ".lock":
                        continue
                    info = item.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise InputRejected("Input store contains an unexpected filesystem entry.")
                    used += info.st_size
                    count += 1
                if used + expected_bytes > self.settings.max_input_storage_bytes or count >= self.settings.max_input_storage_files:
                    raise InputQuotaExceeded("Retained input storage quota is full.")
            return InputUpload(self, lock, digest, expected_bytes, existing)
        except BaseException:
            lock.close()
            raise

    def acquire(self) -> Any:
        """Nonblocking scope lock; close the returned handle to release it."""
        import fcntl

        lock_fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        lock = os.fdopen(lock_fd, "r+b")
        try:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InputRejected("Input storage lock is not a private regular file.")
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise InputQuotaExceeded("Input storage is busy with a transfer, admission, or retention pass; retry later.") from exc
            return lock
        except BaseException:
            lock.close()
            raise


class InputUpload:
    def __init__(self, store: InputStore, lock: Any, digest: str, expected_bytes: int, existing: bool) -> None:
        self.store, self.lock = store, lock
        self.digest, self.expected_bytes, self.existing = digest, expected_bytes, existing
        self.hasher = hashlib.sha256()
        self.received = 0
        self.temp: Path | None = None
        self.output: Any = None
        if not existing:
            fd, name = tempfile.mkstemp(prefix=".pending-", dir=store.root)
            self.temp = Path(name)
            self.output = os.fdopen(fd, "wb")

    def write(self, chunk: bytes) -> None:
        self.received += len(chunk)
        if self.received > self.expected_bytes:
            raise InputRejected("Upload body exceeds the declared size.")
        self.hasher.update(chunk)
        if self.output:
            self.output.write(chunk)

    def commit(self) -> dict[str, Any]:
        if self.received != self.expected_bytes or self.hasher.hexdigest() != self.digest:
            raise InputRejected("Upload body does not match its length and SHA-256 reference.")
        if self.output:
            self.output.flush()
            os.fchmod(self.output.fileno(), 0o444)
            os.fsync(self.output.fileno())
            self.output.close()
            self.output = None
            # Linux RENAME_NOREPLACE atomically publishes a complete file,
            # without a two-hard-link crash window or overwriting a blob.
            libc = ctypes.CDLL(None, use_errno=True)
            rename = libc.renameat2
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            if rename(-100, os.fsencode(self.temp), -100, os.fsencode(self.store._path(self.digest)), 1) != 0:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
            self.temp = None
        # Refresh the upload age even when the same blob is uploaded again.
        # Retention cannot consider a just-acknowledged deduplication expired.
        path = self.store._path(self.digest)
        os.utime(path, None, follow_symlinks=False)
        blob = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(blob)
        finally:
            os.close(blob)
        directory = os.open(self.store.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return {"schema_version": 1, "sha256": self.digest, "bytes": self.expected_bytes,
                "stored": True, "deduplicated": self.existing}

    def close(self) -> None:
        try:
            if self.output:
                self.output.close()
                self.output = None
            if self.temp:
                self.temp.unlink(missing_ok=True)
                self.temp = None
        finally:
            self.lock.close()
