"""Bearer-authenticated HTTP protocol for isolated integration runners."""
from __future__ import annotations

import asyncio
import os
import re
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.services import integration_host
from app.services.integration_media_transfer import managed_media_root
from app.services.integration_runner import CLAIM_PROBE, IntegrationRunnerService
from app.services.integration_worker_invocations import IntegrationWorkerInvocationStore
from app.services.managed_uploads import write_upload_stream
from app.services.platform_services import (
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformServiceError,
    PlatformStore,
    PlatformValidationError,
)
from app.services.work_watch import claim_with_wait, watcher_for


router = APIRouter(prefix="/api/runner/v1", tags=["integration-runners"])


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClaimRequest(_Request):
    wait_seconds: float = Field(default=15, ge=0, le=30)


class ReadyRequest(_Request):
    deployment_id: str = Field(pattern=r"^dep_[a-f0-9]{32}$")
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    loaded_contracts: list[str] = Field(min_length=1, max_length=128)


class SDKCallRequest(_Request):
    call_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    method: str = Field(max_length=80)
    params: dict[str, Any] = Field(max_length=8)


class CompleteRequest(_Request):
    claim_token: str = Field(min_length=20, max_length=200)
    result: Any


class FailRequest(_Request):
    claim_token: str = Field(min_length=20, max_length=200)
    error_code: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,79}$")


def _service(identity: dict[str, str] | None = None) -> IntegrationRunnerService:
    return IntegrationRunnerService(
        integration_host.store,
        tenant_id=str((identity or {}).get("tenant_id") or "ten_default"),
    )


def _identity(authorization: str | None = Header(default=None)) -> dict[str, str]:
    scheme, _, value = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise HTTPException(status_code=401, detail="Runner bearer token required.")
    identity = _service().authenticate(value.strip())
    if identity is None:
        raise HTTPException(status_code=401, detail="Runner token is invalid or revoked.")
    return identity


def _raise(exc: Exception) -> None:
    if isinstance(exc, PlatformNotFoundError):
        raise HTTPException(status_code=404, detail="Runner resource was not found.") from exc
    if isinstance(exc, PlatformValidationError):
        raise HTTPException(status_code=422, detail=exc.message) from exc
    if isinstance(exc, PlatformOperationError):
        message = exc.message
        status = 403 if "scope" in message.lower() or "claimed by this token" in message.lower() else 409
        raise HTTPException(status_code=status, detail=message) from exc
    if isinstance(exc, PlatformServiceError):
        raise HTTPException(status_code=409, detail=exc.message) from exc
    raise exc


@router.post("/ready")
def ready(payload: ReadyRequest, identity: dict[str, str] = Depends(_identity)) -> dict:
    from app.services.integration_deployments import IntegrationDeployments, manifest_hash
    from app.services.integration_registry import IntegrationRegistry
    service = IntegrationDeployments(integration_host.store, tenant_id=identity["tenant_id"])
    try:
        integration = IntegrationRegistry(integration_host.store, tenant_id=identity["tenant_id"]).get(identity["integration_id"])
        digest = manifest_hash(integration["manifest"])
        expected = sorted({item["contract"] for item in integration["manifest"].get("provides", [])})
        if digest != payload.manifest_sha256 or sorted(payload.loaded_contracts) != expected:
            raise PlatformValidationError("Runner loaded manifest does not match this installed adapter.")
        import time
        with integration_host.store.connection() as db:
            service.schema(db)
            row = service._row(db, payload.deployment_id)
            if row["runner_id"] != identity["runner_id"] or row["integration_id"] != identity["integration_id"] or row["state"] not in {"deploying","awaiting_readiness","ready"}:
                raise PlatformNotFoundError("Deployment readiness is outside this runner's scope.")
            import json
            if json.loads(row["intent_json"])["manifest_sha256"] != digest:
                raise PlatformValidationError("Deployment manifest changed since approval.")
            db.execute("UPDATE integration_deployments SET ready_manifest=?,ready_at=? WHERE id=?",
                       (digest,time.time(),payload.deployment_id))
            db.commit()
        return {"manifest_loaded": True, "functional_execution_verified": False}
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.post("/claim")
async def claim(request: Request, payload: ClaimRequest, identity: dict[str, str] = Depends(_identity)) -> dict[str, Any]:
    service, loop = _service(identity), asyncio.get_running_loop()
    deadline = loop.time() + payload.wait_seconds
    try:
        if watcher_for(service.store) is None:  # No database file to watch: the service looks again and again.
            return {"invocation": await run_in_threadpool(service.claim, identity, wait_seconds=payload.wait_seconds)}
        invocation = await claim_with_wait(
            service.store, probe=CLAIM_PROBE, key=identity["runner_id"], wait_seconds=payload.wait_seconds,
            claim=lambda: service.claim(identity), disconnected=request.is_disconnected)
        if invocation is None and loop.time() < deadline:
            # The wait was refused or cut short. A runner asks again at once, so keep it from spinning.
            await asyncio.sleep(min(1.0, deadline - loop.time()))
        return {"invocation": invocation}
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.post("/invocations/{request_id}/sdk")
def sdk_call(request_id: str, payload: SDKCallRequest, identity: dict[str,str] = Depends(_identity)):
    from app.services.runner_sdk_proxy import proxy_sdk
    try:
        return proxy_sdk(_service(identity),identity,request_id=request_id,**payload.model_dump())
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.post("/{request_id}/complete")
def complete(
    request_id: str, payload: CompleteRequest, identity: dict[str, str] = Depends(_identity),
) -> dict[str, Any]:
    try:
        queue = IntegrationWorkerInvocationStore(
            integration_host.store, tenant_id=identity["tenant_id"],
        )
        result = queue.complete_for_runner(
            request_id, integration_id=identity["integration_id"],
            runner_id=identity["runner_id"], claim_token=payload.claim_token,
            result=payload.result,
        )
        if result["status"] != "succeeded":
            raise HTTPException(status_code=403, detail="Runner claim token is invalid or expired.")
        return {"request_id": request_id, "status": result["status"]}
    except HTTPException:
        raise
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.post("/{request_id}/fail")
def fail(
    request_id: str, payload: FailRequest, identity: dict[str, str] = Depends(_identity),
) -> dict[str, Any]:
    try:
        queue = IntegrationWorkerInvocationStore(
            integration_host.store, tenant_id=identity["tenant_id"],
        )
        result = queue.fail_for_runner(
            request_id, integration_id=identity["integration_id"],
            runner_id=identity["runner_id"], claim_token=payload.claim_token,
            error=f"Runner operation failed ({payload.error_code}).",
        )
        if result["status"] != "failed":
            raise HTTPException(status_code=403, detail="Runner claim token is invalid or expired.")
        return {"request_id": request_id, "status": result["status"]}
    except HTTPException:
        raise
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.post("/heartbeat")
def heartbeat(identity: dict[str, str] = Depends(_identity)) -> dict[str, Any]:
    try:
        return _service(identity).heartbeat(identity)
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.get("/invocations/{request_id}/media/{media_id}/link")
def get_media_link(
    request_id: str, media_id: str, ttl_seconds: int = 900,
    identity: dict[str, str] = Depends(_identity),
) -> dict[str, Any]:
    try:
        return _service(identity).media_link(
            identity, request_id=request_id, media_id=media_id, ttl_seconds=ttl_seconds,
        )
    except Exception as exc:
        _raise(exc)
    raise AssertionError("unreachable")


@router.post("/invocations/{request_id}/artifacts")
async def upload_artifact(
    request_id: str, request: Request, identity: dict[str, str] = Depends(_identity),
) -> dict[str, Any]:
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > 250_000_000:
        raise HTTPException(status_code=413, detail="Runner artifact exceeds the 250 MB limit.")
    name = request.headers.get("x-filename", "artifact")[:255]
    if not re.fullmatch(r"[A-Za-z0-9._ -]{1,255}", name):
        raise HTTPException(status_code=422, detail="Artifact filename contains unsupported characters.")
    content_type = request.headers.get("content-type", "application/octet-stream").split(";", 1)[0][:120]
    root = managed_media_root()
    staging = root / ".mcp-uploads"
    root.mkdir(parents=True, exist_ok=True)
    staging.mkdir(mode=0o700, exist_ok=True)
    if staging.is_symlink():
        raise HTTPException(status_code=500, detail="Runner artifact staging is unavailable.")
    staged = staging / f"upl_{secrets.token_hex(16)}.part"
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        expected_bytes = int(content_length) if content_length is not None and content_length.isdigit() else None
        try:
            await write_upload_stream(request.stream(), staged, expected_bytes=expected_bytes,
                                      max_bytes=250_000_000)
        except PlatformValidationError as exc:
            if "exceeds" in exc.message.lower():
                raise HTTPException(status_code=413, detail="Runner artifact exceeds the 250 MB limit.") from exc
            raise
        return _service(identity).upload_artifact(
            identity, request_id=request_id, body=staged, name=name, content_type=content_type,
        )
    except Exception as exc:
        _raise(exc)
    finally:
        staged.unlink(missing_ok=True)
    raise AssertionError("unreachable")


__all__ = ["router"]
