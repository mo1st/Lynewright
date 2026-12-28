"""HTTP request and response models for first-party MCP OAuth."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MCPOAuthDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved: bool
    scopes: list[str] = Field(default_factory=list, max_length=128)
    confirm_writes: bool = False
    # An earlier connection of the same person that this one takes the place of.
    # It must be chosen by hand: application names are not verified.
    replaces_connection_id: str | None = Field(default=None, max_length=64)

    @field_validator("scopes")
    @classmethod
    def unique_scopes(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("Duplicate scopes are not allowed.")
        return value


class MCPOAuthPermissionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scopes: list[str] = Field(max_length=128)
    # The list the person saw when they started editing. A stale page is refused.
    current_scopes: list[str] = Field(max_length=128)
    confirm_writes: bool = False


class MCPOAuthReplaceableConnection(BaseModel):
    id: str
    application_name: str
    redirect_origins: list[str]
    created_at: str
    status: str
    last_used_at: float | None = None
    approved_scopes: list[str]
    preselected_scopes: list[str]


class MCPOAuthRequestDetails(BaseModel):
    request_id: str
    application_name: str
    redirect_origin: str
    requested_scopes: list[str]
    default_scopes: list[str]
    account_email: str
    expires_at: float
    replaceable_connections: list[MCPOAuthReplaceableConnection] = Field(default_factory=list)


class MCPOAuthDecisionResult(BaseModel):
    redirect_to: str


class MCPOAuthConnection(BaseModel):
    id: str
    application_name: str
    account_email: str
    approved_scopes: list[str]
    created_at: str
    revoked_at: str | None = None
    can_add_permissions: bool = False
    status: str = "signed_out"
    last_used_at: float | None = None
    signed_in_until: float | None = None
    reconnect_by: float | None = None
    reconnect_soon: bool = False
