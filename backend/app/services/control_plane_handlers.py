"""Built-in, scope-aware handlers exposed through Control Plane action tokens."""
from __future__ import annotations

from typing import Any, Callable

from app.services.control_plane_actions import ControlPlaneActionDispatcher
from app.services.integration_service_contracts import IntegrationServiceContractRegistry
from app.services.platform_services import PlatformConflictError, PlatformValidationError
from app.services.social_publisher_contract import SOCIAL_PUBLISHER_CONTRACT


RESOURCE_RECONCILE_CAPABILITY = "resource.lifecycle.reconcile"
_DEFAULT_HANDLER_REGISTRARS: list[Callable[[str, ControlPlaneActionDispatcher], None]] = []
SOCIAL_PUBLISH_CREATE_CAPABILITY = "social.publish.create"
SOCIAL_PUBLISH_SCHEDULE_CAPABILITY = "social.publish.schedule"


def register_social_publishing_handlers(
    *,
    dispatcher: ControlPlaneActionDispatcher,
    services: IntegrationServiceContractRegistry,
    require_verified: bool = True,
) -> None:
    """Bridge provider-neutral publish actions to the selected service contract.

    Provider adapters register a single ``lynewright.social.publisher`` service
    contribution; Core owns the action-token boundary.  The token's provider
    claim is checked against the durable provider selection before invocation,
    so a missing or unavailable selection cannot silently fall back to another
    publisher.  Registration is idempotent for one service-registry instance,
    which keeps adapter reloads from creating duplicate handlers.
    """
    if not isinstance(services, IntegrationServiceContractRegistry):
        raise PlatformValidationError("Social publishing handlers require a service contract registry.")
    existing = getattr(dispatcher, "_social_publishing_services", None)
    if existing is not None:
        if existing.contributions is not services.contributions:
            raise PlatformConflictError("Social publishing handlers are already bound to another service registry.")
        return
    def invoke_selected(claims: dict[str, Any], payload: dict[str, Any], *, operation: str) -> dict[str, Any]:
        claimed_provider = str(claims.get("integration_id") or "")
        if not claimed_provider:
            raise PlatformValidationError("Publishing actions require an explicit provider scope.")
        project_id = str(claims.get("project_id") or "") or None
        provider = services.resolve(SOCIAL_PUBLISHER_CONTRACT, project_id=project_id)
        if provider.integration_id != claimed_provider:
            raise PlatformConflictError("Publishing requires the explicitly selected provider.")
        claimed_connection = str(claims.get("connection_id") or "") or None
        if provider.connection_id and provider.connection_id != claimed_connection:
            raise PlatformConflictError("Publishing action is outside the selected provider connection.")
        return services.invoke(
            SOCIAL_PUBLISHER_CONTRACT,
            operation,
            payload,
            project_id=project_id,
            require_verified=require_verified,
        )

    create = lambda claims, payload: invoke_selected(claims, payload, operation="posts.create")
    schedule = lambda claims, payload: invoke_selected(claims, payload, operation="posts.schedule")
    dispatcher.register(
        capability_id=SOCIAL_PUBLISH_CREATE_CAPABILITY,
        action="create",
        handler=create,
    )
    dispatcher.register(
        capability_id=SOCIAL_PUBLISH_SCHEDULE_CAPABILITY,
        action="schedule",
        handler=schedule,
    )
    dispatcher._social_publishing_services = services
    dispatcher._social_publishing_handlers = {"create": create, "schedule": schedule}


def unregister_social_publishing_handlers(
    *, dispatcher: ControlPlaneActionDispatcher, services: IntegrationServiceContractRegistry,
) -> bool:
    """Dispose one provider-neutral social bridge without touching Core handlers."""
    existing = getattr(dispatcher, "_social_publishing_services", None)
    if existing is None or existing.contributions is not services.contributions:
        return False
    handlers = getattr(dispatcher, "_social_publishing_handlers", {})
    dispatcher.unregister(capability_id=SOCIAL_PUBLISH_CREATE_CAPABILITY, action="create", handler=handlers["create"])
    dispatcher.unregister(capability_id=SOCIAL_PUBLISH_SCHEDULE_CAPABILITY, action="schedule", handler=handlers["schedule"])
    dispatcher._social_publishing_services = None
    dispatcher._social_publishing_handlers = {}
    return True


def register_default_control_plane_handler(
    registrar: Callable[[str, ControlPlaneActionDispatcher], None],
) -> Callable[[], bool]:
    """Contribute an optional handler set; no product handlers are built in."""
    if not callable(registrar):
        raise PlatformValidationError("Control Plane handler registrar must be callable.")
    _DEFAULT_HANDLER_REGISTRARS.append(registrar)

    def unregister() -> bool:
        if registrar not in _DEFAULT_HANDLER_REGISTRARS:
            return False
        _DEFAULT_HANDLER_REGISTRARS.remove(registrar)
        return True

    return unregister


def register_default_control_plane_handlers(*, tenant_id: str, dispatcher: ControlPlaneActionDispatcher) -> None:
    if not tenant_id:
        raise PlatformValidationError("Control Plane handlers require a tenant id.")
    from app.services.resource_lifecycle_host import run_resource_lifecycle_tick

    def reconcile(_claims: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        raw_limit = payload.get("max_items", 10)
        try:
            max_items = max(1, min(int(raw_limit), 100))
        except (TypeError, ValueError) as exc:
            raise PlatformValidationError("Resource reconciliation max_items must be an integer.") from exc
        raw_tick = payload.get("tick")
        try:
            tick = int(raw_tick) if raw_tick is not None else None
        except (TypeError, ValueError) as exc:
            raise PlatformValidationError("Resource reconciliation tick must be an integer.") from exc
        return run_resource_lifecycle_tick(tenant_id, max_items=max_items, tick=tick)

    dispatcher.register(
        capability_id=RESOURCE_RECONCILE_CAPABILITY,
        action="reconcile",
        handler=reconcile,
    )
    for registrar in tuple(_DEFAULT_HANDLER_REGISTRARS):
        registrar(tenant_id, dispatcher)


__all__ = [
    "RESOURCE_RECONCILE_CAPABILITY",
    "SOCIAL_PUBLISH_CREATE_CAPABILITY",
    "SOCIAL_PUBLISH_SCHEDULE_CAPABILITY",
    "register_default_control_plane_handler",
    "register_default_control_plane_handlers",
    "register_social_publishing_handlers",
    "unregister_social_publishing_handlers",
]
