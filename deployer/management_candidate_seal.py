"""Hold a verified candidate snapshot in an immutable Linux memory file."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import sys

from deployer.management_candidate import _snapshot_bytes, verify_candidate


@contextmanager
def sealed_candidate_snapshot(config_path: Path, candidate_id: str):
    """Yield a sealed fd, never a path to the mutable on-disk snapshot.

    This is an isolation primitive, not authorization to execute a candidate.
    """
    if sys.platform != "linux" or not hasattr(os, "memfd_create"):
        raise ValueError("Sealed candidate snapshots require Linux")
    import fcntl

    evidence = verify_candidate(config_path, candidate_id)
    body = _snapshot_bytes(config_path.parent / "candidates" / candidate_id / "state.sqlite3")
    if hashlib.sha256(body).hexdigest() != evidence["snapshot_sha256"]:
        raise ValueError("Candidate snapshot changed")
    fd = os.memfd_create("lynewright-candidate-snapshot", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        offset = 0
        view = memoryview(body)
        while offset < len(body):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise OSError("Snapshot sealing failed")
            offset += written
        seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)
        if fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals != seals:
            raise ValueError("Snapshot sealing failed")
        os.lseek(fd, 0, os.SEEK_SET)
        yield fd, evidence
    finally:
        os.close(fd)
