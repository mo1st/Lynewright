"""Offline human signer for target retirement or private source resume."""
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

from deployer.management_generation_recovery import POLICIES
from deployer.management_journal import canonical, expected_decision, validate_intent


def validate_request(raw):
    details = []
    if len(raw) > 131072:
        raise SystemExit('Request too large')
    record = json.loads(raw)
    intent = record.get('intent')
    action = intent.get('action') if isinstance(intent, dict) else None
    if action not in POLICIES:
        raise SystemExit('Not an approved generation recovery request')
    try:
        validate_intent(intent, frozenset(intent['services']), intent['installation_id'], intent['audience'])
    except (ValueError, TypeError, KeyError):
        raise SystemExit('Invalid recovery request or policy') from None
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if record.get('digest') != digest or record.get('status') != 'pending' or intent['expires_at'] <= time.time() or (record.get('policy') != POLICIES[action]) or (intent['recovery_sha256'] != hashlib.sha256(Path(__file__).with_name('management_generation_recovery.py').read_bytes()).hexdigest()):
        raise SystemExit('Changed, expired, or untrusted recovery request')
    details.append(('This signs a one-time recovery action. It does not grant general host access.',))
    if action == 'generation_target_retire':
        details.append(('Only the listed owned target containers may be stopped. Stores and images remain retained; source stays fenced.',))
        display = ('installation_id', 'actor', 'source_generation', 'target_generation', 'parent_launch_id', 'target_members', 'fence_id', 'policy')
    else:
        details.append(('Only the original API and MCP containers may start. Ingress stays stopped; public traffic is not restored.',))
        display = ('installation_id', 'actor', 'source_generation', 'target_generation', 'parent_launch_id', 'target_retire_id', 'source_members', 'target_members', 'fence_id', 'policy')
    if 'storage_identity_protocol' in intent:
        display += ('storage_identity_protocol',)
    details.append((json.dumps({key: intent[key] for key in display}, indent=2, sort_keys=True),))
    details.append(('Intent SHA-256:', digest))
    return (intent, digest, details)


def sign_request(raw, key, choice):
    if choice not in {"approve", "refuse", "cancel"}:
        raise SystemExit("No decision signed")
    intent, digest, _ = validate_request(raw)
    record = json.loads(raw)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("An encrypted Ed25519 key is required")
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    if public != intent["approver_public_key"]:
        raise SystemExit("Approver key does not match this installation")
    decision = expected_decision(intent, digest, choice)
    return {"operation_id": intent["id"], "choice": choice,
            "signature_hex": key.sign(canonical(decision)).hex()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path, help="prepared recovery operation transferred from management")
    parser.add_argument("private_key", type=Path, help="encrypted Ed25519 PEM kept on the human-controlled machine")
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("A human-operated terminal is required")
    raw = args.request.read_bytes()
    _, _, details = validate_request(raw)
    for detail in details:
        print(*detail)
    choice = input("Type approve, refuse, or cancel to sign this exact request: ").strip()
    if choice not in {"approve", "refuse", "cancel"}:
        raise SystemExit("No decision signed")
    key = serialization.load_pem_private_key(args.private_key.read_bytes(),
        getpass.getpass("Key passphrase: ").encode())
    print(json.dumps(sign_request(raw, key, choice), sort_keys=True))


if __name__ == "__main__":
    main()
