import asyncio
import concurrent.futures
import json
import subprocess
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import managed_ingress_activation as host_activation
from deployer import managed_ingress_data as data
from deployer import managed_ingress_engine as engine
from deployer import managed_ingress_forwarding as forwarding
from deployer import managed_ingress_launcher as launcher
from deployer import managed_generation_supervisor as supervisor
from deployer.test_managed_ingress_launcher import ingress_host, host


@pytest.fixture
def environment(ingress_host, monkeypatch):
    # Keep unit-test approval windows deterministic across host/VM wall-clock adjustments.
    wall_time = time.time()
    clock = SimpleNamespace(**vars(time))
    clock.time = lambda: wall_time
    monkeypatch.setattr(host_activation, 'time', clock)
    monkeypatch.setattr(host_activation.contract, 'time', clock)
    monkeypatch.setattr(data.activation, 'time', clock)
    host, registration = ingress_host
    signing = Ed25519PrivateKey.generate()
    registration['activation_key'] = signing.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    launcher.launch('test', 'g1')
    root = host[0]
    with supervisor.closing(supervisor._journal(root)) as db:
        binding = json.loads(db.execute("SELECT binding FROM ingress_containers WHERE installation='test' AND generation='g1'").fetchone()[0])
    runtime = data.Runtime('test', registration['activation_key'], binding['startup'])
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    async def probe(*_): pass
    monkeypatch.setattr(data.engine, 'probe', probe)
    target = engine.VerifiedTarget('test', 'g1', 'a' * 64, 'b' * 64, '10.88.0.2', '10.88.0.3',
                                   'https://example.test', 'c' * 64, 'd' * 64, 'e' * 64, time.monotonic(), engine._TOKEN)
    monkeypatch.setattr(forwarding, 'verified_target', lambda *_: target)
    (root / 'test.g1.mcp-token').write_bytes(b't' * 40)
    grant = {'protocol': 'lynewright.ingress-operator.v1', 'installation': 'test', 'runtime_uid': 1234,
             'actor': 'operator-1', 'purpose': 'private-ingress-activation', 'expires_at': int(time.time()) + 600, 'enabled': True}
    monkeypatch.setattr(host_activation.profile, '_root_file', lambda path, _: host_activation.canonical(grant))
    monkeypatch.setattr(host_activation.readiness, '_state', lambda *_: (host[1], root, host[2], {}, {}, {}, '', {}))
    admin = {'id': 7}
    monkeypatch.setattr(host_activation.readiness, '_admin', lambda *_: admin['id'])
    calls = []
    mode = {'value': ''}
    def command(args, payload, **kwargs):
        request = json.loads(payload)
        calls.append(request['action'])
        if mode['value'] == 'reconcile-during-preflight' and request['action'] == 'activation_preflight':
            mode['value'] = ''
            host_activation.reconcile('test', 'g1', request['intent']['operation_id'])
        if mode['value'] == 'before' and request['action'] == 'activate':
            raise subprocess.TimeoutExpired('exec', 40)
        future = asyncio.run_coroutine_threadsafe(runtime.handle(request), loop)
        result = future.result(timeout=5)
        if mode['value'] == 'after' and request['action'] == 'activate':
            raise subprocess.TimeoutExpired('exec', 40)
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())
    monkeypatch.setattr(supervisor, '_bounded_probe', command)
    yield runtime, signing, grant, admin, calls, mode, loop
    async def cleanup():
        if runtime.lease_task:
            runtime.lease_task.cancel()
            await asyncio.gather(runtime.lease_task, return_exceptions=True)
        await runtime.forwarder.close()
    future = asyncio.run_coroutine_threadsafe(cleanup(), loop)
    future.result(timeout=5)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=3)
    loop.close()


def approve(env):
    pending = host_activation.prepare('test', 'g1')
    signature = env[1].sign(host_activation.canonical(pending['intent'])).hex()
    assert host_activation.decide('test', 'g1', pending['id'], signature)['status'] == 'approved'
    return pending


def test_prepare_sign_apply_and_observation_only_reconcile(environment):
    pending = approve(environment)
    result = host_activation.apply('test', 'g1', pending['id'])
    assert result['status'] == 'confirmed' and result['evidence']['phase'] == 'active'
    assert environment[0].observe()['status'] == 'open'
    with pytest.raises(ValueError): host_activation.apply('test', 'g1', pending['id'])
    retained = host_activation.get('test', 'g1', pending['id'])
    assert retained['status'] == 'confirmed'
    assert 'r' * 40 not in repr(retained) and 't' * 40 not in repr(retained)
    before = environment[4].count('activate')
    assert host_activation.reconcile('test', 'g1', pending['id'])['status'] == 'confirmed'
    assert environment[4].count('activate') == before
    live = environment[0].observe()
    asyncio.run_coroutine_threadsafe(environment[0].handle({'action': 'close', 'boot_id': live['boot_id'], 'operation_id': 'f' * 32, 'expected_revision': live['revision']}), environment[6]).result(5)
    assert host_activation.reconcile('test', 'g1', pending['id'])['status'] == 'finished'


@pytest.mark.parametrize('failure', ['before', 'after'])
def test_lost_ack_reconciliation_never_replays(environment, failure):
    pending = approve(environment)
    environment[5]['value'] = failure
    with pytest.raises(subprocess.TimeoutExpired): host_activation.apply('test', 'g1', pending['id'])
    assert host_activation.get('test', 'g1', pending['id'])['status'] == 'uncertain'
    environment[5]['value'] = ''
    before = environment[4].count('activate')
    result = host_activation.reconcile('test', 'g1', pending['id'])
    assert result['status'] == ('confirmed' if failure == 'after' else 'uncertain')
    assert environment[4].count('activate') == before
    with pytest.raises(ValueError): host_activation.apply('test', 'g1', pending['id'])


@pytest.mark.parametrize('offset', [-1, 301])
def test_changed_approval_clock_refuses_before_activation(environment, monkeypatch, offset):
    pending = host_activation.prepare('test', 'g1')
    now = host_activation.time.time()
    monkeypatch.setattr(host_activation.time, 'time', lambda: now + offset)
    signature = environment[1].sign(host_activation.canonical(pending['intent'])).hex()
    with pytest.raises(ValueError):
        host_activation.decide('test', 'g1', pending['id'], signature)
    assert environment[4].count('activate') == 0


def test_reconcile_during_preflight_fences_before_commit(environment):
    pending = approve(environment)
    environment[5]['value'] = 'reconcile-during-preflight'
    with pytest.raises(ValueError, match='Activation outcome changed'):
        host_activation.apply('test', 'g1', pending['id'])
    assert host_activation.get('test', 'g1', pending['id'])['status'] == 'uncertain'
    assert environment[0].observe()['status'] == 'closed'
    assert environment[4].count('activate') == 0


def test_reconcile_racing_apply_does_not_return_unpersisted_confirmation(environment, monkeypatch):
    pending = approve(environment)
    original = host_activation.launcher.probe
    def reconcile_during_confirmation(*args):
        if environment[0].observe()['status'] == 'open':
            monkeypatch.setattr(host_activation.launcher, 'probe', original)
            host_activation.reconcile('test', 'g1', pending['id'])
        return original(*args)
    monkeypatch.setattr(host_activation.launcher, 'probe', reconcile_during_confirmation)
    with pytest.raises(ValueError, match='Activation outcome changed'):
        host_activation.apply('test', 'g1', pending['id'])
    assert host_activation.get('test', 'g1', pending['id'])['status'] == 'confirmed'
    before = environment[4].count('activate')
    assert before == 1
    result = host_activation.reconcile('test', 'g1', pending['id'])
    assert result['status'] == 'confirmed' and result['evidence']['phase'] == 'active'
    assert environment[4].count('activate') == before


@pytest.mark.parametrize('revocation', ['grant', 'admin', 'signature'])
def test_revocation_and_forgery_refuse_before_effect(environment, revocation):
    pending = host_activation.prepare('test', 'g1')
    signature = environment[1].sign(host_activation.canonical(pending['intent'])).hex()
    if revocation == 'grant': environment[2]['enabled'] = False
    if revocation == 'admin': environment[3]['id'] = 8
    if revocation == 'signature': signature = '0' * 128
    with pytest.raises(ValueError): host_activation.decide('test', 'g1', pending['id'], signature)
    assert 'activate' not in environment[4]


def test_concurrent_apply_has_one_effect(environment):
    pending = approve(environment)
    def run(_):
        try: return host_activation.apply('test', 'g1', pending['id'])['status']
        except Exception: return 'blocked'
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == ['blocked', 'confirmed']
    assert environment[4].count('activate') == 1


@pytest.mark.parametrize('change', ['grant', 'admin', 'credential', 'boot'])
def test_changed_authority_or_state_before_apply_refuses_effect(environment, ingress_host, change):
    pending = approve(environment)
    if change == 'grant': environment[2]['enabled'] = False
    if change == 'admin': environment[3]['id'] = 8
    if change == 'credential': (ingress_host[0][0] / 'test.g1.mcp-token').write_bytes(b'x' * 40)
    if change == 'boot': environment[0].boot_id = '0' * 32
    with pytest.raises(ValueError): host_activation.apply('test', 'g1', pending['id'])
    assert 'activate' not in environment[4]


def test_expired_lease_and_new_boot_reconcile_without_replay(environment):
    pending = approve(environment)
    host_activation.apply('test', 'g1', pending['id'])
    runtime, loop = environment[0], environment[6]
    loop.call_soon_threadsafe(runtime.lease_task.cancel)
    asyncio.run_coroutine_threadsafe(runtime.expire(pending['id'], 0), loop).result(5)
    before = environment[4].count('activate')
    result = host_activation.reconcile('test', 'g1', pending['id'])
    assert result['status'] == 'finished' and result['evidence']['phase'] == 'expired'
    runtime.boot_id = '0' * 32
    retained = host_activation.reconcile('test', 'g1', pending['id'])
    assert retained['status'] == 'finished' and retained['evidence']['phase'] == 'expired'
    assert environment[4].count('activate') == before


def test_host_approved_action_enables_resident_forwarding(environment, monkeypatch):
    pending = approve(environment)
    host_activation.apply('test', 'g1', pending['id'])
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self): yield b'data: approved\n\n'
    async def upstream(_): return httpx.Response(200, stream=Stream())
    monkeypatch.setattr(data.engine, '_client', lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    async def call():
        queue = asyncio.Queue()
        await queue.put({'type': 'http.request', 'body': b''})
        output = []
        async def send(event): output.append(event)
        scope = {'type': 'http', 'method': 'GET', 'path': '/mcp', 'raw_path': b'/mcp', 'query_string': b'', 'headers': [(b'host', b'example.test')]}
        await environment[0].forwarder(scope, queue.get, send)
        return output
    output = asyncio.run_coroutine_threadsafe(call(), environment[6]).result(5)
    assert output[0]['status'] == 200 and any(item.get('body') == b'data: approved\n\n' for item in output)


def test_reading_retained_outcome_does_not_require_unexpired_signature(environment, monkeypatch):
    pending = approve(environment)
    host_activation.apply('test', 'g1', pending['id'])
    now = time.time()
    monkeypatch.setattr(host_activation.time, 'time', lambda: now + 301)
    assert host_activation.get('test', 'g1', pending['id'])['status'] == 'confirmed'


def test_tampered_retained_signature_is_refused(environment, ingress_host):
    pending = approve(environment)
    root = ingress_host[0][0]
    with supervisor.closing(supervisor._journal(root)) as db:
        db.execute("UPDATE ingress_activations SET signature=? WHERE id=?", ('0' * 128, pending['id']))
    with pytest.raises(ValueError, match='signature'):
        host_activation.get('test', 'g1', pending['id'])
