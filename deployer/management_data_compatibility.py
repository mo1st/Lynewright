"""Enforceable same-schema data-compatibility and exclusive-writer handoff contract.

The only supported compatibility class is ``same-schema-no-migration``: the
target release declares no schema effect, admits the observed schema version and
the target store has exactly the source snapshot's schema. This does not prove
arbitrary application semantics; anything else is refused.

Rollback to the source is admitted only when neither store diverged: the source
content still equals its fenced snapshot and the stopped target content still
equals its cutover observation. Post-cutover target writes are never discarded
by restoring older source data; such rollback refuses with precise evidence.

Writer ownership is one row per installation, moved only by compare-and-swap on
an epoch inside the caller's ``BEGIN IMMEDIATE`` journal transaction.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sqlite3

from deployer.management_journal import canonical
from deployer.management_schema_observer import observe_schema, schema_of

PROTOCOL = "lynewright.sqlite-same-schema-handoff.v1"
COMPATIBILITY_CLASS = "same-schema-no-migration"
MAX_CONTENT_BYTES = 256 * 1024 * 1024
_HEX = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
_OP = re.compile(r"[a-f0-9]{32}")
_OBSERVATION = {"protocol", "schema_sha256", "object_count", "application_id", "user_version",
                "integrity", "content_sha256", "content_bytes"}
_CUTOVER = {"protocol", "class", "source_snapshot", "target", "release_schema", "source_snapshot_content_sha256",
            "target_content_sha256", "status", "schema_semantics_verified", "arbitrary_semantics_verified", "data_migrated"}


class CompatibilityRefused(ValueError):
    """Refusal with a stable reason code and non-secret evidence."""

    def __init__(self, reason: str, evidence: dict):
        super().__init__("Data compatibility refused: " + reason)
        self.reason, self.evidence = reason, evidence


def observe_store(path: Path) -> dict:
    """Schema, integrity and committed-content digest from one read snapshot.

    Committed database content is never changed. For a WAL store SQLite itself
    may create ``-wal``/``-shm`` side files when a reader opens it; a read-only
    store directory makes that open fail, which refuses rather than writes.
    The digest detects changed content; writes that restore identical bytes are
    indistinguishable from no writes and lose no data.
    """
    observe_schema(path)  # ownership and path checks
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3, isolation_level=None)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        pages, size = (db.execute(f"PRAGMA {name}").fetchone()[0] for name in ("page_count", "page_size"))
        if pages * size > MAX_CONTENT_BYTES:
            raise ValueError("Store exceeds observation limit")
        content = db.serialize()
    finally:
        db.close()
    copy = sqlite3.connect(":memory:", isolation_level=None)
    try:
        image = bytearray(content)
        if image[18:20] == b"\x02\x02":  # WAL format flag; the image already contains committed WAL pages
            image[18:20] = b"\x01\x01"
        copy.deserialize(bytes(image))
        copy.execute("PRAGMA query_only=ON")
        copy.execute("BEGIN")
        schema = schema_of(copy)
        integrity = copy.execute("PRAGMA integrity_check(1)").fetchone()[0]
    finally:
        copy.close()
    return {**schema, "integrity": "ok" if integrity == "ok" else "failed",
            "content_sha256": hashlib.sha256(content).hexdigest(), "content_bytes": len(content)}


def validate_observation(observation: dict) -> dict:
    if (not isinstance(observation, dict) or set(observation) != _OBSERVATION
            or observation["protocol"] != "lynewright.sqlite-schema.v1"
            or any(not isinstance(observation[k], str) or not _HEX.fullmatch(observation[k]) for k in ("schema_sha256", "content_sha256"))
            or any(type(observation[k]) is not int or observation[k] < 0 for k in ("object_count", "application_id", "user_version", "content_bytes"))
            or observation["integrity"] not in {"ok", "failed"}):
        raise ValueError("Invalid store observation")
    return observation


def _schema(observation):
    return {k: observation[k] for k in ("schema_sha256", "object_count", "application_id", "user_version")}


def cutover_compatibility(source_snapshot: dict, target: dict, release: dict) -> dict:
    """Admit only a no-migration target whose live schema equals the source snapshot.

    Target content may legitimately differ from the snapshot after its verified
    startup; snapshot provenance is bound by the signed materialization manifest.
    """
    source_snapshot, target = validate_observation(source_snapshot), validate_observation(target)
    if (not isinstance(release, dict) or release.get("schema_effect") != "none"
            or any(type(release.get(k)) is not int for k in ("schema_min", "schema_max"))):
        raise ValueError("Invalid release compatibility contract")
    evidence = {"protocol": PROTOCOL, "class": COMPATIBILITY_CLASS, "source_snapshot": _schema(source_snapshot),
                "target": _schema(target), "release_schema": [release["schema_min"], release["schema_max"]],
                "source_snapshot_content_sha256": source_snapshot["content_sha256"],
                "target_content_sha256": target["content_sha256"]}
    if source_snapshot["integrity"] != "ok" or target["integrity"] != "ok":
        raise CompatibilityRefused("store_integrity_failed", evidence)
    if _schema(source_snapshot) != _schema(target):
        raise CompatibilityRefused("schema_mismatch", evidence)
    if not release["schema_min"] <= target["user_version"] <= release["schema_max"]:
        raise CompatibilityRefused("schema_version_outside_release", evidence)
    return {**evidence, "status": "compatible", "schema_semantics_verified": COMPATIBILITY_CLASS,
            "arbitrary_semantics_verified": False, "data_migrated": False}


def _validate_cutover(cutover, expected_sha256):
    schema = {"schema_sha256", "object_count", "application_id", "user_version"}
    if (not isinstance(cutover, dict) or set(cutover) != _CUTOVER or cutover["protocol"] != PROTOCOL
            or cutover["status"] != "compatible" or cutover["class"] != COMPATIBILITY_CLASS
            or not isinstance(expected_sha256, str) or evidence_sha256(cutover) != expected_sha256
            or any(not isinstance(cutover[k], dict) or set(cutover[k]) != schema for k in ("source_snapshot", "target"))
            or any(not isinstance(cutover[k], str) or not _HEX.fullmatch(cutover[k])
                   for k in ("source_snapshot_content_sha256", "target_content_sha256"))):
        raise ValueError("Cutover compatibility evidence unavailable")
    return cutover


def rollback_compatibility(cutover: dict, source_now: dict, target_now: dict, *, target_stopped: bool,
                           cutover_sha256: str) -> dict:
    """Admit return to the source only when no store changed after the handoff point.

    ``cutover`` must match ``cutover_sha256`` retained by the signed cutover
    outcome; ``target_stopped`` must come from verified stop evidence.
    """
    cutover = _validate_cutover(cutover, cutover_sha256)
    source_now, target_now = validate_observation(source_now), validate_observation(target_now)
    evidence = {"protocol": PROTOCOL, "cutover_target_content_sha256": cutover["target_content_sha256"],
                "target_content_sha256": target_now["content_sha256"],
                "source_snapshot_content_sha256": cutover["source_snapshot_content_sha256"],
                "source_content_sha256": source_now["content_sha256"],
                "source": _schema(source_now), "target": _schema(target_now)}
    if target_stopped is not True:
        raise CompatibilityRefused("target_writer_not_stopped", evidence)
    if source_now["integrity"] != "ok" or target_now["integrity"] != "ok":
        raise CompatibilityRefused("store_integrity_failed", evidence)
    if _schema(source_now) != cutover["source_snapshot"] or _schema(target_now) != cutover["target"]:
        raise CompatibilityRefused("schema_changed_after_cutover", evidence)
    if source_now["content_sha256"] != cutover["source_snapshot_content_sha256"]:
        raise CompatibilityRefused("source_data_changed_while_fenced", evidence)
    if target_now["content_sha256"] != cutover["target_content_sha256"]:
        raise CompatibilityRefused("target_data_diverged", evidence)
    return {**evidence, "status": "compatible", "post_cutover_writes_discarded": False, "data_restored": False}


def evidence_sha256(evidence: dict) -> str:
    return hashlib.sha256(canonical(evidence)).hexdigest()


def ensure_writer_table(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS traffic_writers (installation TEXT PRIMARY KEY, generation TEXT NOT NULL,"
               " operation_id TEXT NOT NULL, epoch INTEGER NOT NULL CHECK(epoch >= 1)) STRICT")


def current_writer(db: sqlite3.Connection, installation: str) -> dict | None:
    row = db.execute("SELECT generation,operation_id,epoch FROM traffic_writers WHERE installation=?", (installation,)).fetchone()
    return None if row is None else {"installation": installation, "generation": row[0], "operation_id": row[1], "epoch": row[2]}


def _writer_arguments(db, installation, generations, operation_id):
    if (not db.in_transaction or any(not isinstance(v, str) or not _ID.fullmatch(v) for v in (installation, *generations))
            or not isinstance(operation_id, str) or not _OP.fullmatch(operation_id)):
        raise ValueError("Invalid writer handoff")


def seed_writer(db: sqlite3.Connection, installation: str, generation: str, operation_id: str) -> dict:
    """Record the original writer once; caller must hold ``BEGIN IMMEDIATE``."""
    _writer_arguments(db, installation, (generation,), operation_id)
    if current_writer(db, installation) is not None:
        raise ValueError("Writer ownership changed")
    db.execute("INSERT INTO traffic_writers VALUES (?,?,?,1)", (installation, generation, operation_id))
    return current_writer(db, installation)


def transfer_writer(db: sqlite3.Connection, installation: str, *, source: str, target: str,
                    operation_id: str, expected_epoch: int) -> dict:
    """Move exclusive writer ownership; caller must hold ``BEGIN IMMEDIATE``."""
    _writer_arguments(db, installation, (source, target), operation_id)
    if source == target or type(expected_epoch) is not int or expected_epoch < 1:
        raise ValueError("Invalid writer handoff")
    changed = db.execute("UPDATE traffic_writers SET generation=?, operation_id=?, epoch=epoch+1"
                         " WHERE installation=? AND generation=? AND epoch=?",
                         (target, operation_id, installation, source, expected_epoch)).rowcount
    if changed != 1:
        raise ValueError("Writer ownership changed")
    return current_writer(db, installation)
