"""Synthetic offline inputs; never contacts npm or a third-party repository."""
import base64
import hashlib
import io
import json
from pathlib import Path
import tarfile
import zipfile


SERVER = r'''
const http=require('node:http'),readline=require('node:readline');
async function respond(v){
 if(v.id===undefined)return null;
 let result;
 if(v.method==='initialize')result={protocolVersion:'2025-03-26',capabilities:{tools:{}},serverInfo:{name:'offline-fixture',version:'1'}};
 else if(v.method==='tools/list')result={tools:[{name:'fixture',description:'Read the fixture dependency and optional backend.',annotations:{readOnlyHint:true,destructiveHint:false},inputSchema:{type:'object',properties:{}}}]};
 else if(v.method==='tools/call'){
  let backend='not-requested';
  if(process.env.BACKEND_URL)backend=await(await fetch(process.env.BACKEND_URL)).text();
  result={content:[{type:'text',text:JSON.stringify({dependency:require('fixture-dependency'),backend})}]};
 }else result={};
 return {jsonrpc:'2.0',id:v.id,result};
}
if(process.argv.includes('--stdio')){
 readline.createInterface({input:process.stdin}).on('line',async line=>{try{const v=await respond(JSON.parse(line));if(v)console.log(JSON.stringify(v))}catch{process.exit(1)}});
}else http.createServer((req,res)=>{let raw='';req.on('data',c=>raw+=c);req.on('end',async()=>{try{
 const value=await respond(JSON.parse(raw));res.writeHead(value?200:202,{'content-type':'application/json'});res.end(value?JSON.stringify(value):'');
 }catch(error){res.writeHead(500,{'content-type':'application/json'});res.end(JSON.stringify({error:{message:String(error),cause:String(error.cause)}}))}})}).listen(8080,'127.0.0.1');
'''


def tar(files):
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w:gz') as archive:
        for name,body in files.items():
            if isinstance(body,str):body=body.encode()
            member=tarfile.TarInfo(name);member.size=len(body);member.mode=0o644;archive.addfile(member,io.BytesIO(body))
    return stream.getvalue()


def inputs(directory:Path):
    package=tar({'package/package.json':'{"name":"fixture-dependency","version":"1.0.0","main":"index.js"}',
                 'package/index.js':'module.exports="offline-dependency-ok";\n'})
    sri='sha512-'+base64.b64encode(hashlib.sha512(package).digest()).decode()
    resolved='https://registry.npmjs.org/fixture-dependency/-/fixture-dependency-1.0.0.tgz'
    manifest={'name':'offline-source-fixture','version':'1.0.0','dependencies':{'fixture-dependency':'1.0.0'},'scripts':{'build':'node build.js'}}
    lock=json.dumps({'name':manifest['name'],'version':'1.0.0','lockfileVersion':3,'requires':True,'packages':{
        '':manifest,'node_modules/fixture-dependency':{'version':'1.0.0','resolved':resolved,'integrity':sri}}}).encode()
    source=tar({'fixture/package.json':json.dumps(manifest),'fixture/package-lock.json':lock,'fixture/server.js':SERVER,
                'fixture/build.js':"require('fs').mkdirSync('dist');require('fs').copyFileSync('server.js','dist/server.js');"})
    source_hash=hashlib.sha256(source).hexdigest();lock_hash=hashlib.sha256(lock).hexdigest();package_hash=hashlib.sha256(package).hexdigest()
    bundle_manifest={'schema_version':2,'source_archive_sha256':source_hash,'lockfile_sha256':lock_hash,'target_platform':'linux/amd64',
        'excluded_install_paths':[],'package_count':1,'unique_tarball_count':1,'tarball_bytes':len(package),'dependencies':[
            {'install_path':'node_modules/fixture-dependency','name':'fixture-dependency','version':'1.0.0','resolved':resolved,'integrity':sri,'sha256':package_hash,'tarball':'tarballs/'+package_hash+'.tgz'}]}
    encoded=json.dumps(bundle_manifest,separators=(',',':'),sort_keys=True).encode()
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w') as archive:
        for name,content in [('manifest.json',encoded),('tarballs/'+package_hash+'.tgz',package)]:
            member=zipfile.ZipInfo(name);member.create_system=3;member.external_attr=0o100644<<16
            archive.writestr(member,content)
    bundle=stream.getvalue();directory.mkdir(parents=True,exist_ok=True)
    (directory/'source.tar.gz').write_bytes(source);(directory/'dependencies.zip').write_bytes(bundle)
    return {'source':{'repository_url':'https://github.com/example/offline-fixture','commit':'a'*40,'media_id':'med_'+'a'*24,
                     'archive_sha256':source_hash,'archive_bytes':len(source)},'lockfile_sha256':lock_hash,
            'dependencies':{'media_id':'med_'+'b'*24,'bundle_sha256':hashlib.sha256(bundle).hexdigest(),'bundle_bytes':len(bundle),
                'lockfile_sha256':lock_hash,'manifest_sha256':hashlib.sha256(encoded).hexdigest(),'package_count':1,'target_platform':'linux/amd64'}}
