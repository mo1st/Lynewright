"""Opaque, revocable links for tenant-scoped managed media."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import secrets
import sqlite3
import time
from typing import Any, Callable

from app.services.capability_context import CapabilityInvocationContext
from app.services.integration_media_transfer import IntegrationMediaTransferService, managed_media_root
from app.services.operation_trace import OperationTraceService
from app.services.platform_services import MediaService, PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError
from app.services.tenant_schema import DEFAULT_TENANT_ID


DEFAULT_TTL_SECONDS = 900
MAX_TTL_SECONDS = 86_400
# A social publisher (Buffer) fetches the video when the post goes out, which
# can be hours after the request. Only this purpose may outlive one day.
PUBLICATION_PURPOSE_PREFIX = "publication"
PUBLICATION_MAX_TTL_SECONDS = 259_200


def _open_verified_managed(path, metadata: dict[str, Any], *, hash_content: bool = True):
    """Return a pinned file handle after checking managed upload integrity.

    ``hash_content=False`` still pins the handle and checks type, link count and size against the stored
    metadata, but trusts the stored digest instead of re-reading the bytes (cheap status checks)."""
    if metadata.get("transfer") not in ("mcp_upload", "workspace_export"):
        return path.open("rb")
    from app.services.managed_uploads import HTTPS_MAX_UPLOAD_BYTES, MAX_EXPORT_BYTES, open_managed_file
    digest, size = metadata.get("sha256"), metadata.get("bytes")
    max_size = max(HTTPS_MAX_UPLOAD_BYTES, MAX_EXPORT_BYTES) if metadata.get("transfer") == "mcp_upload" else MAX_EXPORT_BYTES
    if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or type(size) is not int or not 0 <= size <= max_size
            or path.parent != managed_media_root() or not re.fullmatch(r"upl_[a-f0-9]{32}\.stored", path.name)):
        raise OSError("Managed media metadata is invalid.")
    try:
        fd = open_managed_file(path.parent, path.name)
    except (OSError, PlatformConflictError):
        raise OSError("Managed media is unavailable.") from None
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    try:
        info = os.fstat(stream.fileno())
        attributes = getattr(info, "st_file_attributes", None)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size
                or (os.name == "nt" and attributes is None) or (attributes or 0) & 0x400):
            raise OSError("Managed media file is invalid.")
        if not hash_content:
            return stream
        computed, measured = hashlib.sha256(), 0
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            measured += len(chunk)
            if measured > size:
                raise OSError("Managed media size changed.")
            computed.update(chunk)
        if measured != size or not secrets.compare_digest(computed.hexdigest(), digest):
            raise OSError("Managed media integrity check failed.")
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def _managed_file_verified(path, metadata: dict[str, Any], *, hash_content: bool = True) -> bool:
    if metadata.get("transfer") not in ("mcp_upload", "workspace_export"):
        return True
    try:
        with _open_verified_managed(path, metadata, hash_content=hash_content):
            return True
    except (OSError, PlatformConflictError):
        return False


class MediaLinksService:
    """Issue bearer links while keeping the bearer value out of durable storage."""

    def __init__(
        self,
        store: PlatformStore | None = None,
        *,
        tenant_id: str = DEFAULT_TENANT_ID,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.store = store or PlatformStore()
        self.tenant_id = str(tenant_id or DEFAULT_TENANT_ID)
        self.now = now

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS platform_media_links (
                id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                tenant_id TEXT NOT NULL,
                project_id TEXT,
                media_id TEXT NOT NULL,
                purpose TEXT NOT NULL,
                expires_at REAL NOT NULL,
                revoked_at REAL,
                created_by TEXT NOT NULL DEFAULT '',
                access_count INTEGER NOT NULL DEFAULT 0,
                run_id TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_platform_media_links_expiry
                ON platform_media_links(expires_at,revoked_at);
            CREATE INDEX IF NOT EXISTS idx_platform_media_links_scope
                ON platform_media_links(tenant_id,project_id,media_id,run_id);
            CREATE TABLE IF NOT EXISTS platform_media_delivery_retention_cursor (
                id INTEGER PRIMARY KEY CHECK(id=1), last_id INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO platform_media_delivery_retention_cursor(id,last_id) VALUES(1,0);
            CREATE TABLE IF NOT EXISTS platform_media_delivery_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                link_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                media_id TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_media_delivery_retention ON platform_media_delivery_events(created_at,id);
            CREATE INDEX IF NOT EXISTS idx_media_delivery_scope ON platform_media_delivery_events(tenant_id,project_id,media_id,id DESC);
            """
        )

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    @staticmethod
    def public_url(token: str, *, tenant_id: str, internal: bool = False) -> str:
        import os
        from urllib.parse import quote

        base = os.getenv("LYNEWRIGHT_INTERNAL_MEDIA_URL", "").strip() if internal else ""
        base = base or os.getenv("LYNEWRIGHT_PUBLIC_URL", "http://127.0.0.1:8000").strip()
        if not base:
            raise PlatformValidationError("LYNEWRIGHT_PUBLIC_URL must be set to serve media links.")
        tenant = str(tenant_id or "").strip()
        if not tenant:
            raise PlatformValidationError("A tenant-scoped media URL requires a tenant id.")
        return f"{base.rstrip('/')}/api/media/l/{quote(token, safe='')}?tenant_id={quote(tenant, safe='')}"

    @staticmethod
    def public_upload_url(token: str) -> str:
        import os
        from urllib.parse import quote

        base = os.getenv("LYNEWRIGHT_PUBLIC_URL", "http://127.0.0.1:8000").strip()
        if not base:
            raise PlatformValidationError("LYNEWRIGHT_PUBLIC_URL must be set to serve upload links.")
        return f"{base.rstrip('/')}/api/media/u/{quote(token, safe='')}"

    def issue(
        self,
        media_id: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        purpose: str = "integration",
        actor: Any = None,
        *,
        project_id: str | None = None,
        run_id: str = "",
    ) -> str:
        selected_purpose = str(purpose or "").strip()
        if not selected_purpose or len(selected_purpose) > 120:
            raise PlatformValidationError("Media link purpose is required and bounded.")
        publication = selected_purpose.split(":", 1)[0] == PUBLICATION_PURPOSE_PREFIX
        ceiling = PUBLICATION_MAX_TTL_SECONDS if publication else MAX_TTL_SECONDS
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= ceiling:
            raise PlatformValidationError(
                "Publication media link lifetime must be between 1 second and 72 hours."
                if publication else "Media link lifetime must be between 1 second and 24 hours."
            )
        media = MediaService(self.store, tenant_id=self.tenant_id).get(str(media_id))
        media_project = str(media.get("project_id") or "")
        selected_project = str(project_id or "")
        if media_project != selected_project:
            raise PlatformNotFoundError("Media not found.")
        metadata = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
        stored_as = str(metadata.get("stored_as") or "")
        transfer = IntegrationMediaTransferService(temp_dir=managed_media_root())
        path = transfer.resolve_managed_path(stored_as)
        if not path.is_file() or not _managed_file_verified(managed_media_root() / stored_as, metadata):
            raise PlatformNotFoundError("Media not found.")

        token = secrets.token_urlsafe(32)
        digest = self.token_hash(token)
        link_id = "ml_" + secrets.token_hex(12)
        expires_at = self.now() + ttl_seconds
        context = self._context(actor, project_id=selected_project, media_id=str(media_id), entry_point="media.link.issue")
        with self.store.connection() as db, db:
            self.ensure_schema(db)
            db.execute(
                """INSERT INTO platform_media_links
                   (id,token_hash,tenant_id,project_id,media_id,purpose,expires_at,created_by,run_id,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (link_id, digest, self.tenant_id, selected_project or None, str(media_id), selected_purpose,
                 expires_at, self._actor_id(actor), str(run_id or ""), self.now()),
            )
        self.record_delivery(link_id, selected_project, str(media_id), "access_offered")
        self._trace(context, "issued", digest, link_id=link_id, media_id=str(media_id), purpose=selected_purpose, run_id=run_id)
        from app.services.application_logging import log_event
        log_event(
            level="info", category="media_link", source="lynewright.media_links",
            message="Managed media link issued.",
            details={"link_hash_sha256": digest, "link_id": link_id, "media_id": str(media_id), "purpose": selected_purpose},
            project_id=selected_project or None, tenant_id=self.tenant_id,
        )
        return token

    def record_delivery(self, link_id: str, project_id: str, media_id: str, state: str) -> None:
        if state not in {"access_offered", "transfer_started", "transfer_completed", "range_completed", "interrupted"}:
            raise PlatformValidationError("Invalid media delivery state.")
        with self.store.connection() as db, db:
            db.execute(
                "INSERT INTO platform_media_delivery_events(link_id,tenant_id,project_id,media_id,state,created_at) VALUES(?,?,?,?,?,?)",
                (link_id, self.tenant_id, project_id, media_id, state, self.now()),
            )

    def sweep_delivery_events(self, *, max_age_days: int | None = None, limit: int = 100) -> int:
        """Remove old events only when no durable database value refers to their media."""
        import os
        if max_age_days is None:
            try:
                max_age_days = int(os.getenv("LYNEWRIGHT_MEDIA_DELIVERY_RETENTION_DAYS", "90"))
            except ValueError as exc:
                raise PlatformValidationError("Media delivery retention must be a positive number of days.") from exc
        if type(max_age_days) is not int or max_age_days < 1 or not 1 <= limit <= 1000:
            raise PlatformValidationError("Media delivery retention bounds are invalid.")
        with self.store.connection() as db:
            self.ensure_schema(db)
        with self.store.connection() as db:
            version = db.execute("PRAGMA data_version").fetchone()[0]
            cursor = int(db.execute("SELECT last_id FROM platform_media_delivery_retention_cursor WHERE id=1").fetchone()[0])
            query = ("SELECT e.id,e.media_id FROM platform_media_delivery_events e WHERE e.created_at<? AND e.id>? "
                     "AND NOT EXISTS(SELECT 1 FROM platform_media m WHERE m.tenant_id=e.tenant_id AND m.id=e.media_id) "
                     "AND NOT EXISTS(SELECT 1 FROM platform_media_links l WHERE l.tenant_id=e.tenant_id AND l.media_id=e.media_id) "
                     "ORDER BY e.id LIMIT ?")
            candidates = db.execute(query, (self.now() - max_age_days * 86400, cursor, limit)).fetchall()
            if not candidates and cursor:
                candidates = db.execute(query, (self.now() - max_age_days * 86400, 0, limit)).fetchall()
            tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='platform_media_delivery_events'")]
            unreferenced = []
            for event in candidates:
                media_id = str(event["media_id"] or "")
                if not media_id:
                    continue
                referenced = False
                for table in tables:
                    quoted = '"' + str(table).replace('"', '""') + '"'
                    columns = db.execute("PRAGMA table_info(" + quoted + ")").fetchall()
                    if not columns:
                        continue
                    quoted_columns = [chr(34) + str(row[1]).replace(chr(34), chr(34) * 2) + chr(34) for row in columns]
                    predicates = [f"instr(CAST({column} AS TEXT),?)>0" for column in quoted_columns]
                    if db.execute("SELECT 1 FROM " + quoted + " WHERE " + " OR ".join(predicates) + " LIMIT 1", [media_id] * len(predicates)).fetchone():
                        referenced = True
                        break
                if not referenced:
                    unreferenced.append(event["id"])
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA data_version").fetchone()[0] != version:
                    return 0
                if candidates:
                    db.execute("UPDATE platform_media_delivery_retention_cursor SET last_id=? WHERE id=1", (candidates[-1]["id"],))
                removed = 0
                for event_id in unreferenced:
                    removed += db.execute("DELETE FROM platform_media_delivery_events WHERE id=?", (event_id,)).rowcount
            return removed

    def lookup(
        self,
        token: str,
        *,
        expected_tenant_id: str | None = None,
        expected_project_id: str | None = None,
        verify_content: bool = True,
    ) -> dict[str, Any]:
        digest = self.token_hash(token)
        row: dict[str, Any] | None = None
        with self.store.connection() as db:
            self.ensure_schema(db)
            found = db.execute(
                """SELECT l.*,m.name,m.content_type,m.metadata_json,m.deleted_at,m.project_id AS media_project_id
                   FROM platform_media_links l LEFT JOIN platform_media m
                     ON m.tenant_id=l.tenant_id AND m.id=l.media_id
                   WHERE l.token_hash=?""",
                (digest,),
            ).fetchone()
            if found is not None:
                row = dict(found)
        valid = bool(row)
        if row:
            valid = (
                row.get("revoked_at") is None
                and float(row.get("expires_at") or 0) > self.now()
                and row.get("deleted_at") is None
                and str(row.get("tenant_id") or "") == self.tenant_id
                and (expected_tenant_id is None or str(row.get("tenant_id") or "") == str(expected_tenant_id))
                and (expected_project_id is None or str(row.get("project_id") or "") == str(expected_project_id))
                and str(row.get("project_id") or "") == str(row.get("media_project_id") or "")
            )
        if not valid or row is None:
            self._access_record(digest, None, "not_found")
            raise PlatformNotFoundError("Media link not found.") from None
        import json

        try:
            metadata = json.loads(str(row.pop("metadata_json") or "{}"))
        except (TypeError, ValueError):
            metadata = {}
        stored_as = str(metadata.get("stored_as") or "") if isinstance(metadata, dict) else ""
        try:
            path = IntegrationMediaTransferService(temp_dir=managed_media_root()).resolve_managed_path(stored_as)
            if not path.is_file() or not _managed_file_verified(managed_media_root() / stored_as, metadata, hash_content=verify_content):
                raise PlatformNotFoundError("Media not found.")
            stat = path.stat()
        except (OSError, RuntimeError, PlatformNotFoundError, PlatformValidationError):
            self._access_record(digest, row, "not_found")
            raise PlatformNotFoundError("Media link not found.") from None
        with self.store.connection() as db, db:
            db.execute(
                "UPDATE platform_media_links SET access_count=access_count+1 WHERE id=? AND tenant_id=? AND revoked_at IS NULL",
                (row["id"], row["tenant_id"]),
            )
        row["metadata"] = metadata if isinstance(metadata, dict) else {}
        row["path"] = path
        row["raw_path"] = managed_media_root() / stored_as if metadata.get("transfer") in ("mcp_upload", "workspace_export") else path
        row["size"] = metadata["bytes"] if metadata.get("transfer") in ("mcp_upload", "workspace_export") else stat.st_size
        self._access_record(digest, row, "served")
        return row

    def revoke(
        self,
        *,
        token: str | None = None,
        link_id: str | None = None,
        actor: Any = None,
        reason: str = "operator",
    ) -> bool:
        if bool(token) == bool(link_id):
            raise PlatformValidationError("Revoke requires exactly one media link token or id.")
        predicate = "token_hash=?" if token else "id=?"
        value = self.token_hash(token) if token else str(link_id)
        with self.store.connection() as db, db:
            self.ensure_schema(db)
            row = db.execute(
                f"SELECT * FROM platform_media_links WHERE tenant_id=? AND {predicate}",
                (self.tenant_id, value),
            ).fetchone()
            if row is None or row["revoked_at"] is not None:
                return False
            db.execute(
                "UPDATE platform_media_links SET revoked_at=? WHERE id=? AND tenant_id=? AND revoked_at IS NULL",
                (self.now(), row["id"], self.tenant_id),
            )
        digest = str(row["token_hash"])
        context = self._context(actor, project_id=str(row["project_id"] or ""), media_id=str(row["media_id"]), entry_point="media.link.revoke")
        self._trace(context, "revoked", digest, link_id=str(row["id"]), media_id=str(row["media_id"]), reason=reason)
        return True

    def revoke_run(self, run_id: str, *, reason: str, actor: Any = None) -> int:
        if not run_id:
            return 0
        with self.store.connection() as db, db:
            self.ensure_schema(db)
            rows = db.execute(
                "SELECT * FROM platform_media_links WHERE tenant_id=? AND run_id=? AND revoked_at IS NULL",
                (self.tenant_id, str(run_id)),
            ).fetchall()
            if rows:
                db.execute(
                    "UPDATE platform_media_links SET revoked_at=? WHERE tenant_id=? AND run_id=? AND revoked_at IS NULL",
                    (self.now(), self.tenant_id, str(run_id)),
                )
        for row in rows:
            context = self._context(actor, project_id=str(row["project_id"] or ""), media_id=str(row["media_id"]), entry_point="media.link.revoke")
            self._trace(context, "revoked", str(row["token_hash"]), link_id=str(row["id"]), media_id=str(row["media_id"]), run_id=run_id, reason=reason)
        return len(rows)

    def revoke_media(self, media_id: str) -> int:
        with self.store.connection() as db, db:
            self.ensure_schema(db)
            rows = db.execute(
                "SELECT * FROM platform_media_links WHERE tenant_id=? AND media_id=? AND revoked_at IS NULL",
                (self.tenant_id, str(media_id)),
            ).fetchall()
            if rows:
                db.execute(
                    "UPDATE platform_media_links SET revoked_at=? WHERE tenant_id=? AND media_id=? AND revoked_at IS NULL",
                    (self.now(), self.tenant_id, str(media_id)),
                )
        for row in rows:
            context = self._context(None, project_id=str(row["project_id"] or ""), media_id=str(media_id), entry_point="media.link.revoke")
            self._trace(context, "revoked", str(row["token_hash"]), link_id=str(row["id"]), media_id=str(media_id), reason="media_deleted")
        return len(rows)

    def sweep_expired(self, *, limit: int = 500) -> int:
        if not 1 <= int(limit) <= 5_000:
            raise PlatformValidationError("Media link expiry sweep batch is invalid.")
        with self.store.connection() as db, db:
            self.ensure_schema(db)
            rows = db.execute(
                "SELECT id FROM platform_media_links WHERE tenant_id=? AND expires_at<=? AND revoked_at IS NULL ORDER BY expires_at LIMIT ?",
                (self.tenant_id, self.now(), int(limit)),
            ).fetchall()
            if not rows:
                return 0
            ids = [str(row["id"]) for row in rows]
            marks = ",".join("?" for _ in ids)
            db.execute(
                f"UPDATE platform_media_links SET revoked_at=? WHERE tenant_id=? AND id IN ({marks}) AND revoked_at IS NULL",
                (self.now(), self.tenant_id, *ids),
            )
        return len(ids)

    def sweep_expired_all(self, *, limit: int = 500) -> int:
        """Expire a bounded batch across tenants for the shared worker loop."""
        if not 1 <= int(limit) <= 5_000:
            raise PlatformValidationError("Media link expiry sweep batch is invalid.")
        with self.store.connection() as db, db:
            self.ensure_schema(db)
            rows = db.execute(
                "SELECT * FROM platform_media_links WHERE expires_at<=? AND revoked_at IS NULL ORDER BY expires_at LIMIT ?",
                (self.now(), int(limit)),
            ).fetchall()
            if rows:
                ids = [str(row["id"]) for row in rows]
                marks = ",".join("?" for _ in ids)
                db.execute(
                    f"UPDATE platform_media_links SET revoked_at=? WHERE id IN ({marks}) AND revoked_at IS NULL",
                    (self.now(), *ids),
                )
        for row in rows:
            context = self._context(None, tenant_id=str(row["tenant_id"]), project_id=str(row["project_id"] or ""), media_id=str(row["media_id"]), entry_point="media.link.expiry_sweep")
            self._trace(context, "revoked", str(row["token_hash"]), link_id=str(row["id"]), media_id=str(row["media_id"]), reason="expired")
        return len(rows)

    def _access_record(self, digest: str, row: dict[str, Any] | None, status: str) -> None:
        tenant_id = str(row.get("tenant_id") if row else self.tenant_id)
        project_id = str(row.get("project_id") or "") if row else ""
        media_id = str(row.get("media_id") or "") if row else ""
        context = self._context(None, tenant_id=tenant_id, project_id=project_id, media_id=media_id, entry_point="media.link.access")
        self._trace(context, status, digest, link_id=str(row.get("id") or "") if row else "", media_id=media_id)
        from app.services.application_logging import log_event
        log_event(
            level="info" if status == "served" else "warning",
            category="media_link", source="lynewright.media_links",
            message="Managed media link accessed." if status == "served" else "Managed media link access was refused.",
            details={"link_hash_sha256": digest, "outcome": status, "link_id": str(row.get("id") or "") if row else ""},
            project_id=project_id or None, tenant_id=tenant_id,
        )

    def _trace(self, context: CapabilityInvocationContext, status: str, digest: str, **metadata: Any) -> None:
        traces = OperationTraceService(self.store, tenant_id=context.tenant_id)
        try:
            traces.start(context, operation=f"media.link.{status}")
            traces.record(
                context, stage=status, category="media_link", status="completed" if status in {"issued", "served", "revoked"} else "failed",
                resource_type="media", resource_id=str(metadata.get("media_id") or "") or None,
                metadata={"link_hash_sha256": digest, **metadata},
            )
            traces.finish(context.trace_id, tenant_id=context.tenant_id, status="completed" if status in {"issued", "served", "revoked"} else "failed")
        except Exception as exc:
            from app.services.application_logging import log_event
            log_event(
                level="error", category="media_link", source="lynewright.media_links",
                message="Media link trace could not be written.",
                details={"link_hash_sha256": digest, "error_type": type(exc).__name__},
                project_id=context.project_id, tenant_id=context.tenant_id,
            )

    def _context(
        self,
        actor: Any,
        *,
        tenant_id: str | None = None,
        project_id: str = "",
        media_id: str = "",
        entry_point: str,
    ) -> CapabilityInvocationContext:
        if isinstance(actor, CapabilityInvocationContext):
            return CapabilityInvocationContext(
                tenant_id=tenant_id or actor.tenant_id, actor_type=actor.actor_type,
                actor_id=actor.actor_id, client_id=actor.client_id,
                project_id=project_id or actor.project_id, resource_type="media" if media_id else None,
                resource_id=media_id or None, integration_id=actor.integration_id, connection_id=actor.connection_id,
                trace_id=actor.trace_id, parent_span_id=actor.parent_span_id,
                idempotency_key=actor.idempotency_key, entry_point=entry_point,
            )
        client_type = str(getattr(actor, "client_type", "") or "")
        actor_type = "automation" if client_type == "automation" else "operator" if client_type in {"operator", "internal-operator", "internal"} else "human" if actor is not None else "system"
        actor_id = self._actor_id(actor) or None
        return CapabilityInvocationContext.from_actor(
            tenant_id=tenant_id or self.tenant_id, actor_type=actor_type, actor_id=actor_id,
            project_id=project_id or None, resource_type="media" if media_id else None,
            resource_id=media_id or None, entry_point=entry_point,
        )

    @staticmethod
    def _actor_id(actor: Any) -> str:
        if actor is None:
            return "system"
        if isinstance(actor, dict):
            return str(actor.get("user_id") or actor.get("client_id") or actor.get("id") or "")
        return str(getattr(actor, "client_id", "") or getattr(actor, "user_id", "") or "")


__all__ = [
    "DEFAULT_TTL_SECONDS", "MAX_TTL_SECONDS", "MediaLinksService",
    "PUBLICATION_MAX_TTL_SECONDS", "PUBLICATION_PURPOSE_PREFIX",
]
