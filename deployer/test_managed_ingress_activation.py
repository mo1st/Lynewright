import asyncio
import copy
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import managed_ingress_data as data
from deployer import managed_ingress_activation_sign as signer
from deployer.test_managed_ingress_data import startup


def setup():
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    runtime = data.Runtime('test', public, startup())
    target = {'installation': 'test', 'generation': 'g1', 'api_id': 'a' * 64, 'mcp_id': 'b' * 64,
              'api_ip': '10.1.0.2', 'mcp_ip': '10.1.0.3', 'origin': 'https://example.test',
              'binding_sha256': 'c' * 64, 'database_identity_sha256': 'd' * 64, 'stores_sha256': 'e' * 64}
    now = int(time.time())
    intent = {'protocol': 'lynewright.private-ingress-activation.v1', 'purpose': 'private-ingress-activation',
              'installation': 'test', 'generation': 'g1', 'audience': 'https://example.test', 'actor': 'operator-1',
              'operation_id': '1' * 32, 'nonce': '2' * 64, 'boot_id': runtime.boot_id, 'expected_revision': 1,
              'ingress': {'container_id': '3' * 64, 'startup': startup()}, 'target': target,
              'host_binding_sha256': '4' * 64,
              'issued_at': now, 'expires_at': now + 60, 'lease_seconds': 1}
    def request(value=intent):
        return {'action': 'activation_preflight', 'boot_id': runtime.boot_id, 'intent': value,
                'signature': key.sign(data.activation.canonical(value)).hex(), 'key': 'k' * 40, 'token': 't' * 40}
    return runtime, intent, request


def commit(request, preflight):
    return {'action': 'activate', 'boot_id': request['boot_id'], 'intent': request['intent'],
            'signature': request['signature'], 'receipt': preflight['receipt']}


def test_v2_storage_protocol_is_explicitly_bound_in_activation_target():
    runtime, intent, _ = setup()
    value = copy.deepcopy(intent)
    value['target']['storage_identity_protocol'] = 'lynewright.ext4-storage-object.v2'
    assert data.activation.validate(value, 'test', startup())
    for protocol in ('device-inode.v1', 'unknown'):
        altered = copy.deepcopy(value)
        altered['target']['storage_identity_protocol'] = protocol
        with pytest.raises(ValueError):
            data.activation.validate(altered, 'test', startup())


def test_signed_action_forwards_sse_and_lease_drains(monkeypatch):
    async def run():
        runtime, intent, request = setup()
        async def probe(*_): pass
        monkeypatch.setattr(data.engine, 'probe', probe)
        closed = asyncio.Event()
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: first\n\n'
                await asyncio.Event().wait()
            async def aclose(self): closed.set()
        async def upstream(_): return httpx.Response(200, stream=Stream())
        monkeypatch.setattr(data.engine, '_client', lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
        req = request()
        preflight = await runtime.handle(req)
        result = await runtime.handle(commit(req, preflight))
        assert result['status'] == 'open' and result['revision'] == 2 and result['last_activation']['phase'] == 'active'
        assert await runtime.handle(commit(req, preflight)) == result
        queue, first = asyncio.Queue(), asyncio.Event()
        await queue.put({'type': 'http.request', 'body': b''})
        output = []
        async def send(event):
            output.append(event)
            if event.get('body') == b'data: first\n\n': first.set()
        scope = {'type': 'http', 'method': 'GET', 'path': '/mcp', 'raw_path': b'/mcp', 'query_string': b'', 'headers': [(b'host', b'example.test')]}
        task = asyncio.create_task(runtime.forwarder(scope, queue.get, send))
        await asyncio.wait_for(first.wait(), 1)
        await asyncio.wait_for(runtime.lease_task, 3)
        await asyncio.gather(task, return_exceptions=True)
        assert closed.is_set() and runtime.observe()['last_activation']['phase'] == 'expired'
        with pytest.raises(ValueError): await runtime.handle(request())
        assert 'k' * 40 not in repr(runtime.observe()) and 't' * 40 not in repr(runtime.observe())
        denied = []
        async def deny_send(event): denied.append(event)
        await runtime.forwarder(scope, queue.get, deny_send)
        assert denied[0]['status'] == 503
    asyncio.run(run())


@pytest.mark.parametrize('change', ['signature', 'installation', 'actor', 'audience', 'boot', 'revision', 'target', 'policy', 'expired', 'future', 'nonce', 'unsigned'])
def test_rejects_forged_or_stale_intent_before_probe(monkeypatch, change):
    async def run():
        runtime, intent, request = setup()
        called = []
        async def probe(*_): called.append(True)
        monkeypatch.setattr(data.engine, 'probe', probe)
        value = request()
        if change == 'signature': value['signature'] = '0' * 128
        elif change == 'unsigned': value.pop('signature')
        else:
            value['intent'] = copy.deepcopy(intent)
            if change == 'installation': value['intent']['installation'] = 'other'
            if change == 'actor': value['intent']['actor'] = 'attacker'
            if change == 'audience': value['intent']['audience'] = 'https://other.test'
            if change == 'boot': value['intent']['boot_id'] = '0' * 32
            if change == 'revision': value['intent']['expected_revision'] = 2
            if change == 'target': value['intent']['target']['api_ip'] = '10.1.0.7'
            if change == 'policy': value['intent']['ingress']['startup']['policy_sha256'] = 'f' * 64
            if change == 'expired': value['intent']['expires_at'] = int(time.time()) - 1
            if change == 'future': value['intent']['issued_at'] = int(time.time()) + 60
            if change == 'nonce': value['intent']['nonce'] = '0' * 64
        with pytest.raises((ValueError, KeyError)):
            await runtime.handle(value)
        assert not called and runtime.observe()['status'] == 'closed'
    asyncio.run(run())


def test_failed_probe_never_opens_and_signer_displays_scope(monkeypatch):
    async def run():
        runtime, intent, request = setup()
        async def fail(*_): raise ValueError('probe failed')
        monkeypatch.setattr(data.engine, 'probe', fail)
        with pytest.raises(ValueError): await runtime.handle(request())
        assert runtime.observe()['status'] == 'closed' and runtime.revision == 1
        display = signer.describe(intent)
        assert '127.0.0.1:8765' in display and 'not data migration' in display
        invalid = {**intent, 'lease_seconds': 21}
        with pytest.raises(ValueError): signer.describe(invalid)
    asyncio.run(run())


@pytest.mark.parametrize('change', ['installation', 'audience', 'boot', 'revision', 'target', 'policy', 'expired', 'future', 'lease'])
def test_valid_signature_does_not_override_invalid_binding(monkeypatch, change):
    async def run():
        runtime, intent, request = setup()
        called = []
        async def probe(*_): called.append(1)
        monkeypatch.setattr(data.engine, 'probe', probe)
        modified = copy.deepcopy(intent)
        if change == 'installation': modified['installation'] = 'other'
        if change == 'audience': modified['audience'] = 'https://other.test'
        if change == 'boot': modified['boot_id'] = '0' * 32
        if change == 'revision': modified['expected_revision'] = 2
        if change == 'target': modified['target']['api_ip'] = '127.0.0.1'
        if change == 'policy': modified['ingress']['startup']['policy_sha256'] = 'f' * 64
        if change == 'expired': modified['expires_at'] = int(time.time()) - 1
        if change == 'future': modified['issued_at'] = int(time.time()) + 10
        if change == 'lease': modified['lease_seconds'] = True
        with pytest.raises(ValueError): await runtime.handle(request(modified))
        assert runtime.observe()['status'] == 'closed' and not called
    asyncio.run(run())


def test_activation_receipt_is_short_lived_and_bound_to_exact_intent(monkeypatch):
    async def run():
        runtime, intent, request = setup()
        async def probe(*_): pass
        monkeypatch.setattr(data.engine, 'probe', probe)
        req = request()
        preflight = await runtime.handle(req)
        assert 'k' * 40 not in repr(runtime.preflights) and 't' * 40 not in repr(runtime.preflights)
        with pytest.raises(ValueError):
            await runtime.handle({**req, 'action': 'activate'})
        changed = copy.deepcopy(intent)
        changed['target']['api_ip'] = '10.1.0.9'
        with pytest.raises(ValueError):
            await runtime.handle(commit(request(changed), preflight))
        commit_request = commit(req, preflight)
        with monkeypatch.context() as patcher:
            patcher.setattr(data.time, 'monotonic', lambda: max(item['deadline'] for item in runtime.preflights.values()) + 1)
            with pytest.raises(ValueError, match='receipt'):
                await runtime.handle(commit_request)
    asyncio.run(run())


def test_concurrent_duplicate_and_nonce_reuse_closed_replay(monkeypatch):
    async def run():
        runtime, intent, request = setup()
        intent['lease_seconds'] = 5
        calls = []
        async def probe(*_):
            calls.append(1)
            await asyncio.sleep(.01)
        monkeypatch.setattr(data.engine, 'probe', probe)
        req = request()
        preflight = await runtime.handle(req)
        commit_request = commit(req, preflight)
        first, second = await asyncio.gather(runtime.handle(commit_request), runtime.handle(commit_request))
        assert first == second and len(calls) == 1 and runtime.revision == 2
        conflict = {**intent, 'actor': 'other-operator'}
        with pytest.raises(ValueError): await runtime.handle(request(conflict))
        with pytest.raises(ValueError):
            await runtime.handle({'action': 'close', 'boot_id': runtime.boot_id, 'operation_id': '7' * 32, 'expected_revision': 1})
        assert runtime.observe()['status'] == 'open'
        close = {'action': 'close', 'boot_id': runtime.boot_id, 'operation_id': '9' * 32, 'expected_revision': 2}
        assert (await runtime.handle(close))['last_activation']['phase'] == 'closed'
        with pytest.raises(ValueError): await runtime.handle(request())
        changed = {**intent, 'operation_id': '8' * 32, 'expected_revision': 3}
        with pytest.raises(ValueError): await runtime.handle(request(changed))
        assert runtime.observe()['status'] == 'closed' and len(calls) == 1
    asyncio.run(run())


def test_probe_mutation_and_uncertain_cleanup_refuse_open(monkeypatch):
    async def run():
        runtime, intent, request = setup()
        req = request()
        async def mutate(*_): req['intent']['actor'] = 'different'
        monkeypatch.setattr(data.engine, 'probe', mutate)
        with pytest.raises(ValueError): await runtime.handle(req)
        assert runtime.revision == 1 and runtime.observe()['status'] == 'closed'
        runtime.forwarder._cleanup_uncertain = True
        calls = []
        async def probe(*_): calls.append(True)
        monkeypatch.setattr(data.engine, 'probe', probe)
        with pytest.raises(ValueError): await runtime.handle(request())
        assert not calls and not runtime.observe()['drain_verified']
    asyncio.run(run())
