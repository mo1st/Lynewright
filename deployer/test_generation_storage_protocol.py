import copy
import json
import subprocess
from deployer.test_managed_generation_supervisor import host
from deployer.test_managed_profile_bootstrap import registered_fixture
from deployer.test_management_release_verification import release
from pathlib import Path
import sys

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_profile_bootstrap as bootstrap
from deployer.management_config import GenerationMember, ManagedGeneration


def _generation(storage_identity_protocol=None):
    members = [GenerationMember(service_id=role, role=role, container_id=str(i) * 64,
                image_id='sha256:' + 'a' * 64, runtime_sha256='b' * 64)
               for i, role in enumerate(('ingress', 'api', 'mcp'), 1)]
    return ManagedGeneration(protocol='lynewright.container-generation.v1', id='g1', members=members,
        volumes=['lynewright-data', 'lynewright-packages'], networks=['lynewright-net'],
        storage_identity_protocol=storage_identity_protocol)


def test_generation_contract_omits_default_protocol_but_binds_v2():
    legacy = _generation().model_dump()
    v2 = _generation('lynewright.ext4-storage-object.v2').model_dump()
    assert 'storage_identity_protocol' not in legacy
    assert v2['storage_identity_protocol'] == 'lynewright.ext4-storage-object.v2'


def test_registration_protocol_is_explicit_and_legacy_defaults_to_v1():
    assert supervisor._storage_protocol({}) == 'device-inode.v1'
    assert supervisor._storage_protocol({'storage_identity_protocol': 'lynewright.ext4-storage-object.v2'}) == 'lynewright.ext4-storage-object.v2'
    with pytest.raises(ValueError, match='Unsupported storage identity protocol'):
        supervisor._storage_protocol({'storage_identity_protocol': 'unknown'})


@pytest.mark.parametrize('invalid_protocol', ['device-inode.v1', 'unknown', None])
def test_v2_root_registration_cannot_downgrade_its_selected_protocol(registered_fixture, invalid_protocol):
    from deployer.management_journal import canonical
    root, bundle, _ = registered_fixture
    record = bootstrap.register('test', 'lynewright', bundle,
                                storage_identity_protocol='lynewright.ext4-storage-object.v2')
    assert bootstrap.read_registration('test') == record
    if invalid_protocol is None:
        record.pop('storage_identity_protocol')
    else:
        record['storage_identity_protocol'] = invalid_protocol
    (root / 'test.json').write_bytes(canonical(record))
    with pytest.raises(ValueError):
        bootstrap.read_registration('test')


def test_new_v2_private_volume_generation_remains_consistent_across_fresh_status(host, monkeypatch):
    root, registration, _, _, _, containers, _ = host
    protocol = 'lynewright.ext4-storage-object.v2'
    registration['storage_identity_protocol'] = protocol
    original = supervisor._command
    def capable_image_and_runtime(args, **kwargs):
        result = original(args, **kwargs)
        if args[:2] == ['image', 'inspect']:
            images = json.loads(result.stdout)
            images[0]['Config']['Labels']['org.lynewright.storage-identity-protocol'] = protocol
            return subprocess.CompletedProcess(args, 0, json.dumps(images).encode())
        if args[0] == 'create':
            cid = result.stdout.decode()
            assert '--env=LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL=' + protocol in args
            containers[cid]['Config']['Env'].append('LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL=' + protocol)
        return result
    monkeypatch.setattr(supervisor, '_command', capable_image_and_runtime)
    monkeypatch.setattr('backend.app.storage_identity.observe', lambda path: {
        'protocol': protocol, 'filesystem': 'ext4', 'filesystem_id': '1' * 16,
        'inode': path.stat().st_ino, 'kind': 'directory'})
    assert supervisor.launch('test', 'v2-generation')['status'] == 'running'
    assert supervisor.observe('test', 'v2-generation')['status'] == 'running'
    with supervisor._journal(root, create=False) as db:
        binding = json.loads(db.execute('SELECT binding FROM generations').fetchone()[0])
    assert binding['storage_identity_protocol'] == protocol
    with pytest.raises(FileNotFoundError):
        supervisor.readiness('test', 'v2-generation')


def test_volume_hashes_are_not_reinterpreted_across_protocols(tmp_path, monkeypatch):
    root = tmp_path / 'volumes'
    volume = root / 'example' / '_data'
    volume.mkdir(parents=True)
    labels = {'owner': 'test'}
    inspected = {'Name': 'example', 'Driver': 'local', 'Options': {}, 'Labels': labels,
                 'Mountpoint': str(volume), 'CreatedAt': '2026-11-05T00:00:00Z'}
    monkeypatch.setattr(supervisor, '_json', lambda *_: [copy.deepcopy(inspected)])
    monkeypatch.setattr(supervisor, '_volume_root', lambda: root)
    monkeypatch.setattr(supervisor, '_private_directory', lambda _: None)
    monkeypatch.setattr('backend.app.storage_identity.observe', lambda _: {
        'protocol': 'lynewright.ext4-storage-object.v2', 'filesystem': 'ext4',
        'filesystem_id': '0000000000000001', 'inode': 9, 'kind': 'directory'})

    v1 = supervisor._observe_volume('example', labels)[1]
    v2 = supervisor._observe_volume('example', labels,
        identity_protocol='lynewright.ext4-storage-object.v2')[1]
    assert v1 != v2
    with pytest.raises(ValueError, match='ownership unverified'):
        supervisor._observe_volume('example', labels, v1,
            identity_protocol='lynewright.ext4-storage-object.v2')
    with pytest.raises(ValueError, match='ownership unverified'):
        supervisor._observe_volume('example', labels, v2)


def test_observation_cannot_override_root_registration_protocol(monkeypatch):
    registration = {'storage_identity_protocol': 'lynewright.ext4-storage-object.v2'}
    monkeypatch.setattr(supervisor, '_observe_volume', lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError()))
    with pytest.raises(ValueError, match='storage protocol changed'):
        supervisor._observe(registration, {}, {}, {}, 'device-inode.v1')


def test_v2_launch_requires_capable_pinned_image_and_sets_protocol_env(monkeypatch):
    image_id = 'sha256:' + 'a' * 64
    image = {'Id': image_id, 'Config': {'Labels': {
        'org.lynewright.storage-identity-protocol': 'lynewright.ext4-storage-object.v2'}}}
    monkeypatch.setattr(supervisor, '_json', lambda *_: [image])
    args = supervisor._launch_args('install', 'g1', 'api', image_id,
        {'network': 'net', 'data': 'data', 'packages': 'packages'}, Path('private.env'), '1' * 32,
        'lynewright.ext4-storage-object.v2')
    assert '--env=LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL=lynewright.ext4-storage-object.v2' in args

    image['Config']['Labels'].clear()
    with pytest.raises(ValueError, match='lacks storage identity capability'):
        supervisor._launch_args('install', 'g1', 'api', image_id,
            {'network': 'net', 'data': 'data', 'packages': 'packages'}, Path('private.env'), '1' * 32,
            'lynewright.ext4-storage-object.v2')


def test_v2_guard_requires_capability_on_registered_image(monkeypatch, tmp_path):
    image_id = 'sha256:' + 'a' * 64
    registration = {'image_id': image_id, 'target_version': 'v2',
                    'storage_identity_protocol': 'lynewright.ext4-storage-object.v2'}
    image = {'Id': image_id, 'Config': {'Env': [], 'Labels': {
        'org.opencontainers.image.version': 'v2',
        'org.lynewright.storage-identity-protocol': 'lynewright.ext4-storage-object.v2'}}}
    monkeypatch.setattr(supervisor, '_identity', lambda *_: (registration, tmp_path))
    monkeypatch.setattr(supervisor, '_configuration', lambda *_: (tmp_path / 'private.env', 'c' * 64, {}))
    monkeypatch.setattr(supervisor, '_json', lambda args: (
        {'host': {'security': {'rootless': True}, 'cgroupVersion': 'v2'}} if args[0] == 'info' else [image]))

    expected = supervisor._guard('install', 'g1', registration, tmp_path, 'c' * 64)
    assert expected['LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL'] == 'lynewright.ext4-storage-object.v2'
    image['Config']['Labels'].pop('org.lynewright.storage-identity-protocol')
    with pytest.raises(ValueError, match='Rootless runtime or registered image unverified'):
        supervisor._guard('install', 'g1', registration, tmp_path, 'c' * 64)


def test_registration_cli_exposes_explicit_v2_selection(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(bootstrap, 'register', lambda *args, **kwargs: calls.append((args, kwargs)) or {'ok': True})
    monkeypatch.setattr(sys, 'argv', ['bootstrap', 'install', 'runtime', 'bundle.json',
        '--storage-identity-protocol', 'lynewright.ext4-storage-object.v2'])
    bootstrap.main()
    assert calls[0][0][0:2] == ('install', 'runtime')
    assert calls[0][1] == {'storage_identity_protocol': 'lynewright.ext4-storage-object.v2'}
    assert json.loads(capsys.readouterr().out) == {'ok': True}
