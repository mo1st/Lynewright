"""Revalidate completed private validation; never authorizes a transition."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3

from cryptography.exceptions import InvalidSignature

from deployer import management_candidate_launcher as launcher
from deployer.management_config import owned_file
from deployer.management_journal import canonical, expected_decision, validate_intent
from deployer.management_service import FullStateCandidateManager


def verify_validation_evidence(identity, inspector, token: str, operation_id: str) -> dict:
    """Verify the exact completed evidence under the current identity and grants."""
    try:
        return _verify_validation_evidence(identity, inspector, token, operation_id)
    except (KeyError, TypeError, OSError, sqlite3.Error):
        raise ValueError('Validation evidence unavailable') from None


def _verify_validation_evidence(identity, inspector, token: str, operation_id: str) -> dict:
    if not isinstance(operation_id, str) or not re.fullmatch(r'[a-f0-9]{32}', operation_id):
        raise ValueError('Validation evidence unavailable')
    manager = FullStateCandidateManager(identity, inspector)
    config, client = identity.authenticate(token)
    journal = manager.journal(config)
    with journal._db() as db:
        db.execute('BEGIN')
        def signed_record(record_id, action, status):
            row = db.execute('SELECT * FROM operations WHERE id=? AND actor=?', (record_id, client.id)).fetchone()
            if row is None or row['status'] != status:
                raise ValueError('Validation evidence unavailable')
            intent = json.loads(row['intent'])
            validate_intent(intent, journal.allowed_services, journal.installation_id, journal.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, 'approve')
            nonce = db.execute('SELECT operation_id FROM operation_nonces WHERE nonce=?', (intent['nonce'],)).fetchone()
            if (intent['action'] != action or intent['id'] != record_id or intent['actor'] != client.id
                    or digest != row['digest'] or json.loads(row['decision']) != decision
                    or nonce is None or nonce['operation_id'] != record_id):
                raise ValueError('Validation evidence changed')
            try:
                journal.approver.verify(row['signature'], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError('Validation evidence signature invalid') from None
            return intent, digest, row['evidence']

        intent, digest, evidence_raw = signed_record(operation_id, 'full_state_candidate', 'private_validated')
        snapshot, snapshot_digest, _ = signed_record(intent['snapshot_id'], 'generation_snapshot', 'captured')
        fence, fence_digest, _ = signed_record(intent['fence_id'], 'generation_fence', 'fenced')
        claims = db.execute('SELECT service FROM service_claims WHERE operation_id=?', (intent['fence_id'],)).fetchall()
        run = db.execute('SELECT operation_id FROM full_state_runs WHERE run_id=?', (intent['run_id'],)).fetchone()
        if (snapshot_digest != intent['snapshot_digest'] or fence_digest != intent['fence_digest']
                or snapshot['fence_id'] != intent['fence_id'] or snapshot['fence_digest'] != fence_digest
                or snapshot['snapshot_contract_sha256'] != intent['snapshot_contract_sha256']
                or snapshot['services'] != intent['services'] or fence['services'] != intent['services']
                or sorted(item['service'] for item in claims) != intent['services']
                or run is None or run['operation_id'] != operation_id):
            raise ValueError('Validation parent evidence changed')
        evidence = json.loads(evidence_raw)
    staged = owned_file(identity.path.parent / 'release-staging' / (intent['bundle_id'] + '.json'), private=True, limit=2 * 1024 * 1024)
    if hashlib.sha256(staged).hexdigest() != intent['bundle_id']:
        raise ValueError('Validation release evidence changed')
    manager.check(token, operation_id, intent, status='private_validated', require_existing=True)
    local = launcher.read_full_candidate(identity.path, intent['run_id'])
    expected = manager._expected(intent, operation_id)
    if (local['status'] != 'private_validated' or local['run_id'] != intent['run_id']
            or any(local['binding'].get(key) != value for key, value in expected.items())
            or local['evidence'] != evidence or evidence.get('status') != 'private_validated'
            or evidence.get('cutover_authorized') is not False
            or not isinstance(local['container_id'], str) or not re.fullmatch(r'[a-f0-9]{64}', local['container_id'])
            or evidence.get('container_id') != local['container_id']
            or any(evidence.get(key) != value for key, value in expected.items())):
        raise ValueError('Validation run evidence changed')
    launcher._full_result(canonical(evidence['probe']), version=intent['expected_version'],
                          payload_sha=intent['payload_sha256'], manifest_sha=intent['snapshot_manifest_sha256'],
                          probe_sha=intent['probe_sha256'])
    current, actor = manager.check(token, operation_id, intent, status='private_validated', require_existing=True)
    if current != config or actor.id != client.id:
        raise ValueError('Validation authorization changed')
    return {'validation_id': operation_id, 'validation_digest': digest,
            'snapshot_id': intent['snapshot_id'], 'snapshot_digest': snapshot_digest,
            'fence_id': intent['fence_id'], 'fence_digest': fence_digest,
            'bundle_id': intent['bundle_id'], 'image_id': intent['image_id'],
            'cutover_authorized': False}
