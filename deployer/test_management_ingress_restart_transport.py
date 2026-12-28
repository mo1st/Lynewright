"""The restart tool surface is independent of the main app and hides signing keys."""
import json
import logging
import sys

from starlette.testclient import TestClient

from deployer import management_ingress_restart
from deployer import management_service
from deployer.management_config import token_digest
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_generation_materialize import approved_materializer
from deployer.test_management_service import TOKEN, rpc
from deployer.test_management_materialize_transport import _registry


def test_restart_tools_are_authenticated_and_registered_without_main_app(approved_materializer, monkeypatch):
    state = approved_materializer
    path = state["identity"].path
    data = _registry(state, grant=False)
    client = data["clients"][0]
    client.update(generation_target_retire=True, generation_source_resume=True,
        readiness_refresh=True, ingress_restart=True)
    client["token_sha256"] = token_digest(TOKEN)

    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)

    class RestartTools:
        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(management_ingress_restart, "IngressRestartManager", RestartTools)
    monkeypatch.setitem(sys.modules, "app", None)
    save()
    identity = ManagementIdentity(path)
    mcp = create_management_mcp(identity, management_service.UserServiceInspector(), logging.Logger("restart-transport"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as http:
        assert rpc(http, "", method="tools/list", token=None).status_code == 401
        tools = rpc(http, "", method="tools/list").json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert {"management.ingress_restart_prepare", "management.ingress_restart_get",
            "management.ingress_restart_decide", "management.ingress_restart_apply",
            "management.ingress_restart_verify", "management.ingress_restart_reconcile"} <= names
        route = next(tool for tool in tools if tool["name"] == "management.ingress_restart_decide")
        schema = json.dumps(route["inputSchema"])
        assert "private_key" not in schema and "passphrase" not in schema
        context = rpc(http, "management.context").json()["result"]["structuredContent"]
        assert "management:ingress:restart" in context["permissions"]
    assert sys.modules.get("app") is None
