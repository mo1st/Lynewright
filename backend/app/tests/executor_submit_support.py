"""Shared fakes for recoverable-executor submit tests (no network)."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

IMAGE = "registry.example/exec@sha256:" + "a" * 64
SCOPE = {"tenant_id": "ten_x", "project_id": "prj_x", "integration_id": "lynewright.integration.executor"}
LIMITS = {
    "cpu_millis": 64000, "memory_bytes": 274877906944, "process_limit": 8192,
    "workspace_bytes": 4000000000, "log_bytes": 100000000, "wall_time_seconds": 604800,
    "max_files": 128, "max_file_bytes": 2000000000, "max_total_bytes": 4000000000,
}
INTENT = {
    "execution_reference": "ref-1", "image": IMAGE, "argv": ["true"],
    "outputs": {"paths": ["report.json"]},
    "resources": {"cpu_millis": 1000, "memory_bytes": 268435456, "process_limit": 64,
                  "workspace_bytes": 16777216, "log_bytes": 1000000, "wall_time_seconds": 60},
}


class FakeHTTP:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []

    def internal_url(self, path: str, *, internal_endpoint_ref: str) -> str:
        return "http://executor.invalid" + path

    def request(self, url: str, *, method: str, json_body: Any = None, **_: Any) -> dict[str, Any]:
        path = url.removeprefix("http://executor.invalid")
        self.calls.append((method, path))
        if method == "GET" and path == "/v1/capabilities":
            body = {"scope": SCOPE, "allowed_images": [IMAGE], "limits": LIMITS}
        elif method == "POST" and path == "/v1/jobs":
            self.posts.append(json_body)
            body = {"schema_version": 1, "job_id": "job-1", "lifecycle": "accepted",
                    "latest_event_sequence": 0, "created_at": "t", "updated_at": "t",
                    "policy": {}, "recovery_state": "normal", "cleanup_state": "not_required"}
        else:  # pragma: no cover - unexpected call fails loudly
            raise AssertionError(f"unexpected executor call {method} {path}")
        return {"status_code": 200, "body": json.dumps(body).encode()}


def fake_sdk(context: Any = None, http: FakeHTTP | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        tenant_id=SCOPE["tenant_id"], project_id=SCOPE["project_id"],
        integration_id=SCOPE["integration_id"], invocation_context=context,
        http=http or FakeHTTP(),
        credentials=SimpleNamespace(use_declared=lambda _ref, fn: fn("test-token")),
    )
