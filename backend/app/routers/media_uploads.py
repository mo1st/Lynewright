"""Dashboard-scoped upload sessions for the media panel."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.routers.media_library import _ADMIN
from app.services.managed_uploads import HTTPS_MAX_UPLOAD_BYTES, HTTPS_UPLOAD_CONTENT_TYPES, ManagedUploads
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError,
)
from app.services.tenancy import require_project_in_tenant

router = APIRouter(tags=["media"])


def _upload_policy() -> dict[str, Any]:
    return {
        "max_upload_bytes": HTTPS_MAX_UPLOAD_BYTES,
        "allowed_content_types": sorted(HTTPS_UPLOAD_CONTENT_TYPES),
    }


class MediaUploadCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    size: int = Field(strict=True, ge=0)
    content_type: str = Field(min_length=1, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=128)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@router.get("/api/media/uploads/policy")
def read_media_upload_policy(context: dict[str, Any] = Depends(_ADMIN)) -> dict[str, Any]:
    return _upload_policy()


def _project(tenant_id: str, project_id: str) -> None:
    try:
        require_project_in_tenant(tenant_id=tenant_id, project_id=project_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Project not found.") from exc


def _session_row(store: PlatformStore, tenant_id: str, project_id: str, upload_id: str):
    _project(tenant_id, project_id)
    with store.connection() as db:
        row = db.execute(
            "SELECT * FROM managed_upload_sessions WHERE id=? AND tenant_id=? AND project_id=?",
            (upload_id, tenant_id, project_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Upload not found.")
    return row


def _service_error(exc: Exception) -> None:
    if isinstance(exc, PlatformNotFoundError):
        code = 404
    elif isinstance(exc, PlatformConflictError):
        code = 409
    else:
        code = 422
    raise HTTPException(status_code=code, detail=str(exc)) from exc


@router.post("/api/projects/{project_id}/media/uploads")
def begin_media_upload(
    project_id: str,
    payload: MediaUploadCreate,
    context: dict[str, Any] = Depends(_ADMIN),
) -> dict[str, Any]:
    tenant_id = str(context["tenant_id"])
    _project(tenant_id, project_id)
    store = PlatformStore()
    service = ManagedUploads(store, tenant_id, project_id, f"dashboard\x1f{context['user_id']}")
    try:
        session = service.begin(
            name=payload.name, size=payload.size, sha256=payload.sha256,
            content_type=payload.content_type, idempotency_key=payload.idempotency_key,
            transport="https",
        )
        token, expires_in = service.issue_grant(session["id"])
    except (PlatformNotFoundError, PlatformConflictError, PlatformValidationError) as exc:
        _service_error(exc)
    return {**session, **_upload_policy(), "put_path": f"/api/media/u/{token}", "expires_in_seconds": expires_in}


@router.post("/api/projects/{project_id}/media/uploads/{upload_id}/grant")
def grant_media_upload(
    project_id: str,
    upload_id: str,
    context: dict[str, Any] = Depends(_ADMIN),
) -> dict[str, Any]:
    tenant_id = str(context["tenant_id"])
    store = PlatformStore()
    row = _session_row(store, tenant_id, project_id, upload_id)
    service = ManagedUploads(store, tenant_id, project_id, str(row["subject"]))
    try:
        token, expires_in = service.issue_grant(upload_id)
    except (PlatformNotFoundError, PlatformConflictError, PlatformValidationError) as exc:
        _service_error(exc)
    return {"put_path": f"/api/media/u/{token}", "expires_in_seconds": expires_in}


@router.get("/api/projects/{project_id}/media/uploads/{upload_id}")
def read_media_upload(
    project_id: str,
    upload_id: str,
    context: dict[str, Any] = Depends(_ADMIN),
) -> dict[str, Any]:
    row = _session_row(PlatformStore(), str(context["tenant_id"]), project_id, upload_id)
    result = ManagedUploads._view(row)
    if row["state"] != "completed":
        result.pop("media_id", None)
        result.pop("sha256", None)
    return {**result, **_upload_policy()}
