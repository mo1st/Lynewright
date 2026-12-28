"""Independent regressions for refresh approval and prior-token provenance."""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer import management_readiness_refresh as refresh
from deployer.management_journal import canonical
from deployer.test_managed_generation_supervisor import host
from deployer.test_managed_readiness_provision import approve as approve_legacy, provisioning


def _identity(host):
    root = host[0]
    path = root / "management.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)
    member = SimpleNamespace(service_id="api")
    config = SimpleNamespace(installation_id="test", audience="https://example.test/mcp",
        generation=SimpleNamespace(id="g1", profile="managed-private-v1", members=[member]))
    client = SimpleNamespace(id="operator", readiness_refresh=True, services=["api"],
        model_dump=lambda: {"id": "operator", "readiness_refresh": True, "services": ["api"]})
    identity = SimpleNamespace(path=path, authenticate=lambda token: (config, client))
    return identity, config, client


def _refresh_row(host, key, status, *, expires_at=None):
    root = host[0]
    # A real identity file and ManagementClient-shaped grant bind the signed intent.
    identity, config, client = _identity(host)
    suffix = {"approved": "1", "uncertain": "2"}.get(status, "3")
    operation_id, nonce = "a" * 31 + suffix, "b" * 63 + suffix
    intent = {"protocol": "lynewright.readiness-provision.v1",
        "refresh_protocol": refresh.POLICY["protocol"], "policy": refresh.POLICY,
        "policy_sha256": hashlib.sha256(canonical(refresh.POLICY)).hexdigest(),
        "id": operation_id, "installation_id": "test", "generation_id": "g1",
        "audience": "https://example.test/mcp", "nonce": nonce,
        "management_actor": client.id, "management_audience": config.audience,
        "grant_sha256": hashlib.sha256(canonical(client.model_dump())).hexdigest(),
        "management_config_sha256": refresh._sha(identity.path.read_bytes()),
        "source_generation_sha256": "c" * 64,
        "approver_sha256": hashlib.sha256(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).hexdigest(),
        "provisioner_sha256": legacy._SOURCE, "supervisor_sha256": supervisor._SOURCE,
        "refresh_source_sha256": refresh._SOURCE,
        "expires_at": int(time.time()) + 300 if expires_at is None else expires_at}
    digest = refresh._intent_digest(intent)
    decision = legacy._decision(intent, digest)
    signature = key.sign(canonical(decision))
    with closing(supervisor._journal(root)) as db:
        legacy._table(db)
        db.execute("INSERT INTO readiness_provisions(id,nonce,installation,generation,status,intent,digest,signature,evidence) VALUES(?,?,?,?,?,?,?,?,?)",
            (operation_id, nonce, "test", "g1", status, canonical(intent), digest, signature, canonical({"phase": "issuing"})))
        db.commit()
    return operation_id, intent, digest


def test_refresh_accepts_signed_legacy_token_provenance_after_expiry(provisioning, monkeypatch):
    host, key = provisioning
    prior = legacy.prepare("test", "g1")
    approve_legacy(prior, key)
    legacy.apply("test", "g1", prior["id"])

    previous_path = host[0] / "test.g1.mcp-token"
    assert previous_path.is_file()
    with closing(supervisor._journal(host[0], create=False)) as db:
        proof = db.execute("SELECT evidence FROM readiness_provisions WHERE id=?", (prior["id"],)).fetchone()
    token_expiry = json.loads(proof[0])["expires_at"]
    monkeypatch.setattr(refresh, "_approver", lambda: key.public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw))
    monkeypatch.setattr(refresh, "contract_digest", lambda _config: "c" * 64)
    monkeypatch.setattr(legacy.time, "time", lambda: token_expiry + 1)

    with pytest.raises(ValueError, match="expired"):
        legacy.verify_credential("test", "g1", *legacy._state("test", "g1")[:6], previous_path)
    recovered = refresh._previous(host[0], "test", "g1", refresh._approver())
    assert recovered["exists"] is True
    assert recovered["operation_id"] == prior["id"]
    assert recovered["expires_at"] == token_expiry
    assert recovered["token_sha256"] == hashlib.sha256(previous_path.read_bytes()).hexdigest()


def test_refresh_expired_signed_approval_is_readable_only_for_recovery(provisioning, monkeypatch):
    host, key = provisioning
    identity, config, client = _identity(host)
    manager = refresh.ReadinessRefreshManager(identity, lambda _config: None)
    monkeypatch.setattr(refresh, "_approver", lambda: key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    monkeypatch.setattr(refresh, "contract_digest", lambda _config: "c" * 64)
    expired = int(time.time()) - 1
    operation_id, intent, digest = _refresh_row(host, key, "approved", expires_at=expired)
    row = manager._row(host[0], operation_id)

    with pytest.raises(ValueError, match="approval changed"):
        manager._approved(row, config, client)
    assert manager._approved(row, config, client, allow_expired=True) == intent


def test_uncertain_refresh_is_not_reissued(provisioning, monkeypatch):
    host, key = provisioning
    identity, _config, _client = _identity(host)
    manager = refresh.ReadinessRefreshManager(identity, lambda _config: None)
    monkeypatch.setattr(refresh, "_approver", lambda: key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    monkeypatch.setattr(refresh, "contract_digest", lambda _config: "c" * 64)
    monkeypatch.setattr(refresh, "_state", lambda *_: (None, host[0]))
    approved_id, _, _ = _refresh_row(host, key, "approved")
    assert manager._approved(manager._row(host[0], approved_id), *identity.authenticate("management-token"))
    operation_id, _intent, _digest = _refresh_row(host, key, "uncertain")
    before = sum(call[-1] == legacy._ISSUE for call in host[3])

    with pytest.raises(ValueError):
        manager.apply("management-token", operation_id)

    assert sum(call[-1] == legacy._ISSUE for call in host[3]) == before
