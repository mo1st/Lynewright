"""Disposable-key checks for immutable-grant management authentication renewal."""
import hashlib
import json
import os
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from deployer.management_auth_lease import (
    MAX_LEASE_BYTES, prepare_auth_lease, renew_expired_client, sign_auth_lease,
)
from deployer.management_config import load_config, token_digest
from deployer.management_journal import canonical


NOW = 2000000000


@pytest.fixture
def renewal(tmp_path):
    tmp_path.chmod(0o700)
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    data = {"version": 1, "installation_id": "disposable", "audience": "https://example.invalid/mcp",
            "approver_public_key": public,
            "clients": [{"id": "operator", "token_sha256": token_digest("lwm_" + "a" * 43),
                         "expires_at": NOW - 10, "services": ["api"], "restart": True}],
            "services": [{"id": "api", "unit": "lynewright-api.service", "unit_sha256": "a" * 64}]}
    path = tmp_path / "management.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    config = load_config(path)
    client = config.clients[0]
    request = prepare_auth_lease(path, config, client, NOW)
    directory = tmp_path / "auth-leases"
    directory.mkdir(mode=0o700)
    lease_path = directory / "operator.json"

    def save(payload=None, signer=key):
        record = sign_auth_lease(payload or request, signer, NOW)
        lease_path.write_bytes(canonical(record))
        lease_path.chmod(0o600)
        return record

    return path, config, client, request, key, lease_path, save


def test_valid_lease_preserves_exact_grant_token_and_config(renewal):
    path, config, client, request, _, _, save = renewal
    before = path.read_bytes()
    save()
    effective = renew_expired_client(path, config, client, NOW)
    assert effective.expires_at == NOW + 3600
    assert effective.model_dump() == {**client.model_dump(), "expires_at": NOW + 3600}
    assert config.clients[0] == client and client.expires_at == NOW - 10
    assert path.read_bytes() == before
    assert request["grant_sha256"] == hashlib.sha256(canonical(client.model_dump())).hexdigest()
    assert request["services"] == ["api"] and request["grants"] == ["restart"]
    # Authentication renewal is reusable during its window; it consumes no operation nonce or journal state.
    assert renew_expired_client(path, config, client, NOW + 1) == effective


def test_default_target_verification_grant_preserves_legacy_signed_shape(renewal):
    _, _, client, request, _, _, _ = renewal
    assert client.generation_target_verify is False
    assert "generation_target_verify" not in client.model_dump()
    assert request["grant_sha256"] == hashlib.sha256(canonical(client.model_dump())).hexdigest()
    enabled = client.model_copy(update={"generation_target_verify": True})
    assert enabled.model_dump()["generation_target_verify"] is True
    assert hashlib.sha256(canonical(enabled.model_dump())).hexdigest() != request["grant_sha256"]


def test_missing_and_expired_lease_keep_rejection(renewal):
    path, config, client, _, _, _, save = renewal
    assert renew_expired_client(path, config, client, NOW) is None
    save()
    assert renew_expired_client(path, config, client, NOW - 1) is None
    assert renew_expired_client(path, config, client, NOW + 3600) is None


@pytest.mark.parametrize("field,value", [
    ("installation_id", "foreign"), ("audience", "https://foreign.invalid/mcp"),
    ("client_id", "foreign"), ("token_sha256", "b" * 64), ("grant_sha256", "b" * 64),
    ("management_config_sha256", "b" * 64),
    ("configured_expires_at", NOW - 20),
    ("services", ["foreign"]), ("grants", []),
])
def test_signed_foreign_bindings_rejected(renewal, field, value):
    path, config, client, request, _, _, save = renewal
    save({**request, field: value})
    assert renew_expired_client(path, config, client, NOW) is None


@pytest.mark.parametrize("change", ["bytes", "grants", "token", "key", "disabled"])
def test_config_changes_invalidate_even_correctly_signed_lease(renewal, change):
    path, config, client, _, _, _, save = renewal
    save()
    data = json.loads(path.read_bytes())
    if change == "grants":
        data["clients"][0]["restart"] = False
    elif change == "token":
        data["clients"][0]["token_sha256"] = "b" * 64
    elif change == "key":
        data["approver_public_key"] = "b" * 64
    elif change == "disabled":
        data["clients"][0]["enabled"] = False
    path.write_text(json.dumps(data) + " ", encoding="utf-8")
    current = load_config(path)
    assert renew_expired_client(path, current, current.clients[0], NOW) is None
    assert renew_expired_client(path, config, client, NOW) is None


@pytest.mark.parametrize("mutation", ["signature", "foreign_key", "future", "long", "zero", "float",
                                    "protocol", "extra", "duplicate", "malformed", "oversized"])
def test_invalid_lease_rejected(renewal, mutation):
    path, config, client, request, key, lease_path, save = renewal
    record = save()
    if mutation == "signature":
        record["signature_hex"] = "0" * 128
    elif mutation == "foreign_key":
        record["signature_hex"] = Ed25519PrivateKey.generate().sign(canonical(request)).hex()
    elif mutation == "future":
        record["lease"]["issued_at"] = NOW + 1
    elif mutation == "long":
        record["lease"]["expires_at"] = NOW + 3601
    elif mutation == "zero":
        record["lease"]["expires_at"] = NOW
    elif mutation == "float":
        record["lease"]["issued_at"] = float(NOW)
    elif mutation == "protocol":
        record["lease"]["protocol"] = "foreign.v1"
    elif mutation == "extra":
        record["lease"]["restart"] = True
    if mutation not in {"signature", "foreign_key"}:
        record["signature_hex"] = key.sign(canonical(record["lease"])).hex()
    raw = canonical(record)
    if mutation == "duplicate":
        raw = raw[:-1] + b',"signature_hex":"' + b"0" * 128 + b'"}'
    elif mutation == "malformed":
        raw = b"{"
    elif mutation == "oversized":
        raw += b" " * MAX_LEASE_BYTES
    lease_path.write_bytes(raw)
    assert renew_expired_client(path, config, client, NOW) is None


def test_unexpired_or_unregistered_client_cannot_renew(renewal):
    path, config, client, _, _, _, save = renewal
    save()
    assert renew_expired_client(path, config, client, NOW - 11) is None
    assert renew_expired_client(path, config, client.model_copy(update={"id": "unknown"}), NOW) is None
    with pytest.raises(ValueError, match="expired"):
        prepare_auth_lease(path, config, client, NOW - 11)


def test_signer_rejects_wrong_key_and_inactive_request(renewal):
    _, _, _, request, key, _, _ = renewal
    with pytest.raises(ValueError, match="Wrong approver"):
        sign_auth_lease(request, Ed25519PrivateKey.generate(), NOW)
    for now in (NOW - 1, NOW + 3600):
        with pytest.raises(ValueError, match="inactive"):
            sign_auth_lease(request, key, now)


def test_crafted_lease_issued_before_original_expiry_rejected(renewal):
    path, config, client, request, key, lease_path, save = renewal
    record = save()
    request = {**request, "issued_at": client.expires_at - 1,
               "expires_at": client.expires_at + 100}
    with pytest.raises(ValueError, match="configured expiry"):
        sign_auth_lease(request, key, NOW)
    record["lease"] = request
    record["signature_hex"] = key.sign(canonical(request)).hex()
    lease_path.write_bytes(canonical(record))
    assert renew_expired_client(path, config, client, NOW) is None


@pytest.mark.parametrize("mode", ["save", "existing", "changed"])
def test_offline_cli_output_requires_new_file_and_unchanged_request(renewal, monkeypatch, mode):
    from deployer import management_auth_lease as module
    path, config, client, request, key, _, _ = renewal
    request_path = path.with_name("request.json")
    request_path.write_bytes(canonical(request))
    request_path.chmod(0o600)
    key_path = path.with_name("disposable.pem")
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.BestAvailableEncryption(b"disposable")))
    key_path.chmod(0o600)
    output = path.parent / "auth-leases" / "operator.json"
    monkeypatch.setattr(sys, "argv", ["lease", "sign", str(request_path), str(key_path), "--output", str(output)])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(module.time, "time", lambda: NOW)
    prompted = []
    def approve(prompt):
        prompted.append(prompt)
        if mode == "changed":
            request_path.write_bytes(canonical({**request, "id": "b" * 64}))
        return "approve"
    monkeypatch.setattr("builtins.input", approve)
    monkeypatch.setattr(module.getpass, "getpass", lambda prompt: "disposable")
    if mode == "existing":
        output.write_bytes(b"preserve")
        with pytest.raises(SystemExit, match="already exists"):
            module.main()
        assert output.read_bytes() == b"preserve" and prompted == []
    elif mode == "changed":
        with pytest.raises(SystemExit, match="changed"):
            module.main()
        assert not output.exists()
    else:
        module.main()
        assert renew_expired_client(path, config, client, NOW).expires_at == NOW + 3600


@pytest.mark.parametrize("duration", [0, -1, 3601, True])
def test_prepare_refuses_invalid_duration(renewal, duration):
    path, config, client, _, _, _, _ = renewal
    with pytest.raises(ValueError):
        prepare_auth_lease(path, config, client, NOW, duration=duration)


def test_symlink_rejected(renewal):
    path, config, client, _, _, lease_path, save = renewal
    save()
    target = lease_path.with_name("original.json")
    lease_path.rename(target)
    try:
        lease_path.symlink_to(target)
    except OSError:
        pytest.skip("Creating symlinks requires host support/permission")
    assert renew_expired_client(path, config, client, NOW) is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX ownership/mode enforcement")
@pytest.mark.parametrize("target", ["file", "directory"])
def test_non_private_file_or_directory_rejected(renewal, target):
    path, config, client, _, _, lease_path, save = renewal
    save()
    (lease_path if target == "file" else lease_path.parent).chmod(0o644 if target == "file" else 0o755)
    assert renew_expired_client(path, config, client, NOW) is None
