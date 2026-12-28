"""Pinned workspace exports through the managed ingestion engine."""
from __future__ import annotations

import io
import json
import stat
import zipfile

from app.services.assistant_tools import _project, _tool
from app.services.managed_uploads import MAX_EXPORT_BYTES, ManagedUploads
from app.services.platform_capabilities import require_capability
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError
from app.services.project_workspaces import ProjectWorkspaces, _check_paths, _hash



def create_workspace_media(store, tenant, project, subject, workspace_id, revision, idempotency_key, mode="archive"):
    workspace = ProjectWorkspaces(store, tenant, project, subject)
    with store.connection() as db:
        workspace._workspace(db, workspace_id)
        workspace._revision(db, workspace_id, revision)
        if mode != "archive":
            raise PlatformValidationError("Unsupported media creation mode.")
        paths = db.execute("SELECT path FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? ORDER BY path", (workspace_id, revision)).fetchall()
        _check_paths([row["path"] for row in paths])
        workspace._bounded_revision(db, workspace_id, revision)
        rows = db.execute("SELECT path,sha256,content_type,body,size,media_id FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? ORDER BY path", (workspace_id, revision)).fetchall()
    files = []
    inline_size = 0
    for row in rows:
        if row["media_id"]:
            files.append({"path": row["path"], "media_id": row["media_id"], "sha256": row["sha256"], "size": row["size"], "content_type": row["content_type"], "kind": "reference"})
            continue
        body = bytes(row["body"])
        if _hash(body) != row["sha256"]:
            raise PlatformConflictError("Workspace file integrity check failed.")
        files.append({"path": row["path"], "sha256": row["sha256"], "size": len(body), "content_type": row["content_type"]})
        inline_size += len(body)
    if inline_size > MAX_EXPORT_BYTES:
        raise PlatformValidationError("Workspace export exceeds the bounded 17,000,000-byte artifact limit.")
    manifest = {"schema_version": 1, "workspace_id": workspace_id, "revision": revision, "files": files}
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    def add(archive, name, body):
        info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_STORED
        info.create_system = 3
        info.external_attr = (stat.S_IFREG | 0o644) << 16
        archive.writestr(info, body)
    with io.BytesIO() as output:
        with zipfile.ZipFile(output, "w", allowZip64=False) as archive:
            add(archive, "manifest.json", manifest_bytes)
            for row in rows:
                if not row["media_id"]:
                    add(archive, "files/" + row["path"], bytes(row["body"]))
        body = output.getvalue()
    if len(body) > MAX_EXPORT_BYTES:
        raise PlatformValidationError("Workspace export exceeds the bounded 17,000,000-byte artifact limit.")
    source = {"kind": "workspace_export", "workspace_id": workspace_id, "revision": revision, "manifest_sha256": _hash(manifest_bytes)}
    artifact = ManagedUploads(store, tenant, project, subject).ingest(
        name="workspace-export.zip", body=body, content_type="application/octet-stream",
        idempotency_key=idempotency_key, provenance=source,
    )
    return {"upload_id": artifact["id"], "media_id": artifact["media_id"], "sha256": artifact["sha256"],
            "size": artifact["size"], "delivery_state": "persisted", "manifest": manifest, "manifest_sha256": source["manifest_sha256"]}


def register_workspace_export(runtime):
    def create(actor, args):
        require_capability(actor, "storage:read")
        tenant, project = _project(actor, str(args.get("project_id") or ""))
        if not actor.client_id:
            raise PlatformNotFoundError("Client identity is required.")
        subject = actor.client_id + "\x1f" + str(actor.on_behalf_of or "")
        mode = args.get("mode")
        return create_workspace_media(runtime.store, tenant, project, subject, args["workspace_id"], args["revision"],
                                      args["idempotency_key"], "archive" if mode is None else mode)
    schema = {"type": "object", "additionalProperties": False, "required": ["workspace_id", "revision", "idempotency_key"], "properties": {
        "project_id": {"type": "string"}, "workspace_id": {"type": "string", "pattern": "^pws_[a-f0-9]{32}$"},
        "revision": {"type": "integer", "minimum": 0}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
        "mode": {"type": "string", "enum": ["archive"], "default": "archive"},
    }}
    _tool(runtime, "media.create", "media:create", "Export a pinned workspace revision as one ZIP file. Use media.download with the returned upload ID.", create, schema)
