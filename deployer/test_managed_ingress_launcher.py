import concurrent.futures
import importlib.util
import json
import sqlite3
import subprocess
import threading

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_ingress_launcher as launcher
from deployer.test_managed_generation_supervisor import host


@pytest.fixture
def ingress_host(host, monkeypatch):
    supervisor.launch('test', 'g1')
    ingress = {'installation_id': 'test', 'activation_key': 'a' * 64, 'runtime_uid': 1234, 'image_id': 'sha256:' + 'd' * 64, 'version': 'v2', 'host': '127.0.0.1', 'port': 8765, 'cutover_authorized': False}
    monkeypatch.setattr(launcher.image, 'read_registration', lambda _: dict(ingress))
    original = supervisor._command
    containers = host[5]
    calls = host[3]
    def command(args, **kwargs):
        if args[:2] == ['image', 'inspect'] and args[-1] == ingress['image_id']:
            value = [{'Id': ingress['image_id'], 'Config': {'Labels': {'org.opencontainers.image.version': ingress['version']},
                     'Env': ['PATH=/usr/bin:/bin'], 'Entrypoint': ['python', *launcher._COMMAND], 'Cmd': [], 'User': '10001:10001', 'Volumes': None}}]
            return subprocess.CompletedProcess(args, 0, json.dumps(value).encode())
        if args[0] == 'create' and '--user=10001:10001' in args:
            calls.append(args)
            labels = dict(x[len('--label='):].split('=', 1) for x in args if x.startswith('--label='))
            startup_env = next(x[len('--env='):] for x in args if x.startswith('--env=LYNEWRIGHT_INGRESS_STARTUP='))
            network = next(iter(host[6]))
            ports = {'8080/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(ingress['port'])}]}
            cid = 'e' * 64
            containers[cid] = {'Id': cid, 'Image': ingress['image_id'], 'Config': {'Labels': labels, 'Entrypoint': ['python'],
                'Cmd': launcher._COMMAND, 'User': '10001:10001', 'Env': ['PATH=/usr/bin:/bin', 'LYNEWRIGHT_INGRESS_INSTALLATION=test', 'LYNEWRIGHT_INGRESS_ACTIVATION_KEY=' + ingress['activation_key'], startup_env]},
                'HostConfig': {'NetworkMode': network, 'PortBindings': ports, 'PublishAllPorts': False, 'Privileged': False,
                'ReadonlyRootfs': True, 'AutoRemove': False, 'PidMode': '', 'Init': False, 'CapAdd': [], 'CapDrop': ['ALL'],
                'SecurityOpt': ['no-new-privileges'], 'RestartPolicy': {'Name': 'no'}, 'Memory': 268435456,
                'LogConfig': {'Type': 'none'},
                'PidsLimit': 64, 'NanoCpus': 1000000000, 'Tmpfs': {'/tmp': launcher._TMP}},
                'Mounts': [], 'NetworkSettings': {'Networks': {network: {'IPAddress': '10.88.0.4'}}, 'Ports': ports},
                'State': {'Running': False, 'Pid': 0, 'Paused': False, 'Restarting': False, 'StartedAt': '2026-11-02T00:00:00Z'}}
            return subprocess.CompletedProcess(args, 0, cid.encode())
        return original(args, **kwargs)
    monkeypatch.setattr(supervisor, '_command', command)
    return host, ingress


def test_launch_and_fresh_observe_exact_known_ingress(ingress_host):
    host, _ = ingress_host
    result = launcher.launch('test', 'g1')
    assert result['status'] == 'running' and result['traffic'] == 'not-observed' and result['cutover_authorized'] is False
    assert supervisor.observe('test', 'g1')['status'] == 'running'
    create = next(args for args in host[3] if args[0] == 'create' and '--user=10001:10001' in args)
    assert '--publish=127.0.0.1:8765:8080/tcp' in create and '--image-volume=ignore' in create
    assert not any(x.startswith(('--volume=', '--env-file=')) for x in create)
    assert '--env=LYNEWRIGHT_INGRESS_INSTALLATION=test' in create
    assert '--env=LYNEWRIGHT_INGRESS_ACTIVATION_KEY=' + 'a' * 64 in create
    spec = importlib.util.spec_from_file_location('fresh_ingress_launcher', launcher.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.observe('test', 'g1') == result
    with pytest.raises(ValueError, match='reserved'): launcher.launch('test', 'g1')


@pytest.mark.parametrize('change', ['image', 'command', 'user', 'network', 'wildcard', 'extra_port', 'mount', 'privileged', 'logging', 'authority', 'installation', 'api_port', 'foreign'])
def test_changed_ingress_and_foreign_consumers_refused(ingress_host, change):
    host, _ = ingress_host
    launcher.launch('test', 'g1')
    item = host[5]['e' * 64]
    if change == 'image': item['Image'] = 'sha256:' + 'f' * 64
    if change == 'command': item['Config']['Cmd'] = ['sh']
    if change == 'user': item['Config']['User'] = '0:0'
    if change == 'network': item['HostConfig']['NetworkMode'] = 'host'
    if change == 'wildcard': item['HostConfig']['PortBindings']['8080/tcp'][0]['HostIp'] = '0.0.0.0'
    if change == 'extra_port': item['HostConfig']['PortBindings']['22/tcp'] = [{'HostIp': '127.0.0.1', 'HostPort': '22'}]
    if change == 'mount': item['Mounts'].append({'Type': 'bind', 'Source': '/tmp', 'Destination': '/host'})
    if change == 'privileged': item['HostConfig']['Privileged'] = True
    if change == 'logging': item['HostConfig']['LogConfig']['Type'] = 'journald'
    if change == 'authority': item['Config']['Env'][-2] = 'LYNEWRIGHT_INGRESS_ACTIVATION_KEY=' + 'b' * 64
    if change == 'installation': item['Config']['Env'][-3] = 'LYNEWRIGHT_INGRESS_INSTALLATION=other'
    if change == 'api_port': host[5]['a' * 64]['HostConfig']['PortBindings'] = {'8000/tcp': [{}]}
    if change == 'foreign': host[5]['f' * 64] = {**item, 'Id': 'f' * 64}
    assert supervisor.observe('test', 'g1')['status'] == 'uncertain'
    assert launcher.observe('test', 'g1')['status'] == 'uncertain'


@pytest.mark.parametrize('phase', ['create', 'start'])
def test_interrupted_effect_never_replayed(ingress_host, monkeypatch, phase):
    original = supervisor._command
    def fail(args, **kwargs):
        result = original(args, **kwargs)
        if (phase == 'create' and args[0] == 'create' and '--user=10001:10001' in args) or (phase == 'start' and args == ['start', 'e' * 64]):
            raise subprocess.TimeoutExpired('podman', 30)
        return result
    monkeypatch.setattr(supervisor, '_command', fail)
    with pytest.raises(subprocess.TimeoutExpired): launcher.launch('test', 'g1')
    monkeypatch.setattr(supervisor, '_command', original)
    assert launcher.observe('test', 'g1')['status'] == 'uncertain'
    before = len(ingress_host[0][3])
    with pytest.raises(ValueError): launcher.launch('test', 'g1')
    assert not any(args[0] in {'create', 'start'} for args in ingress_host[0][3][before:])


def test_concurrent_reservations_are_single_shot(ingress_host):
    barrier = threading.Barrier(2)
    def run(_):
        barrier.wait()
        try: return launcher.launch('test', 'g1')['status']
        except (ValueError, sqlite3.OperationalError): return 'blocked'
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == ['blocked', 'running']
    assert sum(args[0] == 'create' and '--user=10001:10001' in args for args in ingress_host[0][3]) == 1


def test_wrong_runtime_uid_refused_before_create(ingress_host):
    ingress_host[1]['runtime_uid'] = 4321
    with pytest.raises(ValueError, match='identity'):
        launcher.launch('test', 'g1')
    assert not any(args[0] == 'create' and '--user=10001:10001' in args for args in ingress_host[0][3])


def test_preexisting_container_id_is_not_adopted(ingress_host, monkeypatch):
    original = supervisor._command
    def command(args, **kwargs):
        if args[0] == 'create' and '--user=10001:10001' in args:
            return subprocess.CompletedProcess(args, 0, ('a' * 64).encode())
        return original(args, **kwargs)
    monkeypatch.setattr(supervisor, '_command', command)
    with pytest.raises(ValueError, match='identity'):
        launcher.launch('test', 'g1')
    assert launcher.observe('test', 'g1')['status'] == 'uncertain'


@pytest.mark.parametrize('change', ['image', 'version', 'entrypoint', 'user', 'rootless'])
def test_untrusted_image_or_runtime_refused_before_create(ingress_host, monkeypatch, change):
    original = supervisor._command
    image_id = ingress_host[1]['image_id']
    def altered(args, **kwargs):
        result = original(args, **kwargs)
        if args[:2] == ['image', 'inspect'] and args[-1] == image_id:
            value = json.loads(result.stdout)
            if change == 'image': value[0]['Id'] = 'sha256:' + 'f' * 64
            if change == 'version': value[0]['Config']['Labels']['org.opencontainers.image.version'] = 'wrong'
            if change == 'entrypoint': value[0]['Config']['Entrypoint'] = ['sh']
            if change == 'user': value[0]['Config']['User'] = '0:0'
            result.stdout = json.dumps(value).encode()
        if change == 'rootless' and args[0] == 'info':
            value = json.loads(result.stdout)
            value['host']['security']['rootless'] = False
            result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(supervisor, '_command', altered)
    with pytest.raises(ValueError): launcher.launch('test', 'g1')
    assert not any(args[0] == 'create' and '--user=10001:10001' in args for args in ingress_host[0][3])
