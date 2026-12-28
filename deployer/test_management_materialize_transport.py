"""Exercise materialization through the independent management MCP transport."""
import hashlib
import json
import logging
import time

import pytest
from starlette.testclient import TestClient

from deployer import management_generation_materialize as materializer
from deployer import management_service
from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_generation_materialize import approved_materializer
from deployer.test_management_service import TOKEN, rpc


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _registry(state, *, grant):
    public = state["key"].public_key().public_bytes_raw().hex()
    services = state["client"].services
    data_volumes = ["lynewright-state", "lynewright-packages"]
    release_key, builder_key = "1" * 64, "2" * 64
    return {
        "version": 1,
        "installation_id": state["config"].installation_id,
        "audience": state["config"].audience,
        "approver_public_key": public,
        "release_public_key": release_key,
        "builder_public_key": builder_key,
        "clients": [{
            "id": state["client"].id,
            "token_sha256": token_digest(TOKEN),
            "expires_at": int(time.time()) + 3600,
            "services": services,
            "generation_fence": True,
            "generation_snapshot": True,
            "generation_materialize": grant,
        }],
        "services": [{"id": service, "unit": f"lynewright-{service}.service", "unit_sha256": "a" * 64}
                     for service in services],
        "generation": {
            "protocol": "lynewright.container-generation.v1",
            "profile": "managed-private-v1",
            "release_identity": {
                "protocol": "lynewright.managed-release-identity.v1", "kind": "baseline",
                "installation_id": state["config"].installation_id,
                "base_registration_sha256": "3" * 64, "bundle_id": "4" * 64,
                "artifact_digest": "sha256:" + "5" * 64, "image_id": "sha256:" + "6" * 64,
                "expected_version": "base", "target_version": "target-v3",
                "release_key_sha256": release_key, "builder_key_sha256": builder_key,
                "provenance_digest": "sha256:" + "7" * 64,
                "supervisor_min": 1, "supervisor_max": 1,
                "schema_min": 3, "schema_max": 3, "schema_effect": "none",
            },
            "id": "base",
            "members": [{
                "service_id": service, "role": role, "container_id": str(index) * 64,
                "image_id": "sha256:" + str(index) * 64, "runtime_sha256": str(index + 3) * 64,
            } for index, (service, role) in enumerate(zip(services, ("api", "ingress", "mcp")), 1)],
            "volumes": data_volumes,
            "networks": ["lynewright-network"],
        },
        "snapshot_stores": [store.model_dump() for store in state["config"].snapshot_stores],
    }


@pytest.mark.parametrize("approved_materializer", ["device-inode.v1", "lynewright.ext4-storage-object.v2"],
                         indirect=True, ids=["v1", "v2"])
def test_materialization_mcp_grant_signed_copy_and_fresh_readback(approved_materializer, monkeypatch):
    state = approved_materializer
    path = state["identity"].path
    data = _registry(state, grant=False)
    protocol = state["record"]["intent"].get("storage_identity_protocol")
    if protocol:
        data["generation"]["storage_identity_protocol"] = protocol

    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)

    def endpoint():
        identity = ManagementIdentity(path)
        def materializer_factory(_identity, snapshots, fences, _journal_factory):
            manager = materializer.TargetStateMaterializer(
                identity, snapshots, fences, lambda _config: state["journal"], state["volumes"])
            # Keep the real MCP and identity/grant/approval flow; fixture supplies the approved source binding.
            def bindings(config, actor, *_, **__):
                manager._services(config, actor)
                return state["bound"]
            manager._bindings = bindings
            return manager

        monkeypatch.setattr(management_service, "TargetStateMaterializer", materializer_factory)
        monkeypatch.setattr(management_service.RestartManager, "journal",
                            lambda _self, _config: state["journal"])
        mcp = create_management_mcp(identity, management_service.UserServiceInspector(),
                                    logging.Logger("materialize-transport-test"))
        return TestClient(mcp.streamable_http_app(), base_url="https://management.example")

    save()
    state["bound"]["config_sha256"] = _sha(path.read_bytes())
    with endpoint() as denied:
        listed = rpc(denied, "", method="tools/list").json()["result"]["tools"]
        names = {tool["name"] for tool in listed}
        assert not any(name.startswith("management.generation_materialize_") for name in names)
        denied_call = rpc(denied, "management.generation_materialize_prepare", {
            "fence_id": state["fence_id"], "snapshot_id": state["snapshot_id"],
            "target_generation": "target-v3"})
        assert denied_call.json()["result"]["isError"] is True
        assert state["volumes"].created == []

    data["clients"][0]["generation_materialize"] = True
    save()
    state["bound"]["config_sha256"] = _sha(path.read_bytes())
    with endpoint() as client:
        names = {tool["name"] for tool in rpc(client, "", method="tools/list").json()["result"]["tools"]}
        assert {
            "management.generation_materialize_prepare", "management.generation_materialize_decide",
            "management.generation_materialize_apply", "management.generation_materialize_verify",
        } <= names
        data["clients"][0]["generation_materialize"] = False
        save()
        revoked = rpc(client, "management.generation_materialize_prepare", {
            "fence_id": state["fence_id"], "snapshot_id": state["snapshot_id"],
            "target_generation": "target-v3"})
        assert revoked.json()["result"]["isError"] is True
        assert state["volumes"].created == []
        data["clients"][0]["generation_materialize"] = True
        save()
        prepared = rpc(client, "management.generation_materialize_prepare", {
            "fence_id": state["fence_id"], "snapshot_id": state["snapshot_id"],
            "target_generation": "target-v3"})
        record = prepared.json()["result"]["structuredContent"]
        assert record["status"] == "pending"
        assert record["intent"].get("storage_identity_protocol") == protocol
        decision = expected_decision(record["intent"], record["digest"], "approve")
        signed = rpc(client, "management.generation_materialize_decide", {
            "operation_id": record["id"], "choice": "approve",
            "signature_hex": state["key"].sign(canonical(decision)).hex()})
        assert signed.json()["result"]["structuredContent"]["status"] == "approved"

        applied = rpc(client, "management.generation_materialize_apply", {"operation_id": record["id"]})
        result = applied.json()["result"]["structuredContent"]
        assert result["status"] == "materialized" and result["launch_authorized"] is False
        assert len(state["volumes"].created) == 2
        duplicate = rpc(client, "management.generation_materialize_apply", {"operation_id": record["id"]})
        assert duplicate.json()["result"]["isError"] is True

        verified = rpc(client, "management.generation_materialize_verify", {"operation_id": record["id"]})
        evidence = verified.json()["result"]["structuredContent"]
        assert evidence["manifest_verified"] is True
        data_volume = next(volume for volume in state["volumes"].created if volume["role"] == "data")
        packages_volume = next(volume for volume in state["volumes"].created if volume["role"] == "packages")
        import sqlite3
        with sqlite3.connect(data_volume["path"] / "lynewright.sqlite3") as db:
            assert db.execute("SELECT value FROM retained").fetchone() == ("committed source",)
        assert (data_volume["path"] / "media" / "asset.bin").read_bytes() == state["source_bytes"]["media"]
        assert (packages_volume["path"] / "packages" / "manifest.json").read_bytes() == state["source_bytes"]["packages"]

    # A new MCP instance and materializer read the durable journal and target manifest.
    with endpoint() as fresh:
        readback = rpc(fresh, "management.generation_materialize_verify", {"operation_id": record["id"]})
        assert readback.json()["result"]["structuredContent"]["manifest_verified"] is True
