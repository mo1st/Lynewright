"""Exercise the shipped stdin client against the resident Unix-socket handler."""
import asyncio
import json
from pathlib import Path
import socket
import stat
import subprocess
import sys

import pytest

from deployer import managed_ingress_data as data
from deployer import managed_ingress_activation as host_activation
from deployer import managed_generation_supervisor as supervisor
from deployer.test_managed_ingress_activation_host import approve, environment
from deployer.test_managed_ingress_launcher import ingress_host
from deployer.test_managed_generation_supervisor import host


@pytest.mark.skipif(not (sys.platform.startswith('linux') and hasattr(socket, 'SO_PEERCRED')),
                    reason='requires Linux Unix-socket peer credentials')
def test_host_activation_uses_shipped_client_and_resident_socket_handler(environment, monkeypatch):
    runtime, _, _, _, _, _, loop = environment
    path = data._SOCKET
    if path.parent.exists():
        pytest.skip('fixed controller socket directory already exists')

    async def start_server():
        path.parent.mkdir(mode=0o700)
        server = await asyncio.start_unix_server(runtime.connection, path=str(path), limit=16385, backlog=16)
        path.chmod(0o600)
        return server

    server = asyncio.run_coroutine_threadsafe(start_server(), loop).result(5)
    client = Path(data.__file__).with_name('managed_ingress_control_client.py')
    calls = []

    def execute(args, payload, **kwargs):
        calls.append(json.loads(payload)['action'])
        return subprocess.run([sys.executable, '-I', str(client)], input=payload, capture_output=True,
                              timeout=kwargs.get('timeout', 40), check=False)

    monkeypatch.setattr(supervisor, '_bounded_probe', execute)
    try:
        pending = approve(environment)
        result = host_activation.apply('test', 'g1', pending['id'])
        live = runtime.observe()
        assert result['status'] == 'confirmed'
        assert result['evidence']['phase'] == 'active'
        assert live['status'] == 'open'
        assert live['last_activation']['id'] == pending['id']
        assert calls.count('activate') == 1
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    finally:
        async def stop_server():
            server.close()
            await server.wait_closed()
        asyncio.run_coroutine_threadsafe(stop_server(), loop).result(5)
        path.unlink(missing_ok=True)
        path.parent.rmdir()
