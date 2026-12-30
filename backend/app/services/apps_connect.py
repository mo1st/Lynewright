"""Makes a running app a tool: finds what it offers and keeps that as an ordinary integration.

Nothing is allowed by this step. Every operation starts switched off and needs its usual approval, and a
new version of the app takes the approval away from each operation that now wants or does something else.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from execution_contracts.apps import AppPlan

from app.services import apps_openapi
from app.services.apps_calls import AppCalls
from app.services.apps_store import add_event, app_row, command_hashes, commands_of, dump, ensure_schema, load, plan_of, version_row
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformServiceError, PlatformStore, PlatformValidationError,
)

OPENAPI_PATHS = ("/openapi.json", "/swagger.json", "/v3/api-docs", "/api/openapi.json", "/openapi.yaml", "/docs/openapi.json",
                 "/swagger/v1/swagger.json", "/api-docs", "/api/swagger.json")
MCP_PATHS = ("/mcp", "/mcp/")
MAX_DESCRIPTION_BYTES = 4_000_000


def management_for(store: PlatformStore, tenant_id: str, actor: str) -> Any:
    from app.services.integration_connections import ConnectionProfileService
    from app.services.integration_contributions import ContributionRegistry
    from app.services.integration_management import IntegrationManagementService
    from app.services.integration_registry import IntegrationRegistry

    registry = IntegrationRegistry(store, tenant_id=tenant_id)
    connections = ConnectionProfileService(store, tenant_id=tenant_id, registry=registry)
    return IntegrationManagementService(registry, connections, ContributionRegistry(registry, connections=connections), actor_id=actor)


class AppConnections:
    def __init__(self, store: PlatformStore, *, tenant_id: str, actor: str) -> None:
        self.store, self.tenant_id, self.actor = store, tenant_id, actor

    def connect(self, app_id: str, *, project_id: str, refresh: bool = False) -> dict[str, Any]:
        """Also follows a new version (``refresh``: by itself). An integration that a person switched off stays off."""
        with self.store.connection() as db:
            ensure_schema(db)
            app = dict(app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id))
            version = version_row(db, app_id, app["current_version"]) if app["current_version"] else None
            version = dict(version) if version is not None else None
        plan = plan_of(version) if version is not None else None
        if plan is None or app["state"] not in {"running", "unhealthy"}:
            raise PlatformConflictError(f"{app['name']} is not running. Start it first, then connect it.")
        if plan.kind == "background":
            raise PlatformConflictError(f"{app['name']} runs in the background and offers nothing to call.")
        found = self._look(app, version, plan)
        integration_id = f"lynewright.integration.app-{app['slug']}-{app['id'][-8:]}"
        management = management_for(self.store, self.tenant_id, self.actor)
        try:
            existing = management.integrations.get(integration_id)
        except PlatformNotFoundError:
            existing = None
        value = {
            "format": "lynewright-integration/1", "id": integration_id, "name": app["name"][:120], "version": f"1.{version['number']}.0",
            "lynewright_version": "^0.1.0", "runtime_kind": found["kind"], "endpoint_url": f"lynewright-app://{app['id']}{found['base_path']}",
            "operations": found["operations"], **({"openapi": {"inline": found["document"]}} if found["kind"] == "openapi" else {}),
            **({"async": found["async"]} if found.get("async") else {}),
        }
        before = load(app["connected_json"], {})
        enabled = existing is None or bool(existing["enabled"])
        old_document = (((existing or {}).get("configuration") or {}).get("manual") or {}).get("document") or {}
        moved = existing is not None and self._endpoint(management, integration_id) != value["endpoint_url"]
        if moved or (existing is not None and ((existing["configuration"].get("manual") or {}).get("runtime") != found["kind"])):
            self._remove(management, integration_id)       # It speaks another way now, so nothing of the old approval fits.
            existing = None
        if existing is None:
            self._create(management, value, project_id, enabled=enabled)
        else:
            self._update(management, existing, value, enabled=enabled)
        connection_id = str(management.connections.list(integration_id, project_id=project_id)[0]["id"])
        commands: dict[str, str] = {}
        if found["kind"] == "openapi":
            signature = apps_openapi.fingerprints(found["document"])
            if plan.kind == "command":
                # What a command does is not in its description, so what was allowed for one is bound to it here.
                commands = command_hashes(commands_of(version))
                names = {str(item["post"]["operationId"]): place.removeprefix("/jobs/") for place, item in found["document"]["paths"].items() if "post" in item}
                signature = {name: json.dumps([text, commands.get(names.get(name, ""), "")]) for name, text in signature.items()}
        else:
            tools = self._discover(management, integration_id, connection_id)
            signature = {tool["name"]: json.dumps([*tool["signature"], found["schemas"].get(tool["name"], "")]) for tool in tools}
        known = before.get("operations") or (apps_openapi.fingerprints(old_document) if old_document else {})
        changes = {
            "added": sorted(set(signature) - set(known)), "removed": sorted(set(known) - set(signature)),
            "changed": sorted(name for name in set(signature) & set(known) if signature[name] != known[name]),
        } if known else {"added": [], "removed": [], "changed": []}
        kept = self._keep_approvals(management, integration_id, connection_id, found["kind"],
                                    set(signature) - set(changes["added"]) - set(changes["changed"]) if known else set())
        with self.store.connection() as db, db:
            db.execute("UPDATE apps SET integration_id=?,connected_json=? WHERE id=?", (integration_id, dump({
                "operations": signature, "version_id": version["id"], "kind": found["kind"], "commands": commands}), app["id"]))
            add_event(db, app, "connected", version=version["number"], operations=len(signature),
                      **({"changed": changes["changed"][:20]} if changes["changed"] else {}))
        return {
            "integration_id": integration_id, "connection_id": connection_id, "kind": found["kind"],
            "operations": [{"id": item.get("operation_id") or item.get("tool_name"), "description": item.get("description", ""),
                            "approved": (item.get("operation_id") or item.get("tool_name")) in kept} for item in found["operations"]],
            "changes": changes, "left_out": found["left_out"],
            "next": "Approve the operations that lines and assistants may use, under Integrations." if enabled else
                    "Its integration is switched off and stays so. Switch it on under Integrations, and approve the operations that may be used.",
        }

    def take_back(self, app_id: str, commands: list[str], *, project_id: str) -> None:
        """These commands do something else now, so their operations are not allowed any more."""
        with self.store.connection() as db:
            app = dict(app_row(db, app_id, tenant_id=self.tenant_id, project_id=project_id))
        management = management_for(self.store, self.tenant_id, self.actor)
        try:
            integration = management.integrations.get(app["integration_id"])
            connections = management.connections.list(app["integration_id"], project_id=project_id)
        except PlatformNotFoundError:
            return
        document = ((integration.get("configuration") or {}).get("manual") or {}).get("document") or {}
        lost = {str(item["post"]["operationId"]) for place, item in document.get("paths", {}).items()
                if "post" in item and place.removeprefix("/jobs/") in commands}
        for connection in connections:
            self._keep_approvals(management, app["integration_id"], str(connection["id"]), "openapi", lost, gone=True)

    # ---- finding out what the app offers

    def _get(self, app: dict[str, Any], path: str) -> dict[str, Any] | None:
        try:
            return AppCalls(self.store).http(
                tenant_id=self.tenant_id, project_id=app["project_id"], app_id=app["id"], path=path, timeout_seconds=15,
                headers={"Accept": "application/json, application/yaml;q=0.9, */*;q=0.1"}, max_bytes=MAX_DESCRIPTION_BYTES)
        except PlatformOperationError:
            return None            # This address does not answer; another one may.

    def _look(self, app: dict[str, Any], version: dict[str, Any], plan: AppPlan) -> dict[str, Any]:
        if plan.kind == "command":
            return self._from_commands(app, version)
        own = plan.speaks_path if plan.speaks in {"openapi", "mcp"} else ""
        tried: list[str] = []
        if plan.speaks != "mcp":
            for path in dict.fromkeys([own, *OPENAPI_PATHS] if own else OPENAPI_PATHS):
                tried.append(path)
                answer = self._get(app, path)
                document = apps_openapi.parse(answer["body"]) if answer and answer["status_code"] == 200 else None
                if document is not None:
                    return {"kind": "openapi", **apps_openapi.prepare(document, title=app["name"])}
        for path in dict.fromkeys([own, *MCP_PATHS] if own and plan.speaks == "mcp" else MCP_PATHS):
            tried.append(path)
            tools = self._mcp_tools(app, path)
            if tools is not None:
                # The ordinary client keeps only the kind of the inputs, so what they are is remembered from here.
                schemas = {tool["tool_name"]: tool.pop("schema") for tool in tools}
                return {"kind": "mcp", "base_path": path.rstrip("/"), "operations": tools, "left_out": [], "schemas": schemas}
        raise PlatformOperationError(
            f"{app['name']} runs, but it does not say what it can do, so it cannot become a tool. "
            f"Looked for OpenAPI and MCP at: {', '.join(tried)}. If it has a description at another address, name that address in its plan.")

    def _from_commands(self, app: dict[str, Any], version: dict[str, Any]) -> dict[str, Any]:
        from app.services import app_wrappers

        commands = [item for item in commands_of(version) if item.enabled]
        if not commands:
            raise PlatformConflictError(f"{app['name']} has no commands yet. Add them in its plan, then connect it.")
        try:
            document = app_wrappers.openapi_for_commands(app["name"], commands)
        except ValueError as exc:
            raise PlatformValidationError(f"The commands of {app['name']} cannot be offered. {str(exc)[:300]}") from exc
        return {"kind": "openapi", **apps_openapi.prepare(document, title=app["name"])}

    def _mcp_tools(self, app: dict[str, Any], path: str) -> list[dict[str, Any]] | None:
        """Ask for the tool list directly; the ordinary client asks again once the connection exists."""
        from app.services.integration_mcp import _MCPSession

        class Direct:
            tenant_id = self.tenant_id
            http = _DirectHTTP(self.store, self.tenant_id, app, path)

        session = _MCPSession(None, Direct(), {"endpoint_url": f"lynewright-app://{app['id']}{path}", "origin_kind": "app"}, "")
        try:
            session.initialize()
            tools = session.rpc("tools/list", {}).get("tools")
        except PlatformConflictError:
            raise
        except PlatformServiceError:
            return None
        finally:
            session.close()
        if not isinstance(tools, list):
            return None
        return [{"tool_name": str(item["name"]), "description": str(item.get("description") or "")[:500],
                 "schema": hashlib.sha256(json.dumps(item.get("inputSchema"), sort_keys=True).encode()).hexdigest()}
                for item in tools if isinstance(item, dict) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", str(item.get("name") or ""))][:200]

    # ---- keeping it as an integration

    def _create(self, management: Any, value: dict[str, Any], project_id: str, *, enabled: bool) -> None:
        from app.services.integration_file import IntegrationFileService, IntegrationFileValidationError
        from app.services.integration_install_policy import InstallConfirmationRequired, InstallPolicyForbidden

        service, source = IntegrationFileService(management), value["endpoint_url"].split("/")[2]
        artifact = json.dumps(value, sort_keys=True).encode()
        confirm: dict[str, Any] | None = None
        for _ in range(2):
            try:
                service.import_value(value, project_id=project_id, provenance_source=f"app {source}", provenance_actor=self.actor,
                                     confirm=confirm, artifact_bytes=artifact)
                break
            except InstallConfirmationRequired as exc:
                # The program itself was approved by a person, and this step allows no operation. So the
                # summary is confirmed here in the name of whoever asked to connect the app.
                if confirm is not None:
                    raise
                confirm = {"integration_id": value["id"], "summary_hash": exc.summary_hash}
            except InstallPolicyForbidden as exc:
                raise PlatformOperationError("This server allows only integrations from its catalogue, so an app cannot become a tool here.") from exc
            except IntegrationFileValidationError as exc:
                raise PlatformValidationError(f"The description of the app cannot be used: {'; '.join(exc.errors[:3])}") from exc
        management.set_authorization(value["id"], permission_mode="custom", granted_capabilities=["network:use"])
        if enabled:
            management.set_integration_enabled(value["id"], enabled=True)

    def _update(self, management: Any, existing: dict[str, Any], value: dict[str, Any], *, enabled: bool) -> None:
        """The same integration with the new description. Lines that use it keep working."""
        from app.services.integration_file import IntegrationFileService

        if errors := IntegrationFileService(management).validate(value):
            raise PlatformValidationError(f"The description of the app cannot be used: {'; '.join(errors[:3])}")
        integration_id, was_enabled = value["id"], bool(existing["enabled"])
        configuration = dict(existing.get("configuration") or {})
        manual = dict(configuration.get("manual") or {})
        manual["declaration"] = {key: item for key, item in value.items() if key != "openapi"}
        if "openapi" in value:
            manual["document"] = value["openapi"]["inline"]
        manifest = dict(existing["manifest"]) | {"version": value["version"], "name": value["name"]}
        if was_enabled:
            management.set_integration_enabled(integration_id, enabled=False)
        try:
            management.integrations.configure(integration_id, configuration | {"manual": manual})
            management.integrations.refresh_manifest(manifest)
        finally:
            if enabled:
                management.set_integration_enabled(integration_id, enabled=True)

    @staticmethod
    def _endpoint(management: Any, integration_id: str) -> str:
        connections = management.connections.list(integration_id)
        return str(connections[0]["endpoint_url"]) if connections else ""

    @staticmethod
    def _discover(management: Any, integration_id: str, connection_id: str) -> list[dict[str, Any]]:
        # One that is switched off is looked at as well, so that its operations are known when it is switched on.
        sdk = management._sdk(integration_id, connection_id, allow_disabled_integration_for_preview=True)
        found = management.mcp.discover(sdk, connection_id=connection_id)
        management.connections.configure(integration_id, connection_id, metadata={"mcp": {
            "protocol_version": str(found.get("protocol_version") or ""),
            "tools": [{key: tool.get(key) for key in ("name", "description", "input_schema", "read_only", "destructive", "safety_known")}
                      | {"description": str(tool.get("description") or "")[:500]} for tool in found["tools"]]}})
        return [tool | {"signature": [tool.get("read_only"), tool.get("destructive"), tool.get("description")]} for tool in found["tools"]]

    @staticmethod
    def _keep_approvals(management: Any, integration_id: str, connection_id: str, kind: str, names: set[str], *, gone: bool = False) -> set[str]:
        """Keep what was allowed for these operations, or (``gone``) for all but these."""
        connection = management.connections.get(integration_id, connection_id)
        configuration = dict(connection.get("configuration") or {})
        section, name = ("openapi", "approved_operations") if kind == "openapi" else ("mcp", "approved_tools")
        approved = set((configuration.get(section) or {}).get(name) or [])
        kept = approved - names if gone else approved & names
        if kept != approved:
            configuration[section] = dict(configuration.get(section) or {}) | {name: sorted(kept)}
            management.connections.configure(integration_id, connection_id, configuration=configuration)
        return kept

    @staticmethod
    def _remove(management: Any, integration_id: str) -> None:
        if management.integrations.get(integration_id)["enabled"]:
            management.set_integration_enabled(integration_id, enabled=False)
        management.uninstall_manual(integration_id)

    def disable(self, integration_id: str) -> None:
        """After its app was deleted. The record stays, so a line that used it says clearly what is missing."""
        management = management_for(self.store, self.tenant_id, self.actor)
        try:
            if management.integrations.get(integration_id)["enabled"]:
                management.set_integration_enabled(integration_id, enabled=False)
        except PlatformNotFoundError:
            pass


class _DirectHTTP:
    """What the MCP client needs from the outgoing service, for an app that is not an integration yet."""

    def __init__(self, store: PlatformStore, tenant_id: str, app: dict[str, Any], path: str) -> None:
        self.store, self.tenant_id, self.app, self.path = store, tenant_id, app, path

    def request(self, _url: str, *, method: str, headers: dict[str, str], json_body: Any, max_bytes: int, timeout_seconds: float) -> dict[str, Any]:
        return AppCalls(self.store).http(
            tenant_id=self.tenant_id, project_id=self.app["project_id"], app_id=self.app["id"], method=method, path=self.path, headers=headers,
            body=json.dumps(json_body).encode(), timeout_seconds=timeout_seconds, max_bytes=max_bytes)
