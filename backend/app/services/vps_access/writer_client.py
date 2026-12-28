"""Client for the isolated writer socket."""
from __future__ import annotations

from typing import Any

from app.services.vps_access.sandbox_service import RUN_SECONDS
from app.services.vps_access.wire import WireError, call
from app.services.vps_access.writer_service import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES

# These wait for tests, health checks or a restart. If the caller stops waiting, the writer still finishes.
_LONG = {"patch.test", "patch.promote", "service.apply_approved_action"}


def request(socket_path: str, operation: str, actor: dict[str, str], args: dict[str, Any], *,
            timeout: float | None = None) -> dict[str, Any]:
    return call(socket_path, {"op": operation, "actor": actor, "args": args}, max_request=MAX_REQUEST_BYTES,
                max_response=MAX_RESPONSE_BYTES, unavailable="writer_unavailable",
                timeout=timeout if timeout is not None else (RUN_SECONDS + 120 if operation in _LONG else 60))


__all__ = ["WireError", "request"]
