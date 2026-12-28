"""Capability-scoped image QA integration."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from app.services.asset_library import AssetLibrary
from app.services.image_qa import (
    ALLOWED_MIMES,
    HARD_FAILURES,
    MAX_IMAGE_BYTES,
    RUBRIC_VERSION,
    SOURCE_WEIGHTS,
    THUMBNAIL_WEIGHTS,
    ImageQA,
)
from app.services.integration_media_transfer import IntegrationMediaTransferService, managed_media_root
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError

_ASSET_ID = {"type": "string", "pattern": "^ast_[0-9a-f]{24}$"}
_VERSION_ID = {"type": "string", "pattern": "^asv_[0-9a-f]{24}$"}
_SHA256 = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_OUTPUT = {"type": "object", "additionalProperties": True}
_BRIEF = {"type": "object", "additionalProperties": True}
_STYLE = {"type": "object", "additionalProperties": True}
_EVIDENCE = {"type": "object", "additionalProperties": False, "properties": {
    "previous_asset_id": _ASSET_ID, "previous_version_id": _VERSION_ID,
    "next_asset_id": _ASSET_ID, "next_version_id": _VERSION_ID,
    "claims": {"type": "array", "maxItems": 40, "items": {"type": "string", "maxLength": 1000}},
}}


def _result_output(score_keys: dict[str, int]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "required": ["beat_id", "asset_version_id", "rubric_version", "scores", "hard_failures",
                         "findings", "decision", "uncertain", "weighted_score", "evaluator"],
            "properties": {
                "beat_id": {"type": "string"},
                "asset_version_id": {"anyOf": [_VERSION_ID, {"type": "null"}]},
                "rubric_version": {"type": "string", "const": RUBRIC_VERSION},
                "scores": {"type": "object", "additionalProperties": False, "required": list(score_keys),
                           "properties": {key: {"type": "integer", "minimum": 0, "maximum": 100}
                                          for key in score_keys}},
                "hard_failures": {"type": "array", "items": {"type": "string", "enum": sorted(HARD_FAILURES)}},
                "findings": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                    "required": ["criterion", "observation", "evidence", "repair"],
                    "properties": {"criterion": {"type": "string", "enum": list(score_keys)},
                                   "observation": {"type": "string", "maxLength": 200},
                                   "evidence": {"type": "string", "maxLength": 200},
                                   "repair": {"type": "string", "maxLength": 200}}}},
                "decision": {"type": "string", "enum": ["pass", "repair", "replace", "needs_review"]},
                "uncertain": {"type": "boolean"},
                "weighted_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "evaluator": {"anyOf": [{"type": "null"}, {"type": "object", "additionalProperties": False,
                    "required": ["provider", "model"], "properties": {
                        "provider": {"type": "string"}, "model": {"type": "string"}}}]},
            }}


def _schema(properties: dict[str, Any], required: list[str], *, capability: str,
            read_only: bool, description: str, output: dict[str, Any] = _OUTPUT) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": required,
            "properties": properties, "caller_capability": capability, "read_only": read_only,
            "risk_class": "READ_ONLY" if read_only else "SAFE_OPERATION",
            "description": description, "output_schema": output}


def _is_review_callback(sdk: Any, project_id: str, tenant_id: str) -> bool:
    """Only accept review annotations from the host-bound Telegram callback actor."""
    from app.services.capability_context import current_capability_context

    context = current_capability_context()
    caller_id = str(getattr(getattr(sdk, "caller", None), "client_id", "") or "")
    return bool(
        context is not None
        and context.entry_point == "integration.operation.invoke"
        and context.actor_type == "integration-agent"
        and context.actor_id == caller_id
        and context.client_id == caller_id
        and caller_id.startswith("telegram:")
        and context.project_id == project_id
        and context.tenant_id == tenant_id
    )


class ImageQAIntegration:
    operation_schemas = {
        "evaluate_asset": _schema({
            "asset_id": _ASSET_ID, "version_id": _VERSION_ID,
            "run_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "brief": _BRIEF, "evidence": _EVIDENCE, "style": _STYLE,
        }, ["asset_id", "version_id", "run_id", "brief"], capability="media:create", read_only=False,
            description="Evaluate a library source image with deterministic checks and one capped vision call.",
            output=_result_output(SOURCE_WEIGHTS)),
        "evaluate_thumbnail": _schema({
            "asset_id": _ASSET_ID, "version_id": _VERSION_ID,
            "media_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "concept": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,31}$"},
            "run_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "brief": _BRIEF, "evidence": _EVIDENCE, "style": _STYLE,
        }, ["asset_id", "media_id", "concept", "run_id", "brief"], capability="media:create", read_only=False,
            description="Evaluate a managed thumbnail with the mobile-clarity rubric.",
            output=_result_output(THUMBNAIL_WEIGHTS)),
        "calibration_status": _schema({}, [], capability="media:read", read_only=True,
            description="Read whether visual-qa@1 calibration permits gate mode."),
        # Telegram's built-in review callback actor has media:read. This operation changes only its review annotation.
        "record_human_review": _schema({
            "review_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "asset_id": _ASSET_ID,
            "asset_version_id": {"anyOf": [_VERSION_ID, {"type": "null"}]},
            "asset_sha256": _SHA256,
            "decision": {"type": "string", "enum": ["pass"]},
            "asset_sha256s": {"type": "array", "minItems": 1, "maxItems": 50, "items": _SHA256},
            "refusals": {"type": "array", "maxItems": 50, "items": {"type": "object", "additionalProperties": False,
                "required": ["asset_sha256", "feedback"], "properties": {
                    "asset_sha256": _SHA256, "feedback": {"type": "string", "maxLength": 1000}}}},
        }, ["review_id", "asset_id", "asset_sha256", "decision", "asset_sha256s"],
            capability="media:read", read_only=False,
            description="Save a human pass or refusal reason from the existing image review channel."),
    }

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *,
               invocation_context: Any = None) -> dict[str, Any]:
        project_id = str(getattr(sdk, "project_id", None) or "")
        if not project_id:
            raise PlatformValidationError("Image QA requires a bound project.")
        schema = self.operation_schemas.get(operation)
        if schema is None:
            raise PlatformValidationError("Unsupported image QA operation.")
        # Check the declared capability before constructing services or reading the platform store.
        sdk._allow(str(schema["caller_capability"]), project_id=project_id)
        tenant_id = str(getattr(sdk, "tenant_id", None) or "ten_default")
        if operation == "record_human_review" and not _is_review_callback(sdk, project_id, tenant_id):
            raise PlatformValidationError("Human image overrides require the host-bound Telegram review callback.")
        service = ImageQA(sdk._media.store, tenant_id)
        if operation == "calibration_status":
            return service.calibration_status()
        if operation == "record_human_review":
            return service.record_human_review(
                project_id, payload["asset_id"], payload.get("asset_version_id"), payload["review_id"],
                payload["asset_sha256"], decision=payload["decision"],
                asset_sha256s=payload["asset_sha256s"], refusals=payload.get("refusals", []),
                reviewer=str(getattr(sdk.caller, "name", "human reviewer") or "human reviewer"),
            )

        library = AssetLibrary(sdk._media.store, tenant_id, media_root=managed_media_root())
        asset = library.get(project_id, payload["asset_id"])
        version_id = payload.get("version_id")
        versions = asset["versions"]
        if operation == "evaluate_asset":
            version = next((item for item in versions if item["version_id"] == version_id), None)
            if version is None:
                raise PlatformNotFoundError("Asset version was not found in this project.")
            media_id = str(version["media_id"])
        else:
            if version_id and not any(item["version_id"] == version_id for item in versions):
                raise PlatformNotFoundError("Asset version was not found in this project.")
            media_id = str(payload["media_id"])
        style = dict(payload.get("style") or {})
        if asset["asset"].get("kind") == "illustration":
            style.setdefault("kind", "illustration")
        media = self._read_image(sdk, project_id, media_id)
        return service.evaluate(
            project_id, payload["asset_id"], version_id, payload["brief"], payload.get("evidence") or {},
            style, item_budget={"run_id": payload["run_id"]},
            image_bytes=media["bytes"], mime=media["mime"], media_id=media_id,
            media_sha256=media["sha256"], media_path=media["path"],
            thumbnail_concept=payload.get("concept") if operation == "evaluate_thumbnail" else None,
        )

    @staticmethod
    def _read_image(sdk: Any, project_id: str, media_id: str) -> dict[str, Any]:
        # Managed media reads also authorize media:read and never fetch external URLs.
        sdk._allow("media:read", project_id=project_id)
        record = sdk._media.get(media_id)
        if str(record.get("project_id") or "") != project_id:
            raise PlatformNotFoundError("Managed media was not found in this project.")
        mime = str(record.get("content_type") or "").split(";", 1)[0].strip().lower()
        if mime.startswith("video/"):
            raise PlatformValidationError("Video and render-extracted frames are not accepted.")
        if mime not in ALLOWED_MIMES:
            raise PlatformValidationError("Only PNG, JPEG, WebP, or SVG managed images are accepted.")
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        if not metadata and isinstance(record.get("metadata_json"), str):
            try:
                metadata = json.loads(record["metadata_json"] or "{}")
            except ValueError as exc:
                raise PlatformValidationError("Managed image metadata is invalid.") from exc
        if not isinstance(metadata, dict):
            raise PlatformValidationError("Managed image metadata is invalid.")

        source_values: list[str] = []
        extracted = False
        source_keys = {"source", "source_stage", "stage", "origin", "source_type", "provenance",
                       "provenance_stage", "transfer"}

        def inspect(value: Any, key: str = "") -> None:
            nonlocal extracted
            normalized_key = key.casefold().replace("-", "_")
            if isinstance(value, dict):
                if normalized_key in source_keys:
                    for marker_key in ("kind", "stage", "source", "source_type", "origin", "provenance_stage", "transfer"):
                        marker = value.get(marker_key)
                        if isinstance(marker, str):
                            source_values.append(marker.casefold().replace("-", "_").replace(" ", "_"))
                for name, child in value.items():
                    inspect(child, str(name))
            elif normalized_key in {"extracted_from_render", "render_extracted", "is_render_frame", "video_frame"} and value is True:
                extracted = True
            elif normalized_key in source_keys:
                entries = value if isinstance(value, list) else [value]
                source_values.extend(str(entry).casefold().replace("-", "_").replace(" ", "_") for entry in entries)
            if isinstance(value, str):
                marker = value.casefold().replace("-", "_").replace(" ", "_")
                if ("render" in marker and ("frame" in marker or "extract" in marker)) or "video_frame" in marker:
                    extracted = True

        inspect(metadata)
        if extracted:
            raise PlatformValidationError("Images extracted from rendered video are not accepted.")
        if source_values:
            allowed_sources = ("upload", "uploaded", "mcp_upload", "managed_upload", "asset_search",
                               "asset_library", "library", "thumbnail")
            if any(not any(value == allowed or value.startswith(allowed + "_") for allowed in allowed_sources)
                   for value in source_values):
                raise PlatformValidationError("Image provenance is not an uploaded, asset-search, library, or thumbnail source.")
        # invoke() has already resolved this media through the project-scoped asset library.
        # If explicit source fields are absent, only that registered library/thumbnail
        # stage plus the managed-byte and SHA checks below authorizes the image.
        digest = str(metadata.get("sha256") or "")
        stored_as = str(metadata.get("stored_as") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not stored_as or Path(stored_as).name != stored_as:
            raise PlatformValidationError("Only existing managed image media with a valid SHA-256 can be evaluated.")
        body = sdk.media.read_managed(media_id, max_bytes=MAX_IMAGE_BYTES)
        if hashlib.sha256(body).hexdigest() != digest or (type(metadata.get("bytes")) is int and metadata["bytes"] != len(body)):
            raise PlatformValidationError("Managed image bytes differ from the platform media record.")
        path = IntegrationMediaTransferService(temp_dir=managed_media_root()).resolve_managed_path(stored_as)
        if not path.is_file():
            raise PlatformNotFoundError("Managed image bytes were not found.")
        return {"bytes": body, "mime": mime, "sha256": digest, "path": path}
