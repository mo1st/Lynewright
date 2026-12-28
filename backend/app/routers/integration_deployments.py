"""Human deployment approval and separately authenticated worker transport."""
from __future__ import annotations
import os

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from execution_contracts import SourceBuildResult, SourceBuildWorkerCapabilities

from app.security import require_tenant_role
from app.services.integration_deployments import IntegrationDeployments
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError
from app.services.work_watch import claim_with_wait


router = APIRouter(tags=["integration-deployments"])
_ADMIN = require_tenant_role("admin")


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClaimWait(BaseModel):
    """Optional body of a worker claim. Workers that send nothing, or an empty
    object, get the immediate answer they always got."""
    model_config = ConfigDict(extra="ignore")
    wait_seconds: float = Field(default=0, ge=0)


def _wait(payload: ClaimWait | None) -> float:
    return payload.wait_seconds if payload is not None else 0.0


class Enroll(StrictRequest):
    name: str = Field(min_length=1, max_length=100)
    base_image: str = Field(min_length=1, max_length=2048)


class Preview(StrictRequest):
    installation_id: str = Field(pattern=r"^install_[a-f0-9]{32}$")
    worker_id: str = Field(pattern=r"^dw_[a-f0-9]{32}$")
    project_id: str = Field(min_length=1, max_length=256)


class Approve(StrictRequest):
    intent_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Observation(StrictRequest):
    image_id: str = Field(default="", max_length=71)
    error_code: str = Field(default="", pattern=r"^([a-z][a-z0-9_]{0,79})?$")
    recoverable: bool = False


class SupervisorBootstrap(StrictRequest):
    source_worker_id: str = Field(pattern=r"^dw_[a-f0-9]{32}$")
    target_tenant_id: str = Field(pattern=r"^ten_[a-f0-9]{16}$")
    target_project_id: str = Field(pattern=r"^prj_[a-f0-9]{16}$")
    claim_id: str = Field(pattern=r"^[a-f0-9]{48}$")


def _error(exc):
    if isinstance(exc, PlatformNotFoundError): return HTTPException(404, detail=str(exc))
    if isinstance(exc, PlatformConflictError): return HTTPException(409, detail=str(exc))
    if isinstance(exc, (PlatformValidationError, ValueError)): return HTTPException(422, detail=str(exc))
    return HTTPException(409, detail="Deployment request was refused; check worker enrollment, policy and source trust.")


def _service(context):
    return IntegrationDeployments(tenant_id=str(context["tenant_id"]))


def _worker(authorization: str | None = Header(default=None)):
    scheme, _, token = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, detail="Enrolled worker credential required.")
    try:
        identity = IntegrationDeployments().authenticate(token)
        return IntegrationDeployments(tenant_id=identity["tenant_id"]), identity
    except Exception as exc:
        raise HTTPException(401, detail="Deployment worker credential is invalid, revoked or unavailable.") from exc


def _still_enrolled(request: Request):
    """Repeat the credential check for a claim that waited: a worker revoked meanwhile gets 401."""
    return lambda: _worker(request.headers.get("authorization"))


@router.post("/api/deployments/workers")
def enroll(payload: Enroll, context: dict = Depends(_ADMIN)):
    try: return _service(context).enroll(**payload.model_dump())
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/deployments/workers")
def workers(context: dict = Depends(_ADMIN)):
    if os.getenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "").strip() != "1":
        return {"enabled": False, "workers": []}
    return {"workers": _service(context).workers()}


@router.post("/api/deployments/requests")
def preview(payload: Preview, context: dict = Depends(_ADMIN)):
    try:
        return _service(context).prepare(**payload.model_dump(), client_id="", actor=f"user:{context['user_id']}")
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/deployments/requests")
def requests(project_id: str = "", context: dict = Depends(_ADMIN)):
    if os.getenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "").strip() != "1":
        return {"enabled": False, "requests": []}
    service = _service(context)
    with service.store.connection() as db:
        service.schema(db)
        ids = [row["id"] for row in db.execute("SELECT id FROM integration_deployments WHERE tenant_id=? AND (?='' OR project_id=?) ORDER BY created_at DESC LIMIT 100", (service.tenant_id,project_id,project_id))]
    return {"enabled": True, "requests": [service.get(item) for item in ids]}


@router.get("/api/deployments/requests/{deployment_id}")
def status(deployment_id: str, context: dict = Depends(_ADMIN)):
    try: return _service(context).get(deployment_id)
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployments/requests/{deployment_id}/approve")
def approve(deployment_id: str, payload: Approve, context: dict = Depends(_ADMIN)):
    try:
        return _service(context).approve(deployment_id, intent_hash=payload.intent_hash, actor=f"user:{context['user_id']}")
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployments/workers/{worker_id}/revoke")
def revoke(worker_id: str, context: dict = Depends(_ADMIN)):
    try: return _service(context).revoke_worker(worker_id)
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/claim")
async def claim(request: Request, payload: ClaimWait | None = None, worker=Depends(_worker)):
    from app.services.integration_deployments import CLAIM_PROBE
    service, identity = worker
    try:
        return {"deployment": await claim_with_wait(
            service.store, probe=CLAIM_PROBE, key=identity["id"], wait_seconds=_wait(payload),
            claim=lambda: service.claim(identity), disconnected=request.is_disconnected, revalidate=_still_enrolled(request))}
    except HTTPException: raise
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/supervisor/bootstrap/claim")
def supervisor_claim(payload: SupervisorBootstrap, response: Response, worker=Depends(_worker)):
    service, identity = worker
    try:
        if payload.source_worker_id != identity["id"]:
            raise PlatformNotFoundError("No approved clean-workspace delegation exists for this worker and target.")
        response.headers["Cache-Control"] = "no-store"
        return IntegrationDeployments.claim_supervised_bootstrap(service.store, identity, **payload.model_dump(exclude={"source_worker_id"}))
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/supervisor/bootstrap/acknowledge")
def supervisor_acknowledge(payload: SupervisorBootstrap, response: Response, worker=Depends(_worker)):
    service, identity = worker
    try:
        if payload.source_worker_id != identity["id"]:
            raise PlatformNotFoundError("No approved clean-workspace delegation exists for this worker and target.")
        response.headers["Cache-Control"] = "no-store"
        return IntegrationDeployments.acknowledge_supervised_bootstrap(service.store, identity, **payload.model_dump(exclude={"source_worker_id"}))
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/deployer/v1/readiness")
def worker_readiness(worker=Depends(_worker)):
    service, identity = worker
    try:
        row = next((item for item in service.workers() if item["id"] == identity["id"]), None)
        if row is None: raise PlatformNotFoundError("Worker was not found in this scope.")
        return {key: row.get(key) for key in ("id", "enabled", "last_seen", "source_build_ready", "private_mcp_ready", "source_build_capabilities", "private_mcp_capabilities")}
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/deployer/v1/deployments/{deployment_id}/wheel")
def wheel(deployment_id: str, worker=Depends(_worker)):
    service, identity = worker
    try:
        path, intent = service.wheel(identity, deployment_id)
        return FileResponse(path, media_type="application/octet-stream", headers={"X-Content-SHA256": intent.wheel_sha256 or "", "Cache-Control": "no-store"})
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/deployments/{deployment_id}/observe")
def observe(deployment_id: str, payload: Observation, worker=Depends(_worker)):
    service, identity = worker
    try: return service.observe(identity, deployment_id, **payload.model_dump())
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/deployer/v1/deployments/{deployment_id}/lease")
def deployment_lease(deployment_id: str, worker=Depends(_worker)):
    service, identity = worker
    try: return service.check_lease(identity, deployment_id)
    except Exception as exc: raise _error(exc) from exc


class SourcePrepare(StrictRequest):
    draft_id: str = Field(pattern=r"^drf_[a-f0-9]{24}$")
    worker_id: str = Field(pattern=r"^dw_[a-f0-9]{32}$")
    project_id: str = Field(min_length=1, max_length=256)
    options: dict = Field(max_length=20)


class SourceApprove(Approve):
    project_id: str = Field(min_length=1, max_length=256)


class SourceLease(StrictRequest):
    lease_id: str = Field(pattern=r"^[a-f0-9]{48}$")


class SourceCompletion(SourceLease):
    result: SourceBuildResult


def _sources(worker):
    from app.services.source_builds import SourceBuilds
    deployments, identity = worker
    return SourceBuilds(deployments.store, tenant_id=identity["tenant_id"]), identity


@router.post("/api/source-builds")
def source_prepare(payload: SourcePrepare, context: dict = Depends(_ADMIN)):
    from app.services.source_builds import SourceBuilds
    try:
        return SourceBuilds(tenant_id=context["tenant_id"]).prepare(
            **payload.model_dump(), client_id="", actor=f"user:{context['user_id']}")
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/source-builds/{build_id}")
def source_get(build_id: str, project_id: str, context: dict = Depends(_ADMIN)):
    from app.services.source_builds import SourceBuilds
    try: return SourceBuilds(tenant_id=context["tenant_id"]).get(build_id, project_id=project_id)
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/source-builds/{build_id}/approve")
def source_approve(build_id: str, payload: SourceApprove, context: dict = Depends(_ADMIN)):
    from app.services.source_builds import SourceBuilds
    try: return SourceBuilds(tenant_id=context["tenant_id"]).approve(build_id, **payload.model_dump(), actor=f"user:{context['user_id']}")
    except Exception as exc: raise _error(exc) from exc


@router.delete("/api/source-builds/{build_id}")
def source_cancel(build_id: str, project_id: str, context: dict = Depends(_ADMIN)):
    from app.services.source_builds import SourceBuilds
    try: return SourceBuilds(tenant_id=context["tenant_id"]).cancel(build_id, project_id=project_id)
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-capabilities")
def source_capabilities(payload: SourceBuildWorkerCapabilities, worker=Depends(_worker)):
    try:
        service, identity = _sources(worker)
        return service.report_capabilities(identity, payload.model_dump(mode="json"))
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-builds/claim")
async def source_claim(request: Request, payload: ClaimWait | None = None, worker=Depends(_worker)):
    try:
        from app.services.source_builds import CLAIM_PROBE
        service, identity = _sources(worker)
        return {"build": await claim_with_wait(
            service.store, probe=CLAIM_PROBE, key=identity["id"], wait_seconds=_wait(payload),
            claim=lambda: service.claim(identity), disconnected=request.is_disconnected, revalidate=_still_enrolled(request))}
    except HTTPException: raise
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-builds/{build_id}/lease")
def source_lease(build_id: str, payload: SourceLease, worker=Depends(_worker)):
    try:
        service, identity = _sources(worker)
        row = service.lease(identity, build_id, payload.lease_id)
        return {"active": True, "lease_until": row["lease_until"]}
    except Exception as exc: raise _error(exc) from exc


@router.get("/api/deployer/v1/source-builds/{build_id}/artifacts/{kind}")
def source_artifact(build_id: str, kind: str, x_source_lease: str = Header(default=""), worker=Depends(_worker)):
    from execution_contracts import NodeMcpBuildIntent
    try:
        service, identity = _sources(worker)
        row = service.lease(identity, build_id, x_source_lease)
        intent = NodeMcpBuildIntent.model_validate_json(row["intent_json"])
        return FileResponse(service.artifact_path(intent, kind), media_type="application/octet-stream", headers={"Cache-Control": "no-store"})
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-builds/{build_id}/complete")
def source_complete(build_id: str, payload: SourceCompletion, worker=Depends(_worker)):
    try:
        service, identity = _sources(worker)
        return service.complete(identity, build_id, lease_id=payload.lease_id, result=payload.result.model_dump(mode="json"))
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-builds/{build_id}/release-complete")
def source_release_complete(build_id: str,payload: SourceLease,worker=Depends(_worker)):
    try:
        service,identity=_sources(worker)
        return service.complete_release(identity,build_id,**payload.model_dump())
    except Exception as exc: raise _error(exc) from exc


def _runtimes(worker):
    from app.services.source_runtimes import SourceRuntimes
    deployments, identity = worker
    return SourceRuntimes(deployments.store, tenant_id=identity["tenant_id"]), identity


@router.post("/api/deployer/v1/source-runtime-capabilities")
def runtime_capabilities(payload: dict, worker=Depends(_worker)):
    try:
        service, identity = _runtimes(worker)
        return service.report_capabilities(identity, payload)
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-runtimes/claim")
async def runtime_claim(request: Request, payload: ClaimWait | None = None, worker=Depends(_worker)):
    try:
        from app.services.source_runtimes import CLAIM_PROBE
        service, identity = _runtimes(worker)
        # The answer always lists the worker's runtimes; a wait ends early only for a
        # start or stop, and a wait that runs out answers with a fresh list.
        return {"runtimes": await claim_with_wait(
            service.store, probe=CLAIM_PROBE, key=identity["id"], wait_seconds=_wait(payload),
            claim=lambda: service.claim(identity), refresh_on_timeout=True,
            ready=lambda runtimes: any(item["action"] != "observe" for item in runtimes),
            disconnected=request.is_disconnected, revalidate=_still_enrolled(request))}
    except HTTPException: raise
    except Exception as exc: raise _error(exc) from exc


class RuntimeObservation(SourceLease):
    state: str = Field(pattern=r"^(running|stopped|needs_attention|failed)$")
    image_id: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    error_code: str = Field(default="", max_length=80, pattern=r"^(?:[a-z][a-z0-9_]{0,79})?$")
    error_detail: str = Field(default="", max_length=8192)
    capacity_held: bool | None = None


@router.post("/api/deployer/v1/source-runtimes/{runtime_id}/observe")
def runtime_observe(runtime_id: str, payload: RuntimeObservation, worker=Depends(_worker)):
    try:
        service, identity = _runtimes(worker)
        return service.observe(identity, runtime_id, **payload.model_dump())
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-runtimes/{runtime_id}/lease")
def runtime_lease(runtime_id: str, payload: SourceLease, worker=Depends(_worker)):
    try:
        service, identity = _runtimes(worker)
        return service.lease(identity,runtime_id,**payload.model_dump())
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-runtimes/{runtime_id}/recovery-lease")
def runtime_recovery_lease(runtime_id: str, payload: SourceLease, worker=Depends(_worker)):
    try:
        service, identity = _runtimes(worker)
        return service.check_lease(identity,runtime_id,**payload.model_dump())
    except Exception as exc: raise _error(exc) from exc


@router.post("/api/deployer/v1/source-mcp/claim")
async def private_mcp_claim(request: Request, payload: ClaimWait | None = None, worker=Depends(_worker)):
    try:
        from app.services.source_runtimes import RELAY_PROBE
        service, identity = _runtimes(worker)
        return {"request": await claim_with_wait(
            service.store, probe=RELAY_PROBE, key=identity["id"], wait_seconds=_wait(payload),
            claim=lambda: service.claim_request(identity), disconnected=request.is_disconnected, revalidate=_still_enrolled(request))}
    except HTTPException: raise
    except Exception as exc: raise _error(exc) from exc


class PrivateMCPResult(SourceLease):
    response: dict


@router.post("/api/deployer/v1/source-mcp/{request_id}/complete")
def private_mcp_complete(request_id: str, payload: PrivateMCPResult, worker=Depends(_worker)):
    try:
        service, identity = _runtimes(worker)
        return service.complete_request(identity, request_id, **payload.model_dump())
    except Exception as exc: raise _error(exc) from exc
