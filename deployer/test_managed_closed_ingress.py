import asyncio
import json
import os
import socket
import struct
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
import httpx
import uvicorn

from deployer import managed_closed_ingress as module
from deployer import managed_ingress_engine as engine
from deployer.test_managed_ingress_forwarding import target, host, scope

UID = os.getuid() if hasattr(os, 'getuid') else 1000  # real owner on POSIX, so ancestry checks see actual files


@pytest.fixture
def ingress(tmp_path, monkeypatch):
    root = tmp_path / 'ingress-private'
    root.mkdir()
    config = {'installation_id': 'test', 'host': '127.0.0.1', 'port': 8765}
    monkeypatch.setattr(module, '_runtime', lambda _: (config, root))
    monkeypatch.setattr(os, 'getuid', lambda: UID, raising=False)
    return module.ClosedIngress('test', config, root), root


def test_closed_listener_rejects_all_data_without_echo(ingress):
    instance, _ = ingress
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=instance.forwarder), base_url='http://example.test') as client:
            for method, path in [('GET', '/api/auth/me'), ('POST', '/mcp')]:
                response = await client.request(method, path, headers={'authorization': 'Bearer private'})
                assert response.status_code == 503 and response.content == b''
    asyncio.run(check())
    assert instance.observe()['status'] == 'closed' and instance.observe()['active_target'] is None


def test_closed_asgi_listener_on_disposable_loopback(ingress):
    instance, _ = ingress
    async def check():
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(instance.forwarder, http='h11', ws='none', proxy_headers=False,
                                               access_log=False, log_config=None))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(.01)
            assert server.started
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(f'http://127.0.0.1:{port}/mcp', headers={'authorization': 'Bearer private'})
                assert response.status_code == 503 and response.content == b''
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            listener.close()
    asyncio.run(check())


def test_close_cas_concurrency_and_duplicate(ingress):
    instance, _ = ingress
    async def check():
        revision = instance.revision
        first, second = await asyncio.gather(instance.close('a' * 32, revision), instance.close('b' * 32, revision), return_exceptions=True)
        successful = first if isinstance(first, dict) else second
        assert isinstance(first, ValueError) != isinstance(second, ValueError)
        assert successful['status'] == 'closed' and successful['revision'] == revision + 1
        operation = 'a' * 32 if isinstance(first, dict) else 'b' * 32
        assert await instance.close(operation, revision) == successful
        with pytest.raises(ValueError):
            await instance.close(operation, revision + 1)
    asyncio.run(check())


def test_rejected_close_never_drains_active_stream(ingress, target, monkeypatch):
    instance, root = ingress
    async def check():
        first = asyncio.Event()
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: first\n\n'
                await asyncio.Event().wait()
        async def upstream(_): return httpx.Response(200, stream=Stream())
        monkeypatch.setattr(engine, '_client', lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
        instance.forwarder._activate_verified(target)
        queue = asyncio.Queue()
        await queue.put({'type': 'http.request', 'body': b''})
        async def send(event):
            if event.get('body'): first.set()
        task = asyncio.create_task(instance.forwarder(scope(), queue.get, send))
        await asyncio.wait_for(first.wait(), 2)
        revision = instance.revision
        with pytest.raises(ValueError): await instance.close('a' * 32, revision + 1)
        with module.closing(module._database(root)) as db:
            db.execute("INSERT INTO ingress_closes VALUES(?,?,?,?,?)", ('b' * 32, 'other', 1, 2, 'completed'))
        with pytest.raises(ValueError): await instance.close('b' * 32, revision)
        with module.closing(module._database(root)) as db:
            for i in range(1023):
                db.execute("INSERT INTO ingress_closes VALUES(?,?,?,?,?)", (f'{i:032x}', 'other', 1, 2, 'completed'))
        with pytest.raises(ValueError): await instance.close('c' * 32, revision)
        assert not task.done() and instance.revision == revision and instance.forwarder.state()['status'] == 'open'
        with module.closing(module._database(root)) as db:
            db.execute("DELETE FROM ingress_closes WHERE installation='other'")
        receipt = await instance.close('c' * 32, revision)
        await asyncio.gather(task, return_exceptions=True)
        assert receipt['last_close']['phase'] == 'completed' and receipt['drain_verified']
        assert await instance.close('c' * 32, revision) == receipt
    asyncio.run(check())


def test_interrupted_drain_is_uncertain_and_never_replayed(ingress, monkeypatch):
    instance, root = ingress
    async def broken():
        assert instance.observe()['last_close']['phase'] == 'draining'
        raise RuntimeError('lost drain')
    monkeypatch.setattr(instance.forwarder, 'close', broken)
    revision = instance.revision
    with pytest.raises(RuntimeError):
        asyncio.run(instance.close('f' * 32, revision))
    assert instance.observe()['last_close']['phase'] == 'uncertain'
    with pytest.raises(ValueError):
        asyncio.run(instance.close('f' * 32, revision))
    restarted = module.ClosedIngress('test', instance.config, root)
    assert restarted.observe()['last_close']['phase'] == 'uncertain'


def test_startup_marks_reserved_effect_uncertain(ingress):
    instance, root = ingress
    with module.closing(module._database(root)) as db:
        db.execute("INSERT INTO ingress_closes VALUES(?,?,?,?,?)", ('e' * 32, 'test', instance.revision, instance.revision + 1, 'reserved'))
        db.execute('UPDATE ingress_state SET revision=? WHERE installation=?', (instance.revision + 1, 'test'))
    restarted = module.ClosedIngress('test', instance.config, root)
    assert restarted.observe()['last_close']['phase'] == 'uncertain'
    with pytest.raises(ValueError):
        asyncio.run(restarted.close('e' * 32, instance.revision))


def test_restart_reconciles_committed_revision_as_closed(ingress):
    instance, root = ingress
    previous = instance.revision
    asyncio.run(instance.close('c' * 32, previous))
    restarted = module.ClosedIngress('test', instance.config, root)
    assert restarted.observe()['status'] == 'closed'
    assert restarted.revision == previous + 2 and restarted.boot_id != instance.boot_id
    with pytest.raises(ValueError):
        asyncio.run(restarted.close('c' * 32, previous))


def test_committed_but_unacknowledged_close_never_opens(ingress, monkeypatch):
    instance, root = ingress
    original = module._database
    class Interrupted:
        def __init__(self): self.db = original(root)
        def execute(self, *args): return self.db.execute(*args)
        def commit(self):
            self.db.commit()
            raise RuntimeError('lost acknowledgement')
        def rollback(self): self.db.rollback()
        def close(self): self.db.close()
    monkeypatch.setattr(module, '_database', lambda _: Interrupted())
    with pytest.raises(RuntimeError):
        asyncio.run(instance.close('d' * 32, instance.revision))
    assert instance.observe()['status'] == 'closed'
    monkeypatch.setattr(module, '_database', original)
    restarted = module.ClosedIngress('test', instance.config, root)
    assert restarted.observe()['status'] == 'closed' and restarted.revision > instance.revision
    with pytest.raises(ValueError):
        asyncio.run(restarted.close('d' * 32, instance.revision))


def test_changed_bootstrap_refuses_controller_mutation(ingress, monkeypatch):
    instance, root = ingress
    monkeypatch.setattr(module, '_runtime', lambda _: ({**instance.config, 'port': 9999}, root))
    with pytest.raises(ValueError, match='configuration'):
        asyncio.run(instance.close('e' * 32, instance.revision))
    assert instance.observe()['status'] == 'closed'


@pytest.mark.parametrize('uid,message,allowed', [
    (UID, {'action': 'observe'}, True),
    (UID + 1, {'action': 'observe'}, False),
    (UID, {'action': 'open', 'target': 'http://example.test'}, False),
    (UID, {'action': 'close', 'operation_id': 'bad', 'expected_revision': 1}, False),
])
def test_controller_is_local_uid_authenticated_and_has_no_open(ingress, monkeypatch, uid, message, allowed):
    instance, _ = ingress
    monkeypatch.setattr(socket, 'SO_PEERCRED', 17, raising=False)
    class Peer:
        def getsockopt(self, *_args): return struct.pack('3i', 42, uid, 42)
    class Writer:
        def __init__(self): self.output = b''
        def get_extra_info(self, _name): return Peer()
        def write(self, data): self.output += data
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): pass
    async def check():
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(message).encode() + b'\n')
        reader.feed_eof()
        writer = Writer()
        await instance.controller_connection(reader, writer)
        return json.loads(writer.output)
    result = asyncio.run(check())
    assert (result.get('status') == 'closed') is allowed
    if not allowed:
        assert result == {'error': 'controller unavailable'}


def test_bootstrap_pins_listener_registration_and_source(tmp_path, monkeypatch):
    registration = {'installation_id': 'test', 'runtime_uid': 1234, 'runtime_account': 'lynewright'}
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    monkeypatch.setattr(module, '_root_directory', lambda _: None)
    monkeypatch.setattr(module, '_sync_directory', lambda _: None)
    monkeypatch.setattr(module, '_root_file', lambda path, limit: path.read_bytes())
    monkeypatch.setattr(module, 'read_registration', lambda _: registration)
    monkeypatch.setattr(os, 'geteuid', lambda: 0, raising=False)
    record = module.bootstrap('test', 8765)
    assert module._bootstrap('test') == record and record['host'] == '127.0.0.1'
    with pytest.raises(FileExistsError):
        module.bootstrap('test', 8765)
    registration['runtime_uid'] = 9999
    with pytest.raises(ValueError, match='changed'):
        module._bootstrap('test')


def test_entrypoint_requires_isolated_python(monkeypatch):
    monkeypatch.setattr(module.sys, 'flags', SimpleNamespace(isolated=0))
    with pytest.raises(SystemExit, match='isolated'):
        module.main()


@pytest.mark.parametrize('uid', [UID, UID + 1])
def test_fixed_controller_client_verifies_socket_and_peer(ingress, monkeypatch, uid):
    instance, root = ingress
    monkeypatch.setattr(socket, 'SO_PEERCRED', 17, raising=False)
    original = Path.lstat
    def lstat(path):
        if path == root / 'test.ingress.sock':
            return SimpleNamespace(st_mode=stat.S_IFSOCK | 0o600, st_uid=UID, st_dev=1, st_ino=2)
        return original(path)
    monkeypatch.setattr(Path, 'lstat', lstat)
    class Peer:
        def getsockopt(self, *_args): return struct.pack('3i', 42, uid, 42)
    class Writer:
        def get_extra_info(self, _name): return Peer()
        def write(self, _data): pass
        async def drain(self): pass
        def close(self): pass
        async def wait_closed(self): pass
    async def connect(_path, **_kwargs):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(instance.observe()).encode() + b'\n')
        reader.feed_eof()
        return reader, Writer()
    monkeypatch.setattr(asyncio, 'open_unix_connection', connect, raising=False)
    if uid == UID:
        assert asyncio.run(module.control('test', 'observe'))['status'] == 'closed'
    else:
        with pytest.raises(ValueError, match='identity'):
            asyncio.run(module.control('test', 'observe'))
