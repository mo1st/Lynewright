"""Bounded per-runtime HTTP proxy; public DNS is resolved and pinned here."""
from __future__ import annotations

import fnmatch
import select
import socket
import socketserver
import threading
import time
from urllib.parse import urlsplit
from execution_contracts.public_network import public_addresses,connect_public


class BrokerHandler(socketserver.StreamRequestHandler):
    def read_request(self):
        line=self.rfile.readline(8193)
        if len(line)>8192:raise ValueError('Request target exceeds its bound.')
        method,target,version=line.decode('ascii').strip().split(' ')
        if method not in {'CONNECT','GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS'} or version not in {'HTTP/1.0','HTTP/1.1'}:
            raise ValueError('Unsupported proxy request.')
        headers={};total=0
        for _ in range(65):
            raw=self.rfile.readline(8193);total+=len(raw)
            if total>16384 or not raw or len(raw)>8192:raise ValueError('Proxy headers exceed their bound.')
            if raw in {b'\r\n',b'\n'}:break
            key,value=raw.decode('latin1').rstrip('\r\n').split(':',1);key=key.lower();value=value.strip()
            if key in headers or not key or any(not(c.isalnum() or c=='-') for c in key) or any(ord(c)<32 for c in value):
                raise ValueError('Invalid or repeated proxy header.')
            headers[key]=value
        else:raise ValueError('Too many proxy headers.')
        if 'transfer-encoding' in headers:raise ValueError('Chunked proxy request bodies are unsupported.')
        length=int(headers.get('content-length','0'))
        if not 0<=length<=32768:raise ValueError('Proxy body exceeds its bound.')
        body=self.rfile.read(length)
        if len(body)!=length:raise ValueError('Proxy body is truncated.')
        return method,target,headers,body

    def handle(self):
        server = self.server
        self.request.settimeout(5)
        try:
            if not server.enabled(): raise ValueError('Runtime broker is stopped.')
            method,target,headers,body=self.read_request()
            length=len(body)
            parts = urlsplit('https://' + target if method == 'CONNECT' else target)
            host = (parts.hostname or '').lower()
            if parts.username or parts.password or parts.fragment or not host: raise ValueError('Invalid proxy URL.')
            port = parts.port or (443 if method == 'CONNECT' else 80)
            if method=='CONNECT' and host in server.companions:
                if port!=server.companions[host].port or body or parts.path:
                    raise ValueError('Companion tunnel must stay on its approved HTTP origin.')
                self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n');self.wfile.flush()
                method,target,headers,body=self.read_request()
                if method=='CONNECT' or not target.startswith('/') or target.startswith('//'):
                    raise ValueError('Companion tunnel requires a finite origin-form HTTP request.')
                if headers.get('host','').lower() not in {host,host+':'+str(port)}:
                    raise ValueError('Companion tunnel cannot change its approved host.')
                parts=urlsplit('http://'+host+':'+str(port)+target)
            if method != 'CONNECT' and host in server.companions:
                companion = server.companions[host]
                if parts.scheme != 'http' or port != companion.port: raise ValueError('Companion origin changed.')
                result = server.companion_request(companion, method, (parts.path or '/') + ('?' + parts.query if parts.query else ''),
                    {k:v for k,v in headers.items() if k not in {'proxy-authorization','proxy-connection','connection','content-length'}}, body)
                response_body = result['body']
                self.wfile.write(f"HTTP/1.1 {result['status']} Service\r\n".encode())
                for key, value in result['headers'].items():
                    if key.lower() not in {'content-type', 'location'} or any(ord(c) < 32 for c in value): raise ValueError('Invalid companion reply header.')
                    self.wfile.write((key + ': ' + value + '\r\n').encode('latin1'))
                self.wfile.write(f'Content-Length: {len(response_body)}\r\nConnection: close\r\n\r\n'.encode())
                self.wfile.write(response_body); return
            if (method == 'CONNECT' and (port != 443 or parts.path or length)) or (method != 'CONNECT' and (parts.scheme != 'http' or port != 80)):
                raise ValueError('Public broker permits HTTP 80 or CONNECT 443 only.')
            allowed = server.policy.allowed_hosts
            if not any(pattern == '*' or host == pattern or (pattern.startswith('*.') and fnmatch.fnmatchcase(host, pattern)) for pattern in allowed):
                raise ValueError('Host is outside the approved public egress policy.')
            with connect_public(host,port,timeout=3,resolver=server.resolver) as upstream:
                if method == 'CONNECT':
                    self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n'); self.wfile.flush()
                else:
                    path = (parts.path or '/') + ('?' + parts.query if parts.query else '')
                    outgoing = f'{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n'
                    for key, value in headers.items():
                        if key not in {'host','proxy-authorization','proxy-connection','connection','content-length'}:
                            outgoing += key + ': ' + value + '\r\n'
                    outgoing += f'Content-Length: {len(body)}\r\n\r\n'
                    upstream.sendall(outgoing.encode('latin1') + body)
                sockets = [self.request, upstream]; transferred = 0
                deadline = time.monotonic() + server.policy.max_connection_seconds
                while server.enabled() and time.monotonic() < deadline:
                    ready, _, _ = select.select(sockets, [], [], 0.5)
                    for source in ready:
                        data = source.recv(65536)
                        if not data: return
                        transferred += len(data)
                        if transferred > server.policy.max_connection_bytes: return
                        (upstream if source is self.request else self.request).sendall(data)
        except Exception:
            try: self.wfile.write(b'HTTP/1.1 502 Broker Refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError: pass


class RuntimeHTTPBroker(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, path, policy, companions, companion_request, *, enabled=lambda: True, resolver=socket.getaddrinfo):
        self.policy, self.companions = policy, {c.name + '.lynewright.invalid': c for c in companions}
        self.companion_request, self.enabled, self.resolver = companion_request, enabled, resolver
        self.slots = threading.BoundedSemaphore(policy.max_connections)
        super().__init__(str(path), BrokerHandler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False): self.shutdown_request(request); return
        try: super().process_request(request, address)
        except BaseException: self.slots.release(); raise

    def process_request_thread(self, request, address):
        try: super().process_request_thread(request, address)
        finally: self.slots.release()

    def handle_error(self, *_): pass  # Never log request bodies, queries or credentials.
