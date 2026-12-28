"""The executor adapter is discoverable only when explicitly enabled."""
from __future__ import annotations

import os


RECOVERABLE_EXECUTOR_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.recoverable-executor",
    "name": "Recoverable Executor",
    "version": "1.1.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": ["network:use", "credentials:use", "media:create", "media:read"],
    "credential_refs": ["lynewright_executor_token"],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.execution.executor",
        "implementation": "app.integrations.recoverable_executor.provider:RecoverableExecutor",
        "version": "1.1.0",
        "capabilities": ["capabilities", "submit", "status", "result", "cancel"],
        "invocation": "sdk_scoped",
        "async_operations": {
            "submit": {
                "poll_tool": "result",
                "task_id_field": "job_id",
                "poll_argument": "job_id",
                "state_field": "status",
                "active_states": ["processing"],
                "terminal_states": ["succeeded", "failed", "cancelled"],
            },
        },
    }],
} if os.getenv("LYNEWRIGHT_EXECUTOR_INTEGRATION", "").strip() == "1" else {}
