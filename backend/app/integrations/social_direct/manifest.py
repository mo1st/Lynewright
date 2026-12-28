"""Feature-gated direct social publishing integration."""
from __future__ import annotations


_ASYNC = {
    "poll_tool": "status",
    "task_id_field": "publication_id",
    "poll_argument": "publication_id",
    "state_field": "state",
    # The host normalizes every active state to "processing" before checking this list.
    "active_states": ["running", "processing"],
    "terminal_states": ["succeeded", "partial", "failed"],
}

_TEXT = {"type": "string", "maxLength": 10000}
_SEO_SCHEMA = {
    "type": "object",
    "description": "The approved publishing document: titles, descriptions and captions per platform.",
    "properties": {
        "item_id": {"type": "string", "maxLength": 160},
        "display_title": _TEXT,
        "short_text": _TEXT,
        "hashtags": {"type": "array", "maxItems": 60, "items": _TEXT},
        "youtube": {"type": "object", "properties": {
            "title": _TEXT, "description": _TEXT,
            "tags": {"type": "array", "maxItems": 100, "items": _TEXT},
        }},
        "instagram": {"type": "object", "properties": {"caption": _TEXT}},
        "facebook": {"type": "object", "properties": {"caption": _TEXT}},
        "tiktok": {"type": "object", "properties": {"caption": _TEXT}},
    },
}
_MEDIA = {
    "type": ["string", "object"],
    "description": "Managed media id (med_...) or an artifact object carrying media_id.",
    "properties": {"media_id": {"type": "string"}, "id": {"type": "string"}},
}

SOCIAL_DIRECT_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.social-direct",
    "name": "Direct social publishing",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": [
        "network:use", "credentials:use", "media:read", "storage:read", "storage:write",
    ],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.social.direct",
        "implementation": "app.integrations.social_direct.provider:DirectSocialPublisher",
        "version": "1.0.0",
        "capabilities": ["publish_video", "status"],
        "invocation": "sdk_scoped",
        "execution_timeout_seconds": 150,
        # No host-level async: publish_video waits inline (within the execution budget) and the
        # line engine re-polls status with fresh requests while result["status"] is "processing".
        # Host async replay would repeat the first recorded answer and never advance the uploads.
        "operation_schemas": {
            "publish_video": {
                "type": "object",
                "properties": {
                    "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
                    "video": _MEDIA,
                    "metadata": _SEO_SCHEMA,
                    "thumbnail": _MEDIA,
                    "thumbnail_from_end_ms": {"type": "integer", "minimum": 0, "maximum": 86400000},
                    "thumbnail_offset_ms": {"type": "integer", "minimum": 0, "maximum": 86400000},
                    "services": {
                        "type": "array", "uniqueItems": True, "minItems": 1, "maxItems": 3,
                        "items": {"type": "string", "enum": ["youtube", "instagram", "facebook"]},
                        "default": ["youtube", "instagram", "facebook"],
                    },
                    "brand_id": {"type": "string", "minLength": 2, "maxLength": 32, "default": "main"},
                    "locale": {"type": "string", "minLength": 2, "maxLength": 35, "default": "en"},
                    "youtube_privacy": {"type": "string", "enum": ["public", "unlisted", "private"], "default": "public"},
                    "fail_on_partial": {"type": "boolean", "default": True},
                },
                "required": ["video", "metadata"],
                "additionalProperties": False,
                "caller_capability": "network:use",
                "read_only": False,
                "risk_class": "PUBLICATION",
                "requires_review_gate": True,
                "description": "Publish one reviewed video to connected direct accounts. Must follow a human gate:review. Existing Buffer and disabled accounts are skipped.",
            },
            "status": {
                "type": "object",
                "properties": {"publication_id": {"type": "string", "pattern": "^pub_[a-f0-9]{32}$"}},
                "required": ["publication_id"],
                "additionalProperties": False,
                "caller_capability": "network:use",
                "read_only": False,
                "risk_class": "SAFE_OPERATION",
                "description": "Advance and read one direct social publication without repeating an upload.",
            },
        },
    }],
}
