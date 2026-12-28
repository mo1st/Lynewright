import asyncio
import json
import os
import subprocess
import socket
import struct
import tempfile

import pytest

from deployer import managed_ingress_data as data
from deployer import managed_ingress_launcher as launcher
from deployer.test_managed_ingress_launcher import ingress_host, host


def startup():
    return {'image_id': 'sha256:' + 'd' * 64, 'network_id': '9' * 64, 'listener_host': '127.0.0.1',
            'listener_port': 8765, 'reservation': 'f' * 32, 'policy_sha256': data.activation.policy_digest()}


def test_resident_close_cas_and_restart_closed():
    async def run():
        runtime = data.Runtime('test', 'a' * 64, startup())
        first = await runtime.handle({'action': 'observe'})
        assert first['status'] == 'closed' and first['revision'] == 1
        request = {'action': 'close', 'boot_id': first['boot_id'], 'operation_id': 'a' * 32, 'expected_revision': 1}
        with pytest.raises(ValueError):
            await runtime.handle({**request, 'expected_revision': 2})
        assert runtime.observe() == first
        completed = await runtime.handle(request)
        assert completed['last_close']['phase'] == 'completed' and completed['drain_verified']
        assert await runtime.handle(request) == completed
        with pytest.raises(ValueError): await runtime.handle({**request, 'expected_revision': 2})
        with pytest.raises(ValueError): await runtime.handle({'action': 'open', 'boot_id': first['boot_id']})
        restarted = data.Runtime('test', 'a' * 64, startup())
        assert restarted.observe()['boot_id'] != first['boot_id'] and restarted.observe()['status'] == 'closed'
        with pytest.raises(ValueError): await restarted.handle(request)
    asyncio.run(run())


def test_resident_requires_installation_and_public_authority():
    for installation, key in ((None, 'a' * 64), ('test', None), ('test', 'bad'), ('OTHER', 'a' * 64)):
        with pytest.raises(ValueError): data.Runtime(installation, key, startup())
    assert data.Runtime('test', 'a' * 64, startup()).forwarder.installation == 'test'


def test_uncertain_drain_blocks_replay(monkeypatch):
    async def run():
        runtime = data.Runtime('test', 'a' * 64, startup())
        async def broken(): raise ValueError('unverified')
        monkeypatch.setattr(runtime.forwarder, 'close', broken)
        req = {'action': 'close', 'boot_id': runtime.boot_id, 'operation_id': 'a' * 32, 'expected_revision': 1}
        with pytest.raises(ValueError): await runtime.handle(req)
        assert runtime.observe()['last_close']['phase'] == 'uncertain'
        with pytest.raises(ValueError): await runtime.handle(req)
        with pytest.raises(ValueError): await runtime.handle({**req, 'operation_id': 'b' * 32, 'expected_revision': 2})
    asyncio.run(run())


@pytest.mark.parametrize('identity_protocol', ['device-inode.v1', 'lynewright.ext4-storage-object.v2'])
def test_probe_schema_and_no_credentials_in_response(monkeypatch, identity_protocol):
    async def run():
        runtime = data.Runtime('test', 'a' * 64, startup())
        target = {'installation': 'test', 'generation': 'g1', 'api_id': 'a' * 64, 'mcp_id': 'b' * 64,
                  'api_ip': '10.1.0.2', 'mcp_ip': '10.1.0.3', 'origin': 'https://example.test',
                  'binding_sha256': 'c' * 64, 'database_identity_sha256': 'd' * 64, 'stores_sha256': 'e' * 64}
        if identity_protocol != 'device-inode.v1':
            target['storage_identity_protocol'] = identity_protocol
        called = []
        async def probe(observed, key, token): called.append((observed, key, token))
        monkeypatch.setattr(data.engine, 'probe', probe)
        req = {'action': 'probe', 'boot_id': runtime.boot_id, 'target': target, 'key': 'k' * 40, 'token': 't' * 40}
        result = await runtime.handle(req)
        assert result['status'] == 'verified' and result['activation_authorized'] is False
        assert 'k' * 40 not in repr(result) and 't' * 40 not in repr(result) and len(called) == 1
        assert called[0][0].storage_identity_protocol == identity_protocol
        for bad in ({**target, 'api_ip': '127.0.0.1'}, {**target, 'url': 'https://evil'},
                    {**target, 'mcp_ip': target['api_ip']}, {**target, 'storage_identity_protocol': 'unknown'}):
            with pytest.raises(ValueError): await runtime.handle({**req, 'target': bad})
        with pytest.raises(ValueError): await runtime.handle({**req, 'boot_id': '0' * 32})
        assert len(called) == 1
    asyncio.run(run())


def test_host_exec_is_fixed_and_uses_stdin(ingress_host, monkeypatch):
    launcher.launch('test', 'g1')
    runtime = data.Runtime('test', 'a' * 64, startup())
    calls = []
    def execute(args, payload, **kwargs):
        calls.append((args, payload))
        response = asyncio.run(runtime.handle(json.loads(payload)))
        return subprocess.CompletedProcess(args, 0, json.dumps(response).encode())
    monkeypatch.setattr(launcher.generation, '_bounded_probe', execute)
    result = launcher.live('test', 'g1')
    assert result['boot_id'] == runtime.boot_id
    assert calls[0][0] == ['exec', '--interactive', 'e' * 64, 'python', '-I', '/opt/lynewright/managed_ingress_control_client.py']
    completed = launcher.close('test', 'g1', runtime.boot_id, 'a' * 32, 1)
    assert completed['last_close']['phase'] == 'completed'


def test_host_probe_derives_target_and_keeps_secrets_in_stdin(ingress_host, monkeypatch):
    from deployer import managed_ingress_forwarding as forwarding
    from deployer import managed_generation_supervisor as supervisor
    from deployer import managed_ingress_engine as engine
    import time
    launcher.launch('test', 'g1')
    root = ingress_host[0][0]
    token = 't' * 40
    (root / 'test.g1.mcp-token').write_bytes(token.encode())
    target = engine.VerifiedTarget('test', 'g1', 'a' * 64, 'b' * 64, '10.88.0.2', '10.88.0.3',
                                   'https://example.test', 'c' * 64, 'd' * 64, 'e' * 64, time.monotonic(), engine._TOKEN)
    monkeypatch.setattr(forwarding, 'verified_target', lambda *_: target)
    calls = []
    runtime = data.Runtime('test', 'a' * 64, startup())
    async def checked(observed, key, credential):
        assert observed.api_ip == '10.88.0.2' and key == b'r' * 40 and credential == token.encode()
    monkeypatch.setattr(data.engine, 'probe', checked)
    def execute(args, payload, **kwargs):
        calls.append((args, payload))
        return subprocess.CompletedProcess(args, 0, json.dumps(asyncio.run(runtime.handle(json.loads(payload)))).encode())
    monkeypatch.setattr(supervisor, '_bounded_probe', execute)
    result = launcher.probe('test', 'g1')
    assert result['status'] == 'verified' and result['activation_authorized'] is False
    request = next(json.loads(payload) for _, payload in calls if json.loads(payload)['action'] == 'probe')
    assert request['target']['api_id'] == 'a' * 64 and request['token'] == token
    assert all(token not in str(args) and 'r' * 40 not in str(args) for args, _ in calls)


@pytest.mark.parametrize('same_uid', [True, False])
def test_controller_checks_unix_peer_uid(monkeypatch, same_uid):
    monkeypatch.setattr(socket, 'SO_PEERCRED', 17, raising=False)
    monkeypatch.setattr(data.os, 'getuid', lambda: 1000, raising=False)
    class Peer:
        def getsockopt(self, *_): return struct.pack('3i', 1, 1000 if same_uid else 1001, 1)
    class Writer:
        def __init__(self): self.output = b''
        def get_extra_info(self, _): return Peer()
        def write(self, value): self.output += value
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): pass
    async def run():
        runtime = data.Runtime('test', 'a' * 64, startup())
        reader, writer = asyncio.StreamReader(), Writer()
        reader.feed_data(b'{"action":"observe"}\n')
        await runtime.connection(reader, writer)
        result = json.loads(writer.output)
        assert (result.get('status') == 'closed') == same_uid
        if not same_uid: assert result == {'error': 'controller unavailable'}
    asyncio.run(run())


@pytest.mark.skipif(os.name != 'posix' or not hasattr(socket, 'SO_PEERCRED'), reason='Linux Unix peer credentials required')
def test_real_disposable_unix_controller():
    async def run(path):
        runtime = data.Runtime('test', 'a' * 64, startup())
        server = await asyncio.start_unix_server(runtime.connection, path=str(path))
        try:
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(b'{"action":"observe"}\n')
            await writer.drain()
            value = json.loads(await asyncio.wait_for(reader.readline(), 3))
            assert value['boot_id'] == runtime.boot_id and value['status'] == 'closed'
            writer.close()
            await writer.wait_closed()
        finally:
            server.close()
            await server.wait_closed()
    # Linux sockaddr_un paths are short even when the checkout's pytest root is long.
    with tempfile.TemporaryDirectory(prefix='lw-ipc-', dir='/tmp') as directory:
        asyncio.run(run(os.path.join(directory, 'control.sock')))
