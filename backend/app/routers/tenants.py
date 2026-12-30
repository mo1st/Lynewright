from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.config import get_settings
from app.models.tenant import TenantCreate, TenantDefaultProject, TenantProjectCreate, TenantProjectRead, TenantRead
from app.security import require_tenant_context, require_tenant_role, require_user
from app.services.application_logging import log_event
from app.services.tenancy import (
    create_tenant, create_tenant_project, list_tenant_projects, list_user_tenants, set_default_project,
)

router = APIRouter(prefix="/api/tenants", tags=["tenants"])


@router.get("", response_model=list[TenantRead])
def read_tenants(user: dict = Depends(require_user)) -> list[dict]:
    return list_user_tenants(int(user.get("id", 0)), synthetic=bool(user.get("synthetic")))


@router.post("", response_model=TenantRead, status_code=status.HTTP_201_CREATED)
def add_tenant(payload: TenantCreate, user: dict = Depends(require_user)) -> dict:
    # Whoever makes a workspace becomes its owner, so this is not for every guest of the server.
    if user.get("role") != "admin" and not user.get("synthetic") and not get_settings().users_create_workspaces:
        raise HTTPException(status_code=403, detail="Only an administrator of this server can create a workspace.")
    try:
        return create_tenant(
            name=payload.name,
            slug=payload.slug,
            creator_user_id=None if user.get("synthetic") else int(user["id"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/{tenant_id}/projects", response_model=list[TenantProjectRead])
def read_projects(
    tenant_id: str,
    context: dict = Depends(require_tenant_context),
) -> list[dict]:
    if context["tenant_id"] != tenant_id:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    return list_tenant_projects(tenant_id)


@router.post(
    "/{tenant_id}/projects",
    response_model=TenantProjectRead,
    status_code=status.HTTP_201_CREATED,
)
def add_project(
    tenant_id: str,
    payload: TenantProjectCreate,
    context: dict = Depends(require_tenant_role("admin")),
) -> dict:
    if context["tenant_id"] != tenant_id:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    try:
        return create_tenant_project(
            tenant_id=tenant_id,
            name=payload.name,
            project_id=payload.project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/{tenant_id}/default-project")
def choose_default_project(
    tenant_id: str,
    payload: TenantDefaultProject,
    context: dict = Depends(require_tenant_role("admin")),
) -> dict:
    """Choose the project for assistant requests that name none. An empty choice uses the oldest project."""
    if context["tenant_id"] != tenant_id:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    try:
        result = set_default_project(tenant_id=tenant_id, project_id=payload.project_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="That project was not found or is archived.") from exc
    log_event(
        level="info", category="settings", source="tenants.default_project",
        message="The default project was changed.", tenant_id=tenant_id,
        details={"preferred_project_id": payload.project_id, "user_id": int(context["user_id"])},
        request_path="/api/tenants/{id}/default-project",
    )
    return result
