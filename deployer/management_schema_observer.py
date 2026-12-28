"""Observe the configured SQLite schema without importing or writing the app."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3
import stat

from deployer.management_journal import canonical


def observe_schema(path: Path) -> dict:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Database path unavailable")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Database path unavailable")
    if os.name == "posix":
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("Database ownership unverified")
        for directory in path.parents:
            parent = directory.stat()
            if parent.st_uid not in {0, os.getuid()} or (parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX):
                raise ValueError("Database ownership unverified")
    uri = path.as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=3, isolation_level=None)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return schema_of(db)
    finally:
        db.close()


def schema_of(db: sqlite3.Connection) -> dict:
    """Schema digest of an already-open read connection, within its current snapshot."""
    count, size = db.execute("SELECT count(*), coalesce(sum(length(CAST(type AS BLOB)) + length(CAST(name AS BLOB)) + length(CAST(tbl_name AS BLOB)) + coalesce(length(CAST(sql AS BLOB)),0)),0) FROM sqlite_schema").fetchone()
    if count > 10000 or size > 2 * 1024 * 1024:
        raise ValueError("Schema exceeds observation limit")
    rows = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name,tbl_name").fetchmany(10001)
    if len(rows) > 10000 or any(any(value is not None and (not isinstance(value, str) or len(value) > 65536) for value in row) for row in rows):
        raise ValueError("Schema exceeds observation limit")
    snapshot = {"protocol": "lynewright.sqlite-schema.v1", "objects": rows,
                "application_id": db.execute("PRAGMA application_id").fetchone()[0],
                "user_version": db.execute("PRAGMA user_version").fetchone()[0]}
    raw = canonical(snapshot)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Schema exceeds observation limit")
    return {"protocol": snapshot["protocol"], "schema_sha256": hashlib.sha256(raw).hexdigest(),
            "object_count": len(rows), "application_id": snapshot["application_id"], "user_version": snapshot["user_version"]}
