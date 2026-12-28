"""Disconnect every AI app that one person connected."""
from __future__ import annotations

from app.config import get_settings
from app.services.mcp_oauth import MCPOAuthService, canonical_public_origin
from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService
from app.services.platform_services import PlatformStore


def disconnect_all(user_id: int, email: str) -> int:
    """End this person's app connections and turn off the access keys they created.

    Other people's apps keep working. Keys are turned off, not deleted, so they
    stay visible in the list. Returns how many were disconnected.
    """
    store = PlatformStore()
    issuer = canonical_public_origin(get_settings().public_url or "http://127.0.0.1:8000")
    connections = MCPOAuthService(
        store, issuer_url=f"{issuer}/", resource_url=f"{issuer}/mcp",
    ).revoke_all_grants(int(user_id))
    keys = ClientAuthorizationService(store).disable_clients_of(
        int(user_id), email, actor=CapabilityActor.platform_manager(),
    )
    return connections + keys
