import concurrent.futures
import threading
import logging
import json
import hashlib
import subprocess
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, BestAvailableEncryption
from starlette.testclient import TestClient

from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, RestartManager, UserServiceInspector, create_management_mcp
from deployer.test_management_service import TOKEN, rpc


class Host:
    def __init__(self):
        self.restarts = 0
        self.healthy = True
        self.owned = True

    def inspect(self, service):
        if not self.owned:
            raise ValueError("unowned")
        return {"service_id": service.id, "ownership_verified": True, "ActiveState": "active" if self.healthy else "failed", "SubState": "running" if self.healthy else "failed"}

    def restart(self, service):
        self.restarts += 1


@pytest.fixture
def setup_restart(configuration):
    path, data, save = configuration
    key = Ed25519PrivateKey.generate()
    data["approver_public_key"] = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    data["clients"][0]["restart"] = True
    data["clients"][0]["expires_at"] = int(time.time()) + 3600
    data["clients"].append({"id": "other-client", "token_sha256": token_digest("lwm_" + "b" * 43),
                            "expires_at": int(time.time()) + 300, "services": ["api"], "restart": True})
    save()
    identity, host = ManagementIdentity(path), Host()
    return identity, host, key, data, save


@pytest.fixture
def configuration(tmp_path):
    import json
    tmp_path.chmod(0o700)
    path = tmp_path / "management.json"
    data = {"version": 1, "installation_id": "test", "audience": "https://management.example/mcp",
            "clients": [{"id": "operator-client", "token_sha256": token_digest(TOKEN),
                         "expires_at": int(time.time()) + 300, "services": ["api"]}],
            "services": [{"id": "api", "unit": "lynewright-api.service", "unit_sha256": "a" * 64}]}
    def save():
        path.write_text(json.dumps(data))
        path.chmod(0o600)
    save()
    return path, data, save


def decision(key, record, choice="approve"):
    payload = expected_decision(record["intent"], record["digest"], choice)
    return {"operation_id": record["id"], "choice": choice, "signature_hex": key.sign(canonical(payload)).hex()}


def content(response):
    return response.json()["result"]["structuredContent"]


def test_auth_lease_does_not_revive_an_expired_restart_approval(setup_restart, monkeypatch):
    from deployer.management_auth_lease import prepare_auth_lease, sign_auth_lease

    identity, host, key, data, _ = setup_restart
    config, client = identity.authenticate(TOKEN)
    manager = RestartManager(identity, host)
    record = manager.prepare(config, client, "api")
    payload = expected_decision(record["intent"], record["digest"], "approve")
    manager.journal(config).decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    later = max(item["expires_at"] for item in data["clients"]) + 1
    monkeypatch.setattr(time, "time", lambda: later)
    request = prepare_auth_lease(identity.path, config, client, later)
    directory = identity.path.parent / "auth-leases"
    directory.mkdir(mode=0o700)
    lease = directory / (client.id + ".json")
    lease.write_text(json.dumps(sign_auth_lease(request, key, later)))
    lease.chmod(0o600)
    _, effective = identity.authenticate(TOKEN)
    assert effective.expires_at > later
    assert manager.execute(TOKEN, record["id"])["status"] == "expired"
    assert host.restarts == 0
    assert manager.journal(config).get(client.id, record["id"])["status"] == "expired"


def test_authenticated_restart_offline_approval_and_replay(setup_restart, monkeypatch):
    identity, host, key, _, _ = setup_restart
    monkeypatch.setitem(__import__("sys").modules, "app", None)
    mcp = create_management_mcp(identity, host, logging.Logger("test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        record = content(rpc(client, "management.restart_prepare", {"service_id": "api"}))
        assert record["status"] == "pending"
        foreign = rpc(client, "management.restart_get", {"operation_id": record["id"]}, token="lwm_" + "b" * 43)
        assert foreign.json()["result"]["isError"]
        wrong = decision(Ed25519PrivateKey.generate(), record)
        assert rpc(client, "management.restart_decide", wrong).json()["result"]["isError"]
        assert content(rpc(client, "management.restart_decide", decision(key, record)))["status"] == "approved"
        assert content(rpc(client, "management.restart_execute", {"operation_id": record["id"]}))["status"] == "verified"
        assert rpc(client, "management.restart_execute", {"operation_id": record["id"]}).json()["result"]["isError"]
        assert host.restarts == 1


def test_changed_config_and_unowned_service_refuse(setup_restart):
    identity, host, key, data, save = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    data["services"][0]["unit_sha256"] = "b" * 64
    save()
    with pytest.raises(ValueError, match="changed"):
        manager.execute(TOKEN, record["id"])
    data["services"][0]["unit_sha256"] = "a" * 64
    save()
    host.owned = False
    with pytest.raises(ValueError, match="unverified"):
        manager.execute(TOKEN, record["id"])
    assert host.restarts == 0


@pytest.mark.parametrize("reload_state", ["yes", None])
def test_stale_or_unknown_loaded_unit_prevents_restart(setup_restart, monkeypatch, tmp_path, reload_state):
    identity, _, key, data, save = setup_restart
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True, mode=0o700)
    unit = units / "lynewright-api.service"
    unit.write_bytes(b"[Service]\nExecStart=/opt/lynewright/api\n")
    unit.chmod(0o600)
    data["services"][0]["unit_sha256"] = hashlib.sha256(unit.read_bytes()).hexdigest()
    save()
    monkeypatch.setattr(Path, "home", lambda: home)
    properties = {"Id": unit.name, "FragmentPath": str(unit), "DropInPaths": "", "Transient": "no",
                  "NeedDaemonReload": "no", "LoadState": "loaded", "ActiveState": "active", "SubState": "running"}
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        assert argv[2] == "show"
        assert "NeedDaemonReload" in argv[-1]
        return subprocess.CompletedProcess(argv, 0, "\n".join(f"{k}={v}" for k, v in properties.items()).encode())
    monkeypatch.setattr(subprocess, "run", run)
    manager = RestartManager(identity, UserServiceInspector())
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    if reload_state is None:
        properties.pop("NeedDaemonReload")
    else:
        properties["NeedDaemonReload"] = reload_state
    with pytest.raises(ValueError, match="ownership unverified"):
        manager.execute(TOKEN, record["id"])
    assert len(commands) == 2
    assert journal.get(client.id, record["id"])["status"] == "approved"


def test_concurrent_execution_and_crash_fence(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    journal = manager.journal(config)
    record = manager.prepare(config, client, "api")
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, record["id"])
    journal.interrupt_executions()
    assert journal.get(client.id, record["id"])["status"] == "uncertain"
    with pytest.raises(ValueError):
        manager.execute(TOKEN, record["id"])
    second = manager.prepare(config, client, "api")
    payload = expected_decision(second["intent"], second["digest"], "approve")
    journal.decide(client.id, second["id"], payload, key.sign(canonical(payload)))
    with pytest.raises(ValueError, match="claimed"):
        manager.execute(TOKEN, second["id"])
    assert host.restarts == 0


def test_unhealthy_restart_stays_fenced(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    host.healthy = False
    result = manager.execute(TOKEN, record["id"])
    assert result["status"] == "uncertain" and result["evidence"] == "restart or health unverified"
    assert host.restarts == 1


def test_concurrent_executions_only_restart_once(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    journal = manager.journal(config)
    record = manager.prepare(config, client, "api")
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    gate = threading.Barrier(2)
    def run():
        gate.wait()
        try:
            return manager.execute(TOKEN, record["id"])["status"]
        except ValueError:
            return "blocked"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: run(), range(2)))
    assert sorted(outcomes) == ["blocked", "verified"]
    assert host.restarts == 1


@pytest.mark.parametrize("change", ["grant", "expired", "key"])
def test_authorization_rechecked_before_restart(setup_restart, change):
    identity, host, key, data, save = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    if change == "grant":
        data["clients"][0]["restart"] = False
        save()
    elif change == "key":
        data["approver_public_key"] = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
        save()
    else:
        from unittest.mock import patch
        with patch("deployer.management_journal.time.time", return_value=record["intent"]["expires_at"]):
            assert manager.execute(TOKEN, record["id"])["status"] == "expired"
        assert host.restarts == 0
        return
    with pytest.raises(ValueError):
        manager.execute(TOKEN, record["id"])
    assert host.restarts == 0


def test_reconciliation_observes_without_replay(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, record["id"])
    journal.interrupt_executions()
    mcp = create_management_mcp(identity, host, logging.Logger("test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        result = content(rpc(client, "management.restart_reconcile", {"operation_id": record["id"]}))
    assert result == {"operation_id": record["id"], "status": "uncertain", "claim_held": True,
                      "active_state": "active", "sub_state": "running"}
    assert host.restarts == 0


def test_restart_adapter_uses_only_fixed_command(setup_restart, monkeypatch):
    identity, _, _, _, _ = setup_restart
    service = identity.configuration().services[0]
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(subprocess, "run", run)
    UserServiceInspector().restart(service)
    assert calls == [(["/usr/bin/systemctl", "--user", "restart", "lynewright-api.service"],
                      {"capture_output": True, "timeout": 30, "check": True})]


def test_offline_signer_verifies_and_signs_exact_service(setup_restart, tmp_path, monkeypatch, capsys):
    from deployer import management_sign
    identity, host, key, _, _ = setup_restart
    config, client = identity.authenticate(TOKEN)
    record = RestartManager(identity, host).prepare(config, client, "api")
    request = tmp_path / "request.json"
    request.write_text(json.dumps(record))
    secret = tmp_path / "key.pem"
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"passphrase")))
    monkeypatch.setattr(management_sign.sys, "argv", ["management_sign", str(request), str(secret)])
    monkeypatch.setattr(management_sign.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(management_sign.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "approve")
    monkeypatch.setattr(management_sign.getpass, "getpass", lambda _: "passphrase")
    management_sign.main()
    signed = json.loads(capsys.readouterr().out.splitlines()[-1])
    key.public_key().verify(bytes.fromhex(signed["signature_hex"]), canonical(expected_decision(record["intent"], record["digest"], "approve")))
    record["service_configuration"]["unit_sha256"] = "b" * 64
    request.write_text(json.dumps(record))
    with pytest.raises(SystemExit, match="Invalid"):
        management_sign.main()


def test_crash_after_restart_is_not_replayed(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    def crash(service):
        host.restarts += 1
        raise KeyboardInterrupt()
    host.restart = crash
    with pytest.raises(KeyboardInterrupt):
        manager.execute(TOKEN, record["id"])
    assert journal.get(client.id, record["id"])["status"] == "executing"
    journal.interrupt_executions()
    with pytest.raises(ValueError):
        manager.execute(TOKEN, record["id"])
    assert host.restarts == 1


def test_signed_resolution_of_proven_no_effect_is_durable_and_one_shot(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    journal = manager.journal(config)
    parent = manager.prepare(config, client, "api")
    payload = expected_decision(parent["intent"], parent["digest"], "approve")
    journal.decide(client.id, parent["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, parent["id"])
    journal.interrupt_executions()
    mcp = create_management_mcp(identity, host, logging.Logger("test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as transport:
        resolution = content(rpc(transport, "management.restart_resolution_prepare", {"parent_id": parent["id"]}))
        other = rpc(transport, "management.restart_resolution_prepare", {"parent_id": parent["id"]}, token="lwm_" + "b" * 43)
        assert other.json()["result"]["isError"]
        assert rpc(transport, "management.restart_resolution_execute", {"operation_id": resolution["id"]}).json()["result"]["isError"]
        assert rpc(transport, "management.restart_decide", decision(Ed25519PrivateKey.generate(), resolution)).json()["result"]["isError"]
        assert content(rpc(transport, "management.restart_decide", decision(key, resolution)))["status"] == "approved"
        result = content(rpc(transport, "management.restart_resolution_execute", {"operation_id": resolution["id"]}))
        assert result["status"] == "verified"
        assert rpc(transport, "management.restart_resolution_execute", {"operation_id": resolution["id"]}).json()["result"]["isError"]
    assert manager.journal(identity.configuration()).get(client.id, parent["id"])["status"] == "resolved_no_effect"
    assert host.restarts == 0


def test_offline_signer_supports_resolution(setup_restart, tmp_path, monkeypatch, capsys):
    from deployer import management_sign
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    journal = manager.journal(config)
    parent = manager.prepare(config, client, "api")
    payload = expected_decision(parent["intent"], parent["digest"], "approve")
    journal.decide(client.id, parent["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, parent["id"])
    journal.interrupt_executions()
    record = manager.prepare_resolution(config, client, parent["id"])
    request, secret = tmp_path / "request.json", tmp_path / "key.pem"
    request.write_text(json.dumps(record))
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"passphrase")))
    monkeypatch.setattr(management_sign.sys, "argv", ["management_sign", str(request), str(secret)])
    monkeypatch.setattr(management_sign.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(management_sign.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "approve")
    monkeypatch.setattr(management_sign.getpass, "getpass", lambda _: "passphrase")
    management_sign.main()
    signed = json.loads(capsys.readouterr().out.splitlines()[-1])
    decision_record = expected_decision(record["intent"], record["digest"], "approve")
    key.public_key().verify(bytes.fromhex(signed["signature_hex"]), canonical(decision_record))


def test_uncertain_after_effect_cannot_be_resolved(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    parent = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(parent["intent"], parent["digest"], "approve")
    journal.decide(client.id, parent["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, parent["id"])
    journal.begin_restart_effect(client.id, parent["id"])
    journal.interrupt_executions()
    with pytest.raises(ValueError, match="proof"):
        manager.prepare_resolution(config, client, parent["id"])
    assert journal.get(client.id, parent["id"])["status"] == "uncertain"


def test_concurrent_resolution_claim_release_is_atomic(setup_restart):
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    journal = manager.journal(config)
    parent = manager.prepare(config, client, "api")
    payload = expected_decision(parent["intent"], parent["digest"], "approve")
    journal.decide(client.id, parent["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, parent["id"])
    journal.interrupt_executions()
    resolutions = [manager.prepare_resolution(config, client, parent["id"]) for _ in range(2)]
    for item in resolutions:
        payload = expected_decision(item["intent"], item["digest"], "approve")
        journal.decide(client.id, item["id"], payload, key.sign(canonical(payload)))
    gate = threading.Barrier(2)
    def run(item):
        gate.wait()
        try:
            return manager.resolve(TOKEN, item["id"])["status"]
        except ValueError:
            return "blocked"
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, resolutions)) == ["blocked", "verified"]
    assert host.restarts == 0


def test_resolution_expiry_and_crash_preserve_claim(setup_restart):
    from unittest.mock import patch
    identity, host, key, _, _ = setup_restart
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    journal = manager.journal(config)
    parent = manager.prepare(config, client, "api")
    payload = expected_decision(parent["intent"], parent["digest"], "approve")
    journal.decide(client.id, parent["id"], payload, key.sign(canonical(payload)))
    journal.claim(client.id, parent["id"])
    journal.interrupt_executions()
    resolution = manager.prepare_resolution(config, client, parent["id"])
    payload = expected_decision(resolution["intent"], resolution["digest"], "approve")
    journal.decide(client.id, resolution["id"], payload, key.sign(canonical(payload)))
    with patch("deployer.management_journal.time.time", return_value=resolution["intent"]["expires_at"]):
        with pytest.raises(ValueError, match="expired"):
            manager.resolve(TOKEN, resolution["id"])
    assert journal.get(client.id, parent["id"])["status"] == "uncertain"
    with journal._db() as db:
        assert db.execute("SELECT operation_id FROM service_claims WHERE service='api'").fetchone()[0] == parent["id"]
        db.execute("CREATE TRIGGER fail_resolution BEFORE UPDATE ON operations WHEN NEW.status='verified' BEGIN SELECT RAISE(ABORT,'simulated crash'); END")
    with pytest.raises(Exception, match="simulated crash"):
        manager.resolve(TOKEN, resolution["id"])
    assert journal.get(client.id, parent["id"])["status"] == "uncertain"
    with journal._db() as db:
        assert db.execute("SELECT operation_id FROM service_claims WHERE service='api'").fetchone()[0] == parent["id"]


def test_registered_health_endpoint_is_bounded(setup_restart, monkeypatch):
    import http.client
    identity, _, _, _, _ = setup_restart
    service = identity.configuration().services[0].model_copy(update={"health_port": 8765})
    calls = []
    class Response:
        status = 200
        body = b'{"status":"ok"}'
        def read(self, size):
            assert size == 1025
            return self.body
    response = Response()
    class Connection:
        def __init__(self, host, port, timeout):
            calls.append((host, port, timeout))
        def request(self, *args, **kwargs):
            calls.append((args, kwargs))
        def getresponse(self):
            return response
        def close(self):
            calls.append("closed")
    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    inspector = UserServiceInspector()
    inspector.health(service)
    assert calls == [("127.0.0.1", 8765, 3), (("GET", "/health"), {"headers": {"Host": "127.0.0.1"}}), "closed"]
    response.body = b"x" * 1025
    with pytest.raises(ValueError, match="unverified"):
        inspector.health(service)


def test_health_probe_failure_keeps_restart_fenced(setup_restart):
    identity, host, key, data, save = setup_restart
    data["services"][0]["health_port"] = 8765
    save()
    host.health = lambda service: (_ for _ in ()).throw(ValueError("failed"))
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    journal = manager.journal(config)
    payload = expected_decision(record["intent"], record["digest"], "approve")
    journal.decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    assert manager.execute(TOKEN, record["id"])["status"] == "uncertain"
    with pytest.raises(ValueError, match="proof"):
        manager.prepare_resolution(config, client, record["id"])
    assert host.restarts == 1


def test_health_probe_success_is_recorded(setup_restart):
    identity, host, key, data, save = setup_restart
    data["services"][0]["health_port"] = 8765
    save()
    observed = []
    host.health = lambda service: observed.append(service.health_port)
    manager = RestartManager(identity, host)
    config, client = identity.authenticate(TOKEN)
    record = manager.prepare(config, client, "api")
    payload = expected_decision(record["intent"], record["digest"], "approve")
    manager.journal(config).decide(client.id, record["id"], payload, key.sign(canonical(payload)))
    result = manager.execute(TOKEN, record["id"])
    assert result["status"] == "verified" and result["evidence"].endswith("health endpoint ok")
    assert observed == [8765] and host.restarts == 1
