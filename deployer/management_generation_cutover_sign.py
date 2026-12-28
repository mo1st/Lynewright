"""Offline human signer for one generation cutover or compatibility-gated rollback decision."""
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
from deployer import management_generation_cutover as cutover

_WARNINGS = {
    "generation_cutover": (
        "This authorizes moving live traffic and the exclusive writer from the stopped, fenced source to the target.",
        "Compatibility is limited to identical SQLite schema with no migration; application semantics are not proven.",
        "Traffic opens only after a second, separate ingress-key signature over the exact durable admission.",
        "After cutover, rollback refuses as soon as the target has accepted any write. No data is ever restored."),
    "generation_rollback": (
        "This closes target traffic, stops the target and its ingress, and returns the writer to the source.",
        "It refuses, before any effect, if either store changed since cutover. No data is restored or merged.",
        "If writes race the close it stops with traffic closed and the target running; nothing is discarded.",
        "Traffic stays closed until the separately signed retire, resume, ingress restart and activation."),
}


def validate_request(raw):
    if len(raw) > 131072:
        raise SystemExit("Request too large")
    try:
        record = json.loads(raw)
        intent = record["intent"]
        validate_intent(intent, frozenset(intent["services"]), intent["installation_id"], intent["audience"])
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        if (intent["action"] not in _WARNINGS or record.get("status") != "pending" or record.get("digest") != digest
                or intent["expires_at"] <= time.time()
                or intent["cutover_sha256"] != hashlib.sha256(Path(cutover.__file__).read_bytes()).hexdigest()):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise SystemExit("Invalid, changed, or expired cutover request") from None
    display = ("installation_id", "actor", "action", "source_generation", "target_generation", "target_members",
               "ingress_container_id", "writer_epoch", "policy",
               *(("parent_verification_id", "fence_id", "compatibility") if intent["action"] == "generation_cutover"
                 else ("parent_cutover_id", "cutover_evidence_sha256")))
    details = [(line,) for line in _WARNINGS[intent["action"]]]
    details += [(json.dumps({k: intent[k] for k in display}, indent=2, sort_keys=True),), ("Intent SHA-256:", digest)]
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
