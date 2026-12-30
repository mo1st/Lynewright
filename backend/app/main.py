"""Lynewright API composition root."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.database import init_db, purge_expired_sessions
from app.middleware.request_logging import RequestLoggingMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.routers import (
    ai_provider_settings, ai_readiness, application_logs, attention, auth, automation_plans, catalogue, control_plane,
    health, integration_gateway, integration_management, integration_deployments, interactions,
    integration_runner, mcp_oauth, media_library, media_links, media_uploads, operator, platform_mcp_clients,
    production_lines, review_images, runtime_jobs, settings, telegram_webhooks, tenants, workspace_removal,
    social_oauth, helpdesk, health_watch, apps, ideas,
)
from app.security import _auth_enforced
from app.services.application_logging import log_event
from app.services.auth_bootstrap import bootstrap_admin_user, validate_production_admin_access
from app.services.integration_activation import activate_integrations


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    from app.middleware.request_logging import configure_media_access_log_redaction
    configure_media_access_log_redaction()
    from app.services.catalogue import validate_catalogue_key_configuration
    validate_catalogue_key_configuration()
    settings = get_settings()
    from app.services.secret_store import migrate_legacy_secrets, validate_secret_key_configuration
    validate_secret_key_configuration()
    init_db()
    from app.services.managed_uploads import ManagedUploads
    from app.services.platform_services import PlatformStore
    ManagedUploads.recover(PlatformStore())
    from app.services.project_workspaces import ProjectWorkspaces
    ProjectWorkspaces.recover(PlatformStore())
    resealed = migrate_legacy_secrets()
    if resealed:
        log_event(
            level="info", category="security", source="lynewright.startup",
            message="Re-encrypted secrets that used the public development key.",
            details={"secrets": resealed},
        )
    purge_expired_sessions()
    bootstrap_admin_user()
    validate_production_admin_access()
    from app.services.catalogue import CatalogueService
    CatalogueService().startup_refresh()
    activation = activate_integrations(source="lynewright.startup", recover_enabled=True)
    from app.services.integration_provenance import backfill_earlier_provenance
    backfilled_provenance = backfill_earlier_provenance()
    if backfilled_provenance:
        log_event(
            level="info", category="integration", source="lynewright.startup",
            message="Backfilled provenance for older integrations.",
            details={"integrations": backfilled_provenance},
        )
    if activation.get("recovery", {}).get("failed"):
        log_event(
            level="warning", category="integration", source="lynewright.startup",
            message="Some enabled integrations could not be restored.",
            details={"failed": activation["recovery"]["failed"]},
        )

    worker_stop = threading.Event()
    worker_task: asyncio.Task[None] | None = None
    automation_task: asyncio.Task[None] | None = None
    from app.workers.loop_supervision import keep_running

    if settings.runtime_worker_enabled and settings.runtime_worker_mode != "disabled":
        if settings.runtime_worker_mode == "embedded":
            # Supervised: a worker that exits on a fatal error is restarted with
            # backoff and its state is published, instead of leaving every run queued.
            from app.workers.embedded_worker_supervisor import watch_embedded_supervisor
            worker_task = asyncio.create_task(watch_embedded_supervisor(worker_stop))
        else:
            from app.workers.runtime_job_worker import run as run_job_worker
            worker_task = asyncio.create_task(asyncio.to_thread(run_job_worker, worker_stop))
    telegram_stop = asyncio.Event()
    telegram_task: asyncio.Task[None] | None = None
    if settings.telegram_enabled and not settings.disable_background_schedulers:
        # Long polling: Telegram works without a public address.
        from app.services.telegram_delivery import TelegramPoller
        telegram_task = asyncio.create_task(keep_running(
            "telegram_poller", lambda: TelegramPoller().run(telegram_stop), stop=telegram_stop.is_set,
        ))
    if settings.operator_automation_enabled and not settings.disable_background_schedulers:
        from app.services.operator_automation import run_operator_automation_scheduler
        automation_task = asyncio.create_task(keep_running(
            "operator_automation_scheduler", run_operator_automation_scheduler, stop=worker_stop.is_set,
        ))
    health_task: asyncio.Task[None] | None = None
    if not settings.disable_background_schedulers:
        from app.services.health_watch import run_health_watch
        health_task = asyncio.create_task(keep_running("health_watch", run_health_watch, stop=worker_stop.is_set))
    try:
        yield
    finally:
        worker_stop.set()
        telegram_stop.set()
        if telegram_task is not None:
            telegram_task.cancel()
        if health_task is not None:
            health_task.cancel()
        if automation_task is not None:
            automation_task.cancel()
            try:
                await automation_task
            except asyncio.CancelledError:
                pass
        if worker_task is not None:
            try:
                await asyncio.wait_for(worker_task, timeout=settings.runtime_worker_shutdown_timeout_seconds)
            except asyncio.TimeoutError:
                log_event(level="warning", category="runtime_worker", source="lynewright.shutdown",
                          message="The job worker did not stop before the shutdown timeout.")


settings_at_import = get_settings()
app = FastAPI(title="Lynewright API", version=settings_at_import.application_version, lifespan=lifespan)
use_wildcard_cors = "*" in settings_at_import.cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=[] if use_wildcard_cors else settings_at_import.cors_origins,
    allow_origin_regex=".*" if use_wildcard_cors else None,
    allow_credentials=not use_wildcard_cors,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(SecurityHeadersMiddleware)


@app.exception_handler(RequestValidationError)
async def log_validation_error(request: Request, exc: RequestValidationError):
    request.state.failure_details = {
        "error_type": "RequestValidationError",
        "errors": json.loads(json.dumps(exc.errors(), default=str))[:20],
    }
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(StarletteHTTPException)
async def log_http_error(request: Request, exc: StarletteHTTPException):
    request.state.failure_details = {"status_code": exc.status_code, "detail": str(exc.detail)[:1000]}
    return await http_exception_handler(request, exc)


CORE_ROUTERS = (
    health, auth, tenants, operator, production_lines, automation_plans, integration_gateway,
    integration_management, interactions, mcp_oauth,
    platform_mcp_clients, application_logs, telegram_webhooks, control_plane,
    ai_provider_settings, ai_readiness, settings, runtime_jobs, review_images,
    media_library, media_links, media_uploads, catalogue, integration_runner, integration_deployments,
    workspace_removal, social_oauth, attention, helpdesk, health_watch, apps, ideas,
)
for router_module in CORE_ROUTERS:
    app.include_router(router_module.router)


def load_plugins() -> list[str]:
    """Load optional modules from LYNEWRIGHT_PLUGINS and call register(app)."""
    modules = [item.strip() for item in os.getenv("LYNEWRIGHT_PLUGINS", "").split(",") if item.strip()]
    loaded: list[str] = []
    for module_name in modules:
        module = importlib.import_module(module_name)
        register = getattr(module, "register", None)
        if not callable(register):
            raise TypeError(f"Lynewright plugin {module_name!r} must define register(app)")
        register(app)
        loaded.append(module_name)
    return loaded


loaded_plugins = load_plugins()

__all__ = ["app", "load_plugins", "CORE_ROUTERS"]
