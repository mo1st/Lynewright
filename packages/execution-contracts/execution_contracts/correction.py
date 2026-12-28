"""Domain-neutral artifacts and validation evidence for bounded correction."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictInt, StrictStr, model_validator

from .models import ContractModel

_BOUND_ARGUMENTS = {"artifacts", "validation_report", "validator_revision", "project_id", "idempotency_key"}


class CorrectionArtifact(ContractModel):
    artifact_id: StrictStr = Field(min_length=1, max_length=128)
    sha256: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    bytes: StrictInt = Field(ge=0, le=8_000_000)


class ValidationFinding(ContractModel):
    code: StrictStr = Field(min_length=1, max_length=80)
    message: StrictStr = Field(min_length=1, max_length=500)
    severity: Literal["error", "warning", "info"]


class ValidationReport(ContractModel):
    schema_version: Literal[1]
    validator_revision: StrictStr = Field(min_length=1, max_length=128)
    artifacts: list[CorrectionArtifact] = Field(min_length=1, max_length=8)
    passed: bool
    findings: list[ValidationFinding] = Field(default_factory=list, max_length=16)
    evidence: list[CorrectionArtifact] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def consistent_evidence(self) -> "ValidationReport":
        ids = [item.artifact_id for item in self.artifacts]
        if len(set(ids)) != len(ids):
            raise ValueError("Validation artifact IDs must be unique.")
        if self.passed and any(item.severity == "error" for item in self.findings):
            raise ValueError("Passing validation cannot contain error findings.")
        return self


class CorrectionOperation(ContractModel):
    operation_id: StrictStr = Field(min_length=1, max_length=255)
    revision: StrictStr = Field(min_length=1, max_length=128)
    arguments: dict = Field(default_factory=dict, json_schema_extra={
        "propertyNames": {"not": {"enum": sorted(_BOUND_ARGUMENTS)}},
    })


class CorrectionRequest(ContractModel):
    schema_version: Literal[1]
    artifacts: list[CorrectionArtifact] = Field(min_length=1, max_length=8)
    validator: CorrectionOperation
    corrector: CorrectionOperation
    max_repairs: StrictInt = Field(default=2, ge=0, le=5)
    dispatch_window_seconds: StrictInt = Field(default=1800, ge=60, le=3600)
    max_total_artifact_bytes: StrictInt = Field(default=16_000_000, ge=1, le=32_000_000)
    max_polls: StrictInt = Field(default=120, ge=1, le=1000)

    @model_validator(mode="after")
    def valid_inputs(self) -> "CorrectionRequest":
        ids = [item.artifact_id for item in self.artifacts]
        if len(set(ids)) != len(ids):
            raise ValueError("Initial artifact IDs must be unique.")
        if sum(item.bytes for item in self.artifacts) > self.max_total_artifact_bytes:
            raise ValueError("Initial artifacts exceed the byte budget.")
        for operation in (self.validator, self.corrector):
            if _BOUND_ARGUMENTS & operation.arguments.keys():
                raise ValueError("Operation arguments cannot override correction bindings or host scope.")
        return self
