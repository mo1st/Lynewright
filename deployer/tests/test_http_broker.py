import socket
import threading
import pytest
from execution_contracts.source_runtime import PublicEgressPolicy, CompanionService
from deployer.http_broker import public_addresses, RuntimeHTTPBroker


@pytest.mark.parametrize('address',['127.0.0.1','10.0.0.1','169.254.169.254','::1','fc00::1','::ffff:8.8.8.8','64:ff9b::a00:1','224.0.0.1'])
def test_private_and_transition_dns_is_denied(address):
    with pytest.raises(ValueError): public_addresses('example.test',443,resolver=lambda *a,**kw:[(socket.AF_INET,socket.SOCK_STREAM,6,'',(address,443))])


def test_mixed_dns_cannot_hide_private_addresses():
    def resolve(*args,**kwargs):
        return [(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443)) for ip in ['8.8.8.8','127.0.0.1']]
    with pytest.raises(ValueError): public_addresses('example.test',443,resolver=resolve)


def exchange(path,request):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(3); client.connect(str(path)); client.sendall(request)
        result = bytearray()
        while chunk := client.recv(4096): result.extend(chunk)
        return bytes(result)


def test_named_companion_and_private_egress_policy(tmp_path):
    path = tmp_path/'proxy.sock'
    service = CompanionService(name='backend',image='docker.io/acme/backend@sha256:'+'a'*64,port=8081)
    calls = []
    def forward(service,method,path,headers,body):
        calls.append((service.name,method,path,body))
        return {'status':200,'headers':{'content-type':'application/json'},'body':b'{"real":"reply"}'}
    server = RuntimeHTTPBroker(path,PublicEgressPolicy(),[service],forward)
    thread = threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    try:
        value = exchange(path,b'GET http://backend.lynewright.invalid:8081/search?q=fixture HTTP/1.1\r\nHost: backend.lynewright.invalid\r\n\r\n')
        assert b'200' in value and b'{"real":"reply"}' in value
        assert calls == [('backend','GET','/search?q=fixture',b'')]
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
            client.settimeout(3);client.connect(str(path))
            client.sendall(b'CONNECT backend.lynewright.invalid:8081 HTTP/1.1\r\nHost: backend.lynewright.invalid:8081\r\n\r\n')
            assert b'200' in client.recv(4096)
            client.sendall(b'GET /connected HTTP/1.1\r\nHost: backend.lynewright.invalid:8081\r\n\r\n')
            response=bytearray()
            while chunk:=client.recv(4096):response.extend(chunk)
            assert b'{"real":"reply"}' in response
        assert calls[-1]==('backend','GET','/connected',b'')
        assert b'502' in exchange(path,b'CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: localhost\r\n\r\n')
        assert b'502' in exchange(path,b'GET http://backend.lynewright.invalid:8082/ HTTP/1.1\r\n\r\n')
        assert b'502' in exchange(path,b'GET http://example.com/ HTTP/1.1\r\n\r\n')
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)
