import copy
import json
import os
from types import SimpleNamespace

import pytest

from backend.app import storage_identity
from deployer import managed_generation_supervisor as supervisor
from deployer.management_storage_identity import StorageIdentityInspector
from deployer.test_managed_generation_supervisor import host


@pytest.fixture
def inspection(host, monkeypatch):
    root, registration, _, _, volumes, _, networks = host
    supervisor.launch('test', 'baseline')
    generation = SimpleNamespace(id='baseline', profile='managed-private-v1', volumes=list(volumes), networks=list(networks),
        members=[SimpleNamespace(service_id=role, role=role, container_id=cid * 64, image_id=registration['image_id'])
                 for role, cid in [('api', 'a'), ('mcp', 'b'), ('ingress', 'c')]])
    config = SimpleNamespace(installation_id='test', generation=generation, audience='https://management.example/mcp')
    client = SimpleNamespace(id='reader', services=['api', 'mcp', 'ingress'])
    client.model_dump = lambda: {'id': client.id, 'services': list(client.services)}
    path = root / 'management.json'
    path.write_text('{}')
    if os.name == 'posix':
        path.chmod(0o600)
    class Identity:
        def authenticate(self, token):
            if token != 'token':
                raise ValueError('Invalid token')
            return config, client
    identity = Identity()
    identity.path = path
    monkeypatch.setattr(storage_identity, 'observe', lambda p: {'protocol': storage_identity.PROTOCOL,
        'filesystem': 'ext4', 'filesystem_id': 'a' * 16, 'inode': 42 if str(p).endswith('-data/_data') else 43, 'kind': 'directory'})
    return StorageIdentityInspector(identity), root, config, client


def test_preview_is_scoped_read_only_and_not_an_approval(inspection):
    inspector, root, _, _ = inspection
    before = (root / 'generations.sqlite3').read_bytes()
    result = inspector.inspect('token')
    assert result['status'] == 'observation_only'
    assert all(result[field] is False for field in ('approval_authority', 'migration_available',
        'content_integrity_verified', 'live_generation_verified', 'journal_modified'))
    assert len(result['preview']['volumes']) == 2
    assert all(item['legacy_matches'] for item in result['preview']['volumes'])
    assert (root / 'generations.sqlite3').read_bytes() == before


def test_preview_reports_mismatch_without_repinning(inspection):
    inspector, root, _, _ = inspection
    with supervisor._journal(root) as db:
        row = db.execute('SELECT resources FROM generations').fetchone()
        resources = json.loads(row[0])
        resources['data_identity'] = '0' * 64
        db.execute('UPDATE generations SET resources=?', (json.dumps(resources).encode(),))
    before = (root / 'generations.sqlite3').read_bytes()
    result = inspector.inspect('token')
    assert result['preview']['volumes'][0]['legacy_matches'] is False
    assert (root / 'generations.sqlite3').read_bytes() == before


@pytest.mark.parametrize('change', ['token', 'scope', 'installation', 'membership'])
def test_unscoped_inspection_refuses(inspection, change):
    inspector, _, config, client = inspection
    token = 'token'
    if change == 'token':
        token = 'invalid'
    elif change == 'scope':
        client.services = ['api']
    elif change == 'installation':
        config.installation_id = 'elsewhere'
    else:
        config.generation.members[0].container_id = 'f' * 64
    with pytest.raises(ValueError):
        inspector.inspect(token)


def test_unsafe_storage_and_midflight_scope_changes_refuse(inspection, monkeypatch):
    inspector, _, _, client = inspection
    original = supervisor._observe_volume
    def revoke(*a, **kw):
        result = original(*a, **kw)
        client.services = ['api']
        return result
    monkeypatch.setattr(supervisor, '_observe_volume', revoke)
    with pytest.raises(ValueError, match='authorization changed'):
        inspector.inspect('token')


def test_unsupported_filesystem_produces_no_approval_or_migration(inspection, monkeypatch):
    inspector, root, _, _ = inspection
    before = (root / 'generations.sqlite3').read_bytes()
    def unsupported(*_):
        raise ValueError('Unsupported filesystem')
    monkeypatch.setattr(storage_identity, 'observe', unsupported)
    with pytest.raises(ValueError):
        inspector.inspect('token')
    assert (root / 'generations.sqlite3').read_bytes() == before
