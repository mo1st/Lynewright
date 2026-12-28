import hashlib
import hmac
import io
import json
import pathlib
import os
import builtins
import sys
from types import ModuleType, SimpleNamespace

import pytest
import httpx

from deployer.managed_generation_supervisor import _READINESS_PROBE


@pytest.mark.parametrize('role', ['api', 'mcp'])
@pytest.mark.parametrize('identity_protocol', ['device-inode.v1', 'lynewright.ext4-storage-object.v2'])
@pytest.mark.parametrize('failure', ['none', 'mac', 'nonce', 'store', 'auth', 'protocol', 'process', 'identity_only', 'identity_protocol'])
def test_fixed_probe_verifies_challenge_and_mcp_auth(monkeypatch, capsys, role, failure, identity_protocol):
    key, nonce, token = 'r' * 40, 'a' * 64, 'lwc_' + 't' * 40
    original_path = pathlib.Path
    class FakePath:
        def __init__(self, value): self.value = str(value)
        def resolve(self): return self
        def read_bytes(self):
            module = 'app.main:app' if role == 'api' else 'app.mcp_server:app'
            if failure == 'process': module = 'other:app'
            port = '8000' if role == 'api' else '8001'
            return ('/usr/local/bin/python\0/usr/local/bin/uvicorn\0' + module + '\0--host\0' + '0.0.0.0\0--port\0' + port + '\0').encode()
        def stat(self): return SimpleNamespace(st_dev=1, st_ino={'/data/lynewright.sqlite3': 2, '/data/media': 3, '/packages/packages': 4}[self.value])
        def is_dir(self): return True
        def __str__(self): return self.value
        def __eq__(self, other): return isinstance(other, FakePath) and self.value == other.value
    def identity(inode):
        object_id = {'device': 1, 'inode': inode} if identity_protocol == 'device-inode.v1' else {'filesystem_id': '1' * 16, 'inode': inode}
        return hashlib.sha256(json.dumps(object_id, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    protocol = 'lynewright.managed-readiness.v1' if identity_protocol == 'device-inode.v1' else 'lynewright.managed-readiness.v2'
    value = {'protocol': protocol, 'role': role, 'nonce': nonce,
             'database_path_sha256': hashlib.sha256(b'/data/lynewright.sqlite3').hexdigest(), 'database_identity_sha256': identity(2),
             'media_path_sha256': hashlib.sha256(b'/data/media').hexdigest(), 'media_identity_sha256': identity(3),
             'packages_path_sha256': hashlib.sha256(b'/packages/packages').hexdigest(), 'packages_identity_sha256': identity(4)}
    if failure == 'nonce': value['nonce'] = '0' * 64
    if failure == 'store': value['packages_identity_sha256'] = 'f' * 64
    if failure == 'identity_protocol': value['protocol'] = 'wrong-protocol'
    signature = hmac.new(key.encode(), json.dumps(value, sort_keys=True, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()
    value['response_mac'] = '0' * 64 if failure == 'mac' else signature
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_args): pass
        def read(self, _limit): return json.dumps(value).encode()
    class Opener:
        def open(self, request, timeout):
            assert request.get_header('X-lynewright-readiness-nonce') == nonce
            assert request.get_header('X-lynewright-readiness-mac') == hmac.new(key.encode(), (role + ':' + nonce).encode(), hashlib.sha256).hexdigest()
            return Response()
    module = ModuleType('app.services.mcp_client')
    class Client:
        def __init__(self, endpoint, supplied, **_kwargs):
            assert failure != 'identity_only'
            assert endpoint == 'http://127.0.0.1:8001/mcp' and supplied == token
        async def initialize(self):
            if failure == 'auth': raise ValueError('revoked')
            return {'protocolVersion': 'wrong' if failure == 'protocol' else '2025-06-18', 'serverInfo': {'name': 'Lynewright'}}
        async def ping(self): return {}
    module.MCPClient = Client
    storage = ModuleType('app.storage_identity')
    storage.identity_digest = lambda p: identity(p.stat().st_ino)
    with monkeypatch.context() as patch:
        import urllib.request
        original_open = builtins.open
        def fake_open(path, *args, **kwargs):
            if path == '/proc/1/cmdline':
                return io.BytesIO(FakePath(path).read_bytes())
            return original_open(path, *args, **kwargs)
        patch.setattr(builtins, 'open', fake_open)
        patch.setattr(urllib.request, 'build_opener', lambda *_args: Opener())
        patch.setattr(pathlib, 'Path', FakePath)
        patch.setattr(os, 'readlink', lambda _: '/usr/local/bin/python')
        patch.setattr(sys, 'stdin', io.StringIO(json.dumps({'role': role, 'nonce': nonce, 'key': key, 'token': token,
            'identity_only': failure == 'identity_only', 'storage_identity_protocol': identity_protocol})))
        patch.setitem(sys.modules, 'app', ModuleType('app'))
        patch.setitem(sys.modules, 'app.services', ModuleType('app.services'))
        patch.setitem(sys.modules, 'app.services.mcp_client', module)
        patch.setitem(sys.modules, 'app.storage_identity', storage)
        if failure in {'mac', 'nonce', 'store', 'process', 'identity_protocol'} or (role == 'mcp' and failure in {'auth', 'protocol'}):
            with pytest.raises(ValueError):
                exec(_READINESS_PROBE, {})
        else:
            exec(_READINESS_PROBE, {})
            output = json.loads(capsys.readouterr().out)
            assert output['role'] == role and output['nonce'] == nonce and output['mcp_authenticated'] is (role == 'mcp' and failure != 'identity_only')
            assert key not in repr(output) and token not in repr(output)
    assert pathlib.Path is original_path
