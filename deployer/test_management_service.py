"""Local transport/ownership checks; these are not Linux outage acceptance."""
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from starlette.testclient import TestClient

from deployer.management_config import load_config, token_digest
from deployer.management_service import ManagementIdentity, UserServiceInspector, create_management_mcp


TOKEN = "lwm_" + "a" * 43


def test_signed_lease_renews_only_the_expired_matching_token(configuration):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from deployer.management_auth_lease import prepare_auth_lease, sign_auth_lease

    path, data, save = configuration
    key = Ed25519PrivateKey.generate()
    now = int(time.time())
    data["approver_public_key"] = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    data["clients"][0]["expires_at"] = now - 1
    save()
    identity = ManagementIdentity(path)
    original_config = path.read_bytes()
    config = identity.configuration()
    request = prepare_auth_lease(path, config, config.clients[0], now)
    directory = path.parent / "auth-leases"
    directory.mkdir(mode=0o700)
    lease_path = directory / (config.clients[0].id + ".json")
    lease_path.write_text(json.dumps(sign_auth_lease(request, key, now)))
    lease_path.chmod(0o600)
    loaded, renewed = identity.authenticate(TOKEN)
    assert renewed.id == config.clients[0].id and renewed.expires_at == request["expires_at"]
    assert renewed.model_dump(exclude={"expires_at"}) == config.clients[0].model_dump(exclude={"expires_at"})
    assert loaded == config and path.read_bytes() == original_config
    with pytest.raises(ValueError, match="Invalid management credential"):
        identity.authenticate("lwm_" + "z" * 43)
    lease_path.unlink()
    with pytest.raises(ValueError, match="Invalid management credential"):
        identity.authenticate(TOKEN)


@pytest.mark.parametrize("platform,uid", [("win32", 1000), ("linux", 0)])
def test_cli_refuses_unsupported_platform_or_root_before_opening_config(monkeypatch, platform, uid):
    from deployer.management_service import main
    monkeypatch.setattr(sys, "argv", ["management", "--config", "/must-not-be-opened"])
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os, "getuid", lambda: uid, raising=False)
    with pytest.raises(SystemExit, match="non-root Linux"):
        main()


@pytest.fixture
def configuration(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "management.json"
    data = {"version": 1, "installation_id": "local-test", "audience": "https://management.example/mcp",
            "clients": [{"id": "operator-client", "token_sha256": token_digest(TOKEN),
                         "expires_at": int(time.time()) + 300, "services": ["api"]}],
            "services": [{"id": "api", "unit": "lynewright-api.service", "unit_sha256": "a" * 64},
                         {"id": "other", "unit": "lynewright-other.service", "unit_sha256": "b" * 64}]}
    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)
    save()
    return path, data, save


class Inspector:
    def __init__(self):
        self.calls = []
        self.error = False

    def inspect(self, service):
        self.calls.append(service.id)
        if self.error:
            raise subprocess.CalledProcessError(1, "systemctl", output="secret-output")
        return {"service_id": service.id, "ownership_verified": True, "ActiveState": "active"}


def rpc(client, name, arguments=None, *, token=TOKEN, method="tools/call"):
    params = {} if method == "tools/list" else {"name": name, "arguments": arguments or {}}
    headers = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-03-26"}
    if token:
        headers["authorization"] = "Bearer " + token
    return client.post("/mcp", headers=headers,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


@pytest.fixture
def endpoint(configuration):
    identity = ManagementIdentity(configuration[0])
    inspector = Inspector()
    mcp = create_management_mcp(identity, inspector, logging.Logger("test-management"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        yield client, inspector


def test_transport_rejects_ordinary_credentials_before_discovery(endpoint):
    client, inspector = endpoint
    for token in (None, "lwc_" + "x" * 60, "dwt_" + "x" * 60, "lwm_" + "z" * 43):
        response = rpc(client, "", method="tools/list", token=token)
        assert response.status_code == 401
        assert "management.inspect" not in response.text
    assert inspector.calls == []


def test_transport_bounds_requests_and_rejects_foreign_origin(endpoint):
    client, inspector = endpoint
    headers = {"authorization": "Bearer " + TOKEN, "accept": "application/json, text/event-stream"}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    assert client.post("/mcp", headers={**headers, "origin": "https://foreign.example"}, json=request).status_code == 403
    assert client.post("/mcp", headers={**headers, "host": "foreign.example"}, json=request).status_code == 421
    response = client.post("/mcp", headers=headers,
                           json={**request, "params": {"padding": "x" * 17000}})
    assert response.status_code == 413
    assert inspector.calls == []


def test_authenticated_tools_are_read_only_and_service_scoped(endpoint, monkeypatch):
    client, inspector = endpoint
    # Main application imports/storage are not part of this management path.
    monkeypatch.setitem(__import__("sys").modules, "app", None)
    listed = rpc(client, "", method="tools/list").json()["result"]["tools"]
    assert {t["name"] for t in listed} == {"management.context", "management.services", "management.inspect"}
    assert all(t["annotations"]["readOnlyHint"] is True for t in listed)
    response = rpc(client, "management.context").json()["result"]
    assert "structuredContent" in response, response
    context = response["structuredContent"]
    assert context["installation_id"] == "local-test" and context["client_id"] == "operator-client"
    assert context["host_actions_enabled"] is False
    services = rpc(client, "management.services").json()["result"]["structuredContent"]
    assert services == {"items": [{"service_id": "api"}]}
    denied = rpc(client, "management.inspect", {"service_id": "other"}).json()["result"]
    assert denied["isError"] is True and inspector.calls == []
    status = rpc(client, "management.inspect", {"service_id": "api"}).json()["result"]["structuredContent"]
    assert status["ownership_verified"] is True and inspector.calls == ["api"]
    inspector.error = True
    failed = rpc(client, "management.inspect", {"service_id": "api"})
    assert "secret-output" not in failed.text
    assert failed.json()["result"]["structuredContent"]["status"] == "unverified"


@pytest.mark.parametrize("change", ["revoked", "expired", "audience", "installation", "permissions"])
def test_configuration_is_reloaded_on_each_request(endpoint, configuration, change):
    client, inspector = endpoint
    _, data, save = configuration
    assert rpc(client, "", method="tools/list").status_code == 200
    if change == "revoked":
        data["clients"][0]["enabled"] = False
    elif change == "expired":
        data["clients"][0]["expires_at"] = int(time.time()) - 1
    elif change == "audience":
        data["audience"] = "https://other.example/mcp"
    elif change == "installation":
        data["installation_id"] = "other-installation"
    else:
        data["clients"][0]["services"] = ["other"]
    save()
    response = rpc(client, "management.inspect", {"service_id": "api"})
    if change == "permissions":
        assert response.json()["result"]["isError"] is True
    else:
        assert response.status_code == 401
    assert inspector.calls == []


def test_registry_rejects_ambiguous_or_unbounded_configuration(configuration):
    path, data, save = configuration
    data["clients"].append(dict(data["clients"][0]))
    save()
    with pytest.raises(ValueError):
        load_config(path)
    path.write_text('{"version":1,"version":1}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        load_config(path)


def test_systemd_inspection_checks_pinned_unit_and_effective_ownership(tmp_path, monkeypatch):
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True, mode=0o700)
    path = units / "lynewright-api.service"
    path.write_text("[Service]\nExecStart=/opt/lynewright/api\n")
    path.chmod(0o600)
    monkeypatch.setattr(Path, "home", lambda: home)
    from deployer.management_config import ManagedService
    service = ManagedService(id="api", unit=path.name, unit_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    calls = []
    properties = {"Id": path.name, "FragmentPath": str(path), "DropInPaths": "", "Transient": "no", "NeedDaemonReload": "no",
                  "LoadState": "loaded", "ActiveState": "active", "SubState": "running", "UnitFileState": "enabled"}
    def show(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 5 and kwargs["check"] is True
        return subprocess.CompletedProcess(argv, 0, "\n".join(f"{k}={v}" for k, v in properties.items()).encode())
    monkeypatch.setattr(subprocess, "run", show)
    inspector = UserServiceInspector()
    assert inspector.inspect(service)["ownership_verified"] is True
    assert calls[0][:4] == ["/usr/bin/systemctl", "--user", "show", "lynewright-api.service"]
    properties["DropInPaths"] = "/unreviewed/override.conf"
    with pytest.raises(ValueError, match="ownership"):
        inspector.inspect(service)
    path.write_text("modified")
    with pytest.raises(ValueError, match="ownership"):
        inspector.inspect(service)
    assert len(calls) == 2


@pytest.mark.skipif(os.name != "posix", reason="Linux ownership enforcement")
def test_operator_files_reject_public_permissions_and_symlinks(configuration):
    path, _, _ = configuration
    path.chmod(0o644)
    with pytest.raises(ValueError, match="permissions"):
        load_config(path)
    path.chmod(0o600)
    link = path.parent / "linked.json"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="symlinks"):
        load_config(link)


@pytest.mark.skipif(os.name != "posix", reason="Linux ownership enforcement")
def test_operator_files_reject_writable_ancestor(configuration):
    path, _, _ = configuration
    outer = path.parent / "writable"
    inner = outer / "private"
    inner.mkdir(parents=True, mode=0o700)
    outer.chmod(0o777)
    copied = inner / "config.json"
    copied.write_bytes(path.read_bytes())
    copied.chmod(0o600)
    with pytest.raises(ValueError, match="ancestry"):
        load_config(copied)


@pytest.mark.parametrize("recovery_granted", [True, False])
def test_recovery_mcp_tools_are_separately_granted_and_route_bound(configuration, monkeypatch, recovery_granted):
    import hashlib
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from deployer import managed_generation_supervisor as supervisor
    from deployer import management_generation_recovery as recovery
    from deployer.management_journal import ManagementJournal, canonical, expected_decision

    path, data, save = configuration
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    data["approver_public_key"] = public
    client_data = data["clients"][0]
    client_data.update(services=["api", "ingress", "mcp"], generation_target_retire=recovery_granted, generation_source_resume=recovery_granted,
                       readiness_refresh=True)
    data["services"].extend([
        {"id": "ingress", "unit": "lynewright-ingress.service", "unit_sha256": "c" * 64},
        {"id": "mcp", "unit": "lynewright-mcp.service", "unit_sha256": "d" * 64},
    ])
    release = {"protocol": "lynewright.managed-release-identity.v1", "kind": "baseline",
        "installation_id": "local-test", "base_registration_sha256": "a" * 64, "bundle_id": "b" * 64,
        "artifact_digest": "sha256:" + "c" * 64, "image_id": "sha256:" + "d" * 64,
        "expected_version": "v1", "target_version": "v1", "release_key_sha256": "1" * 64,
        "builder_key_sha256": "2" * 64, "provenance_digest": "sha256:" + "3" * 64,
        "supervisor_min": 1, "supervisor_max": 3, "schema_min": 1, "schema_max": 3, "schema_effect": "none"}
    roles = ("api", "ingress", "mcp")
    data["generation"] = {"protocol": "lynewright.container-generation.v1", "profile": "managed-private-v1",
        "release_identity": release, "id": "source-v1",
        "members": [{"service_id": role, "role": role, "container_id": str(i + 4) * 64,
            "image_id": release["image_id"], "runtime_sha256": hex(i + 8)[2:] * 64} for i, role in enumerate(roles)],
        "volumes": ["lynewright-source-data"], "networks": ["lynewright-source-net"]}
    save()
    identity = ManagementIdentity(path)
    config_model = identity.configuration()
    journal = ManagementJournal(path.parent / "management-journal.sqlite3",
        allowed_services=frozenset(service.id for service in config_model.services), approver_key=bytes.fromhex(public),
        installation_id=config_model.installation_id, audience=config_model.audience)
    source_members = {role: {"service_id": role, "container_id": str(i + 4) * 64,
        "image_id": release["image_id"], "runtime_sha256": hex(i + 8)[2:] * 64} for i, role in enumerate(roles)}
    action = "generation_source_resume"
    intent = {"id": "f" * 32, "actor": client_data["id"], "action": action, "services": list(roles),
        "release_digest": "sha256:" + "0" * 64, "expected_version": "v1", "rollback_digest": "sha256:" + "0" * 64,
        "expires_at": int(time.time()) + 300, "installation_id": config_model.installation_id,
        "audience": config_model.audience, "nonce": "e" * 64, "parent_launch_id": "1" * 32,
        "parent_launch_digest": "4" * 64, "parent_resources_sha256": "5" * 64,
        "target_generation": "target-v1", "target_members": {"api": "a" * 64},
        "source_generation": "source-v1", "source_generation_sha256": "6" * 64,
        "source_members": source_members, "fence_id": "2" * 32, "fence_digest": "7" * 64,
        "policy": recovery.POLICIES[action],
        "policy_sha256": hashlib.sha256(canonical(recovery.POLICIES[action])).hexdigest(),
        "recovery_sha256": recovery._SOURCE, "config_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "trust_sha256": recovery._trust_digest(config_model), "approver_public_key": public,
        "target_retire_id": "3" * 32, "target_retire_digest": "8" * 64}
    operation = journal.create(client_data["id"], intent)
    decision = expected_decision(intent, operation["digest"], "approve")
    journal.decide(client_data["id"], operation["id"], decision, key.sign(canonical(decision)))
    monkeypatch.setattr(supervisor, "_run", lambda *args, **kwargs: pytest.fail("wrong MCP route caused a host effect"))
    mcp = create_management_mcp(identity, UserServiceInspector(), logging.Logger("test-recovery-management"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as http:
        tools = rpc(http, "", method="tools/list").json()["result"]["tools"]
        names = {tool["name"] for tool in tools}
        assert ("management.generation_target_retire_apply" in names) is recovery_granted
        assert ("management.generation_source_resume_apply" in names) is recovery_granted
        assert "management.readiness_refresh_prepare" in names
        assert "management.readiness_refresh_apply" in names
        assert {"management.readiness_finalization_" + name for name in
                ("prepare", "get", "decide", "apply", "reconcile")} <= names
        assert "management.readiness_retirement_prepare" in names
        assert "management.storage_identity_preview" in names
        context = rpc(http, "management.context").json()["result"]["structuredContent"]
        assert ("management:generation:target-retire" in context["permissions"]) is recovery_granted
        assert ("management:generation:source-resume" in context["permissions"]) is recovery_granted
        assert "management:readiness:refresh" in context["permissions"]
        schema = next(t["inputSchema"] for t in tools if t["name"] == "management.readiness_refresh_prepare")
        assert "source_resume_id" not in schema.get("required", [])
        assert "unchanged healthy generation" in next(t["description"] for t in tools if t["name"] == "management.readiness_refresh_prepare")
        if recovery_granted:
            denied = rpc(http, "management.generation_target_retire_apply", {"operation_id": operation["id"]}).json()
            assert denied["result"].get("isError") is True
        else:
            import concurrent.futures
            import threading
            from deployer.management_readiness_refresh import ReadinessRefreshManager
            from deployer.management_readiness_finalize import ReadinessFinalizer
            from deployer.management_storage_identity import StorageIdentityInspector
            inspected = []
            def inspect_storage(_self, token):
                inspected.append(True)
                return {'status': 'observation_only', 'approval_authority': False, 'journal_modified': False}
            monkeypatch.setattr(StorageIdentityInspector, 'inspect', inspect_storage)
            preview = rpc(http, 'management.storage_identity_preview', {}).json()['result']['structuredContent']
            assert preview['approval_authority'] is False and preview['journal_modified'] is False and inspected == [True]
            retired = []
            def prepare_retirement(_self, token, parent):
                retired.append(parent)
                return {"id": "2" * 32, "status": "pending", "candidate_issuance": False}
            monkeypatch.setattr(ReadinessFinalizer, 'prepare_retirement', prepare_retirement)
            retirement = rpc(http, 'management.readiness_retirement_prepare', {'parent_operation_id': '1' * 32}).json()['result']
            assert retirement['structuredContent']['candidate_issuance'] is False and retired == ['1' * 32]
            calls = []
            entered, release = threading.Event(), threading.Event()
            def prepare(_self, token, source_resume_id):
                calls.append(source_resume_id)
                entered.set()
                assert release.wait(3), "Concurrent inspection did not release the blocked renewal"
                return {"id": "1" * 32, "status": "pending", "intent": {"management_actor": client_data["id"]}}
            monkeypatch.setattr(ReadinessRefreshManager, "prepare", prepare)
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(rpc, http, "management.readiness_refresh_prepare", {})
                try:
                    assert entered.wait(3)
                    started = time.monotonic()
                    assert rpc(http, "management.context").status_code == 200
                    assert time.monotonic() - started < 1
                finally:
                    release.set()
                prepared = pending.result(timeout=3).json()["result"]
            assert prepared["structuredContent"]["status"] == "pending" and calls == [None]
            assert "management.ingress_restart_prepare" not in names
    assert journal.get(client_data["id"], operation["id"])["status"] == "approved"
