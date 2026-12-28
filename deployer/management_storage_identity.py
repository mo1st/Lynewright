"""Scoped, read-only storage identity preview; deliberately cannot adopt records."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re

from backend.app import storage_identity
from deployer import managed_generation_supervisor as supervisor
from deployer.management_config import owned_file
from deployer.management_journal import canonical

_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_OBJECT_SOURCE = hashlib.sha256(Path(storage_identity.__file__).read_bytes()).hexdigest()


class StorageIdentityInspector:
    def __init__(self, identity):
        self.identity = identity

    def inspect(self, token):
        config, client = self.identity.authenticate(token)
        generation = config.generation
        if (generation is None or generation.profile != 'managed-private-v1'
                or getattr(generation, 'storage_identity_protocol', None) not in (None, 'device-inode.v1')
                or not {m.service_id for m in generation.members} <= set(client.services)):
            raise ValueError('Storage identity inspection unavailable')
        actor_id = client.id
        grant_digest = hashlib.sha256(canonical(client.model_dump())).hexdigest()
        config_digest = hashlib.sha256(owned_file(self.identity.path, private=True, limit=65536)).hexdigest()
        if (hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE
                or hashlib.sha256(Path(storage_identity.__file__).read_bytes()).hexdigest() != _OBJECT_SOURCE):
            raise ValueError('Storage identity inspector changed')
        registration, root = supervisor._identity(config.installation_id, generation.id)
        with closing(supervisor._journal(root, create=False)) as db:
            row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?',
                             (config.installation_id, generation.id)).fetchone()
        if row is None or row[0] != 'running':
            raise ValueError('Retained generation unavailable')
        binding, resources = json.loads(row[1]), json.loads(row[2])
        members = {m.role: m for m in generation.members}
        if (set(members) != {'api', 'mcp', 'ingress'} or binding['registration'] != registration
                or set(resources) != {'data', 'data_identity', 'packages', 'packages_identity', 'network', 'network_id', 'api', 'mcp'}
                or set(generation.volumes) != {resources['data'], resources['packages']}
                or generation.networks != [resources['network']]
                or any(members[role].container_id != resources[role] or members[role].image_id != registration['image_id']
                       for role in ('api', 'mcp'))):
            raise ValueError('Storage identity scope changed')
        labels = supervisor._labels(config.installation_id, generation.id, binding['nonce'])
        observations = []
        for role in ('data', 'packages'):
            expected = resources[role + '_identity']
            if not isinstance(expected, str) or not re.fullmatch('[a-f0-9]{64}', expected):
                raise ValueError('Retained storage identity unavailable')
            path, legacy_observed = supervisor._observe_volume(resources[role], labels)
            stable = storage_identity.observe(path)
            _, stable_volume = supervisor._observe_volume(resources[role], labels, identity_protocol=storage_identity.PROTOCOL)
            # A preview must refuse drift even though it never authorizes adoption.
            if supervisor._observe_volume(resources[role], labels)[1] != legacy_observed or storage_identity.observe(path) != stable:
                raise ValueError('Storage identity changed during preview')
            observations.append({'role': role, 'volume': resources[role], 'retained_v1': expected,
                'observed_v1': legacy_observed, 'legacy_matches': expected == legacy_observed,
                'proposed_v2': stable_volume, 'object': stable})
        current, current_client = self.identity.authenticate(token)
        if (current_client.id != actor_id or hashlib.sha256(canonical(current_client.model_dump())).hexdigest() != grant_digest
                or hashlib.sha256(owned_file(self.identity.path, private=True, limit=65536)).hexdigest() != config_digest
                or current.installation_id != config.installation_id or current.generation is None
                or current.generation.id != generation.id):
            raise ValueError('Storage identity inspection authorization changed')
        packet = {'protocol': 'lynewright.storage-identity-preview.v1', 'installation_id': config.installation_id,
            'generation_id': generation.id, 'actor': client.id, 'audience': config.audience,
            'management_config_sha256': config_digest, 'grant_sha256': grant_digest,
            'retained_binding_sha256': hashlib.sha256(canonical(binding)).hexdigest(),
            'retained_resources_sha256': hashlib.sha256(canonical(resources)).hexdigest(),
            'inspector_sha256': _SOURCE, 'object_identity_sha256': _OBJECT_SOURCE, 'volumes': observations}
        return {'status': 'observation_only', 'preview': packet, 'preview_sha256': hashlib.sha256(canonical(packet)).hexdigest(),
                'approval_authority': False, 'migration_available': False, 'content_integrity_verified': False,
                'live_generation_verified': False, 'journal_modified': False}
