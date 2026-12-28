"""Offline human signer for an exact target-state materialization request."""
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

from deployer.management_generation_materialize import LAYOUT, POLICY
from deployer.management_journal import canonical, expected_decision, validate_intent


def validate_request(raw):
    details = []
    if len(raw) > 131072:
        raise SystemExit('Request too large')
    record = json.loads(raw)
    intent = record.get('intent')
    if not isinstance(intent, dict) or intent.get('action') != 'generation_materialize':
        raise SystemExit('Not a target-state materialization request')
    try:
        validate_intent(intent, frozenset(intent['services']), intent['installation_id'], intent['audience'])
    except (ValueError, TypeError, KeyError):
        raise SystemExit('Invalid materialization request or policy') from None
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if record.get('digest') != digest or record.get('status') != 'pending' or intent['expires_at'] <= time.time() or (intent['materialization_policy'] != POLICY) or (intent['layout'] != LAYOUT):
        raise SystemExit('Invalid, changed or expired materialization request')
    if record.get('materialization_policy') != POLICY or record.get('layout') != LAYOUT or intent['materializer_sha256'] != hashlib.sha256(Path(__file__).with_name('management_generation_materialize.py').read_bytes()).hexdigest():
        raise SystemExit('Trusted materializer policy differs')
    details.append(('Target-state materialization. This copies data only into new private stores.',))
    details.append(('It does not launch code, switch traffic, or authorize rollback.',))
    if 'storage_identity_protocol' in intent:
        details.append(('Storage identity protocol', intent['storage_identity_protocol']))
    if 'target_bundle_id' in intent:
        details.append(('Signed cross-protocol target bundle', intent['target_bundle_id']))
    details.append((json.dumps({key: intent[key] for key in ('installation_id', 'actor', 'source_generation', 'target_generation', 'release_digest', 'expected_version', 'image_id', 'fence_id', 'fence_digest', 'snapshot_id', 'snapshot_digest', 'snapshot_manifest_sha256', 'snapshot_total_bytes', 'snapshot_file_count', 'materialization_policy', 'layout')}, indent=2, sort_keys=True),))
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
    parser.add_argument("request", type=Path, help="prepared materialization response transferred from management")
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
