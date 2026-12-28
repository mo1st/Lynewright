"""Bounded HTTP/SSE data plane; no host runtime authority."""
from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
import re
import time
from urllib.parse import urlsplit
import httpx

_TOKEN = object()
_HEADER_TOKEN = re.compile(rb"^[!#$%&'*+.^_`|~0-9a-z-]+$")
_HOP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"proxy-connection", b"te", b"trailer", b"transfer-encoding", b"upgrade"}
_MAX_BODY = 1024 * 1024
_MAX_RESPONSE = 16 * 1024 * 1024
_MAX_PROBE_RESPONSE = 4096
_MAX_INITIALIZE_RESPONSE = 64 * 1024
_PROBE_CHUNK = 4096
_IDLE_TIMEOUT = 30
_RESPONSE_TIMEOUT = 120
_CLEANUP_TIMEOUT = 0.5
_API_PORT = 8000
_MCP_PORT = 8001

class _Refused(ValueError):
    def __init__(self, status):
        self.status = status


@dataclass(frozen=True)
class VerifiedTarget:
    installation: str
    generation: str
    api_id: str
    mcp_id: str
    api_ip: str
    mcp_ip: str
    origin: str
    binding_sha256: str
    database_identity_sha256: str
    stores_sha256: str
    verified_at: float
    _seal: object
    storage_identity_protocol: str = 'device-inode.v1'

    def __post_init__(self):
        if self._seal is not _TOKEN:
            raise ValueError('Verified target must come from managed observation')


def _client():
    return httpx.AsyncClient(trust_env=False, follow_redirects=False,
        timeout=httpx.Timeout(connect=3, read=30, write=15, pool=3), limits=httpx.Limits(max_connections=1, max_keepalive_connections=0))


def _headers(headers, *, request):
    if len(headers) > 64 or sum(len(k) + len(v) for k, v in headers) > 16384:
        raise _Refused(400) if request else ValueError('headers')
    normalized = []
    nominated = set()
    for name, value in headers:
        name = name.lower()
        if not _HEADER_TOKEN.fullmatch(name) or b'\r' in value or b'\n' in value or b'\x00' in value:
            raise _Refused(400) if request else ValueError('headers')
        if request and (name == b'forwarded' or name.startswith(b'x-forwarded-') or name in {b'x-real-ip', b'x-original-url', b'x-rewrite-url'}):
            raise _Refused(400)
        if request and (name == b'upgrade' or name.startswith(b'sec-websocket-')):
            raise _Refused(426)
        if name == b'connection':
            for token in value.lower().split(b','):
                token = token.strip()
                if not _HEADER_TOKEN.fullmatch(token):
                    raise _Refused(400) if request else ValueError('connection')
                if request and token == b'upgrade':
                    raise _Refused(426)
                nominated.add(token)
        normalized.append((name, value))
    return [(name, value) for name, value in normalized if name not in _HOP and name not in nominated]


def _route(path):
    if path == '/health' or path.startswith('/api/'):
        return 'api'
    if path == '/mcp' or path.startswith('/.well-known/') or path in {'/authorize', '/token', '/register', '/revoke'}:
        return 'mcp'
    return None


async def _reply(send, status):
    await send({'type': 'http.response.start', 'status': status, 'headers': [(b'cache-control', b'no-store'), (b'content-length', b'0')]})
    await send({'type': 'http.response.body', 'body': b'', 'more_body': False})


class Forwarder:
    def __init__(self, installation):
        self.installation = installation
        self._target = None
        self._admission_deadline = None
        self._tasks = set()
        self._cleanup_uncertain = False

    def _activate_verified(self, target):
        # No controller or public command calls this; future signed activation must do so.
        if not isinstance(target, VerifiedTarget) or target._seal is not _TOKEN or target.installation != self.installation or time.monotonic() - target.verified_at > 5:
            raise ValueError('Verified target unavailable')
        if self._tasks or self._target is not None or self._cleanup_uncertain:
            raise ValueError('Ingress already active')
        self._target = target

    def _renew_verified(self, target, deadline):
        # Durable admission only: refresh the same verified binding; never replaces a target.
        current = self._target
        if (not isinstance(target, VerifiedTarget) or target._seal is not _TOKEN or current is None
                or target.installation != self.installation or time.monotonic() - target.verified_at > 5
                or any(getattr(target, name) != getattr(current, name) for name in
                       ('generation', 'api_id', 'mcp_id', 'api_ip', 'mcp_ip', 'origin', 'binding_sha256',
                        'database_identity_sha256', 'stores_sha256', 'storage_identity_protocol'))):
            raise ValueError('Verified target unavailable')
        self._target = target
        self._admission_deadline = deadline

    def state(self):
        target = self._target
        return {'status': 'open' if target else 'closed',
                'active_target': None if target is None else {'generation_id': target.generation, 'binding_sha256': target.binding_sha256},
                'inflight': len(self._tasks), 'drain_verified': not self._tasks and not self._cleanup_uncertain}

    async def close(self):
        self._target = None
        self._admission_deadline = None
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            if pending:
                raise ValueError('Ingress drain unverified')
        if self._tasks or self._cleanup_uncertain:
            raise ValueError('Ingress drain unverified')

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            while True:
                event = await receive()
                if event['type'] == 'lifespan.startup':
                    await send({'type': 'lifespan.startup.complete'})
                elif event['type'] == 'lifespan.shutdown':
                    await self.close()
                    await send({'type': 'lifespan.shutdown.complete'})
                    return
        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        if scope['type'] != 'http':
            return
        target = self._target
        deadline = time.monotonic() + _RESPONSE_TIMEOUT
        original_send = send
        async def send(event):
            timeout = min(_IDLE_TIMEOUT, max(0, deadline - time.monotonic()))
            pending_send = asyncio.create_task(original_send(event))
            try:
                done, _ = await asyncio.wait({pending_send}, timeout=timeout)
                if not done:
                    if target is not None:
                        self._cleanup_uncertain = True
                    raise ConnectionError('downstream unavailable')
                pending_send.result()
            finally:
                if not pending_send.done():
                    pending_send.cancel()
                    pending_send.add_done_callback(_consume_result)
        if target is None or time.monotonic() - target.verified_at > 30 or (self._admission_deadline is not None and time.monotonic() >= self._admission_deadline):
            await _reply(send, 503)
            return
        if len(self._tasks) >= 16:
            await _reply(send, 503)
            return
        task = asyncio.current_task()
        self._tasks.add(task)
        response = client = watcher = None
        started = False
        try:
            if scope.get('method') not in {'GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'}:
                await _reply(send, 405)
                return
            raw_path = scope.get('raw_path', b'')
            query = scope.get('query_string', b'')
            if (not raw_path.startswith(b'/') or len(raw_path) > 4096 or len(query) > 4096 or b'\\' in raw_path
                    or any(c < 33 or c > 126 for c in raw_path + query) or b'?' in raw_path or b'#' in raw_path or b'#' in query
                    or any(x in raw_path.lower() for x in (b'%2f', b'%5c', b'%2e', b'%00', b'%0d', b'%0a'))
                    or any(part in {'.', '..'} for part in scope['path'].split('/'))):
                raise _Refused(400)
            role = _route(scope['path'])
            if role is None:
                await _reply(send, 404)
                return
            headers = _headers(scope['headers'], request=True)
            host = [value for name, value in headers if name == b'host']
            expected_host = urlsplit(target.origin).netloc.lower().encode('ascii')
            if len(host) != 1 or host[0].lower() != expected_host:
                raise _Refused(400)
            lengths = [value for name, value in headers if name == b'content-length']
            if len(lengths) > 1 or (lengths and not lengths[0].isdigit()):
                raise _Refused(400)
            if lengths and int(lengths[0]) > _MAX_BODY:
                raise _Refused(413)
            body = bytearray()
            deadline = time.monotonic() + 30
            while True:
                event = await asyncio.wait_for(receive(), timeout=max(0.001, deadline - time.monotonic()))
                if event['type'] == 'http.disconnect':
                    return
                if event['type'] != 'http.request':
                    raise ValueError('request')
                body.extend(event.get('body', b''))
                if len(body) > _MAX_BODY:
                    await _reply(send, 413)
                    return
                if not event.get('more_body', False):
                    break
            if lengths and int(lengths[0]) != len(body):
                raise _Refused(400)
            address, port = (target.api_ip, _API_PORT) if role == 'api' else (target.mcp_ip, _MCP_PORT)
            url = 'http://' + address + ':' + str(port) + raw_path.decode('ascii') + (('?' + query.decode('ascii')) if query else '')
            client = _client()
            request = client.build_request(scope['method'], url, headers=headers, content=bytes(body))
            response = await client.send(request, stream=True)
            response_headers = _headers(response.headers.raw, request=False)
            lengths = [value for name, value in response_headers if name == b'content-length']
            if len(lengths) > 1 or (lengths and (not lengths[0].isdigit() or int(lengths[0]) > _MAX_RESPONSE)):
                raise ValueError('upstream length')
            await send({'type': 'http.response.start', 'status': response.status_code, 'headers': response_headers})
            started = True
            async def disconnected():
                while True:
                    event = await receive()
                    if event['type'] == 'http.disconnect':
                        return
            watcher = asyncio.create_task(disconnected())
            stream = response.aiter_raw().__aiter__()
            total = 0
            while True:
                chunk_task = asyncio.create_task(stream.__anext__())
                try:
                    done, _ = await asyncio.wait({chunk_task, watcher}, timeout=min(_IDLE_TIMEOUT, max(0, deadline - time.monotonic())), return_when=asyncio.FIRST_COMPLETED)
                    if watcher in done or not done:
                        raise ConnectionError('stream ended')
                    try:
                        chunk = chunk_task.result()
                    except StopAsyncIteration:
                        break
                    total += len(chunk)
                    if total > _MAX_RESPONSE:
                        raise ConnectionError('response limit')
                    await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})
                finally:
                    if not chunk_task.done():
                        chunk_task.cancel()
                        done, _ = await asyncio.wait({chunk_task}, timeout=_CLEANUP_TIMEOUT)
                        if not done:
                            self._cleanup_uncertain = True
                            chunk_task.add_done_callback(_consume_result)
            await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
        except asyncio.CancelledError:
            raise
        except _Refused as exc:
            if not started:
                await _reply(send, exc.status)
            else:
                raise
        except (ValueError, UnicodeError, httpx.HTTPError, asyncio.TimeoutError, ConnectionError, OSError):
            if not started:
                await _reply(send, 502)
            else:
                raise ConnectionError('forwarding unavailable') from None
        finally:
            try:
                if watcher is not None:
                    watcher.cancel()
                    await self._cleanup(watcher)
                for resource in (response, client):
                    if resource is not None:
                        try:
                            await self._cleanup(asyncio.create_task(resource.aclose()))
                        except BaseException:
                            self._cleanup_uncertain = True
            finally:
                self._tasks.discard(task)

    async def _cleanup(self, task):
        try:
            done, _ = await asyncio.wait({task}, timeout=_CLEANUP_TIMEOUT)
            if not done:
                self._cleanup_uncertain = True
            elif not task.cancelled():
                task.result()
        except BaseException:
            self._cleanup_uncertain = True
        finally:
            if not task.done():
                task.cancel()
                task.add_done_callback(_consume_result)


def _consume_result(task):
    if not task.cancelled():
        task.exception()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _parse_response(raw, content_type):
    text = raw.decode("utf-8")
    if "text/event-stream" in content_type.lower():
        for event in text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in event.splitlines() if line.startswith("data:"))
            if data:
                try:
                    value = json.loads(data)
                except ValueError:
                    continue
                if isinstance(value, dict) and ("result" in value or "error" in value):
                    return value
        raise ValueError("MCP event unavailable")
    if "application/json" not in content_type.lower():
        raise ValueError("MCP content unavailable")
    return json.loads(text)


def _exchange(client):
    async def exchange(method, url, *, response_limit=_MAX_PROBE_RESPONSE, **kwargs):
        async with client.stream(method, url, **kwargs) as response:
            raw = bytearray()
            async for part in response.aiter_bytes(chunk_size=_PROBE_CHUNK):
                if len(raw) + len(part) > response_limit:
                    raise ValueError('response limit')
                raw.extend(part)
            return response.status_code, response.headers, bytes(raw)
    return exchange


async def probe_identity(target, key):
    """HMAC readiness and store identity of both roles; no bearer credential."""
    async with _client() as client:
        await _identity(target, key, _exchange(client))


async def _identity(target, key, exchange):
    host = urlsplit(target.origin).netloc
    for role, ip, port in (('api', target.api_ip, _API_PORT), ('mcp', target.mcp_ip, _MCP_PORT)):
        nonce = secrets.token_hex(32)
        signature = hmac.new(key, (role + ':' + nonce).encode(), hashlib.sha256).hexdigest()
        status, _, body = await asyncio.wait_for(exchange('GET', f'http://{ip}:{port}/health/managed-readiness', headers={
            'host': host, 'x-lynewright-readiness-nonce': nonce, 'x-lynewright-readiness-mac': signature}), 5)
        result = json.loads(body)
        mac = result.pop('response_mac', '')
        expected_protocol = ('lynewright.managed-readiness.v2'
            if target.storage_identity_protocol == 'lynewright.ext4-storage-object.v2'
            else 'lynewright.managed-readiness.v1')
        if (status != 200 or not isinstance(mac, str) or not hmac.compare_digest(mac, hmac.new(key, canonical(result), hashlib.sha256).hexdigest())
                or result.get('protocol') != expected_protocol or result.get('role') != role
                or result.get('nonce') != nonce or result.get('database_identity_sha256') != target.database_identity_sha256
                or result.get('database_path_sha256') != hashlib.sha256(b'/data/lynewright.sqlite3').hexdigest()
                or result.get('media_path_sha256') != hashlib.sha256(b'/data/media').hexdigest()
                or result.get('packages_path_sha256') != hashlib.sha256(b'/packages/packages').hexdigest()
                or hashlib.sha256(canonical({k: result[k] for k in ('media_identity_sha256', 'packages_identity_sha256')})).hexdigest() != target.stores_sha256):
            raise ValueError('identity')


async def probe(target, key, token):
    host = urlsplit(target.origin).netloc
    async with _client() as client:
        exchange = _exchange(client)
        await _identity(target, key, exchange)
        headers = {'host': host, 'authorization': 'Bearer ' + token.decode('ascii'),
                   'accept': 'application/json, text/event-stream', 'content-type': 'application/json'}
        endpoint = f'http://{target.mcp_ip}:{_MCP_PORT}/mcp'
        async def rpc(payload, *, response_limit=_MAX_PROBE_RESPONSE):
            status, response_headers, body = await asyncio.wait_for(
                exchange('POST', endpoint, response_limit=response_limit, headers=headers, json=payload), 5)
            if not 200 <= status < 300:
                raise ValueError('mcp authentication')
            if 'id' not in payload:
                if status not in (202, 204) or body:
                    raise ValueError('mcp notification')
                return None, response_headers
            value = _parse_response(body, response_headers.get('content-type', ''))
            if value.get('jsonrpc') != '2.0' or value.get('id') != payload['id'] or not isinstance(value.get('result'), dict) or 'error' in value:
                raise ValueError('mcp protocol')
            return value['result'], response_headers
        result, response_headers = await rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'Lynewright', 'version': '0.1.0'}}},
            response_limit=_MAX_INITIALIZE_RESPONSE)
        if result.get('protocolVersion') != '2025-06-18' or result.get('serverInfo', {}).get('name') != 'Lynewright':
            raise ValueError('mcp identity')
        session = response_headers.get('mcp-session-id', '')
        if session:
            if len(session) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in session):
                raise ValueError('mcp session')
            headers['mcp-session-id'] = session
        await rpc({'jsonrpc': '2.0', 'method': 'notifications/initialized', 'params': {}})
        result, _ = await rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'ping', 'params': {}})
        if result != {}:
            raise ValueError('mcp ping')
