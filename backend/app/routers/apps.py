"""Dashboard API of apps, and the separately signed-in requests of the computers that run them."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from execution_contracts.apps import MAX_CALL_BYTES, SLUG, AppAnswer, AppHelperCapabilities, AppReport, AppWantedRequest

from app.security import require_project_role
from app.services.apps import Apps
from app.services.credential_access import is_server_admin
from app.services.apps_calls import CALL_PROBE, AppCalls
from app.services.apps_helpers import ORDER_PROBE, AppHelpers, setup_command
from app.services.apps_store import require_enabled
from app.services.platform_services import (
    PlatformNotFoundError, PlatformServiceError, PlatformStore, PlatformValidationError,
)
from app.services.work_watch import claim_with_wait

router = APIRouter(tags=["apps"])
_MEMBER = require_project_role("viewer")
_ADMIN = require_project_role("admin")
APP = r"^app_[a-f0-9]{24}$"
VERSION = r"^apv_[a-f0-9]{24}$"
HASH = r"^[a-f0-9]{64}$"


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateApp(StrictRequest):
    name: str = Field(min_length=1, max_length=80)
    about: str = Field(default="", max_length=2000)
    source: dict[str, Any]


class ChangeApp(StrictRequest):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    about: str | None = Field(default=None, max_length=2000)
    open_mode: Literal["private", "public", "closed"] | None = None


class ChangePlan(StrictRequest):
    # Parts of the plan, answers to its questions, or the commands of a command-line app.
    changes: dict[str, Any] = Field(default_factory=dict)
    answers: dict[str, Any] = Field(default_factory=dict)
    commands: list[dict[str, Any]] | None = Field(default=None, max_length=64)


class ChangeFiles(StrictRequest):
    # A file with null as its text is removed.
    files: dict[str, str | None] = Field(min_length=1)


class Approve(StrictRequest):
    version_id: str = Field(pattern=VERSION)
    plan_sha256: str = Field(pattern=HASH)
    source_sha256: str = Field(pattern=HASH)
    # What was on the page too: the commands, when the version has some already, and the computer. Empty when none was there.
    commands_sha256: str = Field(default="", pattern=f"{HASH}|^$")
    helper_id: str | None = Field(default=None, max_length=64)


class Rollback(StrictRequest):
    version_id: str = Field(pattern=VERSION)


class Remove(StrictRequest):
    remove_data: bool = False


class NewHelper(StrictRequest):
    name: str = Field(min_length=1, max_length=100)
    # Otherwise it runs only the apps of the project in which it is connected.
    all_projects: bool = False


class Wait(BaseModel):
    model_config = ConfigDict(extra="ignore")
    wait_seconds: float = Field(default=0, ge=0)


class Code(StrictRequest):
    code: str = Field(min_length=1, max_length=200)


class Lease(StrictRequest):
    lease_id: str = Field(min_length=1, max_length=64)


class Reports(StrictRequest):
    reports: list[AppReport] = Field(max_length=100)
    lease_id: str = Field(default="", max_length=64)


class Answer(StrictRequest):
    lease_id: str = Field(min_length=1, max_length=64)
    answer: AppAnswer


class Ticket(StrictRequest):
    slug: str = Field(pattern=SLUG)
    ticket: str = Field(default="", max_length=200)


def _error(exc: PlatformServiceError) -> HTTPException:
    status = 404 if isinstance(exc, PlatformNotFoundError) else 422 if isinstance(exc, PlatformValidationError) else 409
    return HTTPException(status, detail=str(exc))


def _apps(context: dict[str, Any]) -> tuple[Apps, dict[str, str]]:
    return Apps(tenant_id=str(context["tenant_id"]), server_admin=is_server_admin(context)), {"project_id": str(context["project_id"])}


def _by(context: dict[str, Any]) -> str:
    return f"user:{context.get('user_id') or 'administrator'}"


# ---- dashboard


@router.get("/api/apps/languages")
def languages(context: dict = Depends(_MEMBER)):
    service, _ = _apps(context)
    return {"languages": service.languages()}


@router.get("/api/apps/helpers")
def helpers(context: dict = Depends(_MEMBER)):
    service, project = _apps(context)
    return service.helpers(**project)


@router.post("/api/apps/helpers", status_code=201)
def add_helper(payload: NewHelper, response: Response, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        code = AppHelpers(service.store).enrol_code(tenant_id=service.tenant_id, name=payload.name, actor=_by(context),
                                                    project_id="" if payload.all_projects else project["project_id"])
    except PlatformServiceError as exc:
        raise _error(exc) from exc
    response.headers["Cache-Control"] = "no-store"
    return {"name": code["name"], "command": setup_command(code["code"]), "code": code["code"], "expires_at": code["expires_at"]}


@router.delete("/api/apps/helpers/{helper_id}")
def remove_helper(helper_id: str, context: dict = Depends(_ADMIN)):
    service, _ = _apps(context)
    try:
        return AppHelpers(service.store).revoke(helper_id, tenant_id=service.tenant_id)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.get("/api/apps")
def list_apps(context: dict = Depends(_MEMBER)):
    service, project = _apps(context)
    return service.list(**project)


@router.post("/api/apps", status_code=201)
def create_app(payload: CreateApp, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.create(name=payload.name, about=payload.about, source=payload.source, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.get("/api/apps/{app_id}")
def get_app(app_id: str, context: dict = Depends(_MEMBER)):
    service, project = _apps(context)
    try:
        return service.get(app_id, **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.put("/api/apps/{app_id}/settings")
def change_app(app_id: str, payload: ChangeApp, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.update(app_id, actor=_by(context), **payload.model_dump(), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.put("/api/apps/{app_id}/plan")
def change_plan(app_id: str, payload: ChangePlan, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.change_plan(app_id, changes=payload.changes, answers=payload.answers, commands=payload.commands,
                                   actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.get("/api/apps/{app_id}/files")
def read_files(app_id: str, path: list[str] = Query(default=[], max_length=400), version_id: str = Query(default="", max_length=64),
               context: dict = Depends(_MEMBER)):
    service, project = _apps(context)
    try:
        return service.read_files(app_id, paths=path or None, version_id=version_id, **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.put("/api/apps/{app_id}/files")
def write_files(app_id: str, payload: ChangeFiles, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.write_files(app_id, files=payload.files, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/api/apps/{app_id}/approve")
def approve(app_id: str, payload: Approve, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.approve(app_id, version_id=payload.version_id, plan_hash=payload.plan_sha256, source_hash=payload.source_sha256,
                               commands_hash=payload.commands_sha256, helper_id=payload.helper_id, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/api/apps/{app_id}/rollback")
def rollback(app_id: str, payload: Rollback, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.rollback(app_id, version_id=payload.version_id, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.get("/api/apps/{app_id}/logs")
def logs(app_id: str, lines: int = Query(default=200, ge=1, le=2000), context: dict = Depends(_MEMBER)):
    service, project = _apps(context)
    try:
        return service.logs(app_id, lines=lines, **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/api/apps/{app_id}/open")
def open_app(app_id: str, response: Response, context: dict = Depends(_MEMBER)):
    service, project = _apps(context)
    try:
        response.headers["Cache-Control"] = "no-store"
        return service.open(app_id, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/api/apps/{app_id}/connect")
def connect(app_id: str, context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.connect(app_id, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post("/api/apps/{app_id}/{action}")
def run(app_id: str, action: Literal["start", "stop", "restart"], context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return getattr(service, action)(app_id, actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.delete("/api/apps/{app_id}")
def delete_app(app_id: str, payload: Remove | None = Body(default=None), context: dict = Depends(_ADMIN)):
    service, project = _apps(context)
    try:
        return service.delete(app_id, remove_data=bool(payload and payload.remove_data), actor=_by(context), **project)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


# ---- the computers that run apps


_HELPER = "/api/app-helper/v1"
_NO_STORE = {"Cache-Control": "no-store"}


def _signed_in(authorization: str | None = Header(default=None)) -> dict[str, str]:
    scheme, _, token = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, detail="This computer has to sign in with its own token.")
    try:
        return AppHelpers().authenticate(token)
    except PlatformNotFoundError as exc:
        raise HTTPException(401, detail=str(exc)) from exc
    except PlatformServiceError as exc:
        # Switched off for now: the helper keeps its apps and asks again later.
        raise HTTPException(503, detail=str(exc), headers={"Retry-After": "60"}) from exc


def _still_signed_in(request: Request):
    """Repeated for a request that waited: a computer removed meanwhile gets no more work."""
    return lambda: _signed_in(request.headers.get("authorization"))


@router.post(f"{_HELPER}/enrol")
def enrol(payload: Code, response: Response):
    response.headers.update(_NO_STORE)
    try:
        require_enabled()
        return AppHelpers().enrol(payload.code)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post(f"{_HELPER}/capabilities")
def capabilities(payload: AppHelperCapabilities, helper: dict = Depends(_signed_in)):
    try:
        return AppHelpers().capabilities(helper, payload)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post(f"{_HELPER}/orders/claim")
async def claim_order(request: Request, response: Response, payload: Wait | None = None, helper: dict = Depends(_signed_in)):
    service = AppHelpers()
    response.headers.update(_NO_STORE)
    try:
        found = await claim_with_wait(
            service.store, probe=ORDER_PROBE, key=helper["id"], wait_seconds=payload.wait_seconds if payload else 0,
            claim=lambda: service.claim_order(helper), disconnected=request.is_disconnected, revalidate=_still_signed_in(request))
    except PlatformServiceError as exc:
        raise _error(exc) from exc
    return found or {"order": None, "lease_id": "", "lease_until": 0}


@router.post(f"{_HELPER}/orders/{{order_id}}/lease")
def renew_order(order_id: str, payload: Lease, helper: dict = Depends(_signed_in)):
    return AppHelpers().lease(helper, order_id, payload.lease_id)


@router.get(f"{_HELPER}/orders/{{order_id}}/source")
def order_source(order_id: str, x_app_lease: str = Header(default="", max_length=64), helper: dict = Depends(_signed_in)):
    try:
        path, sha256 = AppHelpers().source(helper, order_id, x_app_lease)
    except PlatformServiceError as exc:
        raise _error(exc) from exc
    return FileResponse(path, media_type="application/gzip", headers={"X-Content-SHA256": sha256, **_NO_STORE})


@router.post(f"{_HELPER}/orders/{{order_id}}/secrets")
def order_secrets(order_id: str, payload: Lease, response: Response, helper: dict = Depends(_signed_in)):
    response.headers.update(_NO_STORE)
    try:
        return AppHelpers().secrets(helper, order_id, payload.lease_id)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post(f"{_HELPER}/reports")
def reports(payload: Reports, helper: dict = Depends(_signed_in)):
    try:
        return AppHelpers().report(helper, payload.reports, payload.lease_id)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post(f"{_HELPER}/wanted")
def wanted(payload: AppWantedRequest | None = None, helper: dict = Depends(_signed_in)):
    return AppHelpers().wanted(helper, payload.visitors if payload else None)


@router.post(f"{_HELPER}/calls/claim")
async def claim_call(request: Request, response: Response, payload: Wait | None = None, helper: dict = Depends(_signed_in)):
    service = AppCalls(PlatformStore())
    response.headers.update(_NO_STORE)
    try:
        found = await claim_with_wait(
            service.store, probe=CALL_PROBE, key=helper["id"], wait_seconds=payload.wait_seconds if payload else 0,
            claim=lambda: service.claim(helper), disconnected=request.is_disconnected, revalidate=_still_signed_in(request))
    except PlatformServiceError as exc:
        raise _error(exc) from exc
    return found or {"call": None, "lease_id": ""}


@router.get(f"{_HELPER}/calls/{{call_id}}/body")
def call_body(call_id: str, x_app_lease: str = Header(default="", max_length=64), helper: dict = Depends(_signed_in)):
    try:
        return FileResponse(AppCalls().body(helper, call_id, x_app_lease), media_type="application/octet-stream", headers=_NO_STORE)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.put(f"{_HELPER}/calls/{{call_id}}/answer-body")
async def answer_body(call_id: str, request: Request, x_app_lease: str = Header(default="", max_length=64), helper: dict = Depends(_signed_in)):
    service, content = AppCalls(), bytearray()
    try:
        await run_in_threadpool(service.check_lease, helper, call_id, x_app_lease)
        async for part in request.stream():
            content += part
            if len(content) > MAX_CALL_BYTES:
                raise PlatformValidationError(f"An answer can have at most {MAX_CALL_BYTES // 1_000_000} MB.")
        return await run_in_threadpool(service.answer_body, helper, call_id, x_app_lease, bytes(content))
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post(f"{_HELPER}/calls/{{call_id}}/answer")
def answer(call_id: str, payload: Answer, helper: dict = Depends(_signed_in)):
    try:
        return AppCalls().answer(helper, call_id, payload.lease_id, payload.answer)
    except PlatformServiceError as exc:
        raise _error(exc) from exc


@router.post(f"{_HELPER}/tickets/check")
def check_ticket(payload: Ticket, helper: dict = Depends(_signed_in)):
    return AppHelpers().check_ticket(helper, slug=payload.slug, ticket=payload.ticket)
