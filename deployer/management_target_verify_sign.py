"""Offline human signer for target-only authenticated MCP verification."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
from pathlib import Path
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deployer.management_journal import canonical, expected_decision, validate_intent
from deployer import management_target_verify as verification


def validate_request(raw):
    if len(raw) > 131072:
        raise SystemExit("Request too large")
    try:
        record = json.loads(raw)
        intent = record["intent"]
        validate_intent(intent, frozenset(intent["services"]), intent["installation_id"], intent["audience"])
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        if (intent["action"] != "generation_target_verify" or record.get("status") != "pending"
                or record.get("digest") != digest or intent["expires_at"] <= time.time()
                or intent["credential"]["expires_at"] <= time.time() or record.get("policy") != verification.POLICY
                or intent["verifier_sha256"] != hashlib.sha256(Path(verification.__file__).read_bytes()).hexdigest()
                or intent["probe_sha256"] != hashlib.sha256(verification._PROBE.encode()).hexdigest()):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise SystemExit("Invalid, changed, or expired target verification request") from None
    display = ("installation_id", "actor", "parent_launch_id", "parent_launch_digest", "source_generation",
        "target_generation", "target_members", "image_id", "manifest_sha256", "fence_id", "fence_digest",
        "credential", "storage_identity_protocol", "policy")
    details = [("This verifies an already running private target using the exact retained snapshot credential.",),
        ("The credential must remain live with scope system:read. No credential is issued or refreshed.",),
        ("The source stays stopped and fenced. Semantic compatibility, cutover and rollback remain unverified.",),
        (json.dumps({k: intent[k] for k in display}, indent=2, sort_keys=True),), ("Intent SHA-256:", digest)]
    return intent, digest, details


def sign_request(raw, key, choice):
    if choice not in {"approve", "refuse", "cancel"}:
        raise SystemExit("No decision signed")
    intent, digest, _ = validate_request(raw)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("An encrypted Ed25519 key is required")
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    if public != intent["approver_public_key"]:
        raise SystemExit("Approver key does not match this installation")
    return {"operation_id": intent["id"], "choice": choice,
        "signature_hex": key.sign(canonical(expected_decision(intent, digest, choice))).hex()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("private_key", type=Path, help="encrypted Ed25519 PEM kept on the human-controlled machine")
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("A human-operated terminal is required")
    raw = args.request.read_bytes()
    for detail in validate_request(raw)[2]:
        print(*detail)
    choice = input("Type approve, refuse, or cancel to sign this exact request: ").strip()
    if choice not in {"approve", "refuse", "cancel"}:
        raise SystemExit("No decision signed")
    key = serialization.load_pem_private_key(args.private_key.read_bytes(), getpass.getpass("Key passphrase: ").encode())
    print(json.dumps(sign_request(raw, key, choice), sort_keys=True))


if __name__ == "__main__":
    main()
