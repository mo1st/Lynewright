"""Offline human signer for an exact private target launch."""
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

from deployer.management_generation_launch import POLICIES
from deployer.management_journal import canonical, expected_decision, validate_intent


def validate_request(raw):
    details = []
    if len(raw) > 131072:
        raise SystemExit('Request too large')
    record = json.loads(raw)
    intent = record.get('intent')
    if not isinstance(intent, dict) or intent.get('action') != 'generation_launch':
        raise SystemExit('Not a private target launch request')
    try:
        validate_intent(intent, frozenset(intent['services']), intent['installation_id'], intent['audience'])
    except (ValueError, TypeError, KeyError):
        raise SystemExit('Invalid target launch request or policy') from None
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if record.get('digest') != digest or record.get('status') != 'pending' or intent['expires_at'] <= time.time() or (intent['launch_policy'] not in POLICIES) or (record.get('launch_policy') != intent['launch_policy']) or (intent['launcher_sha256'] != hashlib.sha256(Path(__file__).with_name('management_generation_launch.py').read_bytes()).hexdigest()):
        raise SystemExit('Changed, expired, or untrusted target launch request')
    if intent['launch_policy']['network'] == 'none':
        details.append(('This starts the approved API and MCP containers with network=none and no ingress.',))
    else:
        details.append(("This starts the approved API and MCP containers on the stopped source generation's internal network, "
                        'reachable by its closed ingress. No traffic opens; cutover needs separate signatures.',))
    details.append(('It starts only against the exact materialized target stores. App startup may modify the target clone.',))
    details.append(('The source stays stopped and fenced. This does not authorize source resume, traffic cutover, compatibility, or rollback.',))
    display = ('installation_id', 'actor', 'source_generation', 'target_generation', 'expected_version', 'image_id', 'materialization_id', 'manifest_sha256', 'fence_id', 'fence_digest', 'launch_policy')
    details.append((json.dumps({**{key: intent[key] for key in display}, **({'storage_identity_protocol': intent['storage_identity_protocol']} if 'storage_identity_protocol' in intent else {})}, indent=2, sort_keys=True),))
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
    parser.add_argument("request", type=Path, help="prepared target launch response")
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
