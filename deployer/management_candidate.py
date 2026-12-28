"""Prepare a bounded private candidate; this module never starts a process."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from deployer.management_config import ManagementConfig, load_config, owned_file
from deployer.management_journal import canonical
from deployer.management_release_staging import stage_bundle
from deployer.management_schema_observer import observe_schema

MAX_SNAPSHOT = 64 * 1024 * 1024
LAUNCH = {"protocol": "lynewright.private-candidate.v1", "entrypoint": "api-uvicorn",
          "argv": ["python", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"],
          "database": "state.sqlite3", "artifact": "artifact.bin", "external_effects": "forbidden"}


def _private_directory(path: Path) -> None:
    info = path.lstat()
    if (not path.is_absolute() or path.resolve() != path or not stat.S_ISDIR(info.st_mode)
            or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise ValueError("Private candidate directory unavailable")


def _snapshot_bytes(path: Path) -> bytes:
    # A main-file digest must represent the whole database, not just its WAL base.
    sidecars = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(item.exists() or item.is_symlink() for item in sidecars):
        raise ValueError("Snapshot has unexpected SQLite sidecars")
    body = owned_file(path, private=True, limit=MAX_SNAPSHOT)
    if (len(body) < 100 or body[:16] != b"SQLite format 3\x00" or body[18:20] != b"\x01\x01"
            or any(item.exists() or item.is_symlink() for item in sidecars)):
        raise ValueError("Snapshot is not self-contained")
    return body


def prepare_candidate(config_path: Path, config: ManagementConfig, bundle_id: str, *, mutable_stores: tuple[str, ...]) -> dict:
    """Copy one declared SQLite store; no candidate execution or live cutover occurs.

    The caller is a trusted local operator, not an MCP client. The declaration is
    not proof that no other store exists; execution remains unavailable.
    """
    if mutable_stores != ("sqlite",) or config.database_path is None:
        raise ValueError("Unaccounted mutable stores")
    if load_config(config_path) != config:
        raise ValueError("Management configuration changed")
    if not re.fullmatch(r"[a-f0-9]{64}", bundle_id):
        raise ValueError("Invalid release identity")
    root = config_path.parent / "candidates"
    _private_directory(root)
    db_path = Path(config.database_path)
    observe_schema(db_path)  # Apply the existing source ownership and path checks.
    staged = stage_bundle(config_path, config, bundle_id)
    bundle_raw = owned_file(config_path.parent / "release-staging" / (bundle_id + ".json"), private=True, limit=2 * 1024 * 1024)
    if hashlib.sha256(bundle_raw).hexdigest() != bundle_id:
        raise ValueError("Staged bundle changed")
    bundle = json.loads(bundle_raw)
    artifact = base64.b64decode(bundle["artifact_base64"], validate=True)
    if "sha256:" + hashlib.sha256(artifact).hexdigest() != staged["artifact_digest"]:
        raise ValueError("Staged artifact changed")
    reservation_path = root / "reservations.sqlite3"
    fd = os.open(reservation_path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    owned_file(reservation_path, private=True, limit=1024 * 1024)
    candidate_id = secrets.token_hex(16)
    with sqlite3.connect(reservation_path, timeout=5, isolation_level=None) as journal:
        journal.execute("CREATE TABLE IF NOT EXISTS candidates (id TEXT PRIMARY KEY, bundle_id TEXT NOT NULL, status TEXT NOT NULL, evidence BLOB)")
        journal.execute("BEGIN IMMEDIATE")
        if journal.execute("SELECT count(*) FROM candidates").fetchone()[0] >= 32:
            raise ValueError("Candidate reservation limit reached")
        journal.execute("INSERT INTO candidates(id,bundle_id,status) VALUES(?,?,'reserved')", (candidate_id, bundle_id))
        journal.commit()
        candidate = root / candidate_id
        try:
            candidate.mkdir(mode=0o700)
            source = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=3)
            destination = sqlite3.connect(candidate / "state.sqlite3")
            try:
                deadline = time.monotonic() + 15
                page_size = source.execute("PRAGMA page_size").fetchone()[0]
                def progress(status, remaining, total):
                    if total * page_size > MAX_SNAPSHOT or time.monotonic() > deadline:
                        raise ValueError("Snapshot exceeds limit")
                source.backup(destination, pages=128, progress=progress, sleep=0.05)
                if destination.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise ValueError("Snapshot journal normalization failed")
            finally:
                destination.close()
                source.close()
            snapshot = candidate / "state.sqlite3"
            os.chmod(snapshot, 0o600)
            if snapshot.stat().st_size > MAX_SNAPSHOT:
                raise ValueError("Snapshot exceeds limit")
            snapshot_hash = hashlib.sha256(_snapshot_bytes(snapshot)).hexdigest()
            artifact_path = candidate / "artifact.bin"
            with artifact_path.open("xb") as output:
                output.write(artifact)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(artifact_path, 0o600)
            evidence = {"candidate_id": candidate_id, "installation_id": config.installation_id,
                        "bundle_id": bundle_id, "artifact_digest": staged["artifact_digest"],
                        "source_digest": bundle["provenance"]["source_digest"], "snapshot_sha256": snapshot_hash,
                        "source_database_path_sha256": hashlib.sha256(str(db_path).encode()).hexdigest(),
                        "snapshot_schema_sha256": observe_schema(snapshot)["schema_sha256"],
                        "launch_sha256": hashlib.sha256(canonical(LAUNCH)).hexdigest(), "status": "prepared_not_runnable"}
            for name, body in (("launch.json", canonical(LAUNCH)), ("evidence.json", canonical(evidence))):
                fd = os.open(candidate / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    output.write(body)
                    output.flush()
                    os.fsync(output.fileno())
            if os.name == "posix":
                directory = os.open(candidate, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            journal.execute("UPDATE candidates SET status='prepared',evidence=? WHERE id=? AND status='reserved'", (canonical(evidence), candidate_id))
            return evidence
        except BaseException:
            journal.execute("UPDATE candidates SET status='uncertain' WHERE id=? AND status='reserved'", (candidate_id,))
            raise


def verify_candidate(config_path: Path, candidate_id: str) -> dict:
    """Recheck the prepared layout; successful verification does not permit execution."""
    if not re.fullmatch(r"[a-f0-9]{32}", candidate_id):
        raise ValueError("Invalid candidate identity")
    config = load_config(config_path)
    root = config_path.parent / "candidates"
    _private_directory(root)
    journal_path = root / "reservations.sqlite3"
    owned_file(journal_path, private=True, limit=1024 * 1024)
    with sqlite3.connect(journal_path.as_uri() + "?mode=ro", uri=True) as journal:
        row = journal.execute("SELECT status,evidence FROM candidates WHERE id=?", (candidate_id,)).fetchone()
    if row is None or row[0] != "prepared" or row[1] is None:
        raise ValueError("Candidate unavailable")
    candidate = root / candidate_id
    _private_directory(candidate)
    evidence = json.loads(row[1])
    staged = stage_bundle(config_path, config, evidence.get("bundle_id", ""))
    if (evidence.get("candidate_id") != candidate_id or evidence.get("installation_id") != config.installation_id
            or config.database_path is None
            or evidence.get("source_database_path_sha256") != hashlib.sha256(str(Path(config.database_path)).encode()).hexdigest()
            or staged["artifact_digest"] != evidence.get("artifact_digest")
            or owned_file(candidate / "evidence.json", private=True, limit=16384) != row[1]
            or owned_file(candidate / "launch.json", private=True, limit=16384) != canonical(LAUNCH)
            or evidence.get("launch_sha256") != hashlib.sha256(canonical(LAUNCH)).hexdigest()
            or evidence.get("snapshot_sha256") != hashlib.sha256(_snapshot_bytes(candidate / "state.sqlite3")).hexdigest()
            or evidence.get("artifact_digest") != "sha256:" + hashlib.sha256(owned_file(candidate / "artifact.bin", private=True, limit=1024 * 1024)).hexdigest()):
        raise ValueError("Candidate evidence changed")
    return evidence
