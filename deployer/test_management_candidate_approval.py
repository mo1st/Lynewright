import concurrent.futures
import json
import logging
import sqlite3
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from starlette.testclient import TestClient

from deployer import management_candidate_launcher as launcher
from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_candidate_launcher import candidate, fake_command
from deployer.test_management_release_staging import staging, release
from deployer.test_management_service import TOKEN, Inspector, rpc


@pytest.fixture
def approval(candidate, monkeypatch):
    path, record, image = candidate
    data = json.loads(path.read_text())
    key = Ed25519PrivateKey.generate()
    data["approver_public_key"] = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    data["clients"][0]["candidate_run"] = True
    data["clients"][0]["expires_at"] = int(time.time()) + 3600
    data["clients"].append({"id": "other", "token_sha256": token_digest("lwm_" + "b" * 43),
                            "expires_at": int(time.time()) + 3600, "services": ["api"], "candidate_run": True})
    def save():
        path.write_text(json.dumps(data))
        path.chmod(0o600)
    save()
    calls = []
    monkeypatch.setattr(launcher, "_command", fake_command(calls, image))
    return path, record, key, data, save, calls


def make_client(path):
    return TestClient(create_management_mcp(ManagementIdentity(path), Inspector(), logging.Logger("test")).streamable_http_app(),
                      base_url="https://management.example")


def content(response):
    return response.json()["result"]["structuredContent"]


def signed(key, record):
    payload = expected_decision(record["intent"], record["digest"], "approve")
    return {"operation_id": record["id"], "choice": "approve", "signature_hex": key.sign(canonical(payload)).hex()}


def prepare(client, candidate_id):
    return content(rpc(client, "management.candidate_prepare", {"service_id": "api", "candidate_id": candidate_id}))


def test_approved_candidate_transport_and_fresh_readback(approval, monkeypatch):
    path, candidate_record, key, _, _, calls = approval
    monkeypatch.setitem(__import__("sys").modules, "app", None)
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        assert record["intent"]["image_id"].startswith("sha256:")
        assert record["candidate_policy"]["network"] == "none"
        assert rpc(client, "management.candidate_get", {"operation_id": record["id"]}, token="lwm_" + "b" * 43).json()["result"]["isError"]
        assert rpc(client, "management.candidate_decide", signed(Ed25519PrivateKey.generate(), record)).json()["result"]["isError"]
        assert content(rpc(client, "management.candidate_decide", signed(key, record)))["status"] == "approved"
        assert content(rpc(client, "management.candidate_apply", {"operation_id": record["id"]}))["status"] == "verified_health"
        assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    with make_client(path) as fresh:
        retrieved = content(rpc(fresh, "management.candidate_get", {"operation_id": record["id"]}))
    assert retrieved["status"] == "verified_health" and retrieved["run"]["container_id"] == "c" * 64
    assert sum(args[0] == "create" for args, _, _ in calls) == 1


@pytest.mark.parametrize("change", ["grant", "artifact", "snapshot", "trust", "service"])
def test_changed_authorization_or_candidate_refuses_before_create(approval, change):
    path, candidate_record, key, data, save, calls = approval
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        assert content(rpc(client, "management.candidate_decide", signed(key, record)))["status"] == "approved"
        if change == "grant":
            data["clients"][0]["candidate_run"] = False
            save()
        elif change == "trust":
            data["approver_public_key"] = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
            save()
        elif change == "service":
            data["services"][0]["unit_sha256"] = "b" * 64
            save()
        else:
            name = "artifact.bin" if change == "artifact" else "state.sqlite3"
            (path.parent / "candidates" / candidate_record["candidate_id"] / name).write_bytes(b"changed")
        assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(args[0] == "create" for args, _, _ in calls)


def test_candidate_run_grant_is_independent_from_restart(approval):
    path, record, _, data, save, calls = approval
    data["clients"][0]["candidate_run"] = False
    data["clients"][0]["restart"] = True
    save()
    with make_client(path) as client:
        assert rpc(client, "management.candidate_prepare", {"service_id": "api", "candidate_id": record["candidate_id"]}).json()["result"]["isError"]
    assert calls == []


def test_candidate_apply_concurrency_is_one_shot(approval):
    path, candidate_record, key, _, _, calls = approval
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        content(rpc(client, "management.candidate_decide", signed(key, record)))
        barrier = threading.Barrier(2)
        def apply():
            barrier.wait()
            return rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: apply(), range(2)))
        assert sum(result.get("isError", False) for result in results) == 1
    assert sum(args[0] == "create" for args, _, _ in calls) == 1


def test_failure_after_claim_keeps_management_fence(approval, monkeypatch):
    path, candidate_record, key, _, _, calls = approval
    def crash(*args, **kwargs):
        raise RuntimeError("sensitive host output")
    monkeypatch.setattr(launcher, "run_candidate", crash)
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        content(rpc(client, "management.candidate_decide", signed(key, record)))
        result = rpc(client, "management.candidate_apply", {"operation_id": record["id"]})
        assert result.json()["result"]["isError"] and "sensitive host output" not in result.text
        assert content(rpc(client, "management.candidate_get", {"operation_id": record["id"]}))["status"] == "uncertain"
        assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert calls == []


def test_expired_approval_and_cross_installation_refuse(approval, monkeypatch):
    path, candidate_record, key, data, save, calls = approval
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        content(rpc(client, "management.candidate_decide", signed(key, record)))
        with monkeypatch.context() as scoped:
            scoped.setattr(time, "time", lambda: record["intent"]["expires_at"])
            assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    data["installation_id"] = "foreign"
    save()
    with make_client(path) as foreign:
        assert rpc(foreign, "management.candidate_get", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(args[0] == "create" for args, _, _ in calls)


def test_revocation_after_container_create_blocks_start(approval, monkeypatch):
    path, candidate_record, key, data, save, calls = approval
    previous = launcher._command
    def revoke(args, **kwargs):
        result = previous(args, **kwargs)
        if args[:2] == ["container", "inspect"]:
            data["clients"][0]["candidate_run"] = False
            save()
        return result
    monkeypatch.setattr(launcher, "_command", revoke)
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        content(rpc(client, "management.candidate_decide", signed(key, record)))
        assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert sum(args[0] == "create" for args, _, _ in calls) == 1
    assert not any(args[0] == "start" for args, _, _ in calls)
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as db:
        assert db.execute("SELECT status FROM candidate_runs").fetchone()[0] == "uncertain"


def test_offline_signer_displays_and_binds_candidate_policy(approval, monkeypatch, tmp_path, capsys):
    from deployer import management_sign
    from cryptography.hazmat.primitives.serialization import PrivateFormat, BestAvailableEncryption
    path, candidate_record, key, _, _, _ = approval
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
    request = tmp_path / "request.json"
    secret = tmp_path / "key.pem"
    request.write_text(json.dumps(record))
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"passphrase")))
    monkeypatch.setattr(management_sign.sys, "argv", ["management_sign", str(request), str(secret)])
    monkeypatch.setattr(management_sign.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(management_sign.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "approve")
    monkeypatch.setattr(management_sign.getpass, "getpass", lambda _: "passphrase")
    management_sign.main()
    output = capsys.readouterr().out
    assert "Candidate run policy:" in output and '"network": "none"' in output
    signed_result = json.loads(output.splitlines()[-1])
    payload = expected_decision(record["intent"], record["digest"], "approve")
    key.public_key().verify(bytes.fromhex(signed_result["signature_hex"]), canonical(payload))
    record["candidate_policy"]["network"] = "host"
    request.write_text(json.dumps(record))
    with pytest.raises(SystemExit, match="policy"):
        management_sign.main()


def test_signature_cannot_be_reused_for_another_operation(approval):
    path, candidate_record, key, _, _, calls = approval
    with make_client(path) as client:
        first = prepare(client, candidate_record["candidate_id"])
        second = prepare(client, candidate_record["candidate_id"])
        decision = signed(key, first)
        decision["operation_id"] = second["id"]
        assert rpc(client, "management.candidate_decide", decision).json()["result"]["isError"]
    assert not any(args[0] == "create" for args, _, _ in calls)


def test_timeout_after_launcher_reservation_survives_fresh_session(approval, monkeypatch):
    import subprocess
    path, candidate_record, key, _, _, calls = approval
    normal = launcher._command
    def timeout(args, **kwargs):
        if args[0] == "start":
            raise subprocess.TimeoutExpired(args, 60)
        return normal(args, **kwargs)
    monkeypatch.setattr(launcher, "_command", timeout)
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        content(rpc(client, "management.candidate_decide", signed(key, record)))
        assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    with make_client(path) as fresh:
        retrieved = content(rpc(fresh, "management.candidate_get", {"operation_id": record["id"]}))
        assert retrieved["status"] == "uncertain" and retrieved["run"]["status"] == "uncertain"
        assert rpc(fresh, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert sum(args[0] == "create" for args, _, _ in calls) == 1


def test_changed_launcher_policy_refuses_after_approval(approval, monkeypatch):
    path, candidate_record, key, _, _, calls = approval
    with make_client(path) as client:
        record = prepare(client, candidate_record["candidate_id"])
        content(rpc(client, "management.candidate_decide", signed(key, record)))
        monkeypatch.setattr(launcher, "_LOADED_LAUNCHER_SHA256", "f" * 64)
        assert rpc(client, "management.candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(args[0] == "create" for args, _, _ in calls)
