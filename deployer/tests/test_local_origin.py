import ssl
from types import SimpleNamespace

import pytest

from deployer.bridge import LocalOriginHTTPSConnection


def test_local_control_plane_keeps_tls_hostname_verification(monkeypatch):
    connection=LocalOriginHTTPSConnection('app.example.test',timeout=145)
    assert connection._context.check_hostname
    assert connection._context.verify_mode==ssl.CERT_REQUIRED
    calls=[]
    sock=SimpleNamespace(close=lambda:calls.append('closed'))
    monkeypatch.setattr('deployer.bridge.socket.create_connection',lambda address,*a:calls.append(address) or sock)
    connection._context=SimpleNamespace(wrap_socket=lambda raw,**kwargs:calls.append(kwargs) or raw)
    connection.connect()
    assert calls==[('127.0.0.1',443),{'server_hostname':'app.example.test'}]


def test_local_control_plane_refuses_proxy_tunnels(monkeypatch):
    connection=LocalOriginHTTPSConnection('app.example.test')
    connection._tunnel_host='other.example.test'
    with pytest.raises(OSError,match='cannot use a tunnel'):
        connection.connect()
