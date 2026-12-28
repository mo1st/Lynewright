"""Fixed offline Node recipe, versioned independently from repository code."""
import hashlib

RECIPE_VERSION = 1
BUILD_SCRIPT = r'''import hashlib,json,os,signal,stat,subprocess,sys,tarfile,zipfile
from pathlib import Path

def report_failure(kind,error,traceback):
    log=b''
    try:
        fd=os.open('/work/build.log',os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if stat.S_ISREG(info.st_mode) and info.st_size<=1000000:
                stream.seek(max(0,info.st_size-6000));log=stream.read(6000)
    except OSError:pass
    if isinstance(error,subprocess.CalledProcessError) and isinstance(error.output,bytes):log=error.output[-6000:]
    failure={'recipe_status':'failed','error_type':kind.__name__,'error_message':str(error)[:500],'bounded_log':log.decode('utf-8','replace')}
    if isinstance(error,subprocess.CalledProcessError):
        failure['command']=error.cmd[:8]
        failure['command_returncode']=error.returncode
        failure['command_signal']=-error.returncode if error.returncode<0 else None
    print(json.dumps(failure),flush=True)
sys.excepthook=report_failure

intent=json.loads(Path('/inputs/intent.json').read_text())
work=Path('/work')
source=work/'source'; source.mkdir()
for folder in ('cache','home','tmp'):
    (work/folder).mkdir()
for name in ('user.npmrc','global.npmrc'):
    (work/name).write_text('');(work/name).chmod(0o444)
with tarfile.open('/inputs/source.tar.gz','r:gz') as archive:
    for member in archive:
        parts=member.name.rstrip('/').split('/')
        relative='/'.join(parts[1:])
        if not relative:
            continue
        member.name=relative
        member.uid=member.gid=0;member.uname=member.gname=''
        member.mode=(0o755 if member.isdir() else 0o644 | (member.mode & 0o111))
        archive.extract(member,path=source,filter='data')
cwd=source if intent['source_root']=='.' else source/intent['source_root']
package_inputs={name:(cwd/name).read_bytes() for name in ('package.json','package-lock.json')}
environment={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/work/home','TMPDIR':'/work/tmp',
             'LANG':'C.UTF-8','NODE_OPTIONS':'','NPM_CONFIG_USERCONFIG':'/work/user.npmrc',
             'NPM_CONFIG_GLOBALCONFIG':'/work/global.npmrc','NPM_CONFIG_UPDATE_NOTIFIER':'false'}
log_bytes=0
def run(argv):
    global log_bytes
    process=subprocess.Popen(argv,cwd=cwd,env=environment,stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,start_new_session=True)
    try:
        with (work/'build.log').open('ab') as log:
            while chunk:=process.stdout.read(4096):
                log_bytes+=len(chunk)
                if log_bytes>1000000:
                    raise RuntimeError('build_log_limit')
                log.write(chunk)
        returncode=process.wait()
        if returncode!=0:
            raise subprocess.CalledProcessError(returncode,argv)
    finally:
        # Terminate ordinary descendants as well as the package-manager process.
        try: os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError: pass
        process.wait()

def install_runtime_dependencies():
    # Build scripts cannot silently change the pinned production dependency closure.
    for name,expected in package_inputs.items():
        path=cwd/name
        if path.is_symlink() or path.read_bytes()!=expected:
            raise RuntimeError('source_build_dependency_metadata_changed')
    run(['npm','ci','--offline','--ignore-scripts','--engine-strict','--no-audit','--no-fund',
         '--cache=/work/cache','--registry=https://registry.npmjs.org','--omit=dev','--include=optional','--include=peer','--loglevel=error'])
for executable,expected in [('node',intent['node_version']),('npm',intent['npm_version'])]:
    actual=subprocess.check_output([executable,'--version'],env=environment,cwd='/work',stderr=subprocess.STDOUT,timeout=10).decode().strip().lstrip('v')
    if actual!=expected:
        raise RuntimeError('source_toolchain_mismatch')
with zipfile.ZipFile('/inputs/dependencies.zip') as bundle:
    manifest=json.loads(bundle.read('manifest.json'))
    tarballs=sorted({item['tarball'] for item in manifest['dependencies']})
    for index,name in enumerate(tarballs):
        path=work/('package-'+str(index)+'.tgz')
        with bundle.open(name) as src,path.open('xb') as out:
            while chunk:=src.read(1024*1024):out.write(chunk)
        run(['npm','cache','add',str(path),'--offline','--ignore-scripts','--cache=/work/cache','--loglevel=error'])
        path.unlink()
run(['npm','ci','--offline','--ignore-scripts','--engine-strict','--no-audit','--no-fund',
     '--cache=/work/cache','--registry=https://registry.npmjs.org','--include=dev','--include=optional','--include=peer','--loglevel=error'])
if intent['build_script_policy']=='package_script':
    run(['npm','run','--ignore-scripts','--loglevel=error',intent['build_script']])
entry=cwd/intent['entrypoint']
if not entry.is_file() or entry.is_symlink():
    raise RuntimeError('source_entrypoint_missing')
install_runtime_dependencies()
output=work/'runtime.tar'
count=0;expanded=0
with tarfile.open(output,'w:') as archive:
    for parent,dirs,files in os.walk(cwd,followlinks=False):
        for name in sorted(dirs+files):
            path=Path(parent)/name
            member=archive.gettarinfo(str(path),arcname=path.relative_to(cwd).as_posix())
            count+=1;expanded+=member.size
            if count>100000 or expanded>240000000:
                raise RuntimeError('source_runtime_artifact_limit')
            if not (member.isdir() or member.isfile() or member.issym()):
                raise RuntimeError('source_runtime_member_unsupported')
            member.uid=member.gid=0;member.uname=member.gname='';member.mtime=0
            member.mode=0o755 if member.isdir() else 0o644 | (member.mode & 0o111)
            if member.isfile():
                with path.open('rb') as stream:archive.addfile(member,stream)
            else: archive.addfile(member)
            if archive.fileobj.tell()>250000000:
                raise RuntimeError('source_runtime_artifact_limit')
print(json.dumps({'recipe_status':'completed','runtime_bytes':output.stat().st_size}))
'''

RUNTIME_CONTAINERFILE = '''FROM %RUNTIME_IMAGE%
USER 0:0
WORKDIR /app
ADD runtime.tar /app/
USER 10001:10001
ENTRYPOINT %ARGV%
CMD []
'''

ISOLATION_POLICY = "rootless-podman-v1:network-none:read-only-root:cap-drop-all:no-new-privileges:tmpfs-work-quota:fixed-inputs:no-host-socket:container-pid1-deadline"
RECIPE_SHA256 = hashlib.sha256((BUILD_SCRIPT + RUNTIME_CONTAINERFILE + ISOLATION_POLICY).encode()).hexdigest()
