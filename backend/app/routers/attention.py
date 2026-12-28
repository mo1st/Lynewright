"""One light read for the dashboard: what needs a person now, in every project of the workspace."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.security import require_tenant_context, require_tenant_role
from app.services.attention import AttentionService
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformValidationError,
)
from app.services.tenancy import require_project_in_tenant

router = APIRouter(prefix="/api/attention", tags=["attention"])
_READ = require_tenant_context
_WRITE = require_tenant_role("editor")
RunStatus = Literal["", "queued", "running", "waiting", "held", "failed", "done", "done_with_errors", "cancelled", "rejected"]


def _service(context: dict[str, Any]) -> AttentionService:
    return AttentionService(tenant_id=str(context["tenant_id"]), user_id=str(context.get("user_id") or ""))


def _project(context: dict[str, Any], project_id: str) -> str:
    value = project_id.strip()
    if value:
        try:
            require_project_in_tenant(tenant_id=str(context["tenant_id"]), project_id=value)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Project was not found.") from exc
    return value


def _refused(exc: Exception) -> HTTPException:
    code = {PlatformNotFoundError: 404, PlatformConflictError: 409, PlatformValidationError: 400, PlatformOperationError: 409}
    return HTTPException(status_code=code.get(type(exc), 500), detail=str(exc))


_REFUSALS = (PlatformNotFoundError, PlatformConflictError, PlatformValidationError, PlatformOperationError)


@router.get("")
def overview(since: float | None = Query(default=None, ge=0), context: dict[str, Any] = Depends(_READ)) -> dict[str, Any]:
    """``since`` is when the reader's day began, so "today" means their day and not the server's."""
    return _service(context).summary(since=since)


@router.get("/runs")
def list_runs(
    project_id: str = Query(default="", max_length=160), line_id: str = Query(default="", max_length=160),
    run_status: RunStatus = Query(default="", alias="status"), limit: int = Query(default=30, ge=1, le=300),
    context: dict[str, Any] = Depends(_READ),
) -> dict[str, Any]:
    return _service(context).runs(project_id=_project(context, project_id), line_id=line_id, status=run_status, limit=limit)


@router.get("/lines")
def list_lines(project_id: str = Query(min_length=1, max_length=160), context: dict[str, Any] = Depends(_READ)) -> dict[str, Any]:
    return _service(context).lines(project_id=_project(context, project_id))


@router.get("/runs/{run_id}")
def read_run(run_id: str, context: dict[str, Any] = Depends(_READ)) -> dict[str, Any]:
    try:
        return _service(context).run(run_id)
    except _REFUSALS as exc:
        raise _refused(exc) from exc


@router.post("/runs/{run_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
def dismiss(run_id: str, context: dict[str, Any] = Depends(_WRITE)) -> None:
    try:
        _service(context).dismiss(run_id)
    except _REFUSALS as exc:
        raise _refused(exc) from exc


@router.post("/runs/{run_id}/remind")
def remind(run_id: str, context: dict[str, Any] = Depends(_WRITE)) -> dict[str, str]:
    """Send a reminder to the chat that holds the question. It never answers the question."""
    try:
        return _service(context).remind(run_id)
    except _REFUSALS as exc:
        raise _refused(exc) from exc


@router.post("/runs/{run_id}/restart", status_code=status.HTTP_202_ACCEPTED)
def restart(run_id: str, context: dict[str, Any] = Depends(_WRITE)) -> dict[str, Any]:
    try:
        return _service(context).restart(run_id, actor=context)
    except _REFUSALS as exc:
        raise _refused(exc) from exc
