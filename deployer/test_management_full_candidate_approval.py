import concurrent.futures
import hashlib
import json
import logging
import sqlite3
import threading
import time

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, BestAvailableEncryption
from starlette.testclient import TestClient

from deployer import management_candidate_launcher as launcher
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_management_full_launcher import full_run
from deployer.test_management_full_payload import full_snapshot
from deployer.test_management_generation import installed, result
from deployer.test_management_release_verification import release
from deployer.test_management_service import TOKEN, Inspector, rpc


OTHER_TOKEN = "lwm_" + "b" * 43


def make_client(path):
    return TestClient(create_management_mcp(ManagementIdentity(path), Inspector(), logging.Logger("full-state-test")).streamable_http_app(),
                      base_url="https://management.example")


def content(response):
    body = response.json()["result"]
    assert not body.get("isError"), response.text
    return body["structuredContent"]


def approve(client, key, record):
    decision = expected_decision(record["intent"], record["digest"], "approve")
    return content(rpc(client, "management.full_state_candidate_decide", {
        "operation_id": record["id"], "choice": "approve", "signature_hex": key.sign(canonical(decision)).hex(),
    }))


def prepare(client, snapshot, bundle_id):
    return content(rpc(client, "management.full_state_candidate_prepare", {
        "snapshot_id": snapshot["id"], "bundle_id": bundle_id,
    }))


def enable(path, data, save, *, other=False):
    data["clients"][0]["full_state_validate"] = True
    if other:
        data["clients"][1]["full_state_validate"] = True
        data["clients"][1]["generation_snapshot"] = True
    save()


def test_full_state_approval_execution_and_fresh_session_readback(full_run, installed):
    path, snapshot, bundle_id, image, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    with make_client(path) as client:
        context = content(rpc(client, "management.context"))
        assert "management:full-state:validate" in context["permissions"]
        assert "management:candidate:run" not in context["permissions"]
        record = prepare(client, snapshot, bundle_id)
        assert record["intent"]["image_id"] == image
        assert record["full_state_policy"]["memory_bytes"] == 1024 * 1024 * 1024
        assert record["full_state_policy"]["cutover_authorized"] is False
        assert record["cutover_authorized"] is False
        assert "private database" not in repr(record) and "private media" not in repr(record)
        approved = approve(client, key, record)
        assert approved["status"] == "approved" and approved["cutover_authorized"] is False
        applied = content(rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}))
        assert applied["status"] == "private_validated" and applied["cutover_authorized"] is False
        assert applied["run"]["status"] == "private_validated"
        assert rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    with make_client(path) as fresh:
        readback = content(rpc(fresh, "management.full_state_candidate_get", {"operation_id": record["id"]}))
    assert readback["status"] == "private_validated" and readback["run"]["binding"]["image_id"] == image
    assert readback["cutover_authorized"] is False and readback["replay_forbidden"] is False
    assert sum(args[0] == "create" for args in calls) == 1


def test_database_candidate_grant_does_not_authorize_full_state(full_run, installed):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, _, _, _, _, save = installed
    data["clients"][0]["candidate_run"] = True
    data["clients"][0]["full_state_validate"] = False
    save()
    with make_client(path) as client:
        denied = rpc(client, "management.full_state_candidate_prepare", {"snapshot_id": snapshot["id"], "bundle_id": bundle_id})
        assert denied.json()["result"]["isError"]
        assert "management:full-state:validate" not in content(rpc(client, "management.context"))["permissions"]
    assert not any(args[0] == "create" for args in calls)


@pytest.mark.parametrize("tamper", ["snapshot", "bundle", "journal_policy"])
def test_tampered_approved_binding_refuses_execution(full_run, installed, tamper):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        if tamper == "snapshot":
            (path.parent / "generation-snapshots" / snapshot["id"] / "lynewright-state" / "media" / "photo.dat").write_bytes(b"changed")
        elif tamper == "bundle":
            (path.parent / "release-inbox" / (bundle_id + ".json")).write_bytes(b"changed")
        else:
            with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
                raw = db.execute("SELECT intent FROM operations WHERE id=?", (record["id"],)).fetchone()[0]
                intent = json.loads(raw)
                intent["full_state_policy"]["memory_bytes"] = 1
                intent["policy_sha256"] = hashlib.sha256(canonical(intent["full_state_policy"])).hexdigest()
                db.execute("UPDATE operations SET intent=? WHERE id=?", (canonical(intent), record["id"]))
        assert rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(args[0] == "create" for args in calls)


@pytest.mark.parametrize("change", ["expired", "revoked_snapshot", "revoked_full_state"])
def test_stale_approval_or_revoked_grant_blocks_apply(full_run, installed, monkeypatch, change):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        if change == "expired":
            monkeypatch.setattr(time, "time", lambda: record["intent"]["expires_at"])
        elif change == "revoked_snapshot":
            data["clients"][0]["generation_snapshot"] = False
            save()
        else:
            data["clients"][0]["full_state_validate"] = False
            data["clients"][0]["candidate_run"] = True
            save()
        assert rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(args[0] == "create" for args in calls)


def test_full_state_is_actor_and_installation_scoped(full_run, installed):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save, other=True)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        assert rpc(client, "management.full_state_candidate_get", {"operation_id": record["id"]}, token=OTHER_TOKEN).json()["result"]["isError"]
    data["installation_id"] = "foreign"
    save()
    with make_client(path) as foreign_install:
        assert rpc(foreign_install, "management.full_state_candidate_get", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert not any(args[0] == "create" for args in calls)


def test_concurrent_full_state_applies_claim_once(full_run, installed):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        barrier = threading.Barrier(2)
        def apply():
            barrier.wait()
            return rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: apply(), range(2)))
        assert sum(bool(item.get("isError")) for item in outcomes) == 1
    assert sum(args[0] == "create" for args in calls) == 1


def test_second_approval_cannot_repeat_same_snapshot_and_bundle(full_run, installed):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    with make_client(path) as client:
        first = prepare(client, snapshot, bundle_id)
        second = prepare(client, snapshot, bundle_id)
        assert first["intent"]["run_id"] == second["intent"]["run_id"]
        approve(client, key, first)
        approve(client, key, second)
        assert content(rpc(client, "management.full_state_candidate_apply", {"operation_id": first["id"]}))["status"] == "private_validated"
        duplicate = content(rpc(client, "management.full_state_candidate_apply", {"operation_id": second["id"]}))
        assert duplicate["status"] == "duplicate" and duplicate["cutover_authorized"] is False
    assert sum(args[0] == "create" for args in calls) == 1
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM full_state_runs").fetchone()[0] == 1


def test_revocation_after_create_blocks_start(full_run, installed, monkeypatch):
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    original = launcher._command
    def revoke(args, **kwargs):
        result = original(args, **kwargs)
        if args[:2] == ["container", "inspect"]:
            data["clients"][0]["full_state_validate"] = False
            save()
        return result
    monkeypatch.setattr(launcher, "_command", revoke)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        assert rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert sum(args[0] == "create" for args in calls) == 1
    assert not any(args[0] == "start" for args in calls)
    with sqlite3.connect(path.parent / "candidates" / "reservations.sqlite3") as db:
        assert db.execute("SELECT status FROM full_candidate_runs").fetchone()[0] == "uncertain"


def test_interrupted_run_is_durable_and_never_replayed(full_run, installed, monkeypatch):
    import subprocess
    path, snapshot, bundle_id, _, calls = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    monkeypatch.setattr(launcher, "_bounded_probe", lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired("podman", 90)))
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
        approve(client, key, record)
        assert rpc(client, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    with make_client(path) as fresh:
        readback = content(rpc(fresh, "management.full_state_candidate_get", {"operation_id": record["id"]}))
        assert readback["status"] == "uncertain" and readback["run"]["status"] == "uncertain"
        assert readback["replay_forbidden"] is True
        assert rpc(fresh, "management.full_state_candidate_apply", {"operation_id": record["id"]}).json()["result"]["isError"]
    assert sum(args[0] == "create" for args in calls) == 1


def test_unsupported_host_memory_fails_during_prepare(full_run, installed, monkeypatch):
    from deployer import management_full_payload
    path, snapshot, bundle_id, _, calls = full_run
    _, data, _, _, _, _, save = installed
    enable(path, data, save)
    monkeypatch.setattr(management_full_payload, "require_host_memory_capacity",
                        lambda: (_ for _ in ()).throw(ValueError("Full-state payload memory capacity unsupported")))
    with make_client(path) as client:
        denied = rpc(client, "management.full_state_candidate_prepare", {"snapshot_id": snapshot["id"], "bundle_id": bundle_id})
        assert denied.json()["result"]["isError"]
    with sqlite3.connect(path.parent / "management-journal.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM operations WHERE json_extract(intent,'$.action')='full_state_candidate'").fetchone()[0] == 0
    assert not any(args[0] == "create" for args in calls)


def test_offline_signer_displays_exact_profile_and_rejects_policy_tampering(full_run, installed, monkeypatch, tmp_path, capsys):
    from deployer import management_sign
    path, snapshot, bundle_id, _, _ = full_run
    _, data, key, _, _, _, save = installed
    enable(path, data, save)
    with make_client(path) as client:
        record = prepare(client, snapshot, bundle_id)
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
    assert "Full-state validation profile and effects:" in output
    assert '"memory_bytes": 1073741824' in output and '"cutover_authorized": false' in output
    signed = json.loads(output.splitlines()[-1])
    key.public_key().verify(bytes.fromhex(signed["signature_hex"]), canonical(expected_decision(record["intent"], record["digest"], "approve")))

    tampered = json.loads(json.dumps(record))
    tampered["intent"]["full_state_policy"]["memory_bytes"] = 1
    tampered["full_state_policy"]["memory_bytes"] = 1
    tampered["intent"]["policy_sha256"] = hashlib.sha256(canonical(tampered["intent"]["full_state_policy"])).hexdigest()
    tampered["digest"] = hashlib.sha256(canonical(tampered["intent"])).hexdigest()
    request.write_text(json.dumps(tampered))
    with pytest.raises(SystemExit, match="policy"):
        management_sign.main()
