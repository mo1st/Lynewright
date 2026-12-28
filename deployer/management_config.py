"""Independent operator configuration for the management endpoint."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator


Identity = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def owned_file(path: Path, *, private: bool, limit: int) -> bytes:
    """Read a bounded regular file without following symlinks."""
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("An absolute path without symlinks is required")
    if os.name == "posix":
        for directory in path.parents:
            ancestor = directory.stat()
            if (ancestor.st_uid not in {0, os.getuid()}
                    or (ancestor.st_mode & 0o022 and not ancestor.st_mode & stat.S_ISVTX)):
                raise ValueError("Unsafe operator path ancestry")
        parent = path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & (0o077 if private else 0o022):
            raise ValueError("Unsafe operator directory ownership or permissions")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Expected a bounded regular operator file")
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022)):
            raise ValueError("Unsafe operator file ownership or permissions")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            body = stream.read(limit + 1)
        if len(body) > limit:
            raise ValueError("Operator file exceeds its size limit")
        return body
    finally:
        os.close(fd)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ManagedService(StrictModel):
    id: Identity
    unit: Annotated[str, Field(pattern=r"^lynewright-[a-z0-9][a-z0-9-]{0,80}\.service$")]
    unit_sha256: Digest
    health_port: Annotated[int, Field(ge=1, le=65535)] | None = None


class GenerationMember(StrictModel):
    service_id: Identity
    role: Literal["ingress", "api", "mcp", "writer"]
    container_id: Digest
    image_id: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    runtime_sha256: Digest


class SnapshotStore(StrictModel):
    volume: Annotated[str, Field(pattern=r"^lynewright-[a-z0-9-]{1,80}$")]
    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
    kind: Literal["sqlite", "files"]


class ManagedReleaseIdentity(StrictModel):
    protocol: Literal["lynewright.managed-release-identity.v1"]
    kind: Literal["baseline", "target"]
    installation_id: Identity
    base_registration_sha256: Digest
    bundle_id: Digest
    artifact_digest: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    image_id: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    expected_version: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
    target_version: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")]
    release_key_sha256: Digest
    builder_key_sha256: Digest
    provenance_digest: Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
    supervisor_min: int = Field(ge=0)
    supervisor_max: int = Field(ge=0)
    schema_min: int = Field(ge=0)
    schema_max: int = Field(ge=0)
    schema_effect: Literal["none"]

    @model_validator(mode="after")
    def validate_compatibility(self):
        if self.release_key_sha256 == self.builder_key_sha256:
            raise ValueError("Distinct release and builder trust required")
        if (self.supervisor_min > self.supervisor_max or self.schema_min > self.schema_max
                or not self.expected_version):
            raise ValueError("Invalid release compatibility contract")
        return self


class ManagedGeneration(StrictModel):
    protocol: Literal["lynewright.container-generation.v1"]
    storage_identity_protocol: Literal["device-inode.v1", "lynewright.ext4-storage-object.v2"] | None = None
    profile: Literal["legacy", "managed-private-v1"] = "legacy"
    release_identity: ManagedReleaseIdentity | None = None
    id: Identity
    members: Annotated[list[GenerationMember], Field(min_length=3, max_length=16)]
    volumes: Annotated[list[Annotated[str, Field(pattern=r"^lynewright-[a-z0-9-]{1,80}$")]], Field(min_length=1, max_length=8)]
    networks: Annotated[list[Annotated[str, Field(pattern=r"^lynewright-[a-z0-9-]{1,80}$")]], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def validate_members(self):
        if (any(sum(m.role == role for m in self.members) != 1 for role in ("ingress", "api", "mcp"))
                or len({m.container_id for m in self.members}) != len(self.members)
                or len({m.service_id for m in self.members}) != len(self.members)
                or len(set(self.volumes)) != len(self.volumes) or len(set(self.networks)) != len(self.networks)):
            raise ValueError("Invalid generation inventory")
        if (self.profile == "managed-private-v1") != (self.release_identity is not None):
            raise ValueError("Managed generation release identity required")
        return self

    @model_serializer(mode="wrap")
    def serialize_contract(self, handler):
        value = handler(self)
        if self.storage_identity_protocol is None:
            value.pop("storage_identity_protocol", None)
        return value


class ManagementClient(StrictModel):
    id: Identity
    token_sha256: Digest
    expires_at: Annotated[int, Field(gt=0)]
    enabled: bool = True
    services: Annotated[list[Identity], Field(min_length=1, max_length=32)]
    restart: bool = False
    release_stage: bool = False
    schema_inspect: bool = False
    candidate_run: bool = False
    full_state_validate: bool = False
    generation_fence: bool = False
    generation_snapshot: bool = False
    generation_materialize: bool = False
    generation_launch: bool = False
    generation_target_verify: bool = False
    generation_cutover: bool = False
    generation_rollback: bool = False
    generation_target_retire: bool = False
    generation_source_resume: bool = False
    readiness_refresh: bool = False
    storage_identity_adopt: bool = False
    ingress_restart: bool = False
    ingress_activate: bool = False

    @model_serializer(mode="wrap")
    def serialize_grant(self, handler):
        value = handler(self)
        # Preserve existing signed grant hashes until these newer grants are enabled.
        for name in ("generation_target_verify", "generation_cutover", "generation_rollback"):
            if not getattr(self, name):
                value.pop(name, None)
        return value


class ManagementConfig(StrictModel):
    version: Literal[1]
    installation_id: Identity
    audience: str
    clients: Annotated[list[ManagementClient], Field(min_length=1, max_length=32)]
    services: Annotated[list[ManagedService], Field(min_length=1, max_length=32)]
    approver_public_key: Digest | None = None
    release_public_key: Digest | None = None
    builder_public_key: Digest | None = None
    database_path: str | None = None
    generation: ManagedGeneration | None = None
    snapshot_stores: Annotated[list[SnapshotStore], Field(max_length=32)] = []

    @model_validator(mode="after")
    def validate_registry(self):
        if self.database_path is not None and (not Path(self.database_path).is_absolute() or len(self.database_path) > 1024):
            raise ValueError("Database path must be absolute")
        url = urlsplit(self.audience)
        if (url.scheme != "https" or not url.hostname or url.path != "/mcp"
                or url.username or url.password or url.query or url.fragment):
            raise ValueError("Management audience must be an HTTPS /mcp URL")
        service_ids = {s.id for s in self.services}
        if (len(service_ids) != len(self.services)
                or len({s.unit for s in self.services}) != len(self.services)
                or len({c.id for c in self.clients}) != len(self.clients)
                or len({c.token_sha256 for c in self.clients}) != len(self.clients)):
            raise ValueError("Duplicate management identities or services")
        if any(not set(c.services) <= service_ids for c in self.clients):
            raise ValueError("Client references an unregistered service")
        if self.generation is not None and not {m.service_id for m in self.generation.members} <= service_ids:
            raise ValueError("Generation references an unregistered service")
        if self.snapshot_stores:
            if (self.generation is None or {s.volume for s in self.snapshot_stores} != set(self.generation.volumes)
                    or len({(s.volume, s.name) for s in self.snapshot_stores}) != len(self.snapshot_stores)
                    or sum(s.kind == "sqlite" for s in self.snapshot_stores) != 1):
                raise ValueError("Invalid snapshot store inventory")
        if (self.release_public_key is None) != (self.builder_public_key is None):
            raise ValueError("Both release trust keys are required")
        if self.release_public_key is not None and self.release_public_key == self.builder_public_key:
            raise ValueError("Release and builder keys must differ")
        return self


def load_config(path: Path) -> ManagementConfig:
    body = owned_file(path, private=True, limit=65536)
    # Duplicate keys must not make the operator and server interpret different grants.
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate configuration key")
            value[key] = item
        return value
    return ManagementConfig.model_validate(json.loads(body, object_pairs_hook=unique))


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()
