"""Short, independently signed renewal of an unchanged management client grant."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import time
from typing import Annotated, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import Field, model_validator

from deployer.management_config import Digest, Identity, ManagementClient, ManagementConfig, StrictModel, load_config, owned_file
from deployer.management_journal import canonical


PROTOCOL = "lynewright.management-auth-lease.v1"
MAX_LEASE_BYTES = 4096


class AuthLease(StrictModel):
    protocol: Literal["lynewright.management-auth-lease.v1"]
    id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    installation_id: Identity
    audience: str
    client_id: Identity
    token_sha256: Digest
    services: Annotated[list[Identity], Field(min_length=1, max_length=32)]
    grants: Annotated[list[Identity], Field(max_length=32)]
    grant_sha256: Digest
    management_config_sha256: Digest
    approver_public_key: Digest
    configured_expires_at: Annotated[int, Field(gt=0)]
    issued_at: Annotated[int, Field(gt=0)]
    expires_at: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def validate_duration(self):
        if not 0 < self.expires_at - self.issued_at <= 3600:
            raise ValueError("Authentication leases must last at most one hour")
        if self.issued_at < self.configured_expires_at:
            raise ValueError("Authentication leases must be issued after the configured expiry")
        return self


class SignedAuthLease(StrictModel):
    lease: AuthLease
    signature_hex: Annotated[str, Field(pattern=r"^[a-f0-9]{128}$")]


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate authentication lease or configuration key")
        value[key] = item
    return value


def _binding(config_path: Path, config: ManagementConfig, client: ManagementClient) -> dict:
    raw = owned_file(config_path, private=True, limit=65536)
    if (ManagementConfig.model_validate(json.loads(raw, object_pairs_hook=_unique)) != config
            or not client.enabled or client not in config.clients or not config.approver_public_key):
        raise ValueError("An enabled, unchanged registered client and approver are required")
    return {"installation_id": config.installation_id, "audience": config.audience,
            "client_id": client.id, "token_sha256": client.token_sha256,
            "services": client.services,
            "grants": sorted(name for name, value in client.model_dump().items()
                             if name != "enabled" and value is True),
            "grant_sha256": hashlib.sha256(canonical(client.model_dump())).hexdigest(),
            "management_config_sha256": hashlib.sha256(raw).hexdigest(),
            "configured_expires_at": client.expires_at,
            "approver_public_key": config.approver_public_key}


def prepare_auth_lease(config_path: Path, config: ManagementConfig, client: ManagementClient,
                       now: int, *, duration: int = 3600) -> dict:
    """Prepare a request for offline human review; never writes or signs it."""
    if type(duration) is not int or not 0 < duration <= 3600:
        raise ValueError("Authentication leases must last at most one hour")
    if client.expires_at > now:
        raise ValueError("Only an expired management client can be renewed")
    lease = AuthLease.model_validate({"protocol": PROTOCOL, "id": secrets.token_hex(32),
        **_binding(config_path, config, client), "issued_at": now, "expires_at": now + duration})
    return lease.model_dump()


def sign_auth_lease(request: dict, key: Ed25519PrivateKey, now: float) -> dict:
    """Offline signing primitive; the CLI requires explicit human approval."""
    lease = AuthLease.model_validate(request)
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    if public != lease.approver_public_key or not lease.issued_at <= now < lease.expires_at:
        raise ValueError("Wrong approver or inactive authentication lease")
    payload = lease.model_dump()
    return {"lease": payload, "signature_hex": key.sign(canonical(payload)).hex()}


def renew_expired_client(config_path: Path, config: ManagementConfig, client: ManagementClient,
                         now: float) -> ManagementClient | None:
    """Fail closed; callers must already match the presented token to this original client.

    Only the returned copy's expiry changes. Existing operation expiry, decisions,
    grant digests, and the immutable configuration remain untouched.
    """
    if client.expires_at > now or not client.enabled:
        return None
    try:
        binding = _binding(config_path, config, client)
        raw = owned_file(config_path.parent / "auth-leases" / (client.id + ".json"),
                         private=True, limit=MAX_LEASE_BYTES)
        signed = SignedAuthLease.model_validate(json.loads(raw, object_pairs_hook=_unique))
        lease = signed.lease
        if (not lease.issued_at <= now < lease.expires_at
                or any(lease.model_dump()[key] != value for key, value in binding.items())):
            return None
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(config.approver_public_key)).verify(
            bytes.fromhex(signed.signature_hex), canonical(lease.model_dump()))
        return client.model_copy(update={"expires_at": lease.expires_at})
    except (ValueError, OSError, InvalidSignature):
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("config", type=Path)
    prepare.add_argument("client_id")
    prepare.add_argument("--duration", type=int, default=3600)
    sign = commands.add_parser("sign")
    sign.add_argument("request", type=Path)
    sign.add_argument("private_key", type=Path)
    sign.add_argument("--output", type=Path, help="create a new signed lease file exclusively")
    args = parser.parse_args()
    if args.command == "prepare":
        config = load_config(args.config)
        client = next((client for client in config.clients if client.id == args.client_id), None)
        if client is None:
            raise SystemExit("Unknown management client")
        print(json.dumps(prepare_auth_lease(args.config, config, client, int(time.time()),
                                           duration=args.duration), sort_keys=True))
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("A human-operated terminal is required")
    if args.output is not None and (args.output.exists() or args.output.is_symlink()):
        raise SystemExit("Output already exists")
    raw = owned_file(args.request, private=True, limit=MAX_LEASE_BYTES)
    lease = AuthLease.model_validate(json.loads(raw, object_pairs_hook=_unique))
    print("This renews the existing management token and its exact original grants for at most one hour.")
    print(json.dumps(lease.model_dump(), indent=2, sort_keys=True))
    if input("Type approve to sign this exact authentication lease: ").strip() != "approve":
        raise SystemExit("No authentication lease signed")
    key = serialization.load_pem_private_key(
        owned_file(args.private_key, private=True, limit=16384), getpass.getpass("Key passphrase: ").encode())
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("An encrypted Ed25519 key is required")
    signed = sign_auth_lease(lease.model_dump(), key, time.time())
    if owned_file(args.request, private=True, limit=MAX_LEASE_BYTES) != raw:
        raise SystemExit("Authentication lease request changed during review")
    result = json.dumps(signed, sort_keys=True)
    if args.output is None:
        print(result)
    else:
        # Exclusive creation prevents replacing an existing authorization or following a symlink.
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(result + "\n")


if __name__ == "__main__":
    main()
