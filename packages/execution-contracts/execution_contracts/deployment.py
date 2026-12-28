"""Versioned, application-neutral deployment work description (no secrets)."""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from .deployment_recipe import RECIPE_SHA256


IMAGE_PATTERN = r"^[a-z0-9][a-z0-9.:-]*/[a-z0-9][a-z0-9/._-]*@sha256:[a-f0-9]{64}$"


class DeploymentIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1] = 1
    deployment_id: str = Field(pattern=r"^dep_[a-f0-9]{32}$")
    replaces_deployment_id: str | None = Field(default=None, pattern=r"^dep_[a-f0-9]{32}$", exclude_if=lambda value: value is None)
    tenant_id: str = Field(min_length=1, max_length=160)
    project_id: str = Field(min_length=1, max_length=256)
    integration_id: str = Field(pattern=r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$", max_length=160)
    worker_id: str = Field(pattern=r"^dw_[a-f0-9]{32}$")
    kind: Literal["package", "container"]
    image: str = Field(pattern=IMAGE_PATTERN, max_length=2048)
    manifest_module: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$", max_length=240)
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    recipe_sha256: str = Field(default=RECIPE_SHA256, pattern=r"^[a-f0-9]{64}$")
    wheel_filename: str | None = Field(default=None, max_length=240)
    wheel_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    wheel_bytes: int | None = Field(default=None, ge=1, le=100_000_000)
    cpu_millis: int = Field(ge=100, le=8000)
    memory_bytes: int = Field(ge=134_217_728, le=8_589_934_592)
    pids: int = Field(ge=16, le=1024)
    tmp_bytes: int = Field(default=268_435_456, ge=1_048_576, le=536_870_912)
    egress: Literal["none"] = "none"

    @model_validator(mode="after")
    def coherent_artifact(self):
        if self.recipe_sha256 != RECIPE_SHA256:
            raise ValueError("Deployment recipe is not supported by this contract version.")
        if self.kind == "package":
            if not all((self.wheel_filename, self.wheel_sha256, self.wheel_bytes)):
                raise ValueError("Package deployment requires an exact wheel artifact.")
            if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", self.wheel_filename or ""):
                raise ValueError("Wheel filename must be a plain wheel basename.")
        elif any(value is not None for value in (self.wheel_filename, self.wheel_sha256, self.wheel_bytes)):
            raise ValueError("Container deployment cannot include a wheel.")
        return self
