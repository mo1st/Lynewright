"""Plan-then-apply removal of a whole project workspace and its retained history.

Removing a workspace deletes only workspace rows (revisions, files, stored blobs,
pending changes, idempotency keys). It never deletes media rows or managed files:
once nothing references a media item any more, the ordinary media delete and the
media purge can reclaim it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from typing import Any

from app.services.application_logging import log_event
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError,
)
from app.services.project_workspaces import ProjectWorkspaces

_PLAN_ID = re.compile(r"^[a-f0-9]{64}$")
_WORKSPACE_ID = re.compile(r"^pws_[a-f0-9]{32}$")
_BUSY = "The workspace database is busy (a change may be applying). Try again shortly."


def _workspace_row(db: Any, tenant_id: str, workspace_id: str, project_id: str | None) -> Any:
    if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
        raise PlatformNotFoundError("Workspace not found.")
    row = db.execute("SELECT * FROM project_workspaces WHERE id=? AND tenant_id=?", (workspace_id, tenant_id)).fetchone()
    if row is None or (project_id is not None and row["project_id"] != project_id):
        raise PlatformNotFoundError("Workspace not found.")
    return row


def _exclusive_blobs(db: Any, workspace: Any) -> list[Any]:
    """Stored blobs of this workspace that no other workspace of the project still holds."""
    return db.execute(
        "SELECT b.sha256 AS sha256,b.size AS size FROM project_workspace_blobs b "
        "WHERE b.tenant_id=? AND b.project_id=? AND b.sha256 IN "
        "(SELECT sha256 FROM project_workspace_files WHERE blob=1 AND workspace_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM project_workspace_files f JOIN project_workspaces w ON w.id=f.workspace_id "
        "WHERE f.blob=1 AND f.workspace_id<>? AND f.sha256=b.sha256 AND w.tenant_id=b.tenant_id AND w.project_id=b.project_id) "
        "ORDER BY b.sha256",
        (workspace["tenant_id"], workspace["project_id"], workspace["id"], workspace["id"])).fetchall()


def _compute(db: Any, tenant_id: str, workspace_id: str, project_id: str | None) -> dict[str, Any]:
    workspace = _workspace_row(db, tenant_id, workspace_id, project_id)
    wid = workspace["id"]
    revisions = db.execute("SELECT COUNT(*),COALESCE(MAX(revision),0) FROM project_workspace_revisions WHERE workspace_id=?", (wid,)).fetchone()
    files = db.execute("SELECT COUNT(*) FROM project_workspace_files WHERE workspace_id=?", (wid,)).fetchone()[0]
    pending = db.execute("SELECT COUNT(*) FROM project_workspace_changes WHERE workspace_id=?", (wid,)).fetchone()[0]
    by_media: dict[str, set[int]] = {}
    sizes: dict[str, int] = {}
    for row in db.execute("SELECT media_id,revision,COALESCE(size,0) AS size FROM project_workspace_files WHERE workspace_id=? AND media_id IS NOT NULL", (wid,)):
        by_media.setdefault(row["media_id"], set()).add(int(row["revision"]))
        sizes[row["media_id"]] = max(sizes.get(row["media_id"], 0), int(row["size"]))
    # Pending change sets also pin media (the purge treats them as references), so they are listed too.
    for row in db.execute(
            "SELECT DISTINCT f.media_id AS media_id FROM project_workspace_change_files f JOIN project_workspace_changes c ON c.id=f.change_id "
            "WHERE c.workspace_id=? AND f.media_id IS NOT NULL", (wid,)):
        by_media.setdefault(row["media_id"], set())
    inline = db.execute("SELECT COALESCE(SUM(length(body)),0) FROM project_workspace_files WHERE workspace_id=? AND blob=0 AND media_id IS NULL", (wid,)).fetchone()[0]
    blob_bytes = sum(int(r["size"]) for r in _exclusive_blobs(db, workspace))
    references = [{"media_id": media_id, "revisions": sorted(by_media[media_id])} for media_id in sorted(by_media)]
    counts = {"revisions": int(revisions[0]), "files": int(files), "pending_changes": int(pending)}
    digest = hashlib.sha256(json.dumps(
        {"workspace_id": wid, "latest_revision": int(revisions[1]), "counts": counts, "media_ids": sorted(by_media)},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
    return {"plan_id": digest, "workspace_id": wid, "project_id": workspace["project_id"], "name": workspace["name"],
            **counts, "media_references": references, "bytes": sum(sizes.values()) + int(inline) + blob_bytes}


class WorkspaceRemoval:
    def __init__(self, store: PlatformStore, *, tenant_id: str) -> None:
        if not tenant_id:
            raise PlatformValidationError("Tenant is required.")
        self.store, self.tenant_id = store, tenant_id

    def plan_removal(self, workspace_id: str, project_id: str | None = None) -> dict[str, Any]:
        with self.store.connection() as db:
            ProjectWorkspaces.schema(db)
            return _compute(db, self.tenant_id, workspace_id, project_id)

    def remove(self, workspace_id: str, plan_id: str, project_id: str | None = None) -> dict[str, Any]:
        if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
            raise PlatformValidationError("plan_id must be a 64 character hex digest.")
        try:
            removed, plan = self._remove(workspace_id, plan_id, project_id)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise PlatformConflictError(_BUSY) from exc
            raise
        details = {"workspace_id": plan["workspace_id"], "project_id": plan["project_id"], "plan_id": plan["plan_id"],
                   "removed": removed, "media_references": len(plan["media_references"]), "bytes": plan["bytes"]}
        log_event(
            level="info", category="workspace", source="workspace.remove",
            message="Removed a project workspace and its retained history.",
            details=details, tenant_id=self.tenant_id, project_id=plan["project_id"],
        )
        return details

    def _remove(self, workspace_id: str, plan_id: str, project_id: str | None) -> tuple[dict[str, int], dict[str, Any]]:
        with self.store.connection() as db:
            ProjectWorkspaces.schema(db)
            # The write lock serializes with an apply (which runs in one such transaction), so a
            # change is either fully committed before the plan is recomputed or waits for the removal.
            db.execute("BEGIN IMMEDIATE")
            try:
                plan = _compute(db, self.tenant_id, workspace_id, project_id)
                if not hmac.compare_digest(plan["plan_id"], plan_id):
                    raise PlatformConflictError("The removal plan changed. Request a new plan and approve it before removing.")
                workspace = _workspace_row(db, self.tenant_id, workspace_id, project_id)
                wid = workspace["id"]
                blobs = [r["sha256"] for r in _exclusive_blobs(db, workspace)]
                pending = "(SELECT id FROM project_workspace_changes WHERE workspace_id=?)"
                removed: dict[str, int] = {}
                for key, sql in (
                    ("change_file_refs", f"DELETE FROM project_workspace_change_file_refs WHERE change_id IN {pending}"),
                    ("change_files", f"DELETE FROM project_workspace_change_files WHERE change_id IN {pending}"),
                    ("changes", "DELETE FROM project_workspace_changes WHERE workspace_id=?"),
                    ("apply_keys", "DELETE FROM project_workspace_apply_keys WHERE workspace_id=?"),
                    ("revision_hashes", "DELETE FROM project_workspace_revision_hashes WHERE workspace_id=?"),
                    ("files", "DELETE FROM project_workspace_files WHERE workspace_id=?"),
                    ("revisions", "DELETE FROM project_workspace_revisions WHERE workspace_id=?"),
                ):
                    removed[key] = db.execute(sql, (wid,)).rowcount
                removed["blobs"] = sum(
                    db.execute("DELETE FROM project_workspace_blobs WHERE tenant_id=? AND project_id=? AND sha256=?",
                               (workspace["tenant_id"], workspace["project_id"], sha)).rowcount for sha in blobs)
                removed["workspaces"] = db.execute("DELETE FROM project_workspaces WHERE id=? AND tenant_id=?", (wid, self.tenant_id)).rowcount
                if removed["workspaces"] != 1:
                    raise PlatformConflictError("The workspace changed during removal.")
                db.commit()
                return removed, plan
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise


def plan_removal(tenant_id: str, workspace_id: str, *, store: PlatformStore | None = None, project_id: str | None = None) -> dict[str, Any]:
    return WorkspaceRemoval(store or PlatformStore(), tenant_id=tenant_id).plan_removal(workspace_id, project_id)


def remove(tenant_id: str, workspace_id: str, plan_id: str, *, store: PlatformStore | None = None, project_id: str | None = None) -> dict[str, Any]:
    return WorkspaceRemoval(store or PlatformStore(), tenant_id=tenant_id).remove(workspace_id, plan_id, project_id)


__all__ = ["WorkspaceRemoval", "plan_removal", "remove"]
