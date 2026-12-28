"""Immutable private MCP hosting contracts; no arbitrary internal endpoints."""
from __future__ import annotations

import re
import hashlib
from urllib.parse import urlsplit
from typing import Literal

from pydantic import Field, StrictInt, StrictStr, field_validator, model_validator
from .models import ContractModel, canonical_json
from .source_build import NodeMcpBuildIntent, IMAGE_DIGEST


class PublicEgressPolicy(ContractModel):
    allowed_hosts: list[StrictStr] = Field(default_factory=list, max_length=64)
    max_connections: StrictInt = Field(default=8, ge=1, le=16)
    max_connection_bytes: StrictInt = Field(default=16_777_216, ge=1024, le=33_554_432)
    max_connection_seconds: StrictInt = Field(default=30, ge=1, le=60)

    @field_validator("allowed_hosts")
    @classmethod
    def dns_names(cls, values):
        for value in values:
            if value != "*" and not re.fullmatch(r"(?:\*\.)?[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", value):
                raise ValueError("Egress hosts must be lowercase DNS names, wildcard subdomains, or explicit all-public '*'.")
        if len(values) != len(set(values)): raise ValueError("Egress host patterns must be unique.")
        return values


class CompanionFile(ContractModel):
    path: StrictStr = Field(max_length=256, pattern=r"^/(?:etc|app)/[A-Za-z0-9_-]+/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+$")
    content: StrictStr = Field(max_length=32_768)

    @field_validator("path")
    @classmethod
    def safe_config_path(cls, value):
        if any(part in {".", ".."} for part in value.split("/")):
            raise ValueError("Companion configuration paths cannot traverse directories.")
        return value


class CompanionService(ContractModel):
    name: StrictStr = Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")
    image: StrictStr = Field(pattern=IMAGE_DIGEST, max_length=2048)
    port: StrictInt = Field(ge=1024, le=65535)
    # The first service lane requires Python 3 for its fixed socket relay.
    python: StrictStr = Field(default='python3',max_length=256,pattern=r'^(?:python(?:3(?:\.[0-9]+)?)?|/(?:usr|opt|app)/(?:[A-Za-z0-9_.-]+/)*python(?:3(?:\.[0-9]+)?)?)$')
    argv: list[StrictStr] = Field(default_factory=list, max_length=32)
    user: StrictStr = Field(default="10001:10001", pattern=r"^[0-9]{1,5}:[0-9]{1,5}$")
    environment: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=32)
    files: list[CompanionFile] = Field(default_factory=list, max_length=8)
    temporary_paths: list[StrictStr] = Field(default_factory=list, max_length=4)
    memory_bytes: StrictInt = Field(default=268_435_456, ge=134_217_728, le=8_589_934_592)
    cpu_millis: StrictInt = Field(default=500, ge=100, le=8000)
    pids: StrictInt = Field(default=64, ge=16, le=256)
    max_image_bytes: StrictInt = Field(default=536_870_912, ge=1_048_576, le=8_589_934_592)

    @model_validator(mode="after")
    def bounded_service(self):
        if any(part in {'.','..'} for part in self.python.split('/')):
            raise ValueError('Relay interpreter paths cannot traverse directories.')
        if self.image.split("/", 1)[0] not in {"docker.io", "ghcr.io", "quay.io"}:
            raise ValueError("Companion images must use an admitted public OCI registry and an exact digest.")
        repository=self.image.split('/',1)[1].split('@',1)[0]
        if any(not re.fullmatch(r'[a-z0-9]+(?:[._-]+[a-z0-9]+)*',part) for part in repository.split('/')):
            raise ValueError('Companion image repository paths must use OCI name components without traversal.')
        if any(not value or len(value) > 2048 or any(ord(c) < 32 for c in value) for value in self.argv):
            raise ValueError("Companion argv must contain bounded literal arguments.")
        if len({f.path for f in self.files}) != len(self.files): raise ValueError("Companion config paths must be unique.")
        for path in self.temporary_paths:
            if not re.fullmatch(r"/(?:var/cache|app)/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", path):
                raise ValueError("Temporary service paths must stay under /var/cache or /app.")
        SourceRuntimeIntent.bounded_application_environment(self.environment)
        return self


class SourceRuntimeIntent(ContractModel):
    schema_version: Literal[1] = 1
    runtime_id: StrictStr = Field(pattern=r"^srt_[a-f0-9]{32}$")
    build_intent: NodeMcpBuildIntent
    build_intent_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    image_id: StrictStr = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    transport_recipe_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    environment: dict[StrictStr, StrictStr] = Field(default_factory=dict, max_length=32)
    egress_profile: Literal["none", "brokered_http"] = "none"
    network: PublicEgressPolicy = Field(default_factory=PublicEgressPolicy)
    companions: list[CompanionService] = Field(default_factory=list, max_length=3)
    broker_recipe_sha256: StrictStr = Field(default="", pattern=r"^([a-f0-9]{64})?$")
    tmp_bytes: StrictInt = Field(default=67_108_864, ge=1_048_576, le=268_435_456)
    memory_bytes: StrictInt = Field(default=268_435_456,ge=134_217_728,le=8_589_934_592)
    cpu_millis: StrictInt = Field(default=500,ge=100,le=8000)
    pids: StrictInt = Field(default=64,ge=16,le=256)

    @model_validator(mode="after")
    def bind_build_intent(self):
        if hashlib.sha256(canonical_json(self.build_intent).encode()).hexdigest() != self.build_intent_sha256:
            raise ValueError("Private runtime must bind the exact build intent.")
        if self.build_intent.egress_profile != "none" or self.build_intent.credential_refs:
            raise ValueError("This private runtime lane has no egress or credential injection.")
        if len({c.name for c in self.companions}) != len(self.companions): raise ValueError("Companion names must be unique.")
        if self.egress_profile == "none" and (self.companions or self.network.allowed_hosts or self.broker_recipe_sha256):
            raise ValueError("Companions and public access require explicit brokered hosting approval.")
        if self.egress_profile == "brokered_http" and not self.broker_recipe_sha256:
            raise ValueError("Brokered hosting must bind the reviewed broker recipe.")
        if self.egress_profile == 'brokered_http' and (self.build_intent.service_port == 18080 or any(c.port == 18080 for c in self.companions)):
            raise ValueError('Port 18080 is reserved for the managed loopback proxy.')
        return self

    @property
    def reserved_memory_bytes(self):
        return self.memory_bytes + sum(c.memory_bytes for c in self.companions)

    @field_validator("environment")
    @classmethod
    def bounded_application_environment(cls, values):
        for key, value in values.items():
            if (not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", key)
                    or re.search(r"TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|COOKIE|SESSION|BEARER|(^|_)KEY($|_)", key)
                    or key in {"PATH", "HOME", "NODE_OPTIONS", "NODE_PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
                    or key.startswith(("LYNEWRIGHT_", "PYTHON", "NPM_", "LD_"))
                    or (key.startswith("NODE_") and key != "NODE_ENV")
                    or len(value) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError("Runtime configuration must use bounded application variables; credentials and interpreter overrides are unsupported.")
            if key == "NODE_ENV" and value not in {"production", "development", "test"}:
                raise ValueError("NODE_ENV must use a standard environment name.")
            if value.startswith(("http://", "https://")):
                parts = urlsplit(value)
                if parts.username or parts.password or parts.query or parts.fragment:
                    raise ValueError("Runtime URL configuration cannot carry credentials, query values or fragments.")
        return values


class SourceRuntimeWorkerCapabilities(ContractModel):
    schema_version: Literal[1] = 1
    worker_id: StrictStr = Field(pattern=r"^dw_[a-f0-9]{32}$")
    observed_at: StrictInt = Field(ge=0)
    private_mcp_enabled: bool
    rootless_podman: bool
    cgroup_v2: bool
    network_isolated: bool
    platforms: list[Literal["linux/amd64", "linux/arm64"]] = Field(max_length=2)
    transports: list[Literal["mcp_http", "mcp_stdio"]] = Field(max_length=2)
    transport_recipe_sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    max_runtimes: StrictInt = Field(ge=1, le=16)
    retained_runtimes: StrictInt | None = Field(default=None, ge=0)
    reserved_memory_bytes: StrictInt | None = Field(default=None, ge=0)
    held_by_needs_attention: StrictInt | None = Field(default=None, ge=0)
    max_total_memory_bytes: StrictInt = Field(ge=134_217_728, le=17_179_869_184)
    max_memory_bytes: StrictInt = Field(ge=134_217_728, le=8_589_934_592)
    max_cpu_millis: StrictInt = Field(ge=100, le=8000)
    max_pids: StrictInt = Field(ge=16, le=1024)
    # max_* above are the worker's enforced host ceilings. default_* are the
    # operator-configured starting limits; Lynewright settings may choose any
    # effective value up to the ceiling. Older workers omit these fields.
    default_runtimes: StrictInt | None = Field(default=None, ge=1, le=16)
    default_total_memory_bytes: StrictInt | None = Field(default=None, ge=134_217_728, le=17_179_869_184)
    default_memory_bytes: StrictInt | None = Field(default=None, ge=134_217_728, le=8_589_934_592)
    default_cpu_millis: StrictInt | None = Field(default=None, ge=100, le=8000)
    max_companion_image_bytes: StrictInt | None = Field(default=None, ge=1_048_576, le=8_589_934_592)
    default_companion_image_bytes: StrictInt | None = Field(default=None, ge=1_048_576, le=8_589_934_592)
    host_memory_bytes: StrictInt | None = Field(default=None, ge=0)
    host_reserved_memory_bytes: StrictInt | None = Field(default=None, ge=0)
    host_cpu_millis: StrictInt | None = Field(default=None, ge=0)
    brokered_http: bool = False
    companion_services: bool = False
    broker_recipe_sha256: StrictStr = Field(default="", pattern=r"^([a-f0-9]{64})?$")
