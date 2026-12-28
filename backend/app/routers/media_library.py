"""Admin media library with explicit removal for managed integration artifacts."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.security import require_tenant_role
from app.services.media_purge import remove_file_if_unused
from app.services.platform_services import (
    MediaService, PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError,
)

router = APIRouter(prefix="/api/media", tags=["media"])
_ADMIN = require_tenant_role("admin")


class MediaDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_media_id: str = Field(min_length=1, max_length=160)


class MediaPurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
    older_than_seconds: int = Field(default=0, ge=0, le=315_360_000)
    limit: int = Field(default=500, ge=1, le=10_000)


def _service(context: dict[str, Any]) -> MediaService:
    return MediaService(PlatformStore(), tenant_id=str(context["tenant_id"]))


@router.get("")
def list_media(context: dict[str, Any] = Depends(_ADMIN)) -> dict[str, Any]:
    items = _service(context).list()
    safe = []
    for item in items:
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        safe.append({
            "id": str(item["id"]), "name": str(item.get("name") or ""),
            "content_type": str(item.get("content_type") or ""),
            "project_id": str(item.get("project_id") or ""),
            "created_at": str(item.get("created_at") or ""),
            "bytes": int(metadata.get("size_bytes") or metadata.get("bytes") or 0),
            "integration_id": str(metadata.get("integration_id") or ""),
        })
    return {"items": safe}


# Fixed paths are declared before "/{media_id}" so they can never be read as a media id.
@router.get("/purge-plan")
def media_purge_plan(
    older_than_seconds: int = Query(default=0, ge=0, le=315_360_000),
    limit: int = Query(default=500, ge=1, le=10_000),
    context: dict[str, Any] = Depends(_ADMIN),
) -> dict[str, Any]:
    """Read-only: files of soft-deleted media that an approved purge would remove."""
    try:
        return _service(context).plan_purge(older_than_seconds=older_than_seconds, limit=limit)
    except PlatformValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/purge")
def media_purge(payload: MediaPurgeRequest, context: dict[str, Any] = Depends(_ADMIN)) -> dict[str, Any]:
    """Remove exactly the files of the plan identified by ``plan_id``."""
    try:
        return _service(context).purge(
            plan_id=payload.plan_id, older_than_seconds=payload.older_than_seconds, limit=payload.limit)
    except PlatformValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PlatformConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.delete("/{media_id}")
def delete_media(
    media_id: str,
    payload: MediaDeleteRequest,
    context: dict[str, Any] = Depends(_ADMIN),
) -> dict[str, Any]:
    service = _service(context)
    if payload.confirm_media_id != media_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Type the media id to confirm removal.")
    try:
        service.get(media_id)
        result = service.delete(media_id, confirm_media_id=media_id)
        # Content-addressed files can be shared; only a file nothing else needs is removed.
        remove_file_if_unused(PlatformStore(), str(context["tenant_id"]), media_id)
        return result
    except PlatformNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PlatformConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


__all__ = ["router"]
