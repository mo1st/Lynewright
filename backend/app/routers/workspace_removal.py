"""Admin removal of a project workspace (plan, then apply with the plan id)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.security import require_tenant_role
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError,
)
from app.services.workspace_removal import WorkspaceRemoval

router = APIRouter(prefix="/api/projects/{project_id}/workspaces", tags=["workspaces"])
_ADMIN = require_tenant_role("admin")


class WorkspaceRemoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")


def _service(context: dict[str, Any]) -> WorkspaceRemoval:
    return WorkspaceRemoval(PlatformStore(), tenant_id=str(context["tenant_id"]))


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, PlatformNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, PlatformConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/{workspace_id}/removal-plan")
def workspace_removal_plan(project_id: str, workspace_id: str, context: dict[str, Any] = Depends(_ADMIN)) -> dict[str, Any]:
    """Read-only: what removing this workspace would delete."""
    try:
        return _service(context).plan_removal(workspace_id, project_id)
    except (PlatformValidationError, PlatformNotFoundError, PlatformConflictError) as exc:
        raise _http(exc) from exc


@router.post("/{workspace_id}/remove")
def workspace_remove(project_id: str, workspace_id: str, payload: WorkspaceRemoveRequest,
                     context: dict[str, Any] = Depends(_ADMIN)) -> dict[str, Any]:
    """Remove exactly the workspace described by ``plan_id``."""
    try:
        return _service(context).remove(workspace_id, payload.plan_id, project_id)
    except (PlatformValidationError, PlatformNotFoundError, PlatformConflictError) as exc:
        raise _http(exc) from exc


__all__ = ["router"]
