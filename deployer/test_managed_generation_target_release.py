import base64
import hashlib
import importlib.util
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_profile_bootstrap as profile
from deployer.management_journal import canonical
from deployer import test_managed_profile_bootstrap as bootstrap_tests
from deployer import test_management_release_verification as release_tests
from deployer.test_managed_generation_supervisor import host


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def signed_bundle(signer, builder, *, image_id, version, expected_version, retained_digest,
                  schema_min=3, schema_max=3, schema_effect='none'):
    artifact = canonical({'protocol': 'lynewright.candidate-oci.v1', 'image_id': image_id})
    provenance = {'protocol': 'lynewright.provenance.v1', 'artifact_digest': digest(artifact),
                  'source_digest': digest(b'target source'), 'builder': 'reviewed-builder', 'tests_passed': True}
    manifest = {'protocol': 'lynewright.release.v1', 'artifact_digest': digest(artifact),
        'expected_version': expected_version, 'target_version': version, 'retained_digest': retained_digest,
        'supervisor_min': 1, 'supervisor_max': 1, 'schema_min': schema_min, 'schema_max': schema_max,
        'schema_effect': schema_effect, 'provenance_digest': digest(canonical(provenance))}
    body = {'manifest': manifest, 'manifest_signature': signer.sign(canonical(manifest)).hex(),
        'provenance': provenance, 'provenance_signature': builder.sign(canonical(provenance)).hex(),
        'artifact_base64': base64.b64encode(artifact).decode('ascii')}
    return json.dumps(body, sort_keys=True, separators=(',', ':')).encode()


@pytest.fixture
def target_profile(host, tmp_path, monkeypatch):
    release = release_tests.release.__wrapped__()
    registered_fixture = bootstrap_tests.registered_fixture.__wrapped__(tmp_path, monkeypatch, release)
    registry, input_bundle, _ = registered_fixture
    runtime = host
    profile.register('test', 'lynewright', input_bundle)
    registration = profile.read_registration('test')
    original_command = supervisor._command
    calls = runtime[3]

    def command(args, **kwargs):
        if args[:2] == ['image', 'inspect']:
            image = args[-1]
            version = 'v2' if image == registration['image_id'] else 'v3'
            if image not in {registration['image_id'], 'sha256:' + 'f' * 64}:
                return subprocess.CompletedProcess(args, 1, b'')
            return subprocess.CompletedProcess(args, 0, json.dumps([{'Id': image,
                'Config': {'Labels': {'org.opencontainers.image.version': version},
                           'Env': ['PATH=/usr/bin:/bin']}}]).encode())
        result = original_command(args, **kwargs)
        if args[0] == 'create' and result.returncode == 0:
            role = next(value[len('--label=lynewright.role='):] for value in args
                        if value.startswith('--label=lynewright.role='))
            cid = result.stdout.decode().strip()
            runtime[5][cid]['Image'] = args[-len(supervisor._COMMANDS[role]) - 1]
        return result

    monkeypatch.setattr(supervisor, '_identity', lambda installation, generation: (profile.read_registration(installation), runtime[0]))
    monkeypatch.setattr(supervisor, '_command', command)
    supervisor.launch('test', 'base')
    data_volume = next(name for name in runtime[4] if name.endswith('-data'))
    data_root = Path(runtime[4][data_volume]['Mountpoint'])
    with sqlite3.connect(data_root / 'lynewright.sqlite3') as db:
        db.execute('PRAGMA user_version=3')
        db.execute('CREATE TABLE retained(value TEXT NOT NULL)')
        db.execute("INSERT INTO retained VALUES('baseline retained')")
    calls.clear()

    signer, builder = release[0], release[1]
    base = profile._bundle_details((registry / (registration['bundle_sha256'] + '.bundle.json')).read_bytes(),
                                   *profile._trust_keys())
    staged_root = tmp_path / 'management'
    staged = staged_root / 'release-staging'
    staged.mkdir(parents=True)
    raw = signed_bundle(signer, builder, image_id='sha256:' + 'f' * 64, version='v3',
        expected_version='v2', retained_digest=base['manifest']['artifact_digest'])
    bundle_id = hashlib.sha256(raw).hexdigest()
    (staged / (bundle_id + '.json')).write_bytes(raw)
    (staged / (bundle_id + '.json')).chmod(0o600)
    return {'root': registry, 'runtime': runtime, 'registration': registration, 'baseline_bundle': base,
        'data_root': data_root, 'staging_root': staged_root, 'staged_path': staged / (bundle_id + '.json'),
        'bundle_id': bundle_id, 'signer': signer, 'builder': builder, 'calls': calls,
        'original_command': original_command, 'monkeypatch': monkeypatch}


def test_target_release_is_signed_versioned_bound_and_inspection_only(target_profile):
    state = target_profile
    registration_before = (state['root'] / 'test.json').read_bytes()
    with sqlite3.connect(state['data_root'] / 'lynewright.sqlite3') as db:
        before = db.execute('SELECT value FROM retained').fetchall()
    result = supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    readback = supervisor.observe_target_release('test', 'target-v3', state['staging_root'])
    assert result == readback and result['status'] == 'prepared'
    assert result['release_identity']['kind'] == 'target'
    assert result['release_identity']['image_id'] == 'sha256:' + 'f' * 64
    assert result['release_identity']['target_version'] == 'v3'
    assert [member['argv'][-len(supervisor._COMMANDS[member['role']]):]
            for member in result['launch_spec']['members']] == [supervisor._COMMANDS['api'], supervisor._COMMANDS['mcp']]
    assert all('--read-only' in member['argv'] and '--network=' + result['launch_spec']['network']['name'] in member['argv']
               and '--user=0:0' in member['argv'] and member['container_id'] is None for member in result['launch_spec']['members'])
    assert result['launch_spec']['runtime_uid'] == state['registration']['runtime_uid']
    assert result['launch_spec']['configuration_sha256'] == 'd' * 64
    assert result['launch_authorized'] is False and result['cutover_authorized'] is False
    assert result['launch_spec']['requires_generation_fence'] is True
    assert not any(call[0] in {'create', 'start', 'stop', 'exec'} for call in state['calls'])
    assert (state['root'] / 'test.json').read_bytes() == registration_before
    with sqlite3.connect(state['data_root'] / 'lynewright.sqlite3') as db:
        assert db.execute('SELECT value FROM retained').fetchall() == before
    with pytest.raises(ValueError, match='reserved'):
        supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])


def test_target_plan_rejects_generation_id_already_in_use(target_profile):
    state = target_profile
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        db.execute('INSERT INTO generations VALUES(?,?,?,?,?)',
                   ('test', 'target-v3', 'reserved', b'{}', b'{}'))
    with pytest.raises(ValueError, match='already exists'):
        supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM release_plans WHERE generation=?', ('target-v3',)).fetchone()[0] == 0


def test_baseline_launch_rejects_target_id_reserved_by_plan(target_profile):
    state = target_profile
    supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    state['calls'].clear()
    with pytest.raises(ValueError, match='reserved for target release'):
        supervisor.launch('test', 'target-v3')
    assert not any(call[0] in {'create', 'start', 'stop', 'exec', 'volume', 'network'} for call in state['calls'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT 1 FROM generations WHERE generation=?', ('target-v3',)).fetchone() is None


def test_stopped_baseline_plan_reads_back_in_fresh_module_without_authority(target_profile):
    state = target_profile
    prepared = supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    for cid in ('a' * 64, 'b' * 64):
        state['runtime'][5][cid]['State'].update(Running=False, Pid=0)

    spec = importlib.util.spec_from_file_location('fresh_target_generation_supervisor', supervisor.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    fresh._identity = supervisor._identity
    fresh._command = supervisor._command
    fresh._configuration = supervisor._configuration
    fresh._volume_root = supervisor._volume_root
    fresh._private_directory = supervisor._private_directory
    readback = fresh.observe_target_release('test', 'target-v3', state['staging_root'])
    assert readback['status'] == 'prepared'
    assert readback['launch_spec'] == prepared['launch_spec']
    assert readback['launch_authorized'] is False and readback['cutover_authorized'] is False
    assert readback['launch_spec']['requires_generation_fence'] is True


def test_mixed_baseline_state_makes_plan_uncertain(target_profile):
    state = target_profile
    supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    state['runtime'][5]['a' * 64]['State'].update(Running=False, Pid=0)
    with pytest.raises(ValueError, match='claim retained'):
        supervisor.observe_target_release('test', 'target-v3', state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT phase FROM release_plans WHERE generation=?', ('target-v3',)).fetchone() == ('uncertain',)


@pytest.mark.parametrize('defect', ['wrong-installation', 'wrong-key', 'wrong-image', 'wrong-version',
                                    'wrong-digest', 'wrong-provenance', 'schema-effect', 'schema-range'])
def test_target_release_refuses_bad_signed_contract(target_profile, defect):
    state = target_profile
    if defect == 'wrong-installation':
        with pytest.raises(ValueError):
            supervisor.prepare_target_release('other', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
        return
    signer, builder = state['signer'], state['builder']
    if defect == 'wrong-key':
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        signer = Ed25519PrivateKey.generate()
    options = {'image_id': 'sha256:' + ('e' if defect == 'wrong-image' else 'f') * 64,
        'version': 'v4' if defect == 'wrong-version' else 'v3', 'expected_version': 'v2',
        'retained_digest': state['baseline_bundle']['manifest']['artifact_digest'],
        'schema_min': 4 if defect == 'schema-range' else 3,
        'schema_max': 4 if defect == 'schema-range' else 3,
        'schema_effect': 'migration' if defect == 'schema-effect' else 'none'}
    raw = signed_bundle(signer, builder, **options)
    if defect == 'wrong-digest':
        body = json.loads(raw)
        body['manifest']['artifact_digest'] = digest(b'wrong')
        raw = json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
    if defect == 'wrong-provenance':
        body = json.loads(raw)
        body['provenance']['source_digest'] = digest(b'changed source')
        raw = json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
    bundle_id = hashlib.sha256(raw).hexdigest()
    path = state['staged_path'].parent / (bundle_id + '.json')
    path.write_bytes(raw)
    path.chmod(0o600)
    with pytest.raises(ValueError):
        supervisor.prepare_target_release('test', 'base', 'target-' + defect, bundle_id, state['staging_root'])


def test_interrupted_reservation_keeps_uncertain_claim_without_replay(target_profile, monkeypatch):
    state = target_profile
    original = supervisor._target_release_spec
    calls = 0
    def interrupted(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError('simulated interruption after durable reservation')
        return original(*args, **kwargs)
    monkeypatch.setattr(supervisor, '_target_release_spec', interrupted)
    with pytest.raises(OSError):
        supervisor.prepare_target_release('test', 'base', 'target-crash', state['bundle_id'], state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT phase FROM release_plans WHERE generation=?', ('target-crash',)).fetchone() == ('uncertain',)
    assert supervisor.observe_target_release('test', 'target-crash', state['staging_root'])['status'] == 'uncertain'
    with pytest.raises(ValueError, match='reserved'):
        supervisor.prepare_target_release('test', 'base', 'target-crash', state['bundle_id'], state['staging_root'])

    assert not any(call[0] in {'create', 'start', 'stop', 'exec'} for call in state['calls'])


def test_changed_staged_evidence_keeps_prepared_claim(target_profile):
    state = target_profile
    prepared = supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    state['staged_path'].write_bytes(b'changed staged evidence')
    with pytest.raises(ValueError, match='claim retained'):
        supervisor.observe_target_release('test', prepared['generation_id'], state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT phase FROM release_plans WHERE generation=?', ('target-v3',)).fetchone() == ('uncertain',)


def test_changed_base_configuration_refuses_and_retains_plan(target_profile, monkeypatch):
    state = target_profile
    prepared = supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    original = supervisor._configuration
    monkeypatch.setattr(supervisor, '_configuration',
        lambda root, installation: (root / 'test.env', 'e' * 64, original(root, installation)[2]))
    with pytest.raises(ValueError):
        supervisor.observe_target_release('test', prepared['generation_id'], state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT phase FROM release_plans WHERE generation=?', ('target-v3',)).fetchone() == ('uncertain',)


def test_changed_supervisor_source_refuses_plan_without_releasing_claim(target_profile, monkeypatch):
    state = target_profile
    prepared = supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    monkeypatch.setattr(supervisor, '_SOURCE', '0' * 64)
    with pytest.raises(ValueError):
        supervisor.observe_target_release('test', prepared['generation_id'], state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT phase FROM release_plans WHERE generation=?', ('target-v3',)).fetchone() == ('uncertain',)


def test_changed_root_trust_refuses_target_observation_and_keeps_claim(target_profile):
    state = target_profile
    supervisor.prepare_target_release('test', 'base', 'target-v3', state['bundle_id'], state['staging_root'])
    (state['root'] / 'release.pub').write_text('0' * 64)
    with pytest.raises(ValueError):
        supervisor.observe_target_release('test', 'target-v3', state['staging_root'])
    with sqlite3.connect(state['runtime'][0] / 'generations.sqlite3') as db:
        assert db.execute('SELECT phase FROM release_plans WHERE generation=?', ('target-v3',)).fetchone() == ('prepared',)


def test_changed_target_image_version_and_root_trust_refuse(target_profile, monkeypatch):
    state = target_profile
    original = supervisor._command
    def wrong_version(args, **kwargs):
        if args[:2] == ['image', 'inspect'] and args[-1] == 'sha256:' + 'f' * 64:
            return subprocess.CompletedProcess(args, 0, json.dumps([{'Id': args[-1],
                'Config': {'Labels': {'org.opencontainers.image.version': 'v999'}}}]).encode())
        return original(args, **kwargs)
    monkeypatch.setattr(supervisor, '_command', wrong_version)
    with pytest.raises(ValueError, match='image'):
        supervisor.prepare_target_release('test', 'base', 'target-bad-label', state['bundle_id'], state['staging_root'])
    monkeypatch.setattr(supervisor, '_command', original)
    (state['root'] / 'release.pub').write_text('0' * 64)
    with pytest.raises(ValueError):
        supervisor.prepare_target_release('test', 'base', 'target-bad-trust', state['bundle_id'], state['staging_root'])
