"""Plan-then-apply purge of stored files that belong to soft-deleted media.

``MediaService.delete`` only marks the row deleted. This module reclaims the
bytes in two explicit steps: ``plan`` is a pure read that returns the exact set
of files that would be removed plus a ``plan_id`` digest over that set, and
``purge`` recomputes the plan, refuses when the digest differs, re-checks every
safety rule immediately before each unlink, and records the purge on the row.

Only files in the managed media directory are ever touched: the stored name
must be a plain file name, the entry must be a regular file and not a symbolic
link, and files still used by live media (any tenant) or referenced by a
workspace, integration artifact, or asset-library item are skipped. Nothing
here returns or logs an absolute filesystem path.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from pathlib import Path
from typing import Any

from app.services.application_logging import log_event
from app.services.platform_services import PlatformConflictError, PlatformStore, PlatformValidationError

MAX_LIMIT = 10_000
MAX_OLDER_THAN_SECONDS = 10 * 365 * 24 * 3600
MAX_SKIPPED_REPORTED = 200

REASON_OUTSIDE = "path is outside the managed media directory"
REASON_SYMLINK = "path is a symbolic link"
REASON_NOT_FILE = "path is not a regular file"
REASON_LIVE = "file is used by live media"
REASON_REFERENCED = "referenced by a workspace or integration artifact"
REASON_ASSET_LIBRARY = "asset_library_reference"
REASON_INELIGIBLE = "no longer eligible"
REASON_CHANGED = "file changed since the plan"

# (table, columns that reference media by id or by stored file name)
_REFERENCES = (
    ("project_workspace_files", "media_id", None),
    ("project_workspace_change_files", "media_id", None),
    ("integration_artifact_bindings", "media_id", None),
    ("integration_source_artifacts", "media_id", "stored_as"),
)
_ASSET_LIBRARY_TABLES = ("asset_items", "asset_versions", "asset_usage")


def _table(db: Any, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _int_in_range(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise PlatformValidationError(f"{name} must be an integer from {low} to {high}.")
    return value


def _metadata(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _referenced(db: Any, media_id: str, stored_as: str) -> bool:
    for table, media_column, file_column in _REFERENCES:
        if not _table(db, table):
            continue
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        if media_column not in columns:
            continue
        clause, params = f"{media_column}=?", [media_id]
        if file_column and file_column in columns:
            clause, params = f"{clause} OR {file_column}=?", [media_id, stored_as]
        if db.execute(f"SELECT 1 FROM {table} WHERE {clause} LIMIT 1", params).fetchone() is not None:
            return True
    return False


def _used_by_live_media(db: Any, media_id: str, stored_as: str) -> bool:
    rows = db.execute(
        "SELECT metadata_json FROM platform_media WHERE deleted_at IS NULL AND id<>? AND metadata_json LIKE ? ESCAPE '\\'",
        (media_id, "%" + _like_escape(stored_as) + "%"),
    )
    return any(_metadata(row[0]).get("stored_as") == stored_as for row in rows)


_ASSET_LIBRARY_REFERENCE_SQL = """SELECT 1 FROM (
    SELECT i.media_id FROM asset_items i WHERE i.tenant_id=? AND i.project_id=? AND
      (i.status='active' OR EXISTS(SELECT 1 FROM asset_usage u WHERE u.tenant_id=i.tenant_id
        AND u.project_id=i.project_id AND u.asset_id=i.asset_id))
    UNION SELECT v.media_id FROM asset_versions v JOIN asset_items i ON i.asset_id=v.asset_id
    WHERE i.tenant_id=? AND i.project_id=? AND v.tenant_id=i.tenant_id AND v.project_id=i.project_id AND
      (i.status='active' OR EXISTS(SELECT 1 FROM asset_usage u WHERE u.tenant_id=i.tenant_id
        AND u.project_id=i.project_id AND u.asset_id=i.asset_id))
) WHERE media_id=? LIMIT 1"""


def _asset_library_referenced(db: Any, media_id: str, stored_as: str) -> bool:
    """True when the asset library references ``media_id`` or any media row sharing its stored file.

    Uses the same tenant/project scoping as ``AssetLibrary.referenced_media_ids``,
    applied to each media row's own tenant and project. Content-addressed files
    are shared, so a library reference on a soft-deleted sibling row keeps the
    file too. No library tables: no protection (library not enabled). Partial
    tables or any read error: keep the file (fail closed).
    """
    try:
        tables = {str(row[0]) for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?)", _ASSET_LIBRARY_TABLES,
        ).fetchall()}
    except Exception:
        return True
    if not tables:
        return False
    if tables != set(_ASSET_LIBRARY_TABLES):
        return True
    try:
        rows = db.execute(
            "SELECT id,tenant_id,project_id,metadata_json FROM platform_media WHERE id=? OR metadata_json LIKE ? ESCAPE '\\'",
            (media_id, "%" + _like_escape(stored_as) + "%"),
        ).fetchall()
        for row in rows:
            if str(row[0]) != media_id and _metadata(row[3]).get("stored_as") != stored_as:
                continue
            tenant_id, project_id = row[1], row[2]
            if not project_id:
                continue
            if db.execute(
                _ASSET_LIBRARY_REFERENCE_SQL, (tenant_id, project_id, tenant_id, project_id, str(row[0])),
            ).fetchone() is not None:
                return True
    except Exception:
        return True
    return False


def stored_file_still_needed(db: Any, media_id: str, stored_as: str) -> bool:
    """True when anything other than ``media_id`` still needs the stored file.

    Content-addressed files are shared: another live media row (any tenant or
    project) may point at the same file, and workspace, integration, or asset
    library records may reference it by media id (for the asset library, the
    reference may be on any media row that shares the stored file).
    """
    return (_used_by_live_media(db, media_id, stored_as) or _referenced(db, media_id, stored_as)
            or _asset_library_referenced(db, media_id, stored_as))


def _plain_file_name(value: Any) -> bool:
    return (isinstance(value, str) and bool(value) and value not in {".", ".."}
            and "/" not in value and "\\" not in value and "\0" not in value and ".." not in value
            and Path(value).name == value)


def _record_purge(db: Any, tenant_id: str, row: Any, freed: int) -> None:
    metadata = _metadata(row["metadata_json"])
    metadata["purged_at"] = db.execute("SELECT strftime('%Y-%m-%dT%H:%M:%SZ','now')").fetchone()[0]
    metadata["purged_bytes"] = int(freed)
    db.execute("UPDATE platform_media SET metadata_json=? WHERE tenant_id=? AND id=?",
               (json.dumps(metadata), tenant_id, row["id"]))


def remove_file_if_unused(store: PlatformStore, tenant_id: str, media_id: str) -> str:
    """Remove the stored file of a soft-deleted managed media row when nothing else needs it.

    Returns "removed", "shared" (kept: still needed elsewhere), "absent" (nothing
    on disk) or "skipped" (not eligible or not a safe regular file). Never follows
    symbolic links and never leaves the managed media directory.
    """
    from app.services.integration_media_transfer import managed_media_root

    root = managed_media_root()
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT * FROM platform_media WHERE tenant_id=? AND id=?", (tenant_id, media_id)).fetchone()
            if row is None or row["deleted_at"] is None:
                db.rollback()
                return "skipped"
            metadata = _metadata(row["metadata_json"])
            stored_as = metadata.get("stored_as")
            if (metadata.get("storage_kind") != "managed_file" or metadata.get("purged_at")
                    or not _plain_file_name(stored_as)):
                db.rollback()
                return "skipped"
            if stored_file_still_needed(db, media_id, stored_as):
                db.rollback()
                return "shared"
            path = root / stored_as
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                db.rollback()
                return "absent"
            except OSError:
                db.rollback()
                return "skipped"
            if not stat.S_ISREG(info.st_mode):
                db.rollback()
                return "skipped"
            _record_purge(db, tenant_id, row, int(info.st_size))
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                db.rollback()
                return "skipped"
            db.commit()
            return "removed"
        except BaseException:
            db.rollback()
            raise


class MediaPurge:
    def __init__(self, store: PlatformStore, *, tenant_id: str) -> None:
        from app.services.integration_media_transfer import managed_media_root

        self.store = store
        self.tenant_id = tenant_id
        self.root: Path = managed_media_root()

    # ------------------------------------------------------------ evaluation
    @staticmethod
    def _referenced(db: Any, media_id: str, stored_as: str) -> bool:
        return _referenced(db, media_id, stored_as)

    @staticmethod
    def _used_by_live_media(db: Any, media_id: str, stored_as: str) -> bool:
        return _used_by_live_media(db, media_id, stored_as)

    def _evaluate(self, db: Any, row: Any) -> tuple[str, Any]:
        """Return (state, detail). States: ignore, absent, skip (detail=reason), candidate (detail=size)."""
        metadata = _metadata(row["metadata_json"])
        stored_as = metadata.get("stored_as")
        if (row["deleted_at"] is None or metadata.get("storage_kind") != "managed_file"
                or not isinstance(stored_as, str) or not stored_as or metadata.get("purged_at")):
            return "ignore", None
        if (stored_as in {".", ".."} or "/" in stored_as or "\\" in stored_as or "\0" in stored_as
                or Path(stored_as).name != stored_as):
            return "skip", REASON_OUTSIDE
        path = self.root / stored_as
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return "absent", None
        except OSError:
            return "skip", REASON_NOT_FILE
        if stat.S_ISLNK(info.st_mode):
            return "skip", REASON_SYMLINK
        if not stat.S_ISREG(info.st_mode):
            return "skip", REASON_NOT_FILE
        if self._referenced(db, str(row["id"]), stored_as):
            return "skip", REASON_REFERENCED
        if self._used_by_live_media(db, str(row["id"]), stored_as):
            return "skip", REASON_LIVE
        if _asset_library_referenced(db, str(row["id"]), stored_as):
            return "skip", REASON_ASSET_LIBRARY
        return "candidate", int(info.st_size)

    # ------------------------------------------------------------------ plan
    def plan(self, *, older_than_seconds: int = 0, limit: int = 500) -> dict[str, Any]:
        return self._recompute(older_than_seconds, limit)[0]

    def _recompute(self, older_than_seconds: int, limit: int) -> tuple[dict[str, Any], dict[str, str]]:
        older_than_seconds = _int_in_range(older_than_seconds, "older_than_seconds", 0, MAX_OLDER_THAN_SECONDS)
        limit = _int_in_range(limit, "limit", 1, MAX_LIMIT)
        items: list[dict[str, Any]] = []
        files: dict[str, str] = {}
        skipped: list[dict[str, str]] = []
        digest_rows: list[list[Any]] = []
        total_bytes, seen_paths = 0, set()
        with self.store.connection() as db:
            cursor = db.execute(
                "SELECT * FROM platform_media WHERE tenant_id=? AND deleted_at IS NOT NULL "
                "AND deleted_at<=datetime('now',?) ORDER BY deleted_at,id",
                (self.tenant_id, f"-{older_than_seconds} seconds"),
            )
            for row in cursor:
                if len(items) >= limit:
                    break
                state, detail = self._evaluate(db, row)
                if state == "skip":
                    if len(skipped) < MAX_SKIPPED_REPORTED:
                        skipped.append({"media_id": str(row["id"]), "reason": detail})
                    continue
                if state != "candidate":
                    continue
                stored_as = str(_metadata(row["metadata_json"])["stored_as"])
                items.append({
                    "media_id": str(row["id"]), "name": str(row["name"]), "project_id": str(row["project_id"] or ""),
                    "bytes": detail, "deleted_at": str(row["deleted_at"]),
                })
                files[str(row["id"])] = stored_as
                digest_rows.append([str(row["id"]), stored_as, detail])
                if stored_as not in seen_paths:
                    seen_paths.add(stored_as)
                    total_bytes += detail
        plan_id = hashlib.sha256(
            json.dumps(sorted(digest_rows), separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()
        return {
            "plan_id": plan_id, "items": items, "count": len(items), "bytes": total_bytes, "skipped": skipped,
        }, files

    # ----------------------------------------------------------------- purge
    def purge(self, *, plan_id: str, older_than_seconds: int = 0, limit: int = 500) -> dict[str, Any]:
        if not isinstance(plan_id, str) or not plan_id:
            raise PlatformValidationError("plan_id is required.")
        plan, files = self._recompute(older_than_seconds, limit)
        if not hmac.compare_digest(plan["plan_id"], plan_id):
            raise PlatformConflictError("The purge plan changed. Request a new plan and approve it before purging.")
        purged, missing, total_bytes = 0, 0, 0
        failed: list[dict[str, str]] = []
        unlinked: set[str] = set()
        for item in plan["items"]:
            media_id, stored_as = item["media_id"], files[item["media_id"]]
            try:
                outcome, freed = self._purge_one(media_id, stored_as, item["bytes"], unlinked)
            except OSError:
                failed.append({"media_id": media_id, "reason": "file could not be removed"})
                continue
            if outcome == "purged":
                purged, total_bytes = purged + 1, total_bytes + freed
            elif outcome == "missing":
                missing += 1
            else:
                failed.append({"media_id": media_id, "reason": outcome})
        log_event(
            level="info", category="media", source="media.purge",
            message="Purged stored files of deleted media.",
            details={"plan_id": plan["plan_id"], "purged": purged, "missing": missing,
                     "failed": len(failed), "bytes": total_bytes},
            tenant_id=self.tenant_id,
        )
        return {"plan_id": plan["plan_id"], "purged": purged, "bytes": total_bytes, "missing": missing, "failed": failed}

    def _purge_one(self, media_id: str, stored_as: str, planned_bytes: int, unlinked: set[str]) -> tuple[str, int]:
        """Re-check one item under a write lock, unlink it, and record the purge."""
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT * FROM platform_media WHERE tenant_id=? AND id=?", (self.tenant_id, media_id)).fetchone()
                state, detail = ("ignore", None) if row is None else self._evaluate(db, row)
                freed = 0
                if state == "candidate":
                    if detail != planned_bytes:
                        db.rollback()
                        return REASON_CHANGED, 0
                    self._record(db, row, detail)
                    os.unlink(self.root / stored_as)
                    unlinked.add(stored_as)
                    freed, outcome = detail, "purged"
                elif state == "absent" and stored_as in unlinked:
                    self._record(db, row, 0)
                    outcome = "purged"
                elif state == "absent":
                    self._record(db, row, 0)
                    outcome = "missing"
                else:
                    # The asset library may have ingested the media after the plan
                    # was computed; that reference is re-checked here, under the
                    # write lock, immediately before the unlink.
                    db.rollback()
                    return (REASON_ASSET_LIBRARY if detail == REASON_ASSET_LIBRARY else REASON_INELIGIBLE), 0
                db.commit()
                return outcome, freed
            except BaseException:
                db.rollback()
                raise

    def _record(self, db: Any, row: Any, freed: int) -> None:
        _record_purge(db, self.tenant_id, row, freed)


__all__ = ["MediaPurge", "remove_file_if_unused", "stored_file_still_needed"]
