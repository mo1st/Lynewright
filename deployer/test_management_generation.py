import concurrent.futures
import copy
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, BestAvailableEncryption
from starlette.testclient import TestClient

from deployer import management_generation as generation
from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, RestartManager, create_management_mcp
from deployer.test_management_service import TOKEN, Inspector, rpc


@pytest.fixture
def installed(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    store = tmp_path / "private-store"
    store.mkdir(mode=0o700)
    key = Ed25519PrivateKey.generate()
    containers = {}
    members = []
    services = []
    for i, role in enumerate(("ingress", "api", "mcp"), start=1):
        cid = str(i) * 64
        item = {"Id": cid, "Image": "sha256:" + "a" * 64,
                "Config": {"Labels": {"lynewright.installation": "test", "lynewright.generation": "g1",
                                       "lynewright.role": role, "lynewright.service": role},
                           "Env": ["SECRET=not-for-readback"], "Cmd": [role]},
                "HostConfig": {"Privileged": False, "AutoRemove": False, "NetworkMode": "lynewright-core",
                               "RestartPolicy": {"Name": "no"}, "PortBindings": {}, "PublishAllPorts": False},
                "Mounts": [] if role == "ingress" else [{"Type": "volume", "Name": "lynewright-state", "Source": str(store),
                                                          "Destination": "/data", "RW": True}],
                "NetworkSettings": {"Networks": {"lynewright-core": {}}},
                "State": {"Running": True, "Paused": False, "Restarting": False, "Pid": 100 + i}}
        containers[cid] = item
        members.append({"service_id": role, "role": role, "container_id": cid, "image_id": item["Image"],
                        "runtime_sha256": generation.runtime_digest(item)})
        services.append({"id": role, "unit": "lynewright-" + role + ".service", "unit_sha256": "a" * 64})
    data = {"version": 1, "installation_id": "test", "audience": "https://management.example/mcp",
            "approver_public_key": key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
            "clients": [{"id": "operator", "token_sha256": token_digest(TOKEN), "expires_at": int(time.time()) + 3600,
                         "services": ["ingress", "api", "mcp"], "generation_fence": True},
                        {"id": "other", "token_sha256": token_digest("lwm_" + "b" * 43), "expires_at": int(time.time()) + 3600,
                         "services": ["ingress", "api", "mcp"], "generation_fence": True}],
            "services": services, "generation": {"protocol": "lynewright.container-generation.v1", "id": "g1",
                        "members": members, "volumes": ["lynewright-state"], "networks": ["lynewright-core"]}}
    volumes = [{"Name": "lynewright-state", "Driver": "local", "Options": {}, "Mountpoint": str(store),
                "Labels": {"lynewright.installation": "test", "lynewright.generation": "g1"}}]
    path = tmp_path / "management.json"
    def save():
        path.write_text(json.dumps(data))
        path.chmod(0o600)
    save()
    calls = []
    def command(args, **kwargs):
        calls.append(args)
        if args[0] == "info":
            result = {"host": {"security": {"rootless": True}}}
        elif args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, "\n".join(sorted(containers)).encode())
        elif args[:2] == ["container", "inspect"]:
            result = [copy.deepcopy(containers[cid]) for cid in args[3:]]
        elif args[:2] == ["volume", "inspect"]:
            result = copy.deepcopy(volumes)
        elif args[0] == "stop":
            assert args[:2] == ["stop", "--time=30"] and kwargs == {"timeout": 40}
            containers[args[-1]]["State"].update(Running=False, Pid=0)
            return subprocess.CompletedProcess(args, 0, b"")
        else:
            pytest.fail("unexpected host command: " + repr(args))
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())
    monkeypatch.setattr(generation, "_command", command)
    monkeypatch.setattr(generation, "_require_operator", lambda: None)
    return path, data, key, containers, volumes, calls, save


def transport(path):
    return TestClient(create_management_mcp(ManagementIdentity(path), Inspector(), logging.Logger("fence-test")).streamable_http_app(),
                      base_url="https://management.example")


def result(response):
    return response.json()["result"]["structuredContent"]


def test_legacy_profile_observes_pinned_generation_without_private_journals(installed):
    path, *_ = installed
    config = ManagementIdentity(path).configuration()
    assert config.generation.profile == "legacy"
    observed = generation.GenerationHost().observe(config)
    assert observed["members"]["1" * 64]["running"] is True
    assert "traffic" not in observed["members"]["1" * 64]


def approve(client, key, record):
    payload = expected_decision(record["intent"], record["digest"], "approve")
    return rpc(client, "management.generation_fence_decide", {"operation_id": record["id"], "choice": "approve",
                "signature_hex": key.sign(canonical(payload)).hex()})


def test_exact_fence_transport_stops_ingress_first_and_keeps_claims(installed, monkeypatch):
    path, _, key, _, _, calls, _ = installed
    monkeypatch.setitem(sys.modules, "app", None)
    with transport(path) as client:
        context = result(rpc(client, "management.context", {}))
        assert context["host_actions_enabled"] is True
        assert context["permissions"] == ["management:inspect", "management:generation:fence"]
        prepared = result(rpc(client, "management.generation_fence_prepare", {}))
        assert "not-for-readback" not in repr(prepared)
        assert approve(client, key, prepared).json()["result"]["structuredContent"]["status"] == "approved"
        fenced = result(rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]}))
        assert fenced["status"] == "fenced"
        assert json.loads(fenced["evidence"])["cutover_authorized"] is False
        assert rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]}).json()["result"]["isError"]
    assert [call[-1] for call in calls if call[0] == "stop"] == ["1" * 64, "2" * 64, "3" * 64]
    with transport(path) as fresh:
        assert result(rpc(fresh, "management.generation_fence_reconcile", {"operation_id": prepared["id"]}))["status"] == "fenced"
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 3


@pytest.mark.parametrize("defect", ["unknown-network", "unknown-store", "nested-bind", "runtime", "volume", "autorestart", "bind"])
def test_unknown_or_changed_inventory_refuses_before_stop(installed, defect):
    path, _, _, containers, volumes, calls, _ = installed
    if defect.startswith("unknown") or defect == "nested-bind":
        extra = copy.deepcopy(containers["2" * 64])
        extra["Id"] = "9" * 64
        extra["Config"]["Labels"] = {}
        if defect == "unknown-network":
            extra["Mounts"] = []
        else:
            extra["NetworkSettings"]["Networks"] = {}
            if defect == "nested-bind":
                extra["Mounts"] = [{"Type": "bind", "Source": str(path.parent / "private-store" / "media"), "RW": True}]
        containers[extra["Id"]] = extra
    elif defect == "runtime":
        containers["2" * 64]["Config"]["Cmd"] = ["different"]
    elif defect == "volume":
        volumes[0]["Labels"]["lynewright.installation"] = "foreign"
    elif defect == "autorestart":
        containers["2" * 64]["HostConfig"]["RestartPolicy"]["Name"] = "always"
    else:
        containers["2" * 64]["Mounts"][0]["Type"] = "bind"
    with transport(path) as client:
        assert rpc(client, "management.generation_fence_prepare", {}).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)


@pytest.mark.parametrize("change", ["revoked", "service-scope", "expired", "contract", "runtime"])
def test_changed_approval_context_blocks_dispatch(installed, monkeypatch, change):
    path, data, key, containers, _, calls, save = installed
    with transport(path) as client:
        prepared = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, prepared)
        if change == "revoked":
            data["clients"][0]["generation_fence"] = False
        elif change == "service-scope":
            data["clients"][0]["services"] = ["api"]
        elif change == "contract":
            data["generation"]["id"] = "other"
        elif change == "runtime":
            containers["2" * 64]["Config"]["Env"] = ["CHANGED=1"]
        else:
            monkeypatch.setattr(time, "time", lambda: prepared["intent"]["expires_at"])
        save()
        assert rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]}).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)


def test_cross_client_and_signature_substitution_refuse(installed):
    path, _, key, _, _, calls, _ = installed
    with transport(path) as client:
        first = result(rpc(client, "management.generation_fence_prepare", {}))
        second = result(rpc(client, "management.generation_fence_prepare", {}))
        payload = expected_decision(first["intent"], first["digest"], "approve")
        assert rpc(client, "management.generation_fence_decide", {"operation_id": second["id"], "choice": "approve",
            "signature_hex": key.sign(canonical(payload)).hex()}).json()["result"]["isError"]
        assert rpc(client, "management.generation_fence_get", {"operation_id": first["id"]}, token="lwm_" + "b" * 43).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)


def test_partial_stop_preserves_gate_and_reconciliation_never_replays(installed, monkeypatch):
    path, _, key, containers, _, calls, _ = installed
    original = generation._command
    def fail(args, **kwargs):
        if args[0] == "stop" and args[-1] == "2" * 64:
            raise subprocess.TimeoutExpired(args, 40)
        return original(args, **kwargs)
    monkeypatch.setattr(generation, "_command", fail)
    with transport(path) as client:
        prepared = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, prepared)
        assert rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]}).json()["result"]["isError"]
    assert containers["1" * 64]["State"]["Running"] is False
    count = len(calls)
    with transport(path) as fresh:
        observed = result(rpc(fresh, "management.generation_fence_reconcile", {"operation_id": prepared["id"]}))
        assert observed["status"] == "uncertain" and observed["claim_held"] is True
        assert rpc(fresh, "management.generation_fence_apply", {"operation_id": prepared["id"]}).json()["result"]["isError"]
        for item in containers.values():
            item["State"].update(Running=False, Pid=0)
        assert result(rpc(fresh, "management.generation_fence_reconcile", {"operation_id": prepared["id"]}))["status"] == "fenced"
    assert not any(call[0] == "stop" for call in calls[count:])


def test_crash_after_last_stop_can_be_observed_without_replay(installed, monkeypatch):
    path, _, key, containers, _, calls, _ = installed
    identity = ManagementIdentity(path)
    manager = generation.GenerationManager(identity, generation.GenerationHost(), RestartManager(identity, Inspector()).journal)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client)
    journal = manager.journal_factory(config)
    decision = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], decision, key.sign(canonical(decision)))
    original = generation._command
    def crash(args, **kwargs):
        completed = original(args, **kwargs)
        if args[0] == "stop" and args[-1] == "3" * 64:
            raise KeyboardInterrupt()
        return completed
    monkeypatch.setattr(generation, "_command", crash)
    with pytest.raises(KeyboardInterrupt):
        manager.apply(TOKEN, record["id"])
    assert journal.get(client.id, record["id"])["status"] == "uncertain"
    assert manager.reconcile(config, client, record["id"])["status"] == "fenced"
    assert sum(call[0] == "stop" for call in calls) == 3


def test_concurrent_apply_only_stops_once(installed):
    path, _, key, _, _, calls, _ = installed
    identity = ManagementIdentity(path)
    manager = generation.GenerationManager(identity, generation.GenerationHost(), RestartManager(identity, Inspector()).journal)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client)
    journal = manager.journal_factory(config)
    decision = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], decision, key.sign(canonical(decision)))
    gate = threading.Barrier(2)
    def run():
        gate.wait()
        try:
            return manager.apply(TOKEN, record["id"])["status"]
        except ValueError:
            return "blocked"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: run(), range(2))) == ["blocked", "fenced"]
    assert sum(call[0] == "stop" for call in calls) == 3


def test_signer_displays_validated_fence_contract(installed, monkeypatch, capsys):
    from deployer import management_sign
    path, _, key, _, _, _, _ = installed
    identity = ManagementIdentity(path)
    manager = generation.GenerationManager(identity, generation.GenerationHost(), RestartManager(identity, Inspector()).journal)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client)
    request, secret = path.parent / "request.json", path.parent / "private.pem"
    request.write_text(json.dumps(record))
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"disposable")))
    monkeypatch.setattr(sys, "argv", ["management_sign", str(request), str(secret)])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "approve")
    monkeypatch.setattr(management_sign.getpass, "getpass", lambda _: "disposable")
    management_sign.main()
    output = capsys.readouterr().out
    signed = json.loads(output.splitlines()[-1])
    key.public_key().verify(bytes.fromhex(signed["signature_hex"]), canonical(expected_decision(record["intent"], record["digest"], "approve")))
    assert "Generation fence contract:" in output and '"cutover_authorized": false' in output


def test_ingress_failure_never_dispatches_writer_stop(installed, monkeypatch):
    path, _, key, _, _, calls, _ = installed
    original = generation._command
    def fail(args, **kwargs):
        if args[0] == "stop":
            calls.append(args)
            return subprocess.CompletedProcess(args, 1, b"private host error")
        return original(args, **kwargs)
    monkeypatch.setattr(generation, "_command", fail)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, record)
        response = rpc(client, "management.generation_fence_apply", {"operation_id": record["id"]})
        assert response.json()["result"]["isError"] and "private host error" not in response.text
        assert result(rpc(client, "management.generation_fence_get", {"operation_id": record["id"]}))["status"] == "uncertain"
    assert [call[-1] for call in calls if call[0] == "stop"] == ["1" * 64]


def test_stop_exit_zero_without_stopped_observation_is_not_a_receipt(installed, monkeypatch):
    path, _, key, _, _, calls, _ = installed
    original = generation._command
    def no_effect(args, **kwargs):
        if args[0] == "stop":
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, b"")
        return original(args, **kwargs)
    monkeypatch.setattr(generation, "_command", no_effect)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, record)
        assert rpc(client, "management.generation_fence_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
        assert result(rpc(client, "management.generation_fence_get", {"operation_id": record["id"]}))["status"] == "uncertain"
    assert [call[-1] for call in calls if call[0] == "stop"] == ["1" * 64]


def test_expired_or_foreign_installation_cannot_sign_a_new_fence(installed, monkeypatch):
    path, data, key, _, _, calls, save = installed
    with transport(path) as client:
        record = result(rpc(client, "management.generation_fence_prepare", {}))
        data["installation_id"] = "foreign"
        save()
    with transport(path) as foreign:
        assert rpc(foreign, "management.generation_fence_get", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)


def test_inventory_changes_during_observation_refuse(installed, monkeypatch):
    path, _, _, _, _, calls, _ = installed
    original = generation._command
    scans = 0
    def changed(args, **kwargs):
        nonlocal scans
        value = original(args, **kwargs)
        if args[0] == "ps":
            scans += 1
            if scans == 2:
                value.stdout += ("\n" + "9" * 64).encode()
        return value
    monkeypatch.setattr(generation, "_command", changed)
    with transport(path) as client:
        assert rpc(client, "management.generation_fence_prepare", {}).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)


def test_revocation_during_observation_blocks_next_effect(installed, monkeypatch):
    path, data, key, _, _, calls, save = installed
    original = generation._command
    revoke = False
    def observe_and_revoke(args, **kwargs):
        value = original(args, **kwargs)
        if revoke and args[:2] == ["container", "inspect"]:
            with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
                executing = db.execute("SELECT count(*) FROM operations WHERE status='executing'").fetchone()[0]
            if executing:
                data["clients"][0]["generation_fence"] = False
                save()
        return value
    monkeypatch.setattr(generation, "_command", observe_and_revoke)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, record)
        revoke = True
        assert rpc(client, "management.generation_fence_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)


def test_revocation_after_ingress_stop_preserves_partial_fence(installed, monkeypatch):
    path, data, key, containers, _, calls, save = installed
    original = generation._command
    def stop_and_revoke(args, **kwargs):
        value = original(args, **kwargs)
        if args[0] == "stop":
            data["clients"][0]["generation_fence"] = False
            save()
        return value
    monkeypatch.setattr(generation, "_command", stop_and_revoke)
    with transport(path) as client:
        record = result(rpc(client, "management.generation_fence_prepare", {}))
        approve(client, key, record)
        assert rpc(client, "management.generation_fence_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert containers["1" * 64]["State"]["Running"] is False
    assert [call[-1] for call in calls if call[0] == "stop"] == ["1" * 64]


@pytest.mark.parametrize("relationship", ["shared-id", "shared-name", "shared-pod", "unknown-bind", "unknown-volume", "relative-bind"])
def test_unobservable_consumer_relationship_refuses(installed, relationship):
    path, _, _, containers, _, calls, _ = installed
    extra = copy.deepcopy(containers["2" * 64])
    extra["Id"] = "9" * 64
    extra["Config"]["Labels"] = {}
    extra["NetworkSettings"]["Networks"] = {}
    extra["Mounts"] = []
    if relationship.startswith("shared"):
        extra["HostConfig"]["NetworkMode"] = {"shared-id": "container:" + "2" * 64,
            "shared-name": "container:unknown-name", "shared-pod": "pod:unknown"}[relationship]
    else:
        extra["HostConfig"]["NetworkMode"] = "none"
        extra["Mounts"] = [{"Type": "volume" if relationship == "unknown-volume" else "bind",
                            "Source": "relative/source" if relationship == "relative-bind" else None}]
    containers[extra["Id"]] = extra
    with transport(path) as client:
        assert rpc(client, "management.generation_fence_prepare", {}).json()["result"]["isError"]
    assert not any(call[0] == "stop" for call in calls)
