"""Immutable inputs for the first managed Node MCP source build lane.

This is a description of approved work, not a request to run arbitrary build
commands. The worker recipe must remain fixed and separately versioned.
"""
from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, StrictInt, StrictStr, field_validator, model_validator

from .models import ContractModel, validate_relative_path


IMAGE_DIGEST = r"^[a-z0-9][a-z0-9.:-]*/[a-z0-9][a-z0-9/._-]*@sha256:[a-f0-9]{64}$"
_SHA256 = r"^[a-f0-9]{64}$"
_COMMIT = r"^(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})$"
_SEMVER = r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
_SAFE_REFERENCE = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"


class SourceDependencyBundle(ContractModel):
    """Exact retained dependency input that a source build is allowed to consume."""

    media_id: StrictStr = Field(pattern=r"^med_[a-f0-9]{24}$")
    bundle_sha256: StrictStr = Field(pattern=_SHA256)
    bundle_bytes: StrictInt = Field(ge=1, le=101_000_000)
    lockfile_sha256: StrictStr = Field(pattern=_SHA256)
    manifest_sha256: StrictStr = Field(pattern=_SHA256)
    package_count: StrictInt = Field(ge=1, le=3000)
    target_platform: Literal["linux/amd64", "linux/arm64"]


class SourceToolchain(ContractModel):
    builder_image: StrictStr = Field(pattern=IMAGE_DIGEST, max_length=2048)
    runtime_image: StrictStr = Field(pattern=IMAGE_DIGEST, max_length=2048)
    target_platform: Literal["linux/amd64", "linux/arm64"]
    node_version: StrictStr = Field(pattern=_SEMVER, max_length=128)
    npm_version: StrictStr = Field(pattern=_SEMVER, max_length=128)


class SourceBuildWorkerCapabilities(ContractModel):
    """Fresh, worker-reported limits used to reject incompatible builds early.

    This contract does not claim a worker is ready merely because it can emit
    the document. The caller must authenticate the worker, verify freshness,
    and compare the advertised recipe digest to the reviewed recipe.
    """

    schema_version: Literal[1] = 1
    worker_id: StrictStr = Field(pattern=r"^dw_[a-f0-9]{32}$")
    observed_at: StrictInt = Field(ge=0)
    source_build_enabled: bool
    source_derivation_supported: bool = False
    recipe_versions: list[StrictInt] = Field(default_factory=list, max_length=16)
    recipe_sha256_digests: list[StrictStr] = Field(default_factory=list, max_length=16)
    platforms: list[Literal["linux/amd64", "linux/arm64"]] = Field(default_factory=list, max_length=4)
    transports: list[Literal["mcp_http", "mcp_stdio"]] = Field(default_factory=list, max_length=4)
    builder_images: list[StrictStr] = Field(default_factory=list, max_length=16)
    runtime_images: list[StrictStr] = Field(default_factory=list, max_length=16)
    toolchains: list[SourceToolchain] = Field(default_factory=list, max_length=16)
    rootless_podman: bool = False
    cgroup_v2: bool = False
    offline_build_network: bool = False
    enforceable_storage_quota: bool = False
    max_concurrent_builds: StrictInt = Field(default=0, ge=0, le=64)
    active_builds: StrictInt = Field(default=0, ge=0, le=64)
    retained_builds: StrictInt | None = Field(default=None, ge=0)
    max_retained_builds: StrictInt | None = Field(default=None, ge=1, le=16)
    max_cpu_millis: StrictInt = Field(default=0, ge=0, le=8000)
    max_memory_bytes: StrictInt = Field(default=0, ge=0, le=8_589_934_592)
    max_pids: StrictInt = Field(default=0, ge=0, le=1024)
    max_build_disk_bytes: StrictInt = Field(default=0, ge=0, le=10_000_000_000)
    max_build_timeout_seconds: StrictInt = Field(default=0, ge=0, le=3600)
    # max_* are enforced host ceilings; default_* are the operator starting
    # limits that Lynewright settings may raise or lower within the ceiling.
    default_cpu_millis: StrictInt | None = Field(default=None, ge=0, le=8000)
    default_memory_bytes: StrictInt | None = Field(default=None, ge=0, le=8_589_934_592)
    default_build_disk_bytes: StrictInt | None = Field(default=None, ge=0, le=10_000_000_000)
    default_build_timeout_seconds: StrictInt | None = Field(default=None, ge=0, le=3600)
    host_memory_bytes: StrictInt | None = Field(default=None, ge=0)
    host_reserved_memory_bytes: StrictInt | None = Field(default=None, ge=0)
    host_cpu_millis: StrictInt | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def unique_advertisements(self) -> "SourceBuildWorkerCapabilities":
        for values, label in (
            (self.recipe_versions, "recipe versions"),
            (self.recipe_sha256_digests, "recipe digests"),
            (self.platforms, "platforms"),
            (self.transports, "transports"),
            (self.builder_images, "builder images"),
            (self.runtime_images, "runtime images"),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"Worker {label} must be unique.")
        if any(re.fullmatch(_SHA256, value) is None for value in self.recipe_sha256_digests):
            raise ValueError("Worker recipe digests must be lowercase SHA-256 values.")
        if any(re.fullmatch(IMAGE_DIGEST, value) is None for value in [*self.builder_images, *self.runtime_images]):
            raise ValueError("Worker images must be immutable digest-pinned references.")
        return self


class SourceArchive(ContractModel):
    """A retained, bounded archive tied to an immutable public GitHub revision."""

    repository_url: StrictStr = Field(min_length=1, max_length=300)
    commit: StrictStr = Field(pattern=_COMMIT)
    media_id: StrictStr = Field(pattern=r"^med_[a-f0-9]{24}$")
    archive_sha256: StrictStr = Field(pattern=_SHA256)
    archive_bytes: StrictInt = Field(ge=1, le=50_000_000)

    @field_validator("repository_url")
    @classmethod
    def canonical_github_repository(cls, value: str) -> str:
        parts = urlsplit(value)
        segments = parts.path.strip("/").split("/")
        if (parts.scheme != "https" or parts.hostname != "github.com" or parts.username
                or parts.password or parts.port not in {None, 443} or parts.query or parts.fragment or len(segments) != 2
                or any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", item) for item in segments)):
            raise ValueError("Repository must be a canonical https://github.com/owner/repository URL.")
        return f"https://github.com/{segments[0]}/{segments[1].removesuffix('.git')}"


class SourceFileChange(ContractModel):
    path: StrictStr = Field(min_length=1, max_length=1024)
    before_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)
    after_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)

    @model_validator(mode="after")
    def file_changes(self):
        if self.before_sha256 is None and self.after_sha256 is None:
            raise ValueError("A source change must add, replace, or delete a file.")
        if self.before_sha256 == self.after_sha256:
            raise ValueError("A source change must alter the file bytes.")
        return self


class SourceDerivationEvidence(ContractModel):
    schema_version: Literal[1] = 1
    worker_id: StrictStr = Field(pattern=r"^dw_[a-f0-9]{32}$")
    toolchain: SourceToolchain
    original_archive_media_id: StrictStr = Field(pattern=r"^med_[a-f0-9]{24}$")
    original_archive_sha256: StrictStr = Field(pattern=_SHA256)
    parent_archive_sha256: StrictStr = Field(pattern=_SHA256)
    parent_derivation_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)
    patch_media_id: StrictStr = Field(pattern=r"^med_[a-f0-9]{24}$")
    patch_sha256: StrictStr = Field(pattern=_SHA256)
    derived_archive_media_id: StrictStr = Field(pattern=r"^med_[a-f0-9]{24}$")
    derived_archive_sha256: StrictStr = Field(pattern=_SHA256)
    changed_files: list[SourceFileChange] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def unique_paths(self):
        paths = [item.path for item in self.changed_files]
        if len(paths) != len(set(paths)):
            raise ValueError("Derived source changes must contain unique file paths.")
        return self


class NodeMcpBuildIntent(ContractModel):
    """Fixed-recipe request for a reviewed Node.js MCP HTTP service build."""

    schema_version: Literal[1] = 1
    build_id: StrictStr = Field(pattern=r"^bld_[a-f0-9]{32}$")
    tenant_id: StrictStr = Field(min_length=1, max_length=160)
    project_id: StrictStr = Field(min_length=1, max_length=256)
    integration_id: StrictStr = Field(pattern=r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$", max_length=160)
    worker_id: StrictStr = Field(pattern=r"^dw_[a-f0-9]{32}$")
    source: SourceArchive
    source_derivation: SourceDerivationEvidence | None = None
    source_root: StrictStr = Field(default=".", max_length=1024)
    lockfile_path: StrictStr = Field(default="package-lock.json", min_length=1, max_length=1024)
    lockfile_sha256: StrictStr = Field(pattern=_SHA256)
    lockfile_version: Literal[3]
    dependencies: SourceDependencyBundle
    target_platform: Literal["linux/amd64", "linux/arm64"]
    recipe_version: Literal[1]
    recipe_sha256: StrictStr = Field(pattern=_SHA256)
    node_version: StrictStr = Field(pattern=_SEMVER, max_length=128)
    npm_version: StrictStr = Field(pattern=_SEMVER, max_length=128)
    install_scripts_policy: Literal["ignore"] = "ignore"
    build_script_policy: Literal["none", "package_script"] = "none"
    build_script: StrictStr = Field(default="", max_length=80)
    entrypoint: StrictStr = Field(min_length=1, max_length=1024)
    runtime_argv: list[StrictStr] = Field(min_length=2, max_length=16)
    builder_image: StrictStr = Field(pattern=IMAGE_DIGEST, max_length=2048)
    runtime_image: StrictStr = Field(pattern=IMAGE_DIGEST, max_length=2048)
    transport: Literal["mcp_http", "mcp_stdio"] = "mcp_http"
    service_port: StrictInt = Field(default=8080, ge=1024, le=65535)
    mcp_path: StrictStr = Field(default="/mcp", min_length=1, max_length=256)
    health_path: StrictStr = Field(default="/health", min_length=1, max_length=256)
    mcp_protocol_version: StrictStr = Field(default="2025-03-26", pattern=r"^\d{4}-\d{2}-\d{2}$")
    credential_refs: list[StrictStr] = Field(default_factory=list, max_length=32)
    credential_binding_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)
    egress_profile: Literal["none", "public_http_brokered"] = "none"
    network_policy_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)
    cpu_millis: StrictInt = Field(default=1000, ge=100, le=8000)
    memory_bytes: StrictInt = Field(default=536_870_912, ge=134_217_728, le=8_589_934_592)
    pids: StrictInt = Field(default=128, ge=16, le=1024)
    build_disk_bytes: StrictInt = Field(default=2_000_000_000, ge=100_000_000, le=10_000_000_000)
    build_timeout_seconds: StrictInt = Field(default=900, ge=60, le=3600)

    @field_validator("source_root")
    @classmethod
    def safe_source_root(cls, value: str) -> str:
        if value == ".":
            return value
        return validate_relative_path(value)

    @field_validator("lockfile_path", "entrypoint")
    @classmethod
    def safe_file_path(cls, value: str) -> str:
        return validate_relative_path(value)

    @field_validator("health_path", "mcp_path")
    @classmethod
    def safe_service_path(cls, value: str) -> str:
        if (re.fullmatch(r"/[A-Za-z0-9._~/-]{0,255}", value) is None
                or any(part in {".", ".."} for part in value.split("/"))):
            raise ValueError("Service request paths must be absolute paths without traversal components.")
        return value

    @field_validator("credential_refs")
    @classmethod
    def valid_credential_references(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or any(not re.fullmatch(_SAFE_REFERENCE, value) for value in values):
            raise ValueError("Credential references must be unique, bounded identifiers without secret values.")
        return values

    @field_validator("runtime_argv")
    @classmethod
    def bounded_runtime_argv(cls, values: list[str]) -> list[str]:
        if (len(values) < 2 or values[0] != "node" or any(not value or len(value) > 256 for value in values)
                or any(any(ord(char) < 32 or ord(char) == 127 for char in value) for value in values)):
            raise ValueError("Runtime argv must begin with node and contain bounded literal arguments.")
        return values

    @model_validator(mode="after")
    def source_and_lock_are_pinned(self) -> "NodeMcpBuildIntent":
        if self.source_derivation and self.source_derivation.derived_archive_sha256 != self.source.archive_sha256:
            raise ValueError("Derived source evidence must match the approved source archive.")
        if self.source_derivation and self.source_derivation.derived_archive_media_id != self.source.media_id:
            raise ValueError("Derived source evidence must identify the approved source artifact.")
        if self.lockfile_path == self.entrypoint:
            raise ValueError("The service entrypoint cannot be the dependency lockfile.")
        if self.dependencies.lockfile_sha256 != self.lockfile_sha256:
            raise ValueError("The dependency bundle must match the approved lockfile digest.")
        if self.dependencies.target_platform != self.target_platform:
            raise ValueError("The dependency bundle must match the approved build platform.")
        if self.runtime_argv[1] != self.entrypoint:
            raise ValueError("Runtime argv must name the approved service entrypoint.")
        if self.build_script_policy == "none" and self.build_script:
            raise ValueError("A build script name requires the package_script policy.")
        if self.build_script_policy == "package_script" and not re.fullmatch(r"[A-Za-z0-9:_-]{1,80}", self.build_script):
            raise ValueError("The approved package build script must be a bounded package.json script name.")
        if self.egress_profile == "public_http_brokered" and not self.network_policy_sha256:
            raise ValueError("Brokered public egress must bind an immutable network policy digest.")
        if self.egress_profile == "none" and self.network_policy_sha256 is not None:
            raise ValueError("A network policy digest is only valid with brokered public egress.")
        return self


class SourceBuildResult(ContractModel):
    """Worker attestation; an image digest alone does not mean it is enabled."""

    schema_version: Literal[1] = 1
    build_id: StrictStr = Field(pattern=r"^bld_[a-f0-9]{32}$")
    intent_sha256: StrictStr = Field(pattern=_SHA256)
    builder_image: StrictStr = Field(pattern=IMAGE_DIGEST, max_length=2048)
    output_image_id: StrictStr | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    source_archive_sha256: StrictStr = Field(pattern=_SHA256)
    source_derivation_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)
    lockfile_sha256: StrictStr = Field(pattern=_SHA256)
    dependency_bundle_sha256: StrictStr = Field(pattern=_SHA256)
    recipe_sha256: StrictStr = Field(pattern=_SHA256)
    target_platform: Literal["linux/amd64", "linux/arm64"]
    provenance_sha256: StrictStr | None = Field(default=None, pattern=_SHA256)
    evidence_refs: list[StrictStr] = Field(default_factory=list, max_length=32)
    completed_at: StrictInt = Field(ge=0)
    status: Literal["built", "failed", "needs_attention"]
    error_code: StrictStr = Field(default="", pattern=r"^([a-z][a-z0-9_]{0,79})?$")
    diagnostic_excerpt: StrictStr = Field(default="", max_length=12_000)

    @model_validator(mode="after")
    def coherent_result(self) -> "SourceBuildResult":
        if self.status == "built" and (self.error_code or not self.output_image_id or not self.provenance_sha256):
            raise ValueError("A successful build requires an image digest and provenance digest, without an error code.")
        if self.status != "built" and not self.error_code:
            raise ValueError("A failed or uncertain build requires a stable error code.")
        return self


def assert_source_build_worker_compatible(
    intent: NodeMcpBuildIntent,
    worker: SourceBuildWorkerCapabilities,
    *,
    now_epoch: int,
    max_age_seconds: int = 120,
) -> None:
    """Fail closed before approval if a fresh worker cannot enforce the intent."""
    if worker.worker_id != intent.worker_id:
        raise ValueError("worker_identity_mismatch")
    if max_age_seconds < 1 or now_epoch < worker.observed_at or now_epoch - worker.observed_at > max_age_seconds:
        raise ValueError("worker_capabilities_stale")
    if not worker.source_build_enabled:
        raise ValueError("source_build_not_supported")
    if intent.source_derivation and not worker.source_derivation_supported:
        raise ValueError("source_build_derivation_unsupported")
    if intent.recipe_version not in worker.recipe_versions or intent.recipe_sha256 not in worker.recipe_sha256_digests:
        raise ValueError("source_build_recipe_unsupported")
    if intent.target_platform not in worker.platforms or intent.transport not in worker.transports:
        raise ValueError("source_build_target_unsupported")
    if intent.builder_image not in worker.builder_images or intent.runtime_image not in worker.runtime_images:
        raise ValueError("source_build_image_unavailable")
    if not any(toolchain.builder_image == intent.builder_image and toolchain.runtime_image == intent.runtime_image
               and toolchain.node_version == intent.node_version and toolchain.npm_version == intent.npm_version
               and toolchain.target_platform == intent.target_platform for toolchain in worker.toolchains):
        raise ValueError("source_build_toolchain_unavailable")
    if not (worker.rootless_podman and worker.cgroup_v2 and worker.offline_build_network
            and worker.enforceable_storage_quota):
        raise ValueError("source_build_isolation_unsupported")
    if worker.max_concurrent_builds < 1 or worker.active_builds >= worker.max_concurrent_builds:
        raise ValueError("source_build_capacity_unavailable")
    if (intent.cpu_millis > worker.max_cpu_millis or intent.memory_bytes > worker.max_memory_bytes
            or intent.pids > worker.max_pids or intent.build_disk_bytes > worker.max_build_disk_bytes
            or intent.build_timeout_seconds > worker.max_build_timeout_seconds):
        raise ValueError("source_build_resource_limits_unsupported")

