"""Asset library integration provider."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from app.services.asset_library import AssetLibrary, normalize_text
from app.services.platform_services import PlatformValidationError

# What a picture is, in a word the project chooses: icon, photo, diagram, logo, chart ...
_KIND = {"type": "string", "pattern": r"^[a-z][a-z0-9_-]{0,31}$"}
_PHASH = {"type": "string", "pattern": "^[0-9a-f]{16}$"}
_OBJ_OUT = {"type": "object", "additionalProperties": True}
_RESULTS_OUT = {"type": "object", "required": ["results"], "additionalProperties": False,
                "properties": {"results": {"type": "array", "items": {"type": "object", "additionalProperties": True}}}}


def _schema(properties: dict[str, Any], required: list[str], *, capability: str, read_only: bool,
            description: str, output: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": required, "properties": properties,
            "caller_capability": capability, "read_only": read_only,
            "risk_class": "READ_ONLY" if read_only else "SAFE_OPERATION",
            "description": description, "output_schema": output}


_LINE_STAGE_ENTRY_POINT = "production-line.operation.invoke"
_BEAT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _is_beat_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_BEAT_ID_RE.fullmatch(value))


def _beat_id(value: Any) -> str:
    if not _is_beat_id(value):
        raise PlatformValidationError("beat_id must be a short safe identifier.")
    return str(value)


def _entry_point(context: Any) -> str:
    if isinstance(context, dict):
        return str(context.get("entry_point") or "")
    return str(getattr(context, "entry_point", "") or "")


def _is_line_stage(sdk: Any, invocation_context: Any) -> bool:
    """True for line-stage (automation) callers.

    The contribution host calls ``invoke(sdk, operation, payload)`` without the
    ``invocation_context`` keyword; the request context travels on the SDK and
    in the bound capability context, so every source is consulted.
    """
    from app.services.capability_context import current_capability_context

    contexts = [c for c in (invocation_context, getattr(sdk, "invocation_context", None), current_capability_context())
                if c is not None]
    if any(_entry_point(c) == _LINE_STAGE_ENTRY_POINT for c in contexts):
        return True
    if any(str((c.get("actor_type") if isinstance(c, dict) else getattr(c, "actor_type", "")) or "") == "automation"
           for c in contexts):
        return True
    return str(getattr(getattr(sdk, "caller", None), "client_type", "") or "") == "automation"


class AssetLibraryIntegration:
    operation_schemas = {
        "search": _schema({
            "query": {"type": "string", "minLength": 1, "maxLength": 1000},
            "kind": _KIND, "style_profile": {"type": "string", "maxLength": 200},
            "min_width": {"type": "integer", "minimum": 0},
            "aspect": {"type": "string", "enum": ["portrait", "square", "landscape"]},
            "exclude_sha256": {"type": "array", "items": {"type": "string", "pattern": "^[0-9a-f]{64}$"}, "maxItems": 1000},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "include_unverified": {"type": "boolean"},
        }, ["query"], capability="media:read", read_only=True,
           description="Search verified, rights-cleared project assets by text in any language.", output=_RESULTS_OUT),
        "search_approved": _schema({
            "beat_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "query": {"type": "string", "minLength": 1, "maxLength": 1000},
            "kind": _KIND,
            "style_profile": {"type": "string", "maxLength": 200},
            "limit": {"type": "integer", "minimum": 1, "maximum": 3},
            "idempotency_key": {"type": "string", "maxLength": 200},
        }, ["beat_id", "query"], capability="media:read", read_only=True,
           description="Find up to three verified, approved project pictures.", output=_OBJ_OUT),
        "ingest": _schema({
            "media_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "rights": {"type": "object", "additionalProperties": True}, "metadata": {"type": "object", "additionalProperties": True},
            "kind": _KIND, "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 200},
            "phash": _PHASH,
        }, ["media_id", "rights", "metadata", "kind", "idempotency_key"], capability="media:create", read_only=False,
           description="index existing managed media with rights and searchable metadata; stores no image bytes.", output=_OBJ_OUT),
        "get": _schema({"asset_id": {"type": "string", "pattern": "^ast_[0-9a-f]{24}$"}}, ["asset_id"],
           capability="media:read", read_only=True, description="Return an asset, versions, rights, latest reviews, and media references.", output=_OBJ_OUT),
        "record_usage": _schema({
            "asset_id": {"type": "string", "pattern": "^ast_[0-9a-f]{24}$"}, "version_id": {"type": "string", "pattern": "^asv_[0-9a-f]{24}$"},
            "run_id": {"type": "string", "minLength": 1, "maxLength": 200}, "beat_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "line_id": {"type": "string", "minLength": 1, "maxLength": 200},
        }, ["asset_id", "version_id", "run_id", "beat_id", "line_id"], capability="media:create", read_only=False,
           description="Record an idempotent asset use for a run, beat, and version.", output=_OBJ_OUT),
        "quarantine": _schema({
            "asset_id": {"type": "string", "pattern": "^ast_[0-9a-f]{24}$"}, "reason": {"type": "string", "minLength": 1, "maxLength": 2000},
        }, ["asset_id", "reason"], capability="media:create", read_only=False,
           description="Quarantine a project asset and add a needs-review record.", output=_OBJ_OUT),
        "set_phash": _schema({
            "asset_id": {"type": "string", "pattern": "^ast_[0-9a-f]{24}$"}, "phash": _PHASH,
            "algorithm": {"type": "string", "enum": ["dhash64"]}, "computed_by": {"type": "string", "minLength": 1, "maxLength": 200},
        }, ["asset_id", "phash", "computed_by"], capability="media:create", read_only=False,
           description="Store a dhash64 computed outside the API and report nearby hashes.", output=_OBJ_OUT),
        "ingest_asset_search_result": _schema({"media_id": {"type": "string", "minLength": 1, "maxLength": 200}}, ["media_id"],
           capability="media:create", read_only=False,
           description="Read an asset_search assets.json managed media reference and ingest its items with rights and beat-derived tags.", output=_OBJ_OUT),
    }

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        project_id = str(getattr(sdk, "project_id", None) or "")
        if not project_id: raise PlatformValidationError("Asset library operations require a bound project.")
        schema = self.operation_schemas.get(operation)
        if schema is None: raise PlatformValidationError("Unsupported asset library operation.")
        include = payload.get("include_unverified", False) if operation == "search" else False
        if include and _is_line_stage(sdk, invocation_context):
            raise PlatformValidationError("Line-stage callers cannot include unverified assets.")
        # This provider reads the platform store directly, so it applies the same
        # caller + integration + project-scope check the SDK media facades apply.
        sdk._allow(str(schema["caller_capability"]), project_id=project_id)
        library = AssetLibrary(sdk._media.store, tenant_id=sdk.tenant_id)
        if operation == "search":
            if include:
                sdk._allow("media:create", project_id=project_id)
            return {"results": library.search(project_id, payload.get("query", ""), kind=payload.get("kind"),
                style_profile=payload.get("style_profile"), min_width=payload.get("min_width"), aspect=payload.get("aspect"),
                exclude_sha256=payload.get("exclude_sha256", ()), limit=payload.get("limit", 20), include_unverified=include)}
        if operation == "search_approved":
            beat_id = _beat_id(payload.get("beat_id"))
            return {"beat_id": beat_id, "results": library.search_approved(
                project_id, payload.get("query", ""), kind=payload.get("kind", "icon"),
                style_profile=payload.get("style_profile"), limit=payload.get("limit", 3))}
        if operation == "ingest":
            return library.ingest(project_id, payload.get("media_id", ""), rights=payload.get("rights"), metadata=payload.get("metadata"),
                kind=payload.get("kind", ""), idempotency_key=payload.get("idempotency_key", ""), phash=payload.get("phash"))
        if operation == "get": return library.get(project_id, payload.get("asset_id", ""))
        if operation == "record_usage":
            return library.record_usage(project_id, payload.get("asset_id", ""), payload.get("version_id", ""),
                payload.get("run_id", ""), payload.get("beat_id", ""), payload.get("line_id", ""))
        if operation == "quarantine": return library.quarantine(project_id, payload.get("asset_id", ""), payload.get("reason", ""))
        if operation == "set_phash":
            return library.set_phash(project_id, payload.get("asset_id", ""), payload.get("phash", ""),
                algorithm=payload.get("algorithm", "dhash64"), computed_by=payload.get("computed_by", ""))
        if operation == "ingest_asset_search_result":
            return self._ingest_asset_search_result(sdk, library, project_id, payload.get("media_id", ""))
        raise PlatformValidationError("Unsupported asset library operation.")

    @staticmethod
    def _ingest_asset_search_result(sdk: Any, library: AssetLibrary, project_id: str, media_id: str) -> dict[str, Any]:
        body = sdk.media.read_managed(media_id, max_bytes=2_000_000)
        try: document = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlatformValidationError("assets.json managed media is not valid UTF-8 JSON.") from exc
        if not isinstance(document, dict) or document.get("generator") != "lynewright.asset_search" or not isinstance(document.get("assets"), list):
            raise PlatformValidationError("Managed media is not an asset_search assets.json document.")
        for beat in document["assets"]:
            if isinstance(beat, dict) and beat.get("items"):
                if beat.get("kind") not in {"photo", "illustration", "svg"}:
                    raise PlatformValidationError("assets.json beat kind is not supported by the asset library.")
        ingested = []
        for beat in document["assets"]:
            if not isinstance(beat, dict) or not isinstance(beat.get("items", []), list):
                raise PlatformValidationError("assets.json contains an invalid beat entry.")
            beat_id = str(beat.get("beat_id") or "")
            query_tags = [word for word in normalize_text(str(beat.get("query") or "")).split() if word]
            for index, item in enumerate(beat.get("items", [])):
                if not isinstance(item, dict) or not isinstance(item.get("media_id"), str):
                    raise PlatformValidationError("assets.json contains an invalid asset item.")
                license_code = str(item.get("license") or "unknown").lower()
                source_tags = item.get("tags") if isinstance(item.get("tags"), list) else []
                tags = list(dict.fromkeys([*source_tags, *query_tags, f"beat:{beat_id}"]))
                item_media_id = item["media_id"]
                digest = hashlib.sha256(f"{media_id}:{item_media_id}:{beat_id}:{index}".encode()).hexdigest()
                rights = {"source_url": item.get("source_url") or "", "creator": item.get("creator") or "",
                    "license_code": license_code, "license_url": item.get("license_url") or "",
                    "attribution": item.get("attribution") or "",
                    "verification": "verified" if license_code in {"cc0", "pdm", "by"} else "unverified"}
                metadata = {"title_en": item.get("title") or "", "tags": tags,
                    "entities": [item.get("provider")] if item.get("provider") else []}
                result = library.ingest(project_id, item_media_id, rights=rights, metadata=metadata,
                    kind="photo" if beat.get("kind") == "photo" else "illustration", idempotency_key="asset-search:" + digest)
                ingested.append({"beat_id": beat_id, **result})
        return {"ingested": ingested, "count": len(ingested)}
