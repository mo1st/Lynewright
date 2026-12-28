"""End-to-end executor result import through a real project-scoped SDK.

Only the executor HTTP layer is faked: the provider's ``_request`` and the
SDK's streaming download. Everything else (SDK facades, authorization, store,
managed media root, artifact bindings) is real.
"""
from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from execution_contracts import ArtifactManifest, canonical_json

from app.integrations.recoverable_executor.provider import RecoverableExecutor
from app.services.capability_context import CapabilityInvocationContext
from app.services.integration_capabilities import IntegrationAuthorizationService
from app.services.integration_registry import IntegrationRegistry
from app.services.integration_sdk import IntegrationSDKFactory
from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService
from app.services.platform_services import (
    CredentialService, MediaService, PlatformStore, PlatformValidationError,
)
from app.tests.executor_submit_support import IMAGE, INTENT, LIMITS

INTEGRATION_ID = "lynewright.integration.recoverable-executor"
PROJECT = "project-a"
TENANT = "ten_default"
JOB_ID = "job-1"
HOST_KEY = "host-idempotency-key-0001"
CONTENT = b"executor output\n"
CONTENT_TYPE = "text/plain"


def _manifest() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "id": INTEGRATION_ID,
        "name": "Recoverable Executor",
        "version": "0.1.0",
        "type": "native",
        "lynewright_version": "^0.1.0",
        "sdk_version": "^1.0.0",
        "requested_capabilities": ["network:use", "credentials:use", "media:create", "media:read"],
        "credential_refs": ["lynewright_executor_token"],
        "backend": "dist/backend.mjs",
    }


class FakeStreamHTTP:
    """Stands in for the host HTTPService: serves artifact bytes from memory."""

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.bodies: dict[str, bytes] = {}
        self.reported: dict[str, dict[str, Any]] = {}
        self.streams: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def stream_to_temp_file(self, url: str, *, headers=None, max_bytes: int, timeout_seconds=20.0, internal_endpoint_ref=""):
        body = self.bodies[url]
        self.streams.append({"url": url, "headers": dict(headers or {}), "ref": internal_endpoint_ref})
        staged = self.tmp_dir / f"download-{len(self.streams)}.bin"
        staged.write_bytes(body)
        info = {
            "path": staged, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(),
            "content_type": CONTENT_TYPE, "headers": {},
        }
        info.update(self.reported.get(url, {}))
        try:
            yield info
        finally:
            staged.unlink(missing_ok=True)


class FakeExecutor:
    """Fake of the provider's ``_request``: the private executor HTTP API."""

    def __init__(self, scope: dict[str, str]) -> None:
        self.scope = scope
        self.calls: list[tuple[str, str]] = []
        self.submitted: list[dict[str, Any]] = []
        self.acks: list[dict[str, Any]] = []
        self.lifecycle = "accepted"
        self.manifest_hash_override: str | None = None
        self.manifest = ArtifactManifest.model_validate({
            "schema_version": 1, "job_id": JOB_ID, "attempt": 1, "complete": True,
            "entries": [{
                "path": "result.txt", "content_type": CONTENT_TYPE, "bytes": len(CONTENT),
                "sha256": hashlib.sha256(CONTENT).hexdigest(),
                "artifact_ref": "out/result.txt", "producer": "job",
            }],
        })
        # Computed exactly the way provider._result verifies it.
        self.manifest_sha256 = hashlib.sha256(canonical_json(self.manifest).encode("utf-8")).hexdigest()

    def _status(self) -> dict[str, Any]:
        return {
            "schema_version": 1, "job_id": JOB_ID, "lifecycle": self.lifecycle,
            "latest_event_sequence": 1, "created_at": "t", "updated_at": "t",
            "policy": {}, "recovery_state": "normal", "cleanup_state": "not_required",
        }

    def request(self, sdk: Any, *, method: str, path: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        assert token == "executor-token"
        self.calls.append((method, path))
        if (method, path) == ("GET", "/v1/capabilities"):
            return {"scope": self.scope, "allowed_images": [IMAGE], "limits": LIMITS}
        if (method, path) == ("POST", "/v1/jobs"):
            self.submitted.append(body or {})
            return self._status()
        if (method, path) == ("GET", f"/v1/jobs/{JOB_ID}"):
            return self._status()
        if (method, path) == ("GET", f"/v1/jobs/{JOB_ID}/result"):
            return {
                "schema_version": 1, "job_id": JOB_ID, "lifecycle": "succeeded", "exit_code": 0,
                "reason": "completed", "completed_at": "t", "export_status": "committed",
                "manifest": self.manifest.model_dump(mode="json"),
                "manifest_sha256": self.manifest_hash_override or self.manifest_sha256,
                "applied_policy": {}, "containment_evidence": {}, "measurements": {},
                "cleanup_state": "complete",
            }
        if (method, path) == ("POST", f"/v1/jobs/{JOB_ID}/ack"):
            self.acks.append(body or {})
            return {"acknowledged": True}
        raise AssertionError(f"unexpected executor call {method} {path}")  # pragma: no cover


class Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
        monkeypatch.setenv("LYNEWRIGHT_INTERNAL_ENDPOINT__EXECUTOR", "http://executor.invalid")
        self.media_dir = tmp_path / "media"
        self.connection = sqlite3.connect(str(tmp_path / "platform.db"), check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            f"""
            CREATE TABLE tenant_projects (
                project_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(tenant_id,name)
            );
            INSERT INTO tenant_projects (project_id,tenant_id,name) VALUES ('{PROJECT}','{TENANT}','Project A');
            """
        )
        self.store = PlatformStore(lambda: self.connection)
        registry = IntegrationRegistry(self.store)
        registry.register(_manifest())
        registry.enable(INTEGRATION_ID)
        self.authorization = IntegrationAuthorizationService(registry)
        self.authorization.set_permissions(
            INTEGRATION_ID, permission_mode="full", granted_capabilities=[],
            actor=CapabilityActor.platform_manager(),
        )
        self.clients = ClientAuthorizationService(self.store)
        CredentialService(self.store).set({"name": "lynewright_executor_token", "kind": "token", "secret": "executor-token"})
        self.http = FakeStreamHTTP(tmp_path)
        self.factory = IntegrationSDKFactory(
            self.store, authorization=self.authorization, project_scope=lambda *_: True, http=self.http,
        )
        self.executor = RecoverableExecutor()
        self.fake = FakeExecutor({"tenant_id": TENANT, "project_id": PROJECT, "integration_id": INTEGRATION_ID})
        monkeypatch.setattr(
            RecoverableExecutor, "_request",
            staticmethod(lambda sdk, *, method, path, token, body=None: self.fake.request(
                sdk, method=method, path=path, token=token, body=body)),
        )
        self.http.bodies[self.artifact_url()] = CONTENT

    def artifact_url(self) -> str:
        return f"http://executor.invalid/v1/jobs/{JOB_ID}/artifacts/result.txt"

    def sdk(self, project_id: str | None = PROJECT, *, idempotency_key: str | None = HOST_KEY):
        provisioned = self.clients.create_client(
            {"name": f"Caller {project_id}", "permission_mode": "full", "granted_capabilities": []},
            actor=CapabilityActor.platform_manager(),
        )
        caller = self.clients.authenticate(provisioned["access_token"])
        context = CapabilityInvocationContext(
            tenant_id=TENANT, actor_type="system", actor_id=None, client_id=None, project_id=project_id,
            resource_type=None, resource_id=None, integration_id=INTEGRATION_ID, connection_id=None,
            trace_id="trace-1", parent_span_id=None, idempotency_key=idempotency_key, entry_point="test",
        )
        return self.factory.create(
            caller=caller, integration_id=INTEGRATION_ID, project_id=project_id,
            request_id="req-1", invocation_context=context,
        )

    def media_rows(self) -> list[dict[str, Any]]:
        return MediaService(self.store, tenant_id=TENANT).list(project_id=PROJECT)

    def stored_files(self) -> list[Path]:
        return sorted(self.media_dir.iterdir()) if self.media_dir.exists() else []


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    value = Env(tmp_path, monkeypatch)
    yield value
    value.connection.close()


def test_full_executor_path_submits_imports_and_acknowledges(env: Env) -> None:
    sdk = env.sdk()
    expected_sha = hashlib.sha256(CONTENT).hexdigest()

    intent = {**INTENT, "outputs": {"paths": ["result.txt"]}}
    submitted = env.executor.invoke(sdk, "submit", {"intent": intent})
    assert submitted["job_id"] == JOB_ID
    assert env.fake.submitted[0]["idempotency_key"] == HOST_KEY

    # Still running: nothing is imported yet.
    env.fake.lifecycle = "running"
    processing = env.executor.invoke(sdk, "status", {"job_id": JOB_ID})
    assert processing["status"] == "processing"
    assert env.executor.invoke(sdk, "result", {"job_id": JOB_ID})["status"] == "processing"
    assert env.media_rows() == [] and env.fake.acks == []

    env.fake.lifecycle = "succeeded"
    assert env.executor.invoke(sdk, "status", {"job_id": JOB_ID})["status"] == "succeeded"
    result = env.executor.invoke(sdk, "result", {"job_id": JOB_ID})

    assert result["status"] == "succeeded"
    artifact = result["artifacts"][0]
    media_id = artifact["media_id"]
    assert media_id
    assert artifact["project_id"] == PROJECT
    assert artifact["sha256"] == expected_sha and artifact["bytes"] == len(CONTENT)

    rows = env.media_rows()
    assert [row["id"] for row in rows] == [media_id]
    record = MediaService(env.store, tenant_id=TENANT).get(media_id)
    assert record["project_id"] == PROJECT
    assert record["content_type"] == CONTENT_TYPE
    identity = record["metadata"]["artifact_identity"]
    assert identity["sha256"] == expected_sha and identity["bytes"] == len(CONTENT)
    assert identity["path"] == "result.txt" and identity["remote_job_id"] == JOB_ID
    assert identity["manifest_sha256"] == env.fake.manifest_sha256
    stored = env.media_dir / record["metadata"]["stored_as"]
    assert stored.read_bytes() == CONTENT
    assert hashlib.sha256(stored.read_bytes()).hexdigest() == expected_sha

    assert env.fake.acks == [{
        "schema_version": 1, "job_id": JOB_ID, "manifest_sha256": env.fake.manifest_sha256,
        "entries": [{"path": "result.txt", "media_id": media_id, "sha256": expected_sha, "bytes": len(CONTENT)}],
    }]
    assert env.http.streams[0]["headers"] == {"Authorization": "Bearer executor-token"}

    # A repeated poll is idempotent: same media, no second row, no second file.
    again = env.executor.invoke(sdk, "result", {"job_id": JOB_ID})
    assert again["artifacts"][0]["media_id"] == media_id
    assert [row["id"] for row in env.media_rows()] == [media_id]
    assert len(env.stored_files()) == 1
    assert len(env.http.streams) == 1  # reuse path never re-downloads
    assert len(env.fake.acks) == 2 and env.fake.acks[1]["entries"][0]["media_id"] == media_id


def test_import_without_project_scope_is_a_validation_error(env: Env) -> None:
    sdk = env.sdk(project_id=None)
    assert sdk.project_id is None
    with pytest.raises(PlatformValidationError, match="project-scoped invocation"):
        sdk.media.import_execution_artifact(
            artifact_url=env.artifact_url(), authorization_token="executor-token",
            source_system="lynewright-executor", remote_job_id=JOB_ID,
            manifest_sha256=env.fake.manifest_sha256, artifact_path="result.txt",
            expected_sha256=hashlib.sha256(CONTENT).hexdigest(), expected_bytes=len(CONTENT),
            content_type=CONTENT_TYPE,
        )
    assert env.media_rows() == [] and env.http.streams == [] and env.stored_files() == []


def _run_result(env: Env) -> None:
    env.fake.lifecycle = "succeeded"
    env.executor.invoke(env.sdk(), "result", {"job_id": JOB_ID})


def test_manifest_hash_receipt_mismatch_imports_and_acks_nothing(env: Env) -> None:
    env.fake.manifest_hash_override = "0" * 64
    with pytest.raises(PlatformValidationError, match="manifest hash"):
        _run_result(env)
    assert env.media_rows() == [] and env.fake.acks == [] and env.http.streams == []
    assert env.stored_files() == []


@pytest.mark.parametrize("tamper", ["served_bytes", "reported_digest", "response_header_digest"])
def test_artifact_byte_hash_mismatch_is_rejected_without_import_or_ack(env: Env, tamper: str) -> None:
    url = env.artifact_url()
    if tamper == "served_bytes":
        env.http.bodies[url] = b"different bytes!\n"  # same length, different digest
    elif tamper == "reported_digest":
        # The stream layer claims the right size but a wrong digest.
        env.http.reported[url] = {"sha256": "f" * 64}
    else:
        env.http.reported[url] = {"headers": {"x-content-sha256": "e" * 64}}
    with pytest.raises(PlatformValidationError):
        _run_result(env)
    assert env.media_rows() == [] and env.fake.acks == [] and env.stored_files() == []


def test_staged_file_that_disagrees_with_manifest_is_not_materialized(env: Env) -> None:
    """The download metadata matches the manifest but the staged bytes do not."""
    url = env.artifact_url()
    env.http.bodies[url] = b"different bytes!\n"
    env.http.reported[url] = {"bytes": len(CONTENT), "sha256": hashlib.sha256(CONTENT).hexdigest()}
    with pytest.raises(PlatformValidationError, match="do not match"):
        _run_result(env)
    assert env.media_rows() == [] and env.fake.acks == [] and env.stored_files() == []
