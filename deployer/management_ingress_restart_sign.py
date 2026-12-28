"""Offline human signer for one exact managed closed-ingress restart."""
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

from deployer.management_ingress_restart import POLICY
from deployer.management_journal import canonical, expected_decision, validate_intent


def validate_request(raw):
    details = []
    if len(raw) > 131072:
        raise SystemExit('Request too large')
    try:
        record = json.loads(raw)
        intent = record['intent']
        validate_intent(intent, frozenset(intent['services']), intent['installation_id'], intent['audience'])
    except (ValueError, TypeError, KeyError):
        raise SystemExit('Invalid ingress restart request') from None
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if intent.get('action') != 'generation_ingress_restart' or record.get('digest') != digest or record.get('status') != 'pending' or (intent['expires_at'] <= time.time()) or (intent.get('policy') != POLICY) or (intent.get('ingress_restart_sha256') != hashlib.sha256(Path(__file__).with_name('management_ingress_restart.py').read_bytes()).hexdigest()):
        raise SystemExit('Changed, expired, or unsupported restart request')
    details.append(('This signs one start of the exact stopped ingress container. It cannot open traffic or change its configuration.',))
    summary = {key: intent[key] for key in ('installation_id', 'audience', 'actor', 'generation_id', 'container_id', 'image_registration_sha256', 'ingress_binding_sha256', 'source_resume_id', 'refresh_id', 'expires_at', 'policy')}
    if 'storage_identity_protocol' in intent:
        summary['storage_identity_protocol'] = intent['storage_identity_protocol']
    details.append((json.dumps(summary, indent=2, sort_keys=True),))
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
    parser.add_argument("request", type=Path, help="prepared management operation transferred to the human signer")
    parser.add_argument("private_key", type=Path, help="encrypted Ed25519 PEM kept outside the management host")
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
