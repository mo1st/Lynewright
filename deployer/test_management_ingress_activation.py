import json
import logging
import os
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from starlette.testclient import TestClient

from deployer import managed_ingress_activation as activation
from deployer import managed_generation_supervisor as managed_generation
from deployer import managed_ingress_launcher as ingress_launcher
from deployer import managed_ingress_data as ingress_data
from deployer.management_config import token_digest
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.management_readiness_refresh import ReadinessRefreshManager
from deployer.test_management_service import Inspector, TOKEN, rpc
from deployer.test_managed_generation_supervisor import host
from deployer.test_managed_ingress_activation_host import environment
from deployer.test_managed_ingress_launcher import ingress_host


def make_endpoint(tmp_path, signer, environment, *, grant=True):
    path = tmp_path / "independent-management.json"
    pub = signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    digest = "a" * 64
    registration, root = managed_generation._identity("test", "g1")
    with managed_generation.closing(managed_generation._journal(root, create=False)) as db:
        binding, resources = (json.loads(value) for value in db.execute(
            "SELECT binding,resources FROM generations WHERE installation='test' AND generation='g1'").fetchone())
    observed = managed_generation._observe(registration, resources,
        managed_generation._labels("test", "g1", binding["nonce"]), managed_generation._guard(
            "test", "g1", registration, root, binding["config_sha256"]))
    ingress_registration = ingress_launcher._facts("test", "g1")[2]
    ingress_id = ingress_launcher.observe("test", "g1")["container_id"]
    ingress_container = managed_generation._json(["container", "inspect", "--format=json", ingress_id])[0]
    generation_members = [
        {"service_id": role, "role": role, "container_id": resources[role],
         "image_id": registration["image_id"], "runtime_sha256": observed[role]["runtime_sha256"]}
        for role in ("api", "mcp")
    ] + [{"service_id": "ingress", "role": "ingress", "container_id": ingress_id,
          "image_id": ingress_registration["image_id"],
          "runtime_sha256": managed_generation.runtime_digest(ingress_container)}]
    data = {
        "version": 1, "installation_id": "test", "audience": "https://management.example/mcp",
        "approver_public_key": pub,
        "clients": [
            {"id": "operator-1", "token_sha256": token_digest(TOKEN), "expires_at": int(time.time()) + 600,
             "services": ["ingress"], "ingress_activate": grant},
            {"id": "other-client", "token_sha256": token_digest("lwm_" + "b" * 43),
             "expires_at": int(time.time()) + 600, "services": ["ingress"], "ingress_activate": False},
        ],
        "services": [{"id": name, "unit": f"lynewright-{name}.service", "unit_sha256": digest}
                     for name in ("ingress", "api", "mcp")],
        "generation": {"protocol": "lynewright.container-generation.v1", "id": "g1",
                       "members": generation_members,
                       "volumes": [resources["data"], resources["packages"]],
                       "networks": [resources["network"]]},
    }
    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)
    save()
    return path, data, save


@pytest.fixture
def ingress_endpoint(environment, tmp_path, monkeypatch):
    _, signer, operator, _, _, _, _ = environment
    # Keep synthetic runtime identity out of the real filesystem ownership checks.
    monkeypatch.setattr("deployer.management_service.os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr("deployer.management_service.os.getuid", lambda: 1234, raising=False)
    path, config, save = make_endpoint(tmp_path, signer, environment)
    # The isolated MCP path has no import or dependency on the main application.
    monkeypatch.setitem(__import__("sys").modules, "app", None)
    identity = ManagementIdentity(path)
    mcp = create_management_mcp(identity, Inspector(), logging.Logger("ingress-management-test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        yield client, path, config, save, signer, operator


def content(response):
    value = response.json()["result"]
    assert not value.get("isError"), response.text
    return value["structuredContent"]


def test_independent_mcp_signed_activation_lifecycle_and_duplicate_fence(ingress_endpoint, environment):
    client, *_ = ingress_endpoint
    listed = rpc(client, "", method="tools/list").json()["result"]["tools"]
    names = {tool["name"] for tool in listed}
    assert {"management.ingress_activation_prepare", "management.ingress_activation_decide",
            "management.ingress_activation_apply", "management.ingress_activation_get",
            "management.ingress_activation_reconcile"} <= names
    context = content(rpc(client, "management.context"))
    assert "management:ingress:activate" in context["permissions"]

    pending = content(rpc(client, "management.ingress_activation_prepare"))
    assert pending["intent"]["actor"] == "operator-1"
    signature = environment[1].sign(activation.canonical(pending["intent"])).hex()
    assert content(rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
                   "signature_hex": signature}))["status"] == "approved"
    assert rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
        "signature_hex": signature}).json()["result"]["isError"]
    result = content(rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]}))
    assert result["status"] == "confirmed" and result["evidence"]["phase"] == "active"
    assert result["evidence"]["health_verified"] is True
    assert rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]}).json()["result"]["isError"]
    assert content(rpc(client, "management.ingress_activation_reconcile", {"operation_id": pending["id"]}))[
        "status"] == "confirmed"


def test_ingress_tool_is_grant_scoped_and_revocation_during_probe_blocks_prepare(ingress_endpoint, monkeypatch):
    client, _, config, save, _, _ = ingress_endpoint
    # A valid but separately authenticated client cannot borrow the operator grant.
    denied = rpc(client, "management.ingress_activation_prepare", {}, token="lwm_" + "b" * 43)
    assert denied.json()["result"]["isError"]

    original = activation.launcher.probe
    def revoke_during_probe(*args):
        config["clients"][0]["ingress_activate"] = False
        save()
        return original(*args)
    monkeypatch.setattr(activation.launcher, "probe", revoke_during_probe)
    response = rpc(client, "management.ingress_activation_prepare")
    assert response.json()["result"]["isError"]
    # No pending approval was persisted after authorization was revoked.
    from deployer import managed_generation_supervisor as generation
    root = generation._identity("test", "g1")[1]
    with generation.closing(generation._journal(root, create=False)) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingress_activations'").fetchone()
        assert table is None or db.execute("SELECT count(*) FROM ingress_activations").fetchone()[0] == 0


def test_runtime_uid_must_match_registered_ingress_account(ingress_endpoint, monkeypatch):
    client, *_ = ingress_endpoint
    monkeypatch.setattr("deployer.management_service.os.getuid", lambda: 4321, raising=False)
    assert rpc(client, "management.ingress_activation_prepare").json()["result"]["isError"]


def test_legacy_default_false_grant_and_tampered_signature_refuse(ingress_endpoint):
    client, _, config, save, signer, _ = ingress_endpoint
    config["clients"][0].pop("ingress_activate")
    save()
    assert rpc(client, "management.ingress_activation_prepare").json()["result"]["isError"]
    config["clients"][0]["ingress_activate"] = True
    save()
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    signature = signer.sign(activation.canonical({**pending["intent"], "actor": "other-client"})).hex()
    assert rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
        "signature_hex": signature}).json()["result"]["isError"]


def test_ingress_tools_are_not_registered_when_all_startup_grants_are_false(environment, tmp_path):
    path, _, _ = make_endpoint(tmp_path, environment[1], environment, grant=False)
    mcp = create_management_mcp(ManagementIdentity(path), Inspector(), logging.Logger("ingress-disabled-test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        names = {tool["name"] for tool in rpc(client, "", method="tools/list").json()["result"]["tools"]}
        assert not any(name.startswith("management.ingress_activation_") for name in names)


def test_changed_registered_service_configuration_invalidates_signed_intent(ingress_endpoint):
    client, _, config, save, signer, _ = ingress_endpoint
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    config["services"][0]["unit_sha256"] = "f" * 64
    save()
    signature = signer.sign(activation.canonical(pending["intent"])).hex()
    assert rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
        "signature_hex": signature}).json()["result"]["isError"]


@pytest.mark.parametrize("change", ["api-container", "api-image", "api-runtime", "ingress-container",
                                     "ingress-image", "ingress-runtime", "network", "volume", "writer",
                                     "swapped-api-mcp"])
def test_changed_supervisor_generation_contract_invalidates_intent(ingress_endpoint, environment, change):
    client, _, config, save, signer, _ = ingress_endpoint
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    if change == "swapped-api-mcp":
        api = next(item for item in config["generation"]["members"] if item["role"] == "api")
        mcp = next(item for item in config["generation"]["members"] if item["role"] == "mcp")
        for field in ("container_id", "image_id", "runtime_sha256"):
            api[field], mcp[field] = mcp[field], api[field]
        save()
        signature = signer.sign(activation.canonical(pending["intent"])).hex()
        assert rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
            "signature_hex": signature}).json()["result"]["isError"]
        assert environment[4].count("activate") == 0
        return
    member = next(item for item in config["generation"]["members"]
                  if item["role"] == ("api" if change.startswith("api-") else "ingress"))
    if change.endswith("container"):
        member["container_id"] = "f" * 64
    elif change.endswith("image"):
        member["image_id"] = "sha256:" + "f" * 64
    elif change.endswith("runtime"):
        member["runtime_sha256"] = "f" * 64
    elif change == "network":
        config["generation"]["networks"] = ["lynewright-other"]
    elif change == "volume":
        config["generation"]["volumes"] = ["lynewright-other"]
    else:
        config["services"].append({"id": "writer", "unit": "lynewright-writer.service", "unit_sha256": "a" * 64})
        config["clients"][0]["services"].append("writer")
        config["generation"]["members"].append({"service_id": "writer", "role": "writer",
            "container_id": "7" * 64, "image_id": member["image_id"], "runtime_sha256": "d" * 64})
    save()
    signature = signer.sign(activation.canonical(pending["intent"])).hex()
    assert rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
        "signature_hex": signature}).json()["result"]["isError"]
    assert environment[4].count("activate") == 0


def test_stale_supervisor_generation_contract_refuses_prepare(ingress_endpoint, environment):
    client, _, config, save, _, _ = ingress_endpoint
    next(item for item in config["generation"]["members"] if item["role"] == "api")["runtime_sha256"] = "f" * 64
    save()
    assert rpc(client, "management.ingress_activation_prepare").json()["result"]["isError"]
    assert environment[4].count("activate") == 0


def test_expired_intent_and_cross_installation_are_refused(ingress_endpoint, monkeypatch):
    client, _, config, save, signer, _ = ingress_endpoint
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    signature = signer.sign(activation.canonical(pending["intent"])).hex()
    with monkeypatch.context() as patcher:
        patcher.setattr(activation.time, "time", lambda: pending["intent"]["expires_at"])
        assert rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
            "signature_hex": signature}).json()["result"]["isError"]
    config["installation_id"] = "other-installation"
    save()
    assert rpc(client, "management.ingress_activation_get", {"operation_id": pending["id"]}).status_code == 401


def test_post_activation_health_failure_stays_uncertain_without_replay(ingress_endpoint, environment, monkeypatch):
    client, *_ = ingress_endpoint
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    signature = environment[1].sign(activation.canonical(pending["intent"])).hex()
    content(rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
                    "signature_hex": signature}))
    original = activation.launcher.probe
    def fail_after_open(*args):
        if environment[0].observe()["status"] == "open":
            raise ValueError("redacted probe failure")
        return original(*args)
    monkeypatch.setattr(activation.launcher, "probe", fail_after_open)
    response = rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]})
    assert response.json()["result"]["isError"]
    assert "redacted probe failure" not in response.text
    retained = content(rpc(client, "management.ingress_activation_get", {"operation_id": pending["id"]}))
    assert retained["status"] == "uncertain"
    assert rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]}).json()["result"]["isError"]
    assert environment[4].count("activate") == 1


def test_activation_apply_cannot_race_a_generation_restart(ingress_endpoint, environment):
    client, _, _, _, signer, _ = ingress_endpoint
    _, root = managed_generation._identity("test", "g1")
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    signature = signer.sign(activation.canonical(pending["intent"])).hex()
    assert content(rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
        "signature_hex": signature}))["status"] == "approved"
    with ReadinessRefreshManager.generation_lock(root, "test", "g1"):
        response = rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]})
        assert response.json()["result"]["isError"]
    assert environment[4].count("activate") == 0
    applied = content(rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]}))
    assert applied["status"] == "confirmed"
    assert environment[4].count("activate") == 1


def test_revoke_during_resident_activation_probe_prevents_commit(ingress_endpoint, environment, monkeypatch):
    client, _, config, save, signer, _ = ingress_endpoint
    pending = content(rpc(client, "management.ingress_activation_prepare"))
    signature = signer.sign(activation.canonical(pending["intent"])).hex()
    assert content(rpc(client, "management.ingress_activation_decide", {"operation_id": pending["id"],
                   "signature_hex": signature}))["status"] == "approved"
    original = ingress_data.engine.probe

    async def revoke_during_probe(*args):
        config["clients"][0]["ingress_activate"] = False
        save()
        return await original(*args)

    monkeypatch.setattr(ingress_data.engine, "probe", revoke_during_probe)
    assert rpc(client, "management.ingress_activation_apply", {"operation_id": pending["id"]}).json()["result"]["isError"]
    live = environment[0].observe()
    assert live["status"] == "closed"
    assert environment[4].count("activate") == 0

