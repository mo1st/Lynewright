"""Strict versioned contracts shared by the executor and Lynewright adapters.

These models intentionally contain no tenant authority, database handles,
provider names, or host paths. Scope and effective policy are supplied by the
authenticated service boundary, never by an execution request.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator, model_validator


_IMAGE_DIGEST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[a-f0-9]{64}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def validate_relative_path(value: str) -> str:
    if (not value or len(value) > 1024 or "\x00" in value or "\\" in value
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ValueError("Artifact paths must be bounded POSIX relative paths.")
    if value.startswith("/"):
        raise ValueError("Artifact paths must be relative.")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Artifact paths cannot contain empty, dot, or parent components.")
    return value


class InputArtifact(ContractModel):
    artifact_id: StrictStr = Field(min_length=1, max_length=255)
    sha256: StrictStr
    bytes: StrictInt | None = Field(default=None, ge=0)
    path: StrictStr | None = Field(default=None, min_length=1, max_length=1024, json_schema_extra={
        "pattern": r'^(?!.*(?:^|/)\.{1,2}(?:/|$))[^/\\,\x00-\x1f\x7f:\"]+(?:/[^/\\,\x00-\x1f\x7f:\"]+)*$',
    })

    @model_validator(mode="after")
    def safe_mount(self) -> "InputArtifact":
        value = validate_relative_path(self.artifact_id if self.path is None else self.path)
        if any(character in value for character in (",", ":", '"')):
            raise ValueError("Input paths cannot contain mount-option delimiters.")
        return self

    @property
    def mount_path(self) -> str:
        return self.artifact_id if self.path is None else self.path

    @field_validator("sha256")
    @classmethod
    def valid_hash(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("Artifact SHA-256 must be 64 lowercase hexadecimal characters.")
        return value


class OutputSelection(ContractModel):
    paths: list[StrictStr] = Field(min_length=1, max_length=128)
    required_paths: list[StrictStr] = Field(default_factory=list, max_length=128)
    max_files: StrictInt = Field(default=16, ge=1, le=128)
    max_file_bytes: StrictInt = Field(default=50_000_000, ge=1, le=2_000_000_000)
    max_total_bytes: StrictInt = Field(default=100_000_000, ge=1, le=4_000_000_000)

    @field_validator("paths", "required_paths")
    @classmethod
    def validate_paths(cls, values: list[str]) -> list[str]:
        normalized = [validate_relative_path(value) for value in values]
        if len(normalized) != len(set(normalized)):
            raise ValueError("Artifact paths must be unique.")
        return normalized

    @model_validator(mode="after")
    def required_are_selected(self) -> "OutputSelection":
        if not set(self.required_paths).issubset(self.paths):
            raise ValueError("Required outputs must be included in the selected paths.")
        if len(self.paths) > self.max_files:
            raise ValueError("Selected output count exceeds max_files.")
        return self


class RequestedResources(ContractModel):
    cpu_millis: StrictInt = Field(default=1000, ge=1, le=64_000)
    memory_bytes: StrictInt = Field(default=1_073_741_824, ge=16_777_216, le=274_877_906_944)
    process_limit: StrictInt = Field(default=128, ge=1, le=8192)
    workspace_bytes: StrictInt = Field(default=100_000_000, ge=1_048_576, le=4_000_000_000)
    log_bytes: StrictInt = Field(default=1_000_000, ge=0, le=100_000_000)
    wall_time_seconds: StrictInt = Field(default=900, ge=1, le=604_800)


class ExecutionIntent(ContractModel):
    schema_version: Literal[1]
    idempotency_key: StrictStr = Field(min_length=1, max_length=200)
    execution_reference: StrictStr = Field(min_length=1, max_length=255)
    parent_execution_reference: StrictStr | None = Field(default=None, max_length=255)
    image: StrictStr = Field(min_length=1, max_length=512)
    argv: list[StrictStr] = Field(min_length=1, max_length=256)
    input_artifacts: list[InputArtifact] = Field(default_factory=list, max_length=128)
    outputs: OutputSelection
    resources: RequestedResources = Field(default_factory=RequestedResources)
    network_profile: StrictStr = Field(default="offline", min_length=1, max_length=128)
    secret_profiles: list[StrictStr] = Field(default_factory=list, max_length=32)
    side_effect_classification: Literal["none", "idempotent", "non_idempotent"] = "none"

    @model_validator(mode="after")
    def disjoint_inputs(self) -> "ExecutionIntent":
        paths = [item.mount_path for item in self.input_artifacts]
        names = set(paths)
        if len(names) != len(paths) or any("/".join(path.split("/")[:index]) in names
                                            for path in paths for index in range(1, len(path.split("/")))):
            raise ValueError("Input paths must be unique and cannot shadow one another.")
        return self

    @field_validator("image")
    @classmethod
    def require_pinned_image(cls, value: str) -> str:
        if not _IMAGE_DIGEST.fullmatch(value):
            raise ValueError("Images must be referenced by a pinned sha256 digest.")
        return value

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, values: list[str]) -> list[str]:
        if not values or not values[0] or sum(len(value.encode("utf-8")) for value in values) > 65_536:
            raise ValueError("Argument vector is empty or exceeds the 64 KiB bound.")
        if any("\x00" in value for value in values):
            raise ValueError("Arguments cannot contain NUL characters.")
        return values

    @field_validator("secret_profiles")
    @classmethod
    def unique_secret_profiles(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("Secret profile references must be unique.")
        return values


class ArtifactManifestEntry(ContractModel):
    path: StrictStr
    content_type: StrictStr = Field(max_length=120)
    bytes: StrictInt = Field(ge=0)
    sha256: StrictStr
    artifact_ref: StrictStr = Field(min_length=1, max_length=1024)
    producer: StrictStr = Field(min_length=1, max_length=255)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        return validate_relative_path(value)

    @field_validator("sha256")
    @classmethod
    def valid_hash(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("Artifact SHA-256 must be 64 lowercase hexadecimal characters.")
        return value


class ArtifactManifest(ContractModel):
    schema_version: Literal[1]
    job_id: StrictStr = Field(min_length=1, max_length=128)
    attempt: StrictInt = Field(ge=1)
    complete: bool
    entries: list[ArtifactManifestEntry] = Field(max_length=128)

    @model_validator(mode="after")
    def unique_paths(self) -> "ArtifactManifest":
        paths = [entry.path for entry in self.entries]
        if len(paths) != len(set(paths)):
            raise ValueError("Manifest paths must be unique.")
        return self


class ExecutionStatus(ContractModel):
    schema_version: Literal[1]
    job_id: StrictStr
    lifecycle: Literal[
        "accepted", "preparing", "running", "exporting", "cancellation_requested",
        "succeeded", "failed", "cancelled", "indeterminate",
    ]
    latest_event_sequence: StrictInt = Field(ge=0)
    created_at: StrictStr
    updated_at: StrictStr
    policy: dict[str, Any]
    recovery_state: Literal["normal", "reconciling", "retrying", "indeterminate"]
    cleanup_state: Literal["not_required", "pending", "complete", "failed"]


class ExecutionResult(ContractModel):
    schema_version: Literal[1]
    job_id: StrictStr
    lifecycle: Literal["succeeded", "failed", "cancelled", "indeterminate"]
    exit_code: StrictInt | None = None
    signal: StrictInt | None = None
    reason: StrictStr = Field(max_length=255)
    started_at: StrictStr | None = None
    completed_at: StrictStr
    export_status: Literal["committed", "incomplete", "failed", "none"]
    manifest: ArtifactManifest | None = None
    manifest_sha256: StrictStr | None = None
    applied_policy: dict[str, Any]
    containment_evidence: dict[str, Any]
    measurements: dict[str, Any]
    diagnostics: StrictStr = Field(default="", max_length=8192)
    cleanup_state: Literal["pending", "complete", "failed"]

    @field_validator("manifest_sha256")
    @classmethod
    def valid_manifest_hash(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256.fullmatch(value):
            raise ValueError("Manifest SHA-256 must be 64 lowercase hexadecimal characters.")
        return value

    @model_validator(mode="after")
    def manifest_hash_pair(self) -> "ExecutionResult":
        if (self.manifest is None) != (self.manifest_sha256 is None):
            raise ValueError("Manifest and manifest_sha256 must be provided together.")
        return self


class ArtifactAcknowledgementEntry(ContractModel):
    path: StrictStr
    media_id: StrictStr = Field(min_length=1, max_length=128)
    sha256: StrictStr
    bytes: StrictInt = Field(ge=0)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        return validate_relative_path(value)

    @field_validator("sha256")
    @classmethod
    def valid_hash(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("Artifact SHA-256 must be 64 lowercase hexadecimal characters.")
        return value


class ArtifactAcknowledgement(ContractModel):
    schema_version: Literal[1]
    job_id: StrictStr = Field(min_length=1, max_length=128)
    manifest_sha256: StrictStr
    entries: list[ArtifactAcknowledgementEntry] = Field(max_length=128)

    @field_validator("manifest_sha256")
    @classmethod
    def valid_manifest_hash(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("Manifest SHA-256 must be 64 lowercase hexadecimal characters.")
        return value

    @model_validator(mode="after")
    def unique_paths(self) -> "ArtifactAcknowledgement":
        paths = [entry.path for entry in self.entries]
        if len(paths) != len(set(paths)):
            raise ValueError("Acknowledged artifact paths must be unique.")
        return self


def canonical_json(value: BaseModel | dict[str, Any]) -> str:
    if isinstance(value, BaseModel):
        # Optional newer fields must not change persisted v1 intent/result hashes, including when nested.
        def model_document(model: BaseModel) -> dict[str, Any]:
            document = model.model_dump(mode="json")
            for name in type(model).model_fields:
                nested = getattr(model, name)
                if name in {"source_derivation", "source_derivation_sha256"} and nested is None:
                    document.pop(name, None)
                elif name == "diagnostic_excerpt" and nested == "":
                    document.pop(name, None)
                elif isinstance(nested, BaseModel):
                    document[name] = model_document(nested)
                elif isinstance(nested, list):
                    document[name] = [model_document(item) if isinstance(item, BaseModel) else encoded
                                       for item, encoded in zip(nested, document[name])]

            return document

        document = model_document(value)
    else:
        document = value
    return json.dumps(document, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def request_sha256(intent: ExecutionIntent) -> str:
    return hashlib.sha256(canonical_json(intent).encode("utf-8")).hexdigest()

