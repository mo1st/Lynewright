"""Real MCP transport dispatch; host/probe execution is covered separately."""
import logging

import pytest
from starlette.testclient import TestClient

from deployer import management_target_verify as verification
from deployer.management_service import ManagementIdentity, UserServiceInspector, create_management_mcp
from deployer.test_management_service import configuration, rpc, TOKEN


@pytest.mark.parametrize("enabled", [False, True])
def test_target_verification_transport_requires_current_separate_grant(configuration, monkeypatch, enabled):
    path, data, save = configuration
    data["approver_public_key"] = "a" * 64
    data["clients"][0].update(services=["api", "ingress", "mcp"], generation_fence=True,
        generation_snapshot=True, generation_materialize=True, generation_launch=True,
        generation_target_verify=enabled)
    data["services"] += [
        {"id": role, "unit": f"lynewright-{role}.service", "unit_sha256": "c" * 64}
        for role in ("ingress", "mcp")]
    release = {"protocol": "lynewright.managed-release-identity.v1", "kind": "baseline",
        "installation_id": data["installation_id"], "base_registration_sha256": "a" * 64,
        "bundle_id": "b" * 64, "artifact_digest": "sha256:" + "c" * 64,
        "image_id": "sha256:" + "d" * 64, "expected_version": "v1", "target_version": "v1",
        "release_key_sha256": "1" * 64, "builder_key_sha256": "2" * 64,
        "provenance_digest": "sha256:" + "3" * 64, "supervisor_min": 1, "supervisor_max": 3,
        "schema_min": 1, "schema_max": 3, "schema_effect": "none"}
    data["generation"] = {"protocol": "lynewright.container-generation.v1", "profile": "managed-private-v1",
        "release_identity": release, "id": "source-v1",
        "members": [{"service_id": role, "role": role, "container_id": str(i + 4) * 64,
            "image_id": release["image_id"], "runtime_sha256": "8" * 64}
            for i, role in enumerate(("api", "ingress", "mcp"))],
        "volumes": ["lynewright-source-data"], "networks": ["lynewright-source-net"]}
    data["snapshot_stores"] = [{"volume": "lynewright-source-data", "name": "db.sqlite3", "kind": "sqlite"}]
    save()
    calls = []

    class DispatchOnly:
        def __init__(self, identity, *_):
            self.identity = identity

        def check(self, token, name, *arguments):
            _, client = self.identity.authenticate(token)
            if not client.generation_target_verify:
                raise ValueError("private diagnostic must not escape")
            calls.append((name, arguments))
            return {"status": name, "cutover_authorized": False}

        def prepare(self, token, launch_id):
            return self.check(token, "prepare", launch_id)

        def decide(self, token, operation_id, choice, signature_hex):
            return self.check(token, "decide", operation_id, choice, signature_hex)

        def apply(self, token, operation_id):
            return self.check(token, "apply", operation_id)

        def get(self, token, operation_id):
            return self.check(token, "get", operation_id)

        def reconcile(self, token, operation_id):
            return self.check(token, "reconcile", operation_id)

    monkeypatch.setattr(verification, "TargetVerificationManager", DispatchOnly)
    mcp = create_management_mcp(ManagementIdentity(path), UserServiceInspector(), logging.Logger("target-transport"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as http:
        assert rpc(http, "", method="tools/list", token="invalid").status_code == 401
        tools = rpc(http, "", method="tools/list").json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        expected = {"management.generation_target_verify_" + action for action in
                    ("prepare", "decide", "apply", "get", "reconcile")}
        assert (expected <= names) is enabled
        context = rpc(http, "management.context").json()["result"]["structuredContent"]
        assert ("management:generation:target-verify" in context["permissions"]) is enabled
        if not enabled:
            return
        for action, arguments in (("prepare", {"launch_id": "a" * 32}),
                ("decide", {"operation_id": "b" * 32, "choice": "approve", "signature_hex": "c" * 128}),
                ("apply", {"operation_id": "b" * 32}), ("get", {"operation_id": "b" * 32}),
                ("reconcile", {"operation_id": "b" * 32})):
            result = rpc(http, "management.generation_target_verify_" + action, arguments).json()["result"]
            assert result["structuredContent"]["status"] == action
        assert len(calls) == 5
        reconcile = next(tool for tool in tools if tool["name"].endswith("target_verify_reconcile"))
        assert reconcile["annotations"]["readOnlyHint"] is False
        data["clients"][0]["generation_target_verify"] = False
        save()
        denied = rpc(http, "management.generation_target_verify_apply", {"operation_id": "b" * 32}).json()
        assert denied["result"]["isError"] is True
        assert "private diagnostic" not in str(denied) and len(calls) == 5
