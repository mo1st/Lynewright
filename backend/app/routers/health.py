from __future__ import annotations

from fastapi import APIRouter, Request


router = APIRouter(tags=["health"])


@router.get("/health")
@router.get("/api/health", include_in_schema=False)
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/background", include_in_schema=False)
def background_health():
    """Liveness of the in-process loops and the job worker.

    ``/health`` only says the web process answers; this says the work behind it
    is still moving. It returns 503 when a loop has stopped passing or the job
    worker is failed or offline, so a monitor can tell the two apart.
    """
    from fastapi.responses import JSONResponse

    from app.config import get_settings
    from app.workers.loop_supervision import loop_liveness

    settings = get_settings()
    loops = loop_liveness()
    worker_status = "disabled"
    if settings.runtime_worker_enabled and settings.runtime_worker_mode != "disabled":
        try:
            from app.services.job_queue import DatabaseRuntimeJobQueue

            worker_status = str(DatabaseRuntimeJobQueue().health().get("overall_status") or "unknown")
        except Exception as exc:
            worker_status = f"unavailable: {type(exc).__name__}"
    worker_ok = worker_status in {"disabled", "online", "degraded", "restarting", "starting"}
    healthy = bool(loops["alive"]) and worker_ok
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "failing", "job_worker": worker_status, **loops},
    )


@router.get("/health/managed-readiness", include_in_schema=False)
def managed_readiness(request: Request):
    from app.managed_readiness import challenge
    return challenge(request, "api")


@router.get("/health/private-release", include_in_schema=False)
def private_release(request: Request):
    from app.private_release_identity import private_database_identity
    return private_database_identity(request)

