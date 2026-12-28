"""Fixed finite MCP transport helpers executed inside an isolated runtime."""
import hashlib

# The relay has no enrollment token, host socket, arbitrary URL or redirect
# support. It only reaches one approved loopback port/path inside its container.
HTTP_RELAY = r'''
const http=require('node:http');
let input='';process.stdin.on('data',c=>{input+=c;if(Buffer.byteLength(input)>70000)process.exit(2)});
process.stdin.on('end',()=>{
 let data;try{data=JSON.parse(input)}catch{process.exit(2)}
 const body=JSON.stringify(data.payload);
 const req=http.request({host:'127.0.0.1',port:data.port,path:data.path,method:data.close_session?'DELETE':'POST',
  headers:{...data.headers,'Content-Type':'application/json','Content-Length':Buffer.byteLength(body)}},res=>{
   let size=0;const chunks=[];
   res.on('data',c=>{size+=c.length;if(size>2097152){res.destroy();process.exitCode=2}else chunks.push(c)});
   res.on('end',()=>{if(size>2097152)return;
    const headers={};for(const key of ['content-type','mcp-session-id']){
     const value=res.headers[key];if(typeof value==='string'&&value.length<=512)headers[key]=value;
    }
    console.log(JSON.stringify({status_code:res.statusCode,headers,body_base64:Buffer.concat(chunks).toString('base64')}));
   });
 });
 req.setTimeout(15000,()=>{req.destroy();process.exitCode=2});req.on('error',()=>{process.exitCode=2});req.end(body);
});
'''

# This intentionally supports finite request/response MCP, not server push or
# server-to-client requests. Each private HTTP session owns one stdio child.
STDIO_BRIDGE = r'''
const http=require('node:http'),crypto=require('node:crypto'),cp=require('node:child_process'),{StringDecoder}=require('node:string_decoder');
const config=JSON.parse(process.env.LYNEWRIGHT_SOURCE_STDIO_CONFIG);
delete process.env.LYNEWRIGHT_SOURCE_STDIO_CONFIG;
const sessions=new Map();
function stop(id){const s=sessions.get(id);if(s){sessions.delete(id);s.child.kill('SIGKILL');for(const p of s.pending.values())p.reject(new Error('closed'))}}
function create(){
 if(sessions.size>=8)throw new Error('capacity');
 const id=crypto.randomBytes(24).toString('hex');
 const child=cp.spawn('node',config.argv.slice(1),{cwd:'/app',env:process.env,stdio:['pipe','pipe','ignore']});
 const s={child,pending:new Map(),buffer:'',decoder:new StringDecoder('utf8'),last:Date.now(),busy:false};sessions.set(id,s);
 child.stdout.on('data',chunk=>{
  s.buffer+=s.decoder.write(chunk);if(Buffer.byteLength(s.buffer)>2097152)return stop(id);
  let at;while((at=s.buffer.indexOf('\n'))!==-1){
   const line=s.buffer.slice(0,at);s.buffer=s.buffer.slice(at+1);if(!line.trim())continue;
   let value;try{value=JSON.parse(line)}catch{return stop(id)}
   if(value.method&&value.id!==undefined)return stop(id);
   if(value.id!==undefined){const key=JSON.stringify(value.id),pending=s.pending.get(key);if(pending){s.pending.delete(key);pending.resolve(value)}}
  }
 });
 child.on('error',()=>stop(id));child.on('exit',()=>stop(id));
 return [id,s];
}
const server=http.createServer((req,res)=>{
 if(req.method==='DELETE'&&req.url===config.path){const id=req.headers['mcp-session-id'];if(!sessions.has(id)){res.writeHead(404);return res.end()}stop(id);res.writeHead(204);return res.end()}
 if(req.method!=='POST'||req.url!==config.path){res.writeHead(404);return res.end()}
 let size=0,parts=[];req.on('data',chunk=>{size+=chunk.length;if(size>64000)req.destroy();else parts.push(chunk)});
 req.on('end',async()=>{
  let value;try{value=JSON.parse(Buffer.concat(parts).toString())}catch{res.writeHead(400);return res.end()}
  if(!value||Array.isArray(value)||value.jsonrpc!=='2.0'||typeof value.method!=='string'){res.writeHead(400);return res.end()}
  let id=req.headers['mcp-session-id'],s=sessions.get(id);
  try{
   if(value.method==='initialize'){
    if(id){res.writeHead(400);return res.end()}
    [id,s]=create();
   }
   if(!s){res.writeHead(404);return res.end()}
   if(s.busy){res.writeHead(409);return res.end()}
   s.busy=true;s.last=Date.now();
   if(value.id===undefined){s.child.stdin.write(JSON.stringify(value)+'\n');s.busy=false;res.writeHead(202,{'mcp-session-id':id});return res.end()}
   if(!['string','number'].includes(typeof value.id))throw new Error('id');
   const key=JSON.stringify(value.id);
   const result=new Promise((resolve,reject)=>s.pending.set(key,{resolve,reject}));
   const timer=setTimeout(()=>stop(id),14000);
   try{
    s.child.stdin.write(JSON.stringify(value)+'\n');
    const data=Buffer.from(JSON.stringify(await result));
    if(data.length>2097152)throw new Error('size');
    res.writeHead(200,{'content-type':'application/json','mcp-session-id':id,'content-length':data.length});res.end(data);
   }finally{clearTimeout(timer);s.busy=false}
  }catch{if(id)stop(id);if(!res.headersSent)res.writeHead(502);res.end()}
 });
});
server.requestTimeout=16000;server.headersTimeout=16000;server.maxConnections=16;
server.listen(config.port,'127.0.0.1');
setInterval(()=>{for(const[id,s]of sessions)if(Date.now()-s.last>60000)stop(id)},10000).unref();
process.on('SIGTERM',()=>{for(const id of sessions.keys())stop(id);server.close(()=>process.exit())});
'''

TRANSPORT_RECIPE_SHA256 = hashlib.sha256((HTTP_RELAY + STDIO_BRIDGE).encode()).hexdigest()
