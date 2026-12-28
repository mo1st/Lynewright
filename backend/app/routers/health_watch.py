"""Dashboard API of the health watch. Reading is for members; settings and muting are for administrators."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.security import require_admin_token, require_tenant_context
from app.services import health_watch
from app.services.platform_services import PlatformNotFoundError, PlatformServiceError

router = APIRouter(prefix="/api/health-watch", tags=["health-watch"])


class MuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: str = Field(min_length=1, max_length=64)
    # Empty: everything this check watches.
    target: str = Field(default="", max_length=200)
    # Left out: until it is unmuted.
    hours: int | None = Field(default=None, ge=1, le=8760)


class UnmuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: str = Field(min_length=1, max_length=64)
    target: str = Field(default="", max_length=200)


def _actor(user: dict[str, Any]) -> str:
    return str(user.get("username") or user.get("email") or user.get("id") or "admin")


def _error(exc: PlatformServiceError) -> HTTPException:
    return HTTPException(status_code=404 if isinstance(exc, PlatformNotFoundError) else 400, detail=exc.message)


@router.get("")
def read_health(verbose: bool = False, context: dict[str, Any] = Depends(require_tenant_context)) -> dict[str, Any]:
    """The stored state: ``ok``, one sentence, what needs a person, and every check."""
    return health_watch.health_status(str(context["tenant_id"]), verbose=verbose)


@router.get("/settings")
def read_settings(_: dict[str, Any] = Depends(require_admin_token)) -> dict[str, Any]:
    return health_watch.settings_view()


@router.put("/settings")
def write_settings(payload: dict[str, Any] = Body(...), user: dict[str, Any] = Depends(require_admin_token)) -> dict[str, Any]:
    """Change only what is sent; ``null`` restores a default. Applies from the next look, no restart."""
    try:
        return health_watch.save_settings(payload, actor=_actor(user))
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/mute")
def mute(payload: MuteRequest, user: dict[str, Any] = Depends(require_admin_token)) -> dict[str, Any]:
    try:
        return {"muted": health_watch.mute(payload.check_id, payload.target, hours=payload.hours, actor=_actor(user))}
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/unmute")
def unmute(payload: UnmuteRequest, user: dict[str, Any] = Depends(require_admin_token)) -> dict[str, Any]:
    return {"muted": health_watch.unmute(payload.check_id, payload.target, actor=_actor(user))}


__all__ = ["router"]
