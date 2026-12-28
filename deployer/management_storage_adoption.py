"""Independently signed, inactive volume-anchor attestations; no live migration."""
import hashlib
from pathlib import Path
import re
import secrets
import time

from deployer.management_config import ManagedGeneration, owned_file
from deployer.management_journal import canonical, expected_decision
from deployer.management_storage_identity import StorageIdentityInspector, _SOURCE as INSPECTOR_SOURCE, _OBJECT_SOURCE

POLICY = {'protocol': 'lynewright.storage-anchor-attestation.v1',
          'scope': 'two-registered-managed-ext4-volume-anchors', 'effect': 'append-only-inactive-attestation',
          'previous_records': 'preserved-byte-for-byte', 'identity_protocol': 'lynewright.ext4-storage-object.v2',
          'activation_authorized': False, 'credentials_authorized': False, 'services_authorized': False,
          'content_integrity_claim': False}
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
EXTRA_FIELDS = {'generation_id', 'generation_contract', 'generation_sha256', 'preview', 'preview_sha256',
                'policy', 'policy_sha256', 'adopter_sha256', 'approver_public_key'}
_HEX = re.compile('[a-f0-9]{64}')


def sha(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def validate_adoption(intent):
    """Check the signer's exact policy, scope and publicly reviewable observations."""
    preview = intent['preview']
    fields = {'protocol', 'installation_id', 'generation_id', 'actor', 'audience', 'management_config_sha256',
              'grant_sha256', 'retained_binding_sha256', 'retained_resources_sha256', 'inspector_sha256',
              'object_identity_sha256', 'volumes'}
    generation = ManagedGeneration.model_validate(intent['generation_contract'])
    if (intent['policy'] != POLICY or intent['policy_sha256'] != sha(POLICY)
            or intent['adopter_sha256'] != _SOURCE or intent['preview_sha256'] != sha(preview)
            or intent['generation_sha256'] != sha(intent['generation_contract'])
            or generation.profile != 'managed-private-v1' or generation.id != intent['generation_id']
            or len(generation.members) != 3 or {m.role for m in generation.members} != {'api', 'mcp', 'ingress'}
            or getattr(generation, 'storage_identity_protocol', None) not in (None, 'device-inode.v1')
            or generation.release_identity.installation_id != intent['installation_id']
            or generation.release_identity.kind != 'baseline'
            or any(m.image_id != generation.release_identity.image_id for m in generation.members if m.role in {'api', 'mcp'})
            or sorted(m.service_id for m in generation.members) != intent['services']
            or set(preview) != fields or preview['protocol'] != 'lynewright.storage-identity-preview.v1'
            or any(preview[k] != intent[k] for k in ('installation_id', 'generation_id', 'actor', 'audience'))
            or preview['inspector_sha256'] != INSPECTOR_SOURCE or preview['object_identity_sha256'] != _OBJECT_SOURCE
            or not isinstance(intent['approver_public_key'], str) or not _HEX.fullmatch(intent['approver_public_key'])
            or intent['release_digest'] != 'sha256:' + '0' * 64 or intent['rollback_digest'] != 'sha256:' + '0' * 64
            or intent['expected_version'] != 'inactive-storage-attestation'
            or any(not isinstance(preview[k], str) or not _HEX.fullmatch(preview[k]) for k in
                   ('management_config_sha256', 'grant_sha256', 'retained_binding_sha256', 'retained_resources_sha256'))
            or not isinstance(preview['volumes'], list) or len(preview['volumes']) != 2):
        raise ValueError('Invalid inactive storage attestation')
    roles, volumes = set(), set()
    for item in preview['volumes']:
        if (set(item) != {'role', 'volume', 'retained_v1', 'observed_v1', 'legacy_matches', 'proposed_v2', 'object'}
                or item['role'] not in {'data', 'packages'} or item['role'] in roles
                or item['volume'] not in generation.volumes or item['volume'] in volumes
                or not item['volume'].endswith('-' + item['role'])
                or any(not isinstance(item[k], str) or not _HEX.fullmatch(item[k]) for k in ('retained_v1', 'observed_v1', 'proposed_v2'))
                or type(item['legacy_matches']) is not bool or item['legacy_matches'] != (item['retained_v1'] == item['observed_v1'])):
            raise ValueError('Invalid storage volume observation')
        obj = item['object']
        if (set(obj) != {'protocol', 'filesystem', 'filesystem_id', 'inode', 'kind'}
                or obj['protocol'] != POLICY['identity_protocol'] or obj['filesystem'] != 'ext4'
                or obj['kind'] != 'directory' or type(obj['inode']) is not int or obj['inode'] <= 0
                or not isinstance(obj['filesystem_id'], str) or not re.fullmatch('[a-f0-9]{16}', obj['filesystem_id'])
                or int(obj['filesystem_id'], 16) == 0):
            raise ValueError('Invalid persistent storage object')
        roles.add(item['role'])
        volumes.add(item['volume'])
    if volumes != set(generation.volumes):
        raise ValueError('Incomplete storage volume scope')


class StorageAdoptionManager:
    def __init__(self, identity, journal_factory):
        self.identity, self.journal_factory = identity, journal_factory
        self.inspector = StorageIdentityInspector(identity)

    def authorize(self, token):
        config, client = self.identity.authenticate(token)
        if (not client.storage_identity_adopt or config.approver_public_key is None or config.generation is None
                or config.generation.profile != 'managed-private-v1'
                or not {m.service_id for m in config.generation.members} <= set(client.services)
                or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE):
            raise ValueError('Storage attestation unavailable')
        return config, client

    def prepare(self, token):
        config, client = self.authorize(token)
        journal = self.journal_factory(config)
        if journal.has_storage_attestation(config.generation.id):
            raise ValueError('Storage generation already attested')
        observed = self.inspector.inspect(token)
        intent = {'id': secrets.token_hex(16), 'actor': client.id, 'action': 'storage_identity_adopt',
                  'services': sorted(m.service_id for m in config.generation.members),
                  'release_digest': 'sha256:' + '0' * 64, 'rollback_digest': 'sha256:' + '0' * 64,
                  'expected_version': 'inactive-storage-attestation', 'installation_id': config.installation_id,
                  'audience': config.audience, 'nonce': secrets.token_hex(32), 'expires_at': min(int(time.time()) + 300, client.expires_at),
                  'generation_id': config.generation.id, 'generation_contract': config.generation.model_dump(),
                  'generation_sha256': sha(config.generation.model_dump()), 'preview': observed['preview'],
                  'preview_sha256': observed['preview_sha256'], 'policy': POLICY, 'policy_sha256': sha(POLICY),
                  'adopter_sha256': _SOURCE, 'approver_public_key': config.approver_public_key}
        validate_adoption(intent)
        self.check(token, intent)
        return journal.create(client.id, intent) | {'activation_authorized': False}

    def check(self, token, intent):
        config, client = self.authorize(token)
        validate_adoption(intent)
        if (intent['actor'] != client.id or intent['installation_id'] != config.installation_id
                or intent['audience'] != config.audience or intent['approver_public_key'] != config.approver_public_key
                or intent['generation_contract'] != config.generation.model_dump()
                or intent['preview']['grant_sha256'] != sha(client.model_dump())
                or intent['preview']['management_config_sha256'] != hashlib.sha256(owned_file(self.identity.path, private=True, limit=65536)).hexdigest()
                or not time.time() < intent['expires_at'] <= time.time() + 300):
            raise ValueError('Storage attestation authorization changed')
        if self.inspector.inspect(token)['preview'] != intent['preview']:
            raise ValueError('Storage attestation observations changed')
        return config, client

    def get(self, token, operation):
        config, client = self.authorize(token)
        journal = self.journal_factory(config)
        record = journal.get(client.id, operation)
        intent = record['intent']
        if (intent.get('action') != 'storage_identity_adopt' or intent.get('generation_id') != config.generation.id
                or intent.get('services') != sorted(m.service_id for m in config.generation.members)):
            raise ValueError('Storage attestation unavailable')
        if record['status'] == 'adopted_not_active':
            journal.verify_storage_attestation(client.id, operation)
        return record | {'activation_authorized': False, 'live_records_modified': False}

    def decide(self, token, operation, choice, signature_hex):
        record = self.get(token, operation)
        config, client = self.check(token, record['intent'])
        if choice not in {'approve', 'refuse', 'cancel'} or not isinstance(signature_hex, str) or not re.fullmatch('[a-f0-9]{128}', signature_hex):
            raise ValueError('Invalid storage attestation decision')
        return self.journal_factory(config).decide(client.id, operation,
            expected_decision(record['intent'], record['digest'], choice), bytes.fromhex(signature_hex))

    def apply(self, token, operation):
        config, client = self.authorize(token)
        journal = self.journal_factory(config)
        record = self.get(token, operation)
        if record['status'] == 'adopted_not_active':
            return record
        intent = record['intent']
        from deployer import managed_generation_supervisor as supervisor
        from deployer.management_readiness_refresh import ReadinessRefreshManager
        _, root = supervisor._identity(config.installation_id, config.generation.id)
        with ReadinessRefreshManager.generation_lock(root, config.installation_id, config.generation.id):
            if journal.get(client.id, operation)['status'] == 'adopted_not_active':
                return self.get(token, operation)
            self.check(token, intent)
            # The sole durable effect is one atomic journal commit; old generation/credential records stay unchanged.
            journal.append_storage_attestation(client.id, operation, lambda: self.check(token, intent))
        return self.get(token, operation)

    def reconcile(self, token, operation):
        return self.get(token, operation) | {'replayed': False}
