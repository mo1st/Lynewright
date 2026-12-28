"""Feature-gated registration and approval scopes for VPS/social tools."""
from __future__ import annotations

import os
from typing import Any


VPS_SOCIAL_GATED_TOOLS = frozenset({
    "vps.patch.promote", "vps.patch.rollback", "vps.service.apply_approved_action",
    "social.publish.now", "social.publish.retry_safe", "social.accounts.disconnect",
    "social.publisher_mode.set",
})


def register_vps_social_tools(runtime: Any) -> None:
    from app.services.vps_access.tools import register_vps_tools, vps_mode

    vps_mode()  # An unknown mode stops the start before any tool is registered.
    if os.getenv("LYNEWRIGHT_SOCIAL_DIRECT") == "1":
        from app.services.social.tools import register_social_tools
        register_social_tools(runtime, direct_enabled=True)

    register_vps_tools(runtime)


def approval_details(runtime: Any, name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if name.startswith("vps."):
        from app.services.vps_access.tools import vps_approval_subject
        return vps_approval_subject(runtime, name, args)
    from app.services.social.tools import social_approval_subject
    return social_approval_subject(runtime, name, args)


__all__ = ["VPS_SOCIAL_GATED_TOOLS", "approval_details", "register_vps_social_tools"]
