"""Transport-neutral inputs for external automation planning."""
from __future__ import annotations

from typing import Any

from pydantic import Field, model_validator

from app.services.platform_models import _PlatformInput


class AutomationPlanInput(_PlatformInput):
    project_id: str = Field(min_length=1, max_length=160)
    objective: str = Field(min_length=1, max_length=2_000)
    line_name: str = Field(min_length=1, max_length=200)
    definition: dict[str, Any]
    constraints: dict[str, Any] = Field(default_factory=dict, max_length=40)
    plan_id: str | None = Field(default=None, pattern=r"^apl_[a-f0-9]{32}$")
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def revision_requires_version(self) -> "AutomationPlanInput":
        if (self.plan_id is None) != (self.expected_revision is None):
            raise ValueError("plan_id and expected_revision must be supplied together when revising a plan.")
        return self


class AutomationPlanEditInput(_PlatformInput):
    """Only the changes, against one exact version: a saved plan revision or a line that was made from one."""

    project_id: str = Field(min_length=1, max_length=160)
    objective: str = Field(min_length=1, max_length=2_000)
    line_name: str | None = Field(default=None, max_length=200)
    constraints: dict[str, Any] | None = Field(default=None, max_length=40)
    plan_id: str | None = Field(default=None, pattern=r"^apl_[a-f0-9]{32}$")
    expected_revision: int | None = Field(default=None, ge=1)
    base_plan_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    base_line_id: str | None = Field(default=None, min_length=1, max_length=160)
    base_definition_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # Checked by json_edits. Typed fields would strip spaces from the texts to find and to write.
    edits: list[Any]

    @model_validator(mode="after")
    def names_one_exact_base(self) -> "AutomationPlanEditInput":
        if self.base_line_id is not None:
            if self.base_definition_sha256 is None or self.base_plan_hash is not None:
                raise ValueError("Edits to a line need base_line_id and base_definition_sha256, both from lines.get, and no base_plan_hash.")
        elif self.plan_id is None or self.expected_revision is None or self.base_plan_hash is None or self.base_definition_sha256 is not None:
            raise ValueError("Edits need the exact version they start from: plan_id, expected_revision and base_plan_hash of a plan, "
                             "or base_line_id and base_definition_sha256 of a line.")
        return self


class AutomationPlanReference(_PlatformInput):
    project_id: str = Field(min_length=1, max_length=160)


class AutomationPlanApplyInput(AutomationPlanReference):
    revision: int = Field(ge=1)
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class AutomationPlanAuthorizationInput(AutomationPlanApplyInput):
    pass
