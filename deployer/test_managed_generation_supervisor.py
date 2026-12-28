import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import threading
import sys
import sqlite3
from types import SimpleNamespace

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import management_full_payload, management_generation
from deployer.management_config import ManagementConfig
from deployer.management_generation_snapshot import snapshot_contract
from deployer.test_management_generation import installed


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path / 'private'
    root.mkdir()
    image = 'sha256:' + 'c' * 64
    registration = {'installation_id': 'test', 'runtime_uid': 1234, 'runtime_account': 'lynewright',
                    'image_id': image, 'target_version': 'v2'}
    config = {'LYNEWRIGHT_SECRET_KEY': 's' * 40, 'LYNEWRIGHT_PUBLIC_URL': 'https://example.test',
              'LYNEWRIGHT_CORS_ORIGINS': 'https://example.test', 'LYNEWRIGHT_BOOTSTRAP_EMAIL': 'a@example.test',
              'LYNEWRIGHT_BOOTSTRAP_PASSWORD': 'p' * 32, 'LYNEWRIGHT_MANAGED_READINESS_KEY': 'r' * 40}
    env = {'PATH': '/usr/bin:/bin', **config, **supervisor._FIXED_ENV}
    monkeypatch.setattr(supervisor, '_identity', lambda installation, generation: (registration, root))
    monkeypatch.setattr(supervisor, '_configuration', lambda root, installation: (root / 'test.env', 'd' * 64, config))
    monkeypatch.setattr(supervisor, '_private_directory', lambda _: None)
    monkeypatch.setattr(supervisor, '_volume_root', lambda: root / 'volumes')
    monkeypatch.setattr(supervisor, '_seal_new_volume', lambda path, name: None)
    calls, volumes, containers, networks = [], {}, {}, {}
    def command(args, **kwargs):
        calls.append(args)
        if args[0] == 'info':
            value = {'host': {'security': {'rootless': True}, 'cgroupVersion': 'v2'}, 'version': {'Version': '6.0.0'}}
        elif args[:2] == ['image', 'inspect']:
            value = [{'Id': image, 'Config': {'Labels': {'org.opencontainers.image.version': 'v2'}, 'Env': ['PATH=/usr/bin:/bin']}}]
        elif args[:2] == ['volume', 'create']:
            name = args[-1]
            if name in volumes:
                return subprocess.CompletedProcess(args, 1, b'')
            labels = dict(x[len('--label='):].split('=', 1) for x in args if x.startswith('--label='))
            path = root / 'volumes' / name / '_data'
            path.mkdir(parents=True)
            volumes[name] = {'Name': name, 'Driver': 'local', 'Options': {}, 'Labels': labels, 'Mountpoint': str(path), 'CreatedAt': '2026-11-02T00:00:00Z'}
            return subprocess.CompletedProcess(args, 0, name.encode())
        elif args[:2] == ['volume', 'inspect']:
            value = [volumes[name] for name in args[3:]]
        elif args[:2] == ['network', 'create']:
            labels = dict(x[len('--label='):].split('=', 1) for x in args if x.startswith('--label='))
            name = args[-1]
            if name in networks:
                return subprocess.CompletedProcess(args, 1, b'')
            networks[name] = {'name': name, 'id': '9' * 64, 'driver': 'bridge', 'internal': True, 'labels': labels}
            return subprocess.CompletedProcess(args, 0, name.encode())
        elif args[:2] == ['network', 'inspect']:
            value = [networks[args[-1]]]
        elif args[0] == 'create':
            labels = dict(x[len('--label='):].split('=', 1) for x in args if x.startswith('--label='))
            role = labels['lynewright.role']
            cid = ('a' if role == 'api' else 'b') * 64
            data = next(name for name in volumes if name.endswith('-data'))
            packages = next(name for name in volumes if name.endswith('-packages'))
            network = next(iter(networks))
            mounts = [{'Name': n, 'Destination': d, 'Source': volumes[n]['Mountpoint'], 'RW': True, 'Type': 'volume'}
                      for n, d in [(data, '/data'), (packages, '/packages')]]
            containers[cid] = {'Id': cid, 'Image': image, 'Config': {'Labels': labels, 'Entrypoint': ['python'],
                 'Cmd': supervisor._COMMANDS[role], 'User': '0:0', 'Env': [key + '=' + value for key, value in env.items()]},
                 'HostConfig': {'NetworkMode': network, 'PortBindings': {}, 'PublishAllPorts': False, 'Privileged': False,
                 'ReadonlyRootfs': True, 'AutoRemove': False, 'PidMode': '', 'Init': False, 'CapAdd': [], 'CapDrop': ['ALL'],
                 'SecurityOpt': ['no-new-privileges'], 'RestartPolicy': {'Name': 'no'}, 'Memory': 1073741824,
                 'PidsLimit': 256, 'NanoCpus': 2000000000,
                 'Tmpfs': {'/tmp': 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'}},
                 'Mounts': mounts, 'NetworkSettings': {'Networks': {network: {'IPAddress': '10.88.0.2' if role == 'api' else '10.88.0.3'}}},
                 'State': {'Running': False, 'Pid': 0, 'Paused': False, 'Restarting': False, 'StartedAt': '2026-11-02T00:00:00Z'}}
            return subprocess.CompletedProcess(args, 0, cid.encode())
        elif args[:2] == ['container', 'inspect']:
            value = [containers[cid] for cid in args[3:]]
        elif args[0] == 'ps':
            return subprocess.CompletedProcess(args, 0, ' '.join(containers).encode())
        elif args[0] == 'start':
            containers[args[-1]]['State'].update(Running=True, Pid=123)
            return subprocess.CompletedProcess(args, 0, b'')
        elif args[0] == 'exec':
            return subprocess.CompletedProcess(args, 0, b'')
        else:
            pytest.fail('unexpected Podman command')
        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())
    monkeypatch.setattr(supervisor, '_command', command)
    return root, registration, config, calls, volumes, containers, networks


def test_private_launch_and_fresh_observation(host):
    _, registration, config, calls, volumes, _, networks = host
    result = supervisor.launch('test', 'g1')
    assert result['status'] == 'running' and result['cutover_authorized'] is False
    assert supervisor.observe('test', 'g1')['status'] == 'running'
    spec = importlib.util.spec_from_file_location('independent_supervisor', supervisor.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    fresh._identity, fresh._configuration = supervisor._identity, supervisor._configuration
    fresh._private_directory, fresh._command, fresh._volume_root = supervisor._private_directory, supervisor._command, supervisor._volume_root
    assert fresh.observe('test', 'g1')['status'] == 'running'
    creates = [call for call in calls if call[0] == 'create']
    network = next(iter(networks))
    assert len(creates) == 2 and all('--network=' + network in x and '--read-only' in x for x in creates)
    assert all(not any(y.startswith('--publish') for y in x) for x in creates)
    assert all(registration['image_id'] in x for x in creates)
    data = next(name for name in volumes if name.endswith('-data'))
    packages = next(name for name in volumes if name.endswith('-packages'))
    assert all('--volume=' + data + ':/data:nocreate' in x and '--volume=' + packages + ':/packages:nocreate' in x for x in creates)
    assert not any(config['LYNEWRIGHT_SECRET_KEY'] in str(x) for x in calls)
    assert any(x[:3] == ['network', 'create', '--internal'] for x in calls)
    assert next(i for i, x in enumerate(calls) if x[0] == 'exec') < next(i for i, x in enumerate(calls) if x[0] == 'start' and x[-1] == 'b' * 64)
    with pytest.raises(ValueError, match='reserved'):
        supervisor.launch('test', 'g1')


@pytest.mark.parametrize('failure', ['data', 'packages', 'network', 'api_create', 'mcp_create', 'api_start', 'mcp_start'])
def test_interrupted_effect_is_fenced_without_replay(host, monkeypatch, failure):
    _, _, _, calls, volumes, _, _ = host
    original = supervisor._command
    def broken(args, **kwargs):
        result = original(args, **kwargs)
        if ((failure == 'data' and args[:2] == ['volume', 'create'] and len(volumes) == 1)
                or (failure == 'packages' and args[:2] == ['volume', 'create'] and len(volumes) == 2)
                or (failure == 'network' and args[:2] == ['network', 'create'])
                or (failure in {'api_create', 'mcp_create'} and args[0] == 'create'
                    and '--label=lynewright.role=' + failure.split('_')[0] in args)
                or (failure in {'api_start', 'mcp_start'} and args[0] == 'start'
                    and args[-1] == ('a' if failure == 'api_start' else 'b') * 64)):
            raise subprocess.TimeoutExpired('podman', 30)
        return result
    monkeypatch.setattr(supervisor, '_command', broken)
    with pytest.raises(subprocess.TimeoutExpired):
        supervisor.launch('test', 'g1')
    monkeypatch.setattr(supervisor, '_command', original)
    before = len(calls)
    assert supervisor.observe('test', 'g1')['status'] == 'uncertain'
    assert all(call[0] not in {'start', 'create'} for call in calls[before:])
    with pytest.raises(ValueError, match='reserved'):
        supervisor.launch('test', 'g1')


@pytest.mark.parametrize('change', ['image', 'ports', 'mount', 'command', 'network'])
def test_changed_actual_state_refuses_running_observation(host, change):
    _, _, _, _, _, containers, networks = host
    supervisor.launch('test', 'g1')
    api = containers['a' * 64]
    if change == 'image': api['Image'] = 'sha256:' + 'f' * 64
    if change == 'ports': api['HostConfig']['PortBindings'] = {'8000/tcp': [{}]}
    if change == 'mount': api['Mounts'][0]['Type'] = 'bind'
    if change == 'command': api['Config']['Cmd'] = ['sh']
    if change == 'network': next(iter(networks.values()))['internal'] = False
    assert supervisor.observe('test', 'g1')['status'] == 'uncertain'


@pytest.mark.parametrize('init', ['omitted', True])
def test_podman_6_omitted_false_init_is_supported_but_enabled_init_refuses(host, monkeypatch, init):
    original = supervisor._command
    def changed(args, **kwargs):
        result = original(args, **kwargs)
        if args[:2] == ['container', 'inspect']:
            body = json.loads(result.stdout)
            for item in body:
                item['HostConfig']['Tmpfs']['/tmp'] += ',rprivate,tmpcopyup'
                if init == 'omitted':
                    item['HostConfig'].pop('Init', None)
                else:
                    item['HostConfig']['Init'] = True
            result.stdout = json.dumps(body).encode()
        return result
    monkeypatch.setattr(supervisor, '_command', changed)
    if init == 'omitted':
        assert supervisor.launch('test', 'g1')['status'] == 'running'
        assert supervisor.observe('test', 'g1')['status'] == 'running'
    else:
        with pytest.raises(ValueError, match='container identity'):
            supervisor.launch('test', 'g1')
        assert not any(args[0] == 'start' for args in host[3])


def test_concurrent_launch_is_single_shot(host):
    barrier = threading.Barrier(2)
    def run():
        barrier.wait()
        try:
            return supervisor.launch('test', 'g1')['status']
        except (ValueError, sqlite3.OperationalError):
            return 'blocked'
    import sqlite3
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: run(), range(2))) == ['blocked', 'running']
    assert sum(args[0] == 'create' for args in host[3]) == 2


@pytest.mark.parametrize('change', ['rootful', 'wrong_image', 'wrong_version', 'image_env'])
def test_untrusted_runtime_or_image_refused_before_effect(host, monkeypatch, change):
    calls = host[3]
    original = supervisor._command
    def changed(args, **kwargs):
        result = original(args, **kwargs)
        if args[0] == 'info' and change == 'rootful':
            body = json.loads(result.stdout)
            body['host']['security']['rootless'] = False
            result.stdout = json.dumps(body).encode()
        if args[:2] == ['image', 'inspect'] and change != 'rootful':
            body = json.loads(result.stdout)
            if change == 'wrong_image': body[0]['Id'] = 'sha256:' + 'f' * 64
            if change == 'wrong_version': body[0]['Config']['Labels']['org.opencontainers.image.version'] = 'wrong'
            if change == 'image_env': body[0]['Config']['Env'].append('LYNEWRIGHT_ENV=development')
            result.stdout = json.dumps(body).encode()
        return result
    monkeypatch.setattr(supervisor, '_command', changed)
    with pytest.raises(ValueError):
        supervisor.launch('test', 'g1')
    assert not any(args[0] in {'create', 'start', 'volume', 'network'} for args in calls)


@pytest.mark.parametrize('version', ['4.9.3', '5.4.2', None])
def test_missing_nocreate_support_refuses_before_reservation_or_resources(host, monkeypatch, version):
    original = supervisor._command
    def changed(args, **kwargs):
        result = original(args, **kwargs)
        if args[0] == 'info':
            body = json.loads(result.stdout)
            body['version'] = {'Version': version}
            result.stdout = json.dumps(body).encode()
        return result
    monkeypatch.setattr(supervisor, '_command', changed)
    with pytest.raises(ValueError, match='nocreate'):
        supervisor.launch('test', 'g1')
    assert not (host[0] / 'generations.sqlite3').exists()
    assert not any(args[0] in {'create', 'start', 'volume', 'network'} for args in host[3])


def test_foreign_resource_consumer_refused_before_start(host, monkeypatch):
    calls, containers = host[3], host[5]
    original = supervisor._command
    def changed(args, **kwargs):
        result = original(args, **kwargs)
        if args[0] == 'create' and len(containers) == 2:
            foreign = json.loads(json.dumps(containers['a' * 64]))
            foreign['Id'] = 'f' * 64
            containers[foreign['Id']] = foreign
        return result
    monkeypatch.setattr(supervisor, '_command', changed)
    with pytest.raises(ValueError, match='consumer'):
        supervisor.launch('test', 'g1')
    assert not any(args[0] == 'start' for args in calls)
    assert supervisor.observe('test', 'g1')['status'] == 'uncertain'


def test_preexisting_generated_name_is_not_adopted(host, monkeypatch):
    calls, volumes = host[3], host[4]
    nonce = '1' * 32
    monkeypatch.setattr(supervisor.secrets, 'token_hex', lambda _n: nonce)
    volumes['lynewright-' + nonce + '-data'] = {'foreign': True}
    with pytest.raises(ValueError):
        supervisor.launch('test', 'g1')
    assert not any(args[0] in {'create', 'start'} for args in calls)


def test_api_startup_failure_never_starts_mcp(host, monkeypatch):
    original = supervisor._command
    def failed(args, **kwargs):
        if args[0] == 'exec':
            host[3].append(args)
            return subprocess.CompletedProcess(args, 1, b'private failure')
        return original(args, **kwargs)
    monkeypatch.setattr(supervisor, '_command', failed)
    with pytest.raises(ValueError):
        supervisor.launch('test', 'g1')
    assert not any(args[0] == 'start' and args[-1] == 'b' * 64 for args in host[3])
    assert supervisor.observe('test', 'g1')['status'] == 'uncertain'


def test_volume_replacement_is_not_adopted(host):
    root, _, _, _, volumes, _, _ = host
    supervisor.launch('test', 'g1')
    replacement = root / 'replacement'
    replacement.mkdir()
    next(value for name, value in volumes.items() if name.endswith('-data'))['Mountpoint'] = str(replacement)
    assert supervisor.observe('test', 'g1')['status'] == 'uncertain'


def test_private_configuration_requires_production_credentials(tmp_path):
    path = tmp_path / 'test.env'
    path.write_text('LYNEWRIGHT_SECRET_KEY=' + 's' * 40 + '\nLYNEWRIGHT_PUBLIC_URL=https://example.test\n'
                    'LYNEWRIGHT_CORS_ORIGINS=https://example.test\nLYNEWRIGHT_BOOTSTRAP_EMAIL=a@example.test\n'
                    'LYNEWRIGHT_BOOTSTRAP_PASSWORD=' + 'p' * 32 + '\nLYNEWRIGHT_MANAGED_READINESS_KEY=' + 'r' * 40 + '\n')
    _, digest, config = supervisor._configuration(tmp_path, 'test')
    assert len(digest) == 64 and config['LYNEWRIGHT_BOOTSTRAP_EMAIL'] == 'a@example.test'
    path.write_text('LYNEWRIGHT_SECRET_KEY=short\n')
    with pytest.raises(ValueError, match='configuration'):
        supervisor._configuration(tmp_path, 'test')


def test_changed_private_configuration_refused_before_effect(host, monkeypatch):
    original = supervisor._configuration
    calls = 0
    def changed(*args):
        nonlocal calls
        calls += 1
        path, digest, config = original(*args)
        return path, digest if calls == 1 else 'e' * 64, config
    monkeypatch.setattr(supervisor, '_configuration', changed)
    with pytest.raises(ValueError, match='configuration changed'):
        supervisor.launch('test', 'g1')
    assert not any(args[0] in {'create', 'start', 'volume', 'network'} for args in host[3])


def test_wrong_dedicated_uid_is_refused_before_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(os, 'getuid', lambda: 1234, raising=False)
    monkeypatch.setattr(os, 'geteuid', lambda: 1234, raising=False)
    monkeypatch.setitem(sys.modules, 'pwd', SimpleNamespace(getpwuid=lambda _: SimpleNamespace(pw_dir=str(tmp_path), pw_name='lynewright')))
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(supervisor, 'read_registration', lambda _: {'runtime_uid': 5678, 'runtime_account': 'lynewright'})
    with pytest.raises(ValueError, match='identity'):
        supervisor._identity('test', 'g1')


@pytest.mark.parametrize('uid', [1234, 5678])
def test_new_volume_mode_is_restricted_only_for_runtime_owner(tmp_path, monkeypatch, uid):
    root = tmp_path / 'volumes'
    path = root / 'named' / '_data'
    path.mkdir(parents=True)
    monkeypatch.setattr(supervisor, '_volume_root', lambda: root)
    monkeypatch.setattr(Path, 'resolve', lambda self: self)
    monkeypatch.setattr(Path, 'stat', lambda self: SimpleNamespace(st_uid=1234, st_mode=0o40755))
    monkeypatch.setattr(os, 'getuid', lambda: 1234, raising=False)
    monkeypatch.setattr(os, 'O_DIRECTORY', 0, raising=False)
    monkeypatch.setattr(os, 'O_NOFOLLOW', 0, raising=False)
    real_open, real_close, real_fstat, real_fchmod = os.open, os.close, os.fstat, getattr(os, 'fchmod', None)
    fake = 1 << 20  # never a real descriptor, so pytest's own capture descriptors keep real behavior
    monkeypatch.setattr(os, 'open', lambda target, *args: fake if Path(target) == path else real_open(target, *args))
    monkeypatch.setattr(os, 'close', lambda fd: None if fd == fake else real_close(fd))
    state = {'mode': 0o40755}
    monkeypatch.setattr(os, 'fstat', lambda fd: SimpleNamespace(st_uid=uid, st_mode=state['mode'], st_dev=1, st_ino=2) if fd == fake else real_fstat(fd))
    monkeypatch.setattr(os, 'fchmod', lambda fd, mode: state.update(mode=0o40000 | mode) if fd == fake else real_fchmod(fd, mode), raising=False)
    if uid == 1234:
        supervisor._seal_new_volume(path, 'named')
        assert state['mode'] & 0o777 == 0o700
    else:
        with pytest.raises(ValueError, match='ownership'):
            supervisor._seal_new_volume(path, 'named')
        assert state['mode'] & 0o777 == 0o755


def test_generated_layout_is_accepted_by_real_full_state_validator(host, installed, monkeypatch):
    _, _, _, _, volumes, containers, networks = host
    supervisor.launch('test', 'g1')
    _, data, _, _, _, _, _ = installed
    for member in data['generation']['members']:
        if member['role'] in {'api', 'mcp'}:
            cid = ('a' if member['role'] == 'api' else 'b') * 64
            item = containers[cid]
            item['State'].update(Running=False, Pid=0)
            member.update(container_id=cid, image_id=item['Image'], runtime_sha256=management_generation.runtime_digest(item))
    paths = {key: value['Mountpoint'] for key, value in volumes.items()}
    data_volume = next(name for name in paths if name.endswith('-data'))
    package_volume = next(name for name in paths if name.endswith('-packages'))
    state = Path(paths[data_volume])
    packages = Path(paths[package_volume])
    (state / 'media').mkdir()
    (packages / 'packages').mkdir()
    with sqlite3.connect(state / 'lynewright.sqlite3') as db:
        db.execute('CREATE TABLE sample (id INTEGER)')
    data['generation']['volumes'] = sorted(paths)
    data['generation']['networks'] = list(networks)
    data['snapshot_stores'] = [{'volume': data_volume, 'name': 'lynewright.sqlite3', 'kind': 'sqlite'},
                               {'volume': data_volume, 'name': 'media', 'kind': 'files'},
                               {'volume': package_volume, 'name': 'packages', 'kind': 'files'}]
    data['database_path'] = str(state / 'lynewright.sqlite3')
    config = ManagementConfig.model_validate(data)
    observation = {'members': {cid: {'running': False} for cid in containers}, '_volume_paths': paths}
    observed_host = SimpleNamespace(observe=lambda *_args, **_kwargs: observation)
    contract = snapshot_contract(config, observation)
    monkeypatch.setattr(management_full_payload, '_json', lambda _args: list(containers.values()))
    layout = management_full_payload._member_layout(config, observed_host, contract)
    assert management_full_payload._state_layout(config, layout)[1]['packages'] == '/packages/packages'
    layout['environment']['LYNEWRIGHT_PACKAGES_DIR'] = '/packages'
    with pytest.raises(ValueError, match='State paths'):
        management_full_payload._state_layout(config, layout)


@pytest.fixture
def readiness_host(host, monkeypatch):
    from deployer import managed_readiness_provision as provision
    root, _, _, calls, _, _, _ = host
    supervisor.launch('test', 'g1')
    token = root / 'test.g1.mcp-token'
    token.write_bytes(b'lwc_' + b't' * 40)
    monkeypatch.setattr(provision, 'verify_credential', lambda *args: (
        {'database_identity_sha256': 'e' * 64, 'stores_sha256': 'c' * 64}, provision._token_identity(args[-1])))
    def probe(args, raw, **_kwargs):
        calls.append(args)
        request = json.loads(raw)
        value = {'role': request['role'], 'nonce': request['nonce'], 'database_identity_sha256': 'e' * 64, 'stores_sha256': 'c' * 64,
                 'mcp_authenticated': request['role'] == 'mcp'}
        return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())
    monkeypatch.setattr(supervisor, '_bounded_probe', probe)
    return host, token


def test_readiness_rechecks_both_processes_and_redacts_secrets(readiness_host):
    host, _ = readiness_host
    result = supervisor.readiness('test', 'g1')
    assert result['status'] == 'ready' and result['mcp_authenticated'] is True and result['cutover_authorized'] is False
    assert 's' * 40 not in repr(result) and 'r' * 40 not in repr(result) and 't' * 40 not in repr(result)
    assert len([args for args in host[3] if args[:2] == ['exec', '--interactive']]) == 2
    assert supervisor.observe('test', 'g1')['status'] == 'running'
    spec = importlib.util.spec_from_file_location('fresh_readiness_supervisor', supervisor.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    fresh._identity, fresh._configuration = supervisor._identity, supervisor._configuration
    fresh._private_directory, fresh._command = supervisor._private_directory, supervisor._command
    fresh._volume_root, fresh._bounded_probe = supervisor._volume_root, supervisor._bounded_probe
    assert fresh.readiness('test', 'g1')['status'] == 'ready'


@pytest.mark.parametrize('change', ['nonce', 'role', 'database', 'stores', 'mcp_auth', 'identity_only', 'process', 'image', 'revoked'])
def test_readiness_refuses_wrong_instance_auth_or_revoked_access(readiness_host, monkeypatch, change):
    host, token = readiness_host
    original = supervisor._bounded_probe
    def altered(args, raw, **kwargs):
        result = original(args, raw, **kwargs)
        request = json.loads(raw)
        value = json.loads(result.stdout)
        if change == 'nonce': value['nonce'] = '0' * 64
        if change == 'role': value['role'] = 'other'
        if change == 'database' and request['role'] == 'mcp': value['database_identity_sha256'] = 'f' * 64
        if change == 'stores' and request['role'] == 'mcp': value['stores_sha256'] = 'f' * 64
        if change == 'mcp_auth' and request['role'] == 'mcp': result.returncode = 1
        if change == 'identity_only' and request['role'] == 'mcp': value['mcp_authenticated'] = False
        if change == 'process': host[5]['a' * 64]['State']['StartedAt'] = 'another'
        if change == 'image': host[5]['a' * 64]['Image'] = 'sha256:' + 'f' * 64
        if change == 'revoked': token.write_bytes(b'lwc_' + b'x' * 40)
        result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(supervisor, '_bounded_probe', altered)
    with pytest.raises(ValueError):
        supervisor.readiness('test', 'g1')


def test_missing_mcp_readiness_access_refuses_before_probe(readiness_host):
    host, token = readiness_host
    token.unlink()
    before = len(host[3])
    with pytest.raises(OSError):
        supervisor.readiness('test', 'g1')
    assert not any(args[:2] == ['exec', '--interactive'] for args in host[3][before:])
