import asyncio
from dataclasses import replace
import hashlib
import hmac
import json

import pytest

from deployer import managed_ingress_forwarding as forwarding
from deployer import managed_ingress_engine as engine
from deployer.management_journal import canonical
from deployer.test_managed_ingress_forwarding import target, host


@pytest.mark.parametrize('failure', ['none', 'large_initialize_sse', 'oversized_initialize', 'oversized_identity',
                                    'oversized_ping', 'mac', 'role', 'state', 'auth', 'protocol', 'unreachable', 'changed'])
@pytest.mark.parametrize('storage_protocol', ['device-inode.v1', 'lynewright.ext4-storage-object.v2'])
def test_ingress_transport_proves_challenge_and_authenticated_mcp(target, host, monkeypatch, failure, storage_protocol):
    async def run():
        root, _, config = host[:3]
        token = b'lw-token-' + b't' * 40
        (root / 'test.g1.mcp-token').write_bytes(token)
        key = config['LYNEWRIGHT_MANAGED_READINESS_KEY'].encode()
        identities = {'media_identity_sha256': 'a' * 64, 'packages_identity_sha256': 'b' * 64}
        current = replace(target, api_ip='127.0.0.1', mcp_ip='127.0.0.1',
                          stores_sha256=hashlib.sha256(canonical(identities)).hexdigest(),
                          storage_identity_protocol=storage_protocol)
        token_protocols = []
        from deployer import managed_readiness_provision as provision
        monkeypatch.setattr(provision, '_token_identity', lambda _path, protocol='device-inode.v1':
            token_protocols.append(protocol) or 'f' * 64)
        calls = []
        def inspected(*_):
            calls.append(1)
            return replace(current, binding_sha256='f' * 64) if failure == 'changed' and len(calls) > 1 else current
        monkeypatch.setattr(forwarding, 'verified_target', inspected)
        methods = []
        async def handler(reader, writer, role):
            try:
                header = await reader.readuntil(b'\r\n\r\n')
                lines = header.decode('ascii').split('\r\n')
                method, path, _ = lines[0].split(' ')
                headers = dict(line.split(': ', 1) for line in lines[1:] if ': ' in line)
                headers = {k.lower(): v for k, v in headers.items()}
                body = await reader.readexactly(int(headers.get('content-length', '0')))
                assert headers.get('host') == 'example.test'
                status = 200
                extra = ''
                content_type = 'application/json'
                if path == '/health/managed-readiness':
                    nonce = headers['x-lynewright-readiness-nonce']
                    assert headers['x-lynewright-readiness-mac'] == hmac.new(key, (role + ':' + nonce).encode(), hashlib.sha256).hexdigest()
                    body_protocol = ('lynewright.managed-readiness.v2'
                        if storage_protocol == 'lynewright.ext4-storage-object.v2' else 'lynewright.managed-readiness.v1')
                    if failure == 'protocol':
                        body_protocol = ('lynewright.managed-readiness.v1' if body_protocol.endswith('.v2')
                                         else 'lynewright.managed-readiness.v2')
                    data = {'protocol': body_protocol, 'role': 'bad' if failure == 'role' else role,
                            'nonce': nonce, 'database_path_sha256': hashlib.sha256(b'/data/lynewright.sqlite3').hexdigest(),
                            'database_identity_sha256': 'f' * 64 if failure == 'state' else current.database_identity_sha256,
                            'media_path_sha256': hashlib.sha256(b'/data/media').hexdigest(),
                            'packages_path_sha256': hashlib.sha256(b'/packages/packages').hexdigest(), **identities}
                    if failure == 'oversized_identity' and role == 'api':
                        data['padding'] = 'x' * 5000
                    data['response_mac'] = '0' * 64 if failure == 'mac' else hmac.new(key, canonical(data), hashlib.sha256).hexdigest()
                else:
                    assert method == 'POST' and path == '/mcp'
                    payload = json.loads(body)
                    methods.append(payload['method'])
                    if payload['method'] == 'initialize':
                        assert 'mcp-session-id' not in headers
                    else:
                        assert headers.get('mcp-session-id') == 'local-session'
                    if headers.get('authorization') != 'Bearer ' + token.decode() or failure == 'auth':
                        status, data = 401, {}
                    elif payload['method'] == 'notifications/initialized':
                        status, data = 202, None
                    else:
                        result = ({'protocolVersion': 'wrong' if failure == 'protocol' else '2025-06-18',
                                   'serverInfo': {'name': 'Lynewright'}} if payload['method'] == 'initialize' else {})
                        if payload['method'] == 'initialize' and failure in {'large_initialize_sse', 'oversized_initialize'}:
                            result['instructions'] = 'x' * (3947 if failure == 'large_initialize_sse' else 65500)
                        data = {'jsonrpc': '2.0', 'id': payload['id'], 'result': result}
                        extra = 'mcp-session-id: local-session\r\n'
                        if payload['method'] == 'initialize' and failure == 'large_initialize_sse':
                            content_type = 'text/event-stream'
                        if payload['method'] == 'ping' and failure == 'oversized_ping':
                            data = {'jsonrpc': '2.0', 'id': payload['id'], 'result': {}}
                raw = b'' if data is None else json.dumps(data).encode()
                if failure == 'large_initialize_sse' and path == '/mcp' and methods[-1] == 'initialize':
                    raw = b'event: message\ndata: ' + raw + b'\n\n'
                elif failure == 'oversized_ping' and path == '/mcp' and methods[-1] == 'ping':
                    raw += b' ' * 4096
                writer.write(f'HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\n{extra}Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n'.encode() + raw)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        api = await asyncio.start_server(lambda r, w: handler(r, w, 'api'), '127.0.0.1', 0)
        mcp = await asyncio.start_server(lambda r, w: handler(r, w, 'mcp'), '127.0.0.1', 0)
        monkeypatch.setattr(engine, '_API_PORT', api.sockets[0].getsockname()[1])
        monkeypatch.setattr(engine, '_MCP_PORT', mcp.sockets[0].getsockname()[1])
        try:
            if failure == 'unreachable':
                api.close()
                await api.wait_closed()
            result = await forwarding.verify_forwarding_transport('test', 'g1')
            assert result['status'] == ('verified' if failure in {'none', 'large_initialize_sse'} else 'unsupported')
            assert result['activation_authorized'] is False and token.decode() not in repr(result)
            if failure in {'none', 'large_initialize_sse'}:
                assert methods == ['initialize', 'notifications/initialized', 'ping']
            assert token_protocols and set(token_protocols) == {storage_protocol}
        finally:
            api.close()
            mcp.close()
            await api.wait_closed()
            await mcp.wait_closed()
    asyncio.run(run())
