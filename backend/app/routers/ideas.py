"""Dashboard API of ideas: from a sentence to an app or a line. Members read, administrators change."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.security import require_project_role
from app.services import ideas_starters
from app.services.ideas import Ideas
from app.services.platform_services import PlatformNotFoundError, PlatformServiceError, PlatformValidationError

router = APIRouter(prefix="/api/ideas", tags=["ideas"])
_MEMBER = require_project_role("viewer")
_ADMIN = require_project_role("admin")


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewIdea(StrictRequest):
    text: str = Field(min_length=3, max_length=4000)
    # A ready-made product that the person chose, when they did not leave that to Lynewright.
    starter: str = Field(default="", max_length=80)
    answers: dict[str, Any] = Field(default_factory=dict)


class Answers(StrictRequest):
    answers: dict[str, Any]


class Change(StrictRequest):
    text: str = Field(min_length=3, max_length=4000)


class Accept(StrictRequest):
    # The proposal that the person saw. With it, a proposal that changed in the meantime is refused.
    proposal_sha256: str = Field(default="", pattern=r"^([a-f0-9]{64})?$")
    # The exact files of the app in it.
    source_sha256: str = Field(default="", pattern=r"^([a-f0-9]{64})?$")


def _error(exc: PlatformServiceError) -> HTTPException:
    status = 404 if isinstance(exc, PlatformNotFoundError) else 422 if isinstance(exc, PlatformValidationError) else 409
    return HTTPException(status, detail=str(exc))


def _ideas(context: dict[str, Any]) -> tuple[Ideas, dict[str, str]]:
    return Ideas(tenant_id=str(context["tenant_id"])), {"project_id": str(context["project_id"])}


def _by(context: dict[str, Any]) -> str:
    return f"user:{context.get('user_id') or 'administrator'}"


@router.get("/starters")
def list_starters(context: dict = Depends(_MEMBER)):
    """Ready-made apps, and ready-made lines apart from them: a line is made through an idea and not through /api/apps."""
    found = ideas_starters.starters()
    return {"starters": [item for item in found if item["kind"] == "app"], "lines": [item for item in found if item["kind"] == "line"]}


@router.get("")
def list_ideas(context: dict = Depends(_MEMBER)):
    service, project = _ideas(context)
    return service.list(**project)


@router.post("", status_code=201)
def start_idea(payload: NewIdea, context: dict = Depends(_ADMIN)):
    service, project = _ideas(context)
    try:
        return service.start(text=payload.text, starter=payload.starter, answers=payload.answers, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.get("/{idea_id}")
def get_idea(idea_id: str, context: dict = Depends(_MEMBER)):
    service, project = _ideas(context)
    try:
        return service.get(idea_id, **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/{idea_id}/answer")
def answer_idea(idea_id: str, payload: Answers, context: dict = Depends(_ADMIN)):
    service, project = _ideas(context)
    try:
        return service.answer(idea_id, answers=payload.answers, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/{idea_id}/change")
def change_idea(idea_id: str, payload: Change, context: dict = Depends(_ADMIN)):
    service, project = _ideas(context)
    try:
        return service.change(idea_id, text=payload.text, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/{idea_id}/accept")
def accept_idea(idea_id: str, payload: Accept, context: dict = Depends(_ADMIN)):
    service, project = _ideas(context)
    try:
        return service.accept(idea_id, proposal_sha256=payload.proposal_sha256, source_sha256=payload.source_sha256, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc
