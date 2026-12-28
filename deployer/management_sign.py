"""Offline human decision signer. Run only on a trusted human-controlled machine."""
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
from deployer.management_config import ManagedService, ManagedGeneration, SnapshotStore
from deployer import management_candidate_launcher
from deployer import management_generation
from deployer import management_generation_snapshot


def validate_request(raw):
    details = []
    if len(raw) > 131072:
        raise SystemExit('Request too large')
    record = json.loads(raw)
    intent = record['intent']
    try:
        validate_intent(intent, frozenset(intent['services']), intent['installation_id'], intent['audience'])
    except (ValueError, TypeError, KeyError):
        raise SystemExit('Invalid management request or policy') from None
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if record['digest'] != digest or intent['expires_at'] <= time.time():
        raise SystemExit('Invalid or expired management request')
    is_fence = intent['action'] in {'generation_fence', 'generation_snapshot'}
    is_full_state = intent['action'] == 'full_state_candidate'
    is_storage = intent['action'] in {'storage_identity_adopt', 'storage_migration_fence', 'storage_migration_fence_release', 'storage_migration_stage'}
    if intent['action'] in {'storage_migration_fence', 'storage_migration_fence_release', 'storage_migration_stage'}:
        if record.get('status') != 'pending' or not time.time() < intent['expires_at'] <= time.time() + 300:
            raise SystemExit('Migration fence request unavailable or expired')
        if intent['action'] == 'storage_migration_stage':
            details.append(('Capture an exclusive private v2 copy of the fenced source. No services will start and no traffic will switch.',))
        elif intent['action'] == 'storage_migration_fence_release':
            details.append(('Release the exact migration fence claim on this already-stopped source. No services will start and no traffic will switch.',))
        else:
            details.append(('Claim the named services for an already-stopped remapped source. This does not stop containers, migrate data or switch traffic.',))
    elif is_storage:
        from deployer.management_storage_adoption import validate_adoption
        validate_adoption(intent)
        if not time.time() < intent['expires_at'] <= time.time() + 300:
            raise SystemExit('Storage attestation request expired or exceeds five minutes')
        details.append(('Storage anchor attestation ONLY: append an inactive record. No live records, credentials, services or traffic will change. This does not approve a migration or prove content integrity.',))
        details.append(('Exact observations:', json.dumps(intent['preview'], sort_keys=True)))
    elif is_fence:
        if intent['action'] == 'generation_snapshot':
            snapshot = intent['snapshot_contract']
            contract = snapshot['generation_contract']
            stores = [SnapshotStore.model_validate(value) for value in snapshot['stores']]
            if record.get('snapshot_contract') != snapshot or set(snapshot) != {'generation_contract', 'stores', 'volume_identity', 'policy', 'adapter_sha256', 'database_location_sha256', 'database_file_identity_sha256'} or snapshot['policy'] != management_generation_snapshot.POLICY or (snapshot['adapter_sha256'] != management_generation_snapshot._ADAPTER_SHA256) or (len({(s.volume, s.name) for s in stores}) != len(stores)) or (sum((s.kind == 'sqlite' for s in stores)) != 1) or any((not isinstance(snapshot[k], str) or len(snapshot[k]) != 64 or any((c not in '0123456789abcdef' for c in snapshot[k])) for k in ('database_location_sha256', 'database_file_identity_sha256'))) or (set(snapshot['volume_identity']) != {s.volume for s in stores}) or any((not isinstance(v, str) or len(v) != 64 or any((c not in '0123456789abcdef' for c in v)) for v in snapshot['volume_identity'].values())):
                raise SystemExit('Invalid generation snapshot contract')
            details.append(('Generation snapshot contract:', json.dumps(snapshot, sort_keys=True)))
        else:
            contract = record['generation_contract']
        generation = ManagedGeneration.model_validate(contract['generation'])
        services = [ManagedService.model_validate(value) for value in contract['services']]
        if set(contract) != {'installation', 'audience', 'generation', 'approver', 'services', 'policy', 'adapter_sha256'} or contract['installation'] != intent['installation_id'] or contract['audience'] != intent['audience'] or (contract['policy'] != management_generation.POLICY) or (contract['adapter_sha256'] != management_generation._ADAPTER_SHA256) or (hashlib.sha256(canonical(contract)).hexdigest() != intent['generation_sha256']) or (generation.id != intent['generation_id']) or (sorted((m.service_id for m in generation.members)) != intent['services']) or (sorted((s.id for s in services)) != intent['services']):
            raise SystemExit('Invalid generation fence contract')
        if intent['action'] == 'generation_snapshot' and {s.volume for s in stores} != set(generation.volumes):
            raise SystemExit('Invalid snapshot volume inventory')
        details.append(('Generation fence contract:', json.dumps(contract, sort_keys=True)))
    elif is_full_state:
        services = [ManagedService.model_validate(value) for value in record['service_configuration']]
        service_ids = sorted((service.id for service in services))
        policy = {**management_candidate_launcher.FULL_POLICY, 'artifact_digest': intent['release_digest'], 'target_version': intent['expected_version'], 'image_id': intent['image_id'], 'bundle_id': intent['bundle_id']}
        from deployer import management_full_payload
        if service_ids != intent['services'] or hashlib.sha256(canonical([service.model_dump() for service in services])).hexdigest() != intent['service_config_sha256'] or record.get('full_state_policy') != policy or (intent['full_state_policy'] != policy) or (hashlib.sha256(canonical(policy)).hexdigest() != intent['policy_sha256']) or (intent['launcher_sha256'] != management_candidate_launcher._LOADED_LAUNCHER_SHA256) or (intent['payload_builder_sha256'] != management_full_payload._LOADED_PAYLOAD_BUILDER_SHA256) or (intent['probe_sha256'] != management_candidate_launcher._trusted_full_probe_sha()) or (intent['run_id'] != management_candidate_launcher.full_candidate_run_id(intent['installation_id'], intent['snapshot_id'], intent['bundle_id'])) or (intent['payload_bytes'] > policy['max_payload_json_bytes']):
            raise SystemExit('Invalid full-state candidate profile')
        details.append(('Full-state validation profile and effects:', json.dumps(policy, sort_keys=True)))
        details.append(('Registered services:', json.dumps([service.model_dump() for service in services], sort_keys=True)))
    else:
        service = ManagedService.model_validate(record['service_configuration'])
    if not is_fence and (not is_full_state) and (not is_storage) and (intent['action'] not in {'restart', 'resolve_no_effect', 'candidate_run'} or len(intent['services']) != 1 or 'service_config_sha256' not in intent or (intent['services'] != [service.id]) or (intent['service_config_sha256'] != hashlib.sha256(canonical(service.model_dump())).hexdigest())):
        raise SystemExit('Invalid or expired management request')
    if intent['action'] == 'candidate_run':
        if record.get('candidate_policy') != management_candidate_launcher.POLICY or intent['launcher_sha256'] != management_candidate_launcher._LOADED_LAUNCHER_SHA256:
            raise SystemExit('Candidate policy or launcher differs from trusted signer copy')
        details.append(('Candidate run policy:', json.dumps(record['candidate_policy'], sort_keys=True)))
    details.append((json.dumps(intent, indent=2, sort_keys=True),))
    if not is_fence and (not is_full_state) and (not is_storage):
        details.append(('Registered service:', json.dumps(service.model_dump(), sort_keys=True)))
    details.append(('Intent SHA-256:', digest))
    return (intent, digest, details)


def sign_request(raw, key, choice):
    if choice not in {"approve", "refuse", "cancel"}:
        raise SystemExit("No decision signed")
    if len(raw) > 131072:
        raise SystemExit("Request too large")
    record = json.loads(raw)
    intent = record["intent"]
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit("An encrypted Ed25519 key is required")
    if intent["action"] in {"generation_fence", "generation_snapshot"} and key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex() != (record["generation_contract"] if intent["action"] == "generation_fence" else intent["snapshot_contract"]["generation_contract"])["approver"]:
        raise SystemExit("Generation approver does not match signing key")
    if intent["action"] in {"storage_identity_adopt", "storage_migration_fence", "storage_migration_fence_release", "storage_migration_stage"}:
        if (key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex() != intent['approver_public_key']
                or not time.time() < intent['expires_at'] <= time.time() + 300):
            raise SystemExit('Storage operation approver or expiry changed')
    intent, digest, _ = validate_request(raw)
    decision = expected_decision(intent, digest, choice)
    return {"operation_id": intent["id"], "choice": choice,
            "signature_hex": key.sign(canonical(decision)).hex()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path, help="JSON operation record transferred to this machine")
    parser.add_argument("private_key", type=Path, help="encrypted Ed25519 PEM on this machine")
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
    key = serialization.load_pem_private_key(args.private_key.read_bytes(), getpass.getpass("Key passphrase: ").encode())
    print(json.dumps(sign_request(raw, key, choice), sort_keys=True))


if __name__ == "__main__":
    main()
