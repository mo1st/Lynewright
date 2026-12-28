"""Real MCP transport: cutover/rollback tools exist only with their own default-off grants."""
import logging

import pytest
from starlette.testclient import TestClient

from deployer import management_generation_cutover as cutover
from deployer.management_service import ManagementIdentity, UserServiceInspector, create_management_mcp
from deployer.test_management_service import configuration, rpc


def _configure(configuration, *, cutover_grant, rollback_grant):
    path, data, save = configuration
    data["approver_public_key"] = "a" * 64
    data["clients"][0].update(services=["api", "ingress", "mcp"], generation_fence=True,
        generation_snapshot=True, generation_materialize=True, generation_launch=True,
        generation_target_verify=True, generation_cutover=cutover_grant, generation_rollback=rollback_grant)
    data["services"] += [{"id": role, "unit": f"lynewright-{role}.service", "unit_sha256": "c" * 64}
                         for role in ("ingress", "mcp")]
    release = {"protocol": "lynewright.managed-release-identity.v1", "kind": "baseline",
        "installation_id": data["installation_id"], "base_registration_sha256": "a" * 64,
        "bundle_id": "b" * 64, "artifact_digest": "sha256:" + "c" * 64, "image_id": "sha256:" + "d" * 64,
        "expected_version": "v1", "target_version": "v1", "release_key_sha256": "1" * 64,
        "builder_key_sha256": "2" * 64, "provenance_digest": "sha256:" + "3" * 64, "supervisor_min": 1,
        "supervisor_max": 3, "schema_min": 1, "schema_max": 3, "schema_effect": "none"}
    data["generation"] = {"protocol": "lynewright.container-generation.v1", "profile": "managed-private-v1",
        "release_identity": release, "id": "source-v1",
        "members": [{"service_id": role, "role": role, "container_id": str(i + 4) * 64,
                     "image_id": release["image_id"], "runtime_sha256": "8" * 64}
                    for i, role in enumerate(("api", "ingress", "mcp"))],
        "volumes": ["lynewright-source-data"], "networks": ["lynewright-source-net"]}
    data["snapshot_stores"] = [{"volume": "lynewright-source-data", "name": "db.sqlite3", "kind": "sqlite"}]
    save()
    return path


@pytest.mark.parametrize("cutover_grant,rollback_grant", [(False, False), (True, False), (True, True)])
def test_cutover_tools_follow_separate_grants_and_hide_diagnostics(configuration, monkeypatch, cutover_grant, rollback_grant):
    path = _configure(configuration, cutover_grant=cutover_grant, rollback_grant=rollback_grant)
    calls = []

    class Dispatch:
        def __init__(self, identity, *_args):
            self.identity = identity

        def _call(self, token, name, *arguments):
            self.identity.authenticate(token)
            calls.append((type(self).__name__, name, arguments))
            if name == "reconcile":
                raise ValueError("private diagnostic must not escape")
            return {"status": name}

        def prepare(self, token, parent):
            return self._call(token, "prepare", parent)

        def decide(self, token, operation_id, choice, signature_hex):
            return self._call(token, "decide", operation_id, choice, signature_hex)

        def apply(self, token, operation_id):
            return self._call(token, "apply", operation_id)

        def admit(self, token, operation_id, signature_hex):
            return self._call(token, "admit", operation_id, signature_hex)

        def get(self, token, operation_id):
            return self._call(token, "get", operation_id)

        def reconcile(self, token, operation_id):
            return self._call(token, "reconcile", operation_id)

    monkeypatch.setattr(cutover, "CutoverManager", type("CutoverManager", (Dispatch,), {}))
    monkeypatch.setattr(cutover, "RollbackManager", type("RollbackManager", (Dispatch,), {}))
    monkeypatch.setattr(cutover, "CutoverHost", lambda *args: None)
    mcp = create_management_mcp(ManagementIdentity(path), UserServiceInspector(), logging.Logger("cutover-transport"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as http:
        names = {tool["name"] for tool in rpc(http, "", method="tools/list").json()["result"]["tools"]}
        cut = {"management.generation_cutover_" + a for a in ("prepare", "decide", "apply", "admit", "get", "reconcile")}
        back = {"management.generation_rollback_" + a for a in ("prepare", "decide", "apply", "get", "reconcile")}
        assert (cut <= names) is cutover_grant and (back <= names) is rollback_grant
        assert not (cut & names) or cutover_grant
        permissions = rpc(http, "management.context").json()["result"]["structuredContent"]["permissions"]
        assert ("management:generation:cutover" in permissions) is cutover_grant
        assert ("management:generation:rollback" in permissions) is rollback_grant
        if not cutover_grant:
            return
        result = rpc(http, "management.generation_cutover_admit",
                     {"operation_id": "b" * 32, "admission_signature_hex": "c" * 128}).json()["result"]
        assert result["structuredContent"] == {"status": "admit"}
        hidden = rpc(http, "management.generation_cutover_reconcile", {"operation_id": "b" * 32}).text
        assert "private diagnostic" not in hidden and "unavailable, refused or unverified" in hidden
        assert ("CutoverManager", "admit", ("b" * 32, "c" * 128)) in calls
