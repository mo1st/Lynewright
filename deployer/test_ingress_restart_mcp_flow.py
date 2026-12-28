"""Authenticated MCP dispatch through the signed manager and durable journal."""
import json
import logging
import sys
import time

from starlette.testclient import TestClient

from deployer import management_ingress_restart as restart
from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_service import Inspector, TOKEN, rpc
from deployer.test_management_ingress_restart import env
from deployer.test_ingress_restart_flow import signed_flow


def test_authenticated_mcp_restart_and_fresh_session_readback(signed_flow, monkeypatch):
    state = signed_flow
    release = {"protocol": "lynewright.managed-release-identity.v1", "kind": "baseline",
        "installation_id": "test", "base_registration_sha256": "a" * 64, "bundle_id": "b" * 64,
        "artifact_digest": "sha256:" + "c" * 64, "image_id": "sha256:" + "d" * 64,
        "expected_version": "v1", "target_version": "v1", "release_key_sha256": "1" * 64,
        "builder_key_sha256": "2" * 64, "provenance_digest": "sha256:" + "3" * 64,
        "supervisor_min": 1, "supervisor_max": 3, "schema_min": 1, "schema_max": 3, "schema_effect": "none"}
    roles = ("ingress", "api", "mcp")
    data = {"version": 1, "installation_id": "test", "audience": state["config"].audience,
        "approver_public_key": state["public"].hex(),
        "clients": [{"id": "operator", "token_sha256": token_digest(TOKEN),
            "expires_at": int(time.time()) + 3600, "services": list(roles),
            "generation_source_resume": True, "readiness_refresh": True, "ingress_restart": True}],
        "services": [{"id": role, "unit": f"lynewright-{role}.service", "unit_sha256": "a" * 64} for role in roles],
        "generation": {"protocol": "lynewright.container-generation.v1", "profile": "managed-private-v1",
            "id": "source-v1", "release_identity": release,
            "members": [{"service_id": role, "role": role, "container_id": letter * 64,
                "image_id": release["image_id"], "runtime_sha256": "6" * 64}
                for role, letter in zip(roles, "abc")],
            "volumes": ["lynewright-source-data", "lynewright-source-packages"],
            "networks": ["lynewright-source-net"]}}
    state["path"].write_text(json.dumps(data))
    state["path"].chmod(0o600)
    identity = ManagementIdentity(state["path"])
    manager = state["manager"]
    manager.identity = identity
    monkeypatch.setattr(restart, "IngressRestartManager", lambda *args: manager)
    monkeypatch.setitem(sys.modules, "app", None)
    mcp = create_management_mcp(identity, Inspector(), logging.Logger("signed-restart-mcp"))

    def content(response):
        result = response.json()["result"]
        assert not result.get("isError"), response.text
        assert "lwo_" not in json.dumps(result)
        return result["structuredContent"]

    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as http:
        assert rpc(http, "", method="tools/list", token=None).status_code == 401
        proposal = content(rpc(http, "management.ingress_restart_prepare",
            {"source_resume_id": "7" * 32, "refresh_id": "9" * 32}))
        decision = expected_decision(proposal["intent"], proposal["digest"], "approve")
        signature = state["key"].sign(canonical(decision)).hex()
        assert content(rpc(http, "management.ingress_restart_decide", {"operation_id": proposal["id"],
            "choice": "approve", "signature_hex": signature}))["status"] == "approved"
        assert content(rpc(http, "management.ingress_restart_apply", {"operation_id": proposal["id"]}))["status"] == "verified"
        assert rpc(http, "management.ingress_restart_apply", {"operation_id": proposal["id"]}).json()["result"]["isError"]
    # A new authenticated session can read and verify the retained exact operation.
    fresh_identity = ManagementIdentity(state["path"])
    manager.identity = fresh_identity
    fresh_mcp = create_management_mcp(fresh_identity, Inspector(), logging.Logger("fresh-signed-restart-mcp"))
    with TestClient(fresh_mcp.streamable_http_app(), base_url="https://management.example") as http:
        retained = content(rpc(http, "management.ingress_restart_verify", {"operation_id": proposal["id"]}))
        assert retained["status"] == "verified" and retained["evidence"]["traffic_activation"] is False
        data["clients"][0]["ingress_restart"] = False
        state["path"].write_text(json.dumps(data))
        assert rpc(http, "management.ingress_restart_get", {"operation_id": proposal["id"]}).json()["result"]["isError"]
    assert state["effects"] == [["start", state["cid"]]]
