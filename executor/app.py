"""Authenticated polling API for the independent execution service."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from execution_contracts import ArtifactAcknowledgement, ExecutionIntent, validate_relative_path

from .config import Settings
from .engine import ExecutionEngine, UnsupportedPolicy
from .journal import AdmissionRejected, IdempotencyConflict, JournalError
from .inputs import InputQuotaExceeded, InputRejected


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("lynewright.executor.api")

WAIT_REASON_HEADER = "X-Lynewright-Wait-Reason"


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings = Settings.from_env()
        engine = ExecutionEngine(settings)
        engine.validate_runtime()
        stop = threading.Event()
        worker = threading.Thread(target=engine.run_forever, args=(stop,), name="executor-recovery-worker", daemon=True)
        app.state.settings = settings
        app.state.engine = engine
        app.state.worker_stop = stop
        app.state.worker = worker
        worker.start()
        try:
            yield
        finally:
            stop.set()
            await asyncio.to_thread(worker.join, 15)

    app = FastAPI(
        title="Lynewright Executor",
        version="1.0.0",
        description="Private, scoped API for durable rootless execution jobs.",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    def get_runtime(request: Request) -> tuple[Settings, ExecutionEngine]:
        settings = getattr(request.app.state, "settings", None)
        engine = getattr(request.app.state, "engine", None)
        if settings is None or engine is None:
            raise HTTPException(status_code=503, detail="Executor is not ready.")
        return settings, engine

    def authenticate(request: Request, authorization: str | None) -> tuple[Settings, ExecutionEngine]:
        settings, engine = get_runtime(request)
        scheme, _, token = str(authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip(), settings.bearer_token):
            raise HTTPException(status_code=401, detail="Service authentication failed.", headers={"WWW-Authenticate": "Bearer"})
        return settings, engine

    @app.get("/healthz")
    def healthz(request: Request) -> dict[str, str]:
        get_runtime(request)
        return {"status": "ok"}

    @app.get("/v1/capabilities")
    def capabilities(request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        settings, _ = authenticate(request, authorization)
        return {
            "schema_version": 1,
            "service_status": "ready",
            "allowed_images": list(settings.allowed_images),
            "network_profiles": ["offline"],
            "input_artifact_transfer": True,
            "input_root": "/inputs",
            "input_mode": "read_only_managed_files",
            "input_retention_mode": "operator_cli_preview_then_apply",
            "scope": {"tenant_id": settings.scope.tenant_id, "project_id": settings.scope.project_id,
                      "integration_id": settings.scope.integration_id},
            "secret_profiles": [],
            "working_directory": "/work",
            "output_root": "/work",
            "artifact_path_format": "Paths relative to /work, never absolute paths. Required outputs must also be listed in required_paths.",
            "limits": {
                "cpu_millis": settings.max_cpu_millis,
                "memory_bytes": settings.max_memory_bytes,
                "process_limit": settings.max_processes,
                "workspace_bytes": settings.max_workspace_bytes,
                "log_bytes": settings.max_log_bytes,
                "wall_time_seconds": settings.max_wall_time_seconds,
                "max_files": settings.max_output_files,
                "max_file_bytes": settings.max_output_file_bytes,
                "max_total_bytes": settings.max_output_total_bytes,
                "max_concurrent_jobs": settings.max_concurrent_jobs,
                "max_input_file_bytes": settings.max_input_file_bytes,
                "max_input_total_bytes": settings.max_input_total_bytes,
                "max_input_files": 128,
                "max_input_storage_bytes": settings.max_input_storage_bytes,
                "max_input_storage_files": settings.max_input_storage_files,
            },
        }

    @app.put("/v1/inputs/{digest}")
    async def upload_input(digest: str, request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        settings, engine = authenticate(request, authorization)
        try:
            length = int(request.headers["content-length"])
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=411, detail="Input upload requires an exact Content-Length.") from exc
        if not 0 <= length <= settings.max_input_file_bytes:
            raise HTTPException(status_code=413, detail="Input upload exceeds the file limit.")
        upload = None
        try:
            # Lock acquisition is nonblocking; slow readers cannot queue
            # unbounded blocked threads behind another upload.
            upload = engine.inputs.begin(digest, length)
            async with asyncio.timeout(120):
                async for chunk in request.stream():
                    # Bounded local writes stay with this request so timeout
                    # cleanup cannot race a still-running writer thread.
                    upload.write(chunk)
            return upload.commit()
        except InputQuotaExceeded as exc:
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "5"}) from exc
        except InputRejected as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=408, detail="Input transfer timed out.") from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail="Input storage is unavailable.") from exc
        finally:
            if upload is not None:
                upload.close()

    @app.post("/v1/jobs")
    def submit(intent: ExecutionIntent, request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _, engine = authenticate(request, authorization)
        try:
            job, created = engine.submit(intent)
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AdmissionRejected as exc:
            raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "5"}) from exc
        except UnsupportedPolicy as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        status = engine.status(job["job_id"])
        if status is None:
            raise HTTPException(status_code=500, detail="Accepted job could not be read back.")
        return JSONResponse(status_code=202 if created else 200, content=status)

    @app.get("/v1/jobs/{job_id}")
    def status(job_id: str, request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _, engine = authenticate(request, authorization)
        value = engine.status(job_id)
        if value is None:
            raise HTTPException(status_code=404, detail="Execution job was not found.")
        # The status body is a closed contract; the reason a queued job is
        # held back travels as an optional header older clients ignore.
        held = engine.wait_reason(job_id)
        if held:
            return JSONResponse(content=value, headers={WAIT_REASON_HEADER: held})
        return value

    @app.get("/v1/jobs/{job_id}/result")
    def result(job_id: str, request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _, engine = authenticate(request, authorization)
        value = engine.result(job_id)
        if value is None:
            current = engine.status(job_id)
            if current is None:
                raise HTTPException(status_code=404, detail="Execution job was not found.")
            raise HTTPException(status_code=409, detail={"state": current["lifecycle"], "result": "not_ready"})
        return value

    @app.post("/v1/jobs/{job_id}/ack")
    def acknowledge(job_id: str, acknowledgement: ArtifactAcknowledgement, request: Request,
                    authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _, engine = authenticate(request, authorization)
        if acknowledgement.job_id != job_id:
            raise HTTPException(status_code=422, detail="Acknowledgement job ID does not match the request path.")
        try:
            value = engine.acknowledge(acknowledgement)
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JournalError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if value is None:
            raise HTTPException(status_code=404, detail="Execution job was not found.")
        return value

    @app.post("/v1/jobs/{job_id}/cancel")
    def cancel(job_id: str, request: Request, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _, engine = authenticate(request, authorization)
        value = engine.cancel(job_id)
        if value is None:
            raise HTTPException(status_code=404, detail="Execution job was not found.")
        return value

    @app.get("/v1/jobs/{job_id}/artifacts/{artifact_path:path}")
    def artifact(job_id: str, artifact_path: str, request: Request,
                 authorization: str | None = Header(default=None)) -> FileResponse:
        settings, engine = authenticate(request, authorization)
        try:
            validate_relative_path(artifact_path)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="Artifact was not found.") from exc
        receipt = engine.artifact(job_id, artifact_path)
        if receipt is None:
            raise HTTPException(status_code=404, detail="Artifact was not found.")
        root = settings.data_dir.resolve()
        path = Path(receipt["storage_path"])
        if not path.is_absolute():
            path = settings.data_dir / path
        try:
            if path.is_symlink():
                raise OSError("symlink")
            resolved = path.resolve(strict=True)
            if root not in resolved.parents or not resolved.is_file() or resolved.stat().st_size != int(receipt["bytes"]):
                raise OSError("artifact path mismatch")
            hasher = hashlib.sha256()
            with resolved.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    hasher.update(chunk)
            digest = hasher.hexdigest()
            if not hmac.compare_digest(digest, str(receipt["sha256"])):
                raise OSError("artifact hash mismatch")
        except OSError as exc:
            logger.error("Stored artifact failed integrity checks for job %s", job_id)
            raise HTTPException(status_code=410, detail="Stored artifact is unavailable or failed integrity checks.") from exc
        return FileResponse(
            str(resolved), media_type=receipt["content_type"], filename=Path(artifact_path).name,
            headers={"Cache-Control": "private, no-store", "X-Content-SHA256": str(receipt["sha256"])},
        )

    return app


app = create_app()

