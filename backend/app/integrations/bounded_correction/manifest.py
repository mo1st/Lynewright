"""Explicitly enabled discovery; normal installation still leaves it disabled."""
import os

_ASYNC = {
    "poll_tool": "poll", "task_id_field": "session_id", "poll_argument": "session_id",
    "state_field": "status", "active_states": ["processing"],
    "terminal_states": ["succeeded", "failed", "cancelled"],
}

BOUNDED_CORRECTION_MANIFEST = {
    "schema_version": "1.2", "id": "lynewright.integration.bounded-correction",
    "name": "Bounded Correction", "version": "1.0.0", "type": "native",
    "lynewright_version": "0.1.0", "sdk_version": "1.0.0",
    "requested_capabilities": [
        "storage:read", "storage:write", "media:read", "media:create",
        "integrations:discover", "mcp:client:use", "network:use", "ai:use", "system:read",
    ],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.execution.correction",
        "implementation": "app.integrations.bounded_correction.provider:BoundedCorrection",
        "version": "1.0.0", "capabilities": ["start", "status", "poll", "cancel"],
        "invocation": "sdk_scoped", "async_operations": {"start": _ASYNC, "poll": _ASYNC},
    }],
} if os.getenv("LYNEWRIGHT_CORRECTION_INTEGRATION", "").strip() == "1" else {}
