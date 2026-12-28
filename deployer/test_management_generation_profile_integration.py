import json
import sqlite3
import subprocess
import sys
import time
import importlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import managed_generation_export as registration_export
from deployer import managed_generation_supervisor as supervisor
from deployer import managed_profile_bootstrap as profile
from deployer import test_managed_profile_bootstrap as bootstrap_tests
from deployer import test_management_release_verification as release_tests
from deployer import managed_ingress_forwarding as ingress_forwarding
from deployer import management_generation
from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import create_management_mcp
from deployer.test_managed_generation_supervisor import host
from deployer.test_managed_ingress_launcher import ingress_host
from deployer.test_managed_ingress_activation_host import environment
from deployer.test_management_generation import TOKEN, result, rpc, transport


@pytest.fixture
def integrated_generation(environment, ingress_host, tmp_path, monkeypatch):
    host_state, _ = ingress_host
    runtime, signer, _, _, _, _, _ = environment
    monkeypatch.setattr(management_generation, "_command", supervisor._command)
    monkeypatch.setattr(management_generation, "_require_operator", lambda: None)
    release = release_tests.release.__wrapped__()
    _, baseline_bundle, _ = bootstrap_tests.make_registered_fixture(
        tmp_path, monkeypatch, release, image_id="sha256:" + "c" * 64)
    profile.register("test", "lynewright", baseline_bundle)
    baseline_identity = profile.baseline_release_identity("test")
    assert baseline_identity.image_id == "sha256:" + "c" * 64
    monkeypatch.setitem(sys.modules, "app", None)

    data_volume = next(volume for volume in host_state[4] if volume.endswith("-data"))
    package_volume = next(volume for volume in host_state[4] if volume.endswith("-packages"))
    data_root = host_state[4][data_volume]["Mountpoint"]
    package_root = host_state[4][package_volume]["Mountpoint"]
    (data_root_path := Path(data_root)).mkdir(parents=True, exist_ok=True)
    (data_root_path / "media").mkdir(exist_ok=True)
    (data_root_path / "media" / "fixture.bin").write_bytes(b"retained media")
    (package_root_path := Path(package_root)).mkdir(parents=True, exist_ok=True)
    (package_root_path / "packages").mkdir(exist_ok=True)
    (package_root_path / "packages" / "manifest.json").write_text('{"fixture":"retained"}', encoding="utf-8")
    with sqlite3.connect(data_root_path / "lynewright.sqlite3") as db:
        db.execute("CREATE TABLE retained(value TEXT NOT NULL)")
        db.execute("INSERT INTO retained VALUES('committed state')")

    exported = registration_export.export("test", "g1")
    assert exported["cutover_authorized"] is False
    assert exported["generation"]["members"] == [
        {"service_id": "api", "role": "api", "container_id": "a" * 64,
         "image_id": "sha256:" + "c" * 64,
         "runtime_sha256": management_generation.runtime_digest(host_state[5]["a" * 64])},
        {"service_id": "mcp", "role": "mcp", "container_id": "b" * 64,
         "image_id": "sha256:" + "c" * 64,
         "runtime_sha256": management_generation.runtime_digest(host_state[5]["b" * 64])},
        {"service_id": "ingress", "role": "ingress", "container_id": "e" * 64,
         "image_id": "sha256:" + "d" * 64,
         "runtime_sha256": management_generation.runtime_digest(host_state[5]["e" * 64])},
    ]

    path = tmp_path / "independent-management.json"
    data = {"version": 1, "installation_id": "test", "audience": "https://management.example/mcp",
        "approver_public_key": signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
        "clients": [{"id": "operator", "token_sha256": token_digest(TOKEN),
            "expires_at": int(time.time()) + 3600, "services": exported["service_ids"],
            "generation_fence": True, "generation_snapshot": True}],
        "services": [{"id": role, "unit": f"lynewright-{role}.service", "unit_sha256": "a" * 64}
                     for role in exported["service_ids"]],
        "generation": exported["generation"], "snapshot_stores": exported["snapshot_stores"],
        "database_path": exported["database_path"]}
    def save():
        path.write_text(json.dumps(data), encoding="utf-8")
        path.chmod(0o600)
    save()
    return path, data, save, signer, runtime, host_state, exported


def sign_approval(client, key, name, record):
    payload = expected_decision(record["intent"], record["digest"], "approve")
    response = rpc(client, name, {"operation_id": record["id"], "choice": "approve",
                                  "signature_hex": key.sign(canonical(payload)).hex()})
    assert result(response)["status"] == "approved"


def test_registration_export_cli_is_isolated_and_bounded():
    script = Path(registration_export.__file__)
    help_result = subprocess.run([sys.executable, "-I", str(script), "--help"],
                                 capture_output=True, timeout=10)
    assert help_result.returncode == 0 and b"installation" in help_result.stdout


def test_real_profile_exports_and_completes_signed_fence_and_snapshot(integrated_generation, monkeypatch):
    path, _, _, signer, _, host_state, exported = integrated_generation
    ordered_stops = []
    original = supervisor._command
    def record_stop(args, **kwargs):
        if args[0] == "stop":
            role = next((name for name, cid in (("ingress", "e" * 64), ("api", "a" * 64), ("mcp", "b" * 64))
                         if cid == args[-1]), "unknown")
            if role != "ingress":
                assert host_state[5]["e" * 64]["State"]["Pid"] == 0
            ordered_stops.append((role, host_state[5][args[-1]]["State"]["Pid"]))
            host_state[5][args[-1]]["State"].update(Running=False, Pid=0)
            return subprocess.CompletedProcess(args, 0, b"")
        return original(args, **kwargs)
    monkeypatch.setattr(supervisor, "_command", record_stop)
    monkeypatch.setattr(management_generation, "_command", record_stop)
    def connect():
        return transport(path)

    with connect() as client:
        prepared = result(rpc(client, "management.generation_fence_prepare", {}))
        sign_approval(client, signer, "management.generation_fence_decide", prepared)
        fenced = result(rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]}))
        assert fenced["status"] == "fenced"
        assert ordered_stops == [("ingress", 123), ("api", 123), ("mcp", 123)]
        assert json.loads(fenced["evidence"])["cutover_authorized"] is False
        reconciled = result(rpc(client, "management.generation_fence_reconcile", {"operation_id": prepared["id"]}))
        assert reconciled["observation"]["members"]["e" * 64]["traffic"] == "process-stopped"
        assert reconciled["observation"]["members"]["e" * 64]["drain_verified"] is None

        snapshot = result(rpc(client, "management.generation_snapshot_prepare", {"fence_id": prepared["id"]}))
        sign_approval(client, signer, "management.generation_snapshot_decide", snapshot)
        captured_response = rpc(client, "management.generation_snapshot_apply", {"operation_id": snapshot["id"]})
        assert "structuredContent" in captured_response.json()["result"], captured_response.text
        captured = result(captured_response)
        assert captured["status"] == "captured"
        assert json.loads(captured["evidence"])["cutover_authorized"] is False
        verified = result(rpc(client, "management.generation_snapshot_verify", {"operation_id": snapshot["id"]}))
        assert verified["artifact_verified"] is True
        assert exported["network_id"] == "9" * 64

    with connect() as fresh:
        assert result(rpc(fresh, "management.generation_fence_get", {"operation_id": prepared["id"]}))[
            "claim_held"] is True
        assert result(rpc(fresh, "management.generation_snapshot_get", {"operation_id": snapshot["id"]}))["status"] == "captured"
        assert result(rpc(fresh, "management.generation_snapshot_verify", {"operation_id": snapshot["id"]}))[
            "artifact_verified"] is True
        with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
            assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 3
            assert db.execute("SELECT count(*) FROM generation_snapshots WHERE status='captured'").fetchone()[0] == 1


def test_inflight_ingress_refuses_fence_before_any_stop(integrated_generation):
    path, *_ = integrated_generation
    # Model an active stream in the real resident handler; no proxy/application is run.
    runtime = integrated_generation[4]
    runtime.forwarder._inflight = 1
    target = ingress_forwarding.verified_target("test", "g1")
    engine = importlib.import_module(runtime.forwarder.__class__.__module__)
    target = engine.VerifiedTarget(target.installation, target.generation, target.api_id, target.mcp_id,
        target.api_ip, target.mcp_ip, target.origin, target.binding_sha256,
        target.database_identity_sha256, target.stores_sha256, time.monotonic(), engine._TOKEN)
    runtime.forwarder._activate_verified(target)
    try:
        with transport(path) as client:
            assert rpc(client, "management.generation_fence_prepare", {}).json()["result"]["isError"]
    finally:
        runtime.forwarder._inflight = 0
        runtime.forwarder._target = None
    assert not any(call[0] == "stop" for call in integrated_generation[5][3])


def test_replaced_managed_network_is_refused_after_ingress_is_stopped(integrated_generation, monkeypatch):
    path, _, _, signer, _, host_state, exported = integrated_generation
    original = supervisor._command
    def stop(args, **kwargs):
        if args[0] == "stop":
            host_state[5][args[-1]]["State"].update(Running=False, Pid=0)
            return subprocess.CompletedProcess(args, 0, b"")
        return original(args, **kwargs)
    monkeypatch.setattr(supervisor, "_command", stop)
    monkeypatch.setattr(management_generation, "_command", stop)
    with transport(path) as client:
        prepared = result(rpc(client, "management.generation_fence_prepare", {}))
        sign_approval(client, signer, "management.generation_fence_decide", prepared)
        fenced = result(rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]}))
        assert fenced["status"] == "fenced"

        host_state[6][exported["generation"]["networks"][0]]["id"] = "8" * 64
        response = rpc(client, "management.generation_snapshot_prepare", {"fence_id": prepared["id"]})
        assert response.json()["result"]["isError"]
        with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='generation_snapshots'").fetchone()
            assert table is None or db.execute("SELECT count(*) FROM generation_snapshots").fetchone()[0] == 0


@pytest.mark.parametrize("defect", ["stop", "identity", "foreign-consumer"])
def test_profile_refuses_failed_stop_changed_identity_and_foreign_consumer(integrated_generation, monkeypatch, defect):
    path, _, _, signer, _, host_state, _ = integrated_generation
    original = supervisor._command
    calls = []
    def changed(args, **kwargs):
        if defect == "stop" and args[0] == "stop" and args[-1] == "e" * 64:
            calls.append(args)
            return subprocess.CompletedProcess(args, 1, b"private stop error")
        if defect == "identity" and args[:2] == ["container", "inspect"]:
            host_state[5]["e" * 64]["Image"] = "sha256:" + "f" * 64
        if defect == "foreign-consumer" and args[0] == "ps":
            host_state[5]["f" * 64] = {**host_state[5]["a" * 64], "Id": "f" * 64}
        value = original(args, **kwargs)
        calls.append(args)
        return value
    monkeypatch.setattr(supervisor, "_command", changed)
    monkeypatch.setattr(management_generation, "_command", changed)
    with transport(path) as client:
        prepared_response = rpc(client, "management.generation_fence_prepare", {})
        if defect == "stop":
            prepared = result(prepared_response)
            sign_approval(client, signer, "management.generation_fence_decide", prepared)
            response = rpc(client, "management.generation_fence_apply", {"operation_id": prepared["id"]})
            assert response.json()["result"]["isError"] and "private stop error" not in response.text
            assert [item[-1] for item in calls if item[0] == "stop"] == ["e" * 64]
            assert host_state[5]["a" * 64]["State"]["Running"] is True
        else:
            assert prepared_response.json()["result"]["isError"]
            assert not any(item[0] == "stop" for item in calls)
