"""MCP entry points for scoped managed upload sessions."""
from __future__ import annotations

from urllib.parse import urlencode

from app.config import get_settings
from app.services.assistant_tools import _project, _tool
from app.services.managed_uploads import CHUNK_UPLOAD_CONTENT_TYPES, HTTPS_UPLOAD_CONTENT_TYPES, ManagedUploads
from app.services.media_links import MediaLinksService, _managed_file_verified
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError


def register_media_tools(runtime):
    def service(actor, args):
        tenant, project = _project(actor, str(args.get("project_id") or ""))
        if not actor.client_id:
            raise PlatformNotFoundError("Client identity is required.")
        subject = actor.client_id + "\x1f" + str(actor.on_behalf_of or "")
        return ManagedUploads(runtime.store, tenant, project, subject)

    def begin(actor, args):
        upload = service(actor, args)
        transport = args.get("transport")
        transport = "mcp_chunks" if transport is None else transport
        if args.get("client_put") is not None and type(args["client_put"]) is not bool:
            raise PlatformValidationError("client_put must be a boolean.")
        if args.get("client_put") is True and transport != "https":
            raise PlatformValidationError("client_put is only available for HTTPS uploads.")
        session = upload.begin(name=args["name"], size=args["size"], sha256=args.get("sha256"),
                               content_type=args["content_type"], idempotency_key=args["idempotency_key"],
                               transport=transport)
        if transport != "https":
            return session
        from app.services.media_links import MediaLinksService
        result = dict(session)
        result["upload_page_url"] = get_settings().public_url.rstrip("/") + "/settings/media?" + urlencode({
            "upload_id": session["id"], "project_id": upload.project_id,
        })
        if args.get("client_put") is True and args.get("sha256") and session["state"] == "prepared":
            token, ttl = upload.issue_grant(session["id"])
            result["put_url"] = MediaLinksService.public_upload_url(token)
            result["expires_in_seconds"] = ttl
        return result

    def append(actor, args):
        return service(actor, args).append(args["upload_id"], args["offset"], args["content_base64"])

    def finalize(actor, args):
        return service(actor, args).finalize(args["upload_id"], args["sha256"])

    def cancel(actor, args):
        return service(actor, args).cancel(args["upload_id"])

    def status(actor, args):
        upload = service(actor, args)
        with runtime.store.connection() as db:
            row = upload._row(db, args["upload_id"])
            result = upload._view(row)
            if row["transport"] == "https":
                result["received_bytes"] = row["received"]
            if row["media_id"]:
                media = db.execute("SELECT metadata_json FROM platform_media WHERE id=? AND tenant_id=? AND project_id=? AND deleted_at IS NULL", (row["media_id"], upload.tenant_id, upload.project_id)).fetchone()
                import json
                try:
                    metadata = json.loads(media["metadata_json"]) if media else {}
                    available = (bool(media) and isinstance(metadata, dict)
                                 and metadata.get("transfer") in ("mcp_upload", "workspace_export")
                                 and _managed_file_verified(upload._final(row["id"]), metadata, hash_content=False)
                                 and metadata.get("sha256") == row["sha256"])
                except (TypeError, ValueError):
                    available = False
                if not available:
                    result["delivery_state"] = "unavailable"
                    return result
                MediaLinksService.ensure_schema(db)
                events = db.execute("SELECT state,created_at FROM platform_media_delivery_events WHERE tenant_id=? AND project_id=? AND media_id=? ORDER BY id DESC LIMIT 100",
                                    (upload.tenant_id, upload.project_id, row["media_id"])).fetchall()
                result["delivery_events"] = [dict(event) for event in events]
                latest = events[0]["state"] if events else "persisted"
                result["delivery_state"] = "transfer_in_progress_or_unknown" if latest == "transfer_started" else latest
        return result

    def download(actor, args):
        upload = service(actor, args)
        with runtime.store.connection() as db:
            row = upload._row(db, args["upload_id"])
            if row["state"] != "completed" or not row["media_id"]:
                raise PlatformNotFoundError("Completed upload not found.")
            media_id = row["media_id"]
        links = MediaLinksService(runtime.store, tenant_id=upload.tenant_id)
        token = links.issue(media_id, project_id=upload.project_id, purpose="mcp_transfer", actor=actor)
        return {"media_id": media_id, "delivery_state": "access_offered", "expires_in_seconds": 900,
                "url": links.public_url(token, tenant_id=upload.tenant_id)}

    project = {"project_id": {"type": "string"}}
    upload_id = {"upload_id": {"type": "string", "pattern": "^upl_[0-9a-f]{32}$"}}
    obj = {"type": "object", "additionalProperties": False}
    specs = [
        ("media.upload_begin", "media:create", begin, ["name", "size", "content_type", "idempotency_key"],
         {"name": {"type": "string", "minLength": 1, "maxLength": 200}, "size": {"type": "integer", "minimum": 0, "maximum": get_settings().media_upload_https_max_bytes}, "sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}, "content_type": {"type": "string", "enum": sorted(CHUNK_UPLOAD_CONTENT_TYPES | HTTPS_UPLOAD_CONTENT_TYPES)}, "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128}, "transport": {"type": "string", "enum": ["mcp_chunks", "https"]}, "client_put": {"type": "boolean"}}, False),
        ("media.upload_append", "media:create", append, ["upload_id", "offset", "content_base64"],
         {**upload_id, "offset": {"type": "integer"}, "content_base64": {"type": "string", "maxLength": 42668}}, False),
        ("media.upload_finalize", "media:create", finalize, ["upload_id", "sha256"], {**upload_id, "sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}}, False),
        ("media.upload_cancel", "media:create", cancel, ["upload_id"], upload_id, False),
        ("media.transfer_status", "media:read", status, ["upload_id"], upload_id, True),
        ("media.download", "media:read", download, ["upload_id"], upload_id, False),
    ]
    descriptions = {
        "media.upload_begin": "Reserve an upload for this project and client; HTTPS sessions can accept one streamed PUT.",
        "media.upload_append": "Append a bounded base64 chunk at the exact offset; identical retries are accepted.",
        "media.upload_finalize": "Verify and durably commit an upload; repeated calls return the same artifact.",
        "media.upload_cancel": "Cancel an unfinished upload.",
        "media.transfer_status": "Inspect an upload and its server-observed delivery events.",
        "media.download": "Offer a short-lived authorized download link for a completed upload.",
    }
    for name, capability, handler, required, properties, readonly in specs:
        _tool(runtime, name, capability, descriptions[name], handler,
              obj | {"required": required, "properties": {**properties, **project}}, read_only=readonly)
