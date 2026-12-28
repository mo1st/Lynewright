import asyncio

import httpx
import pytest

from deployer import managed_ingress_forwarding as forwarding
from deployer import managed_ingress_engine as engine
from deployer import managed_generation_supervisor as supervisor
from deployer.test_managed_generation_supervisor import host


@pytest.fixture
def target(host, monkeypatch):
    supervisor.launch('test', 'g1')
    members = supervisor.observe('test', 'g1')['members']
    monkeypatch.setattr(supervisor, 'readiness', lambda *_: {
        'status': 'ready', 'cutover_authorized': False, 'members': members,
        'database_identity_sha256': 'd' * 64, 'stores_sha256': 'e' * 64})
    return forwarding.verified_target('test', 'g1')


def scope(path='/mcp', headers=None):
    return {'type': 'http', 'method': 'GET', 'path': path, 'raw_path': path.encode(), 'query_string': b'',
            'headers': headers or [(b'host', b'example.test')]}


async def request(app, request_scope):
    queue = asyncio.Queue()
    await queue.put({'type': 'http.request', 'body': b'', 'more_body': False})
    output = []
    async def send(event): output.append(event)
    await app(request_scope, queue.get, send)
    return output


def test_private_routes_headers_and_closed_default(target, monkeypatch):
    seen = []
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'ok'
    async def upstream(req):
        seen.append(req)
        return httpx.Response(200, headers=[('connection', 'x-remove'), ('x-remove', 'secret'),
                                           ('set-cookie', 'one=1'), ('set-cookie', 'two=2')], stream=Stream())
    monkeypatch.setattr(engine, '_client', lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    async def run():
        app = forwarding.Forwarder('test')
        assert (await request(app, scope()))[0]['status'] == 503
        app._activate_verified(target)
        headers = [(b'host', b'example.test'), (b'authorization', b'Bearer private'),
                   (b'cookie', b'a=b'), (b'connection', b'x-remove'), (b'x-remove', b'ignored')]
        result = await request(app, scope('/api/test', headers))
        assert result[0]['status'] == 200
        assert [v for k, v in result[0]['headers'] if k == b'set-cookie'] == [b'one=1', b'two=2']
        assert b'x-remove' not in dict(result[0]['headers'])
        assert seen[0].url.host == target.api_ip and seen[0].headers['authorization'] == 'Bearer private'
        assert seen[0].headers['cookie'] == 'a=b' and 'x-remove' not in seen[0].headers
        assert (await request(app, scope('/mcp')))[0]['status'] == 200
        assert seen[-1].url.host == target.mcp_ip
        assert (await request(app, scope('/elsewhere')))[0]['status'] == 404
        assert (await request(app, scope('/mcp', [(b'host', b'example.test'), (b'x-forwarded-for', b'1.2.3.4')])))[0]['status'] == 400
        assert (await request(app, scope('/mcp', [(b'host', b'example.test'), (b'upgrade', b'websocket')])))[0]['status'] == 426
        assert (await request(app, scope('/mcp', [(b'host', b'other.test')])))[0]['status'] == 400
        await app.close()
        assert (await request(app, scope()))[0]['status'] == 503
    asyncio.run(run())


def test_streams_incrementally_and_close_cancels(target, monkeypatch):
    async def run():
        first, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: first\n\n'
                await release.wait()
                yield b'data: second\n\n'
            async def aclose(self): closed.set()
        async def upstream(_): return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Stream())
        monkeypatch.setattr(engine, '_client', lambda: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
        app = forwarding.Forwarder('test')
        app._activate_verified(target)
        queue = asyncio.Queue()
        await queue.put({'type': 'http.request', 'body': b'', 'more_body': False})
        output = []
        async def send(event):
            output.append(event)
            if event.get('body') == b'data: first\n\n': first.set()
        task = asyncio.create_task(app(scope(), queue.get, send))
        await asyncio.wait_for(first.wait(), 2)
        assert not task.done() and app.state()['inflight'] == 1
        await app.close()
        await asyncio.gather(task, return_exceptions=True)
        assert closed.is_set() and app.state()['inflight'] == 0 and app.state()['status'] == 'closed'
        assert (await request(app, scope()))[0]['status'] == 503
    asyncio.run(run())


def test_generation_change_denied(host, monkeypatch):
    supervisor.launch('test', 'g1')
    members = supervisor.observe('test', 'g1')['members']
    host[5]['a' * 64]['HostConfig']['Privileged'] = True
    monkeypatch.setattr(supervisor, 'readiness', lambda *_: {'status': 'ready', 'cutover_authorized': False, 'members': members})
    with pytest.raises(ValueError):
        forwarding.verified_target('test', 'g1')


@pytest.mark.parametrize('failure', ['response', 'client', 'stall', 'downstream'])
def test_cleanup_failure_is_bounded_and_drain_is_uncertain(target, monkeypatch, failure):
    async def run():
        closed = []
        monkeypatch.setattr(engine, '_CLEANUP_TIMEOUT', .03)
        monkeypatch.setattr(engine, '_IDLE_TIMEOUT', .03)
        class Response:
            headers = httpx.Headers()
            status_code = 200
            async def aiter_raw(self):
                yield b'hello'
            async def aclose(self):
                closed.append('response')
                if failure == 'response': raise RuntimeError('private')
                if failure == 'stall': await asyncio.Event().wait()
        class Client:
            def build_request(self, *args, **kwargs): return None
            async def send(self, *_args, **_kwargs): return Response()
            async def aclose(self):
                closed.append('client')
                if failure == 'client': raise RuntimeError('private')
        monkeypatch.setattr(engine, '_client', Client)
        app = forwarding.Forwarder('test')
        app._activate_verified(target)
        queue = asyncio.Queue()
        await queue.put({'type': 'http.request', 'body': b'', 'more_body': False})
        async def send(event):
            if failure == 'downstream' and event['type'] == 'http.response.body':
                await asyncio.Event().wait()
        task = asyncio.create_task(app(scope(), queue.get, send))
        result = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        if failure == 'downstream': assert isinstance(result[0], ConnectionError)
        assert closed == ['response', 'client']
        assert app.state()['inflight'] == 0 and not app.state()['drain_verified']
        with pytest.raises(ValueError, match='drain unverified'):
            await app.close()
    asyncio.run(run())
