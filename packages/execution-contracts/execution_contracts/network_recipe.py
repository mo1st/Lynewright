"""Fixed in-container helpers for the worker-owned Unix-socket HTTP broker."""
import hashlib

NODE_SOCKET_PROXY = r'''
const net=require('node:net');
const server=net.createServer(client=>{
 const remote=net.connect('/lynewright-broker/proxy.sock');
 client.setTimeout(35000,()=>client.destroy());remote.setTimeout(35000,()=>remote.destroy());
 client.on('error',()=>remote.destroy());remote.on('error',()=>client.destroy());
 client.on('close',()=>remote.destroy());remote.on('close',()=>client.destroy());
 client.pipe(remote);remote.pipe(client);
});server.maxConnections=16;server.listen(18080,'127.0.0.1');
'''

PYTHON_SOCKET_PROXY = r'''
import socket,socketserver,select,time
class Handler(socketserver.BaseRequestHandler):
 def handle(self):
  with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as remote:
   remote.connect('/lynewright-broker/proxy.sock'); sockets=[self.request,remote]; end=time.monotonic()+35
   for s in sockets:s.settimeout(3)
   while time.monotonic()<end:
    ready,_,_=select.select(sockets,[],[],1)
    for src in ready:
     value=src.recv(65536)
     if not value:return
     (remote if src is self.request else self.request).sendall(value)
class Server(socketserver.ThreadingTCPServer):
 allow_reuse_address=True;daemon_threads=True;request_queue_size=16
Server(('127.0.0.1',18080),Handler).serve_forever()
'''

COMPANION_HTTP_RELAY = r'''
import sys,json,http.client,base64
value=json.loads(sys.stdin.buffer.read(70001))
body=base64.b64decode(value['body'],validate=True)
connection=http.client.HTTPConnection('127.0.0.1',value['port'],timeout=15)
connection.request(value['method'],value['path'],body=body,headers=value['headers'])
response=connection.getresponse(); data=response.read(2097153)
if len(data)>2097152:raise ValueError('companion_response_limit')
headers={}
for key,val in response.getheaders():
 if key.lower() in ('content-type','location') and len(val)<=2048:headers[key.lower()]=val
print(json.dumps({'status':response.status,'headers':headers,'body':base64.b64encode(data).decode()}))
connection.close()
'''

BROKER_RECIPE_SHA256 = hashlib.sha256((NODE_SOCKET_PROXY + PYTHON_SOCKET_PROXY + COMPANION_HTTP_RELAY
    + 'public-only-dns-pinned:http80:https-connect443:owned-companion-loopback:v1').encode()).hexdigest()
