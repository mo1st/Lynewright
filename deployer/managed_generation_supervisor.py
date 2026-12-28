"""One-shot private API/MCP generation; no ingress, restart or cutover."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
from urllib.parse import urlsplit

from deployer.management_candidate import _private_directory
from deployer.management_candidate_launcher import _command, _bounded_probe
from deployer.management_config import owned_file
from deployer.managed_container_policy import all_capabilities_dropped, entrypoint_matches, environment_matches, labels_match, require_named_volume_nocreate, tmpfs_matches
from deployer.management_generation import runtime_digest
from deployer.management_journal import canonical
from deployer.managed_profile_bootstrap import read_registration
from deployer.managed_profile_bootstrap import baseline_release_identity, _verify_target_release

_ID = re.compile(r'[a-z][a-z0-9-]{0,47}')
_HEX = re.compile(r'[a-f0-9]{64}')
_STORAGE_PROTOCOLS = {'device-inode.v1', 'lynewright.ext4-storage-object.v2'}


def _storage_protocol(registration):
    protocol = registration.get('storage_identity_protocol', 'device-inode.v1')
    if not isinstance(protocol, str) or protocol not in _STORAGE_PROTOCOLS:
        raise ValueError('Unsupported storage identity protocol')
    return protocol
_RESOURCE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}')
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_FIXED_ENV = {'LYNEWRIGHT_ENV': 'production', 'LYNEWRIGHT_DB_PATH': '/data/lynewright.sqlite3',
              'LYNEWRIGHT_PACKAGES_DIR': '/packages/packages', 'LYNEWRIGHT_MANAGED_MEDIA_DIR': '/data/media',
              'LYNEWRIGHT_MCP_OAUTH_ENABLED': '1', 'LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS': '1',
              'LYNEWRIGHT_RUNTIME_WORKER_ENABLED': '0', 'LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED': '0',
              'LYNEWRIGHT_TELEGRAM_ENABLED': '0', 'LYNEWRIGHT_DEMO': '0'}
_COMMANDS = {'api': ['entrypoint.py', 'uvicorn', 'app.main:app', '--host', '0.0.0.0', '--port', '8000'],
             'mcp': ['entrypoint.py', 'uvicorn', 'app.mcp_server:app', '--host', '0.0.0.0', '--port', '8001']}
_API_STARTUP = '''import json,os,time,urllib.request
from pathlib import Path
for name in ("/data/media","/packages/packages"):
 path=Path(name)
 if path.is_symlink(): raise ValueError("unsafe store")
 path.mkdir(mode=0o700,parents=True,exist_ok=True)
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): raise ValueError("redirect refused")
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
for attempt in range(30):
 try:
  with opener.open("http://127.0.0.1:8000/health",timeout=1) as response:
   if response.status==200 and json.loads(response.read(1025))=={"status":"ok"}: break
 except Exception: pass
 time.sleep(1)
else: raise SystemExit(1)
'''
_READINESS_PROBE = r'''import asyncio,hashlib,hmac,json,os,sys,urllib.request
from pathlib import Path
v=json.load(sys.stdin); role=v["role"]; nonce=v["nonce"]; key=v["key"].encode()
port={"api":8000,"mcp":8001}[role]
with open("/proc/1/cmdline","rb") as stream: cmdline=stream.read(4097)
if len(cmdline)>4096: raise ValueError("process")
args=cmdline.rstrip(b"\0").decode("utf-8").split("\0")
module={"api":"app.main:app","mcp":"app.mcp_server:app"}[role]
if (len(args)!=7 or Path(args[0]).resolve()!=Path("/usr/local/bin/python").resolve()
 or args[1:]!=["/usr/local/bin/uvicorn",module,"--host","0.0.0.0","--port",str(port)]
 or Path(os.readlink("/proc/1/exe")).resolve()!=Path("/usr/local/bin/python").resolve()): raise ValueError("process")
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): raise ValueError("redirect refused")
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
mac=hmac.new(key,(role+":"+nonce).encode(),hashlib.sha256).hexdigest()
request=urllib.request.Request("http://127.0.0.1:%d/health/managed-readiness"%port,headers={"X-Lynewright-Readiness-Nonce":nonce,"X-Lynewright-Readiness-Mac":mac})
with opener.open(request,timeout=3) as response:
 raw=response.read(4097)
 if response.status!=200 or len(raw)>4096: raise ValueError("response")
 result=json.loads(raw)
signature=result.pop("response_mac","")
body=json.dumps(result,sort_keys=True,separators=(",", ":")).encode()
path=Path("/data/lynewright.sqlite3").resolve()
if str(path)!="/data/lynewright.sqlite3": raise ValueError("database path")
identity_protocol=v.get("storage_identity_protocol","device-inode.v1")
if identity_protocol not in {"device-inode.v1","lynewright.ext4-storage-object.v2"}: raise ValueError("identity protocol")
def storage_identity(p):
 if identity_protocol=="lynewright.ext4-storage-object.v2":
  sys.path.insert(0,"/lynewright/backend")
  from app.storage_identity import identity_digest
  return identity_digest(p)
 s=p.stat()
 return hashlib.sha256(json.dumps({"device":s.st_dev,"inode":s.st_ino},sort_keys=True,separators=(",", ":")).encode()).hexdigest()
db=storage_identity(path)
if not hmac.compare_digest(signature,hmac.new(key,body,hashlib.sha256).hexdigest()): raise ValueError("signature")
expected={"protocol":"lynewright.managed-readiness.v2" if identity_protocol=="lynewright.ext4-storage-object.v2" else "lynewright.managed-readiness.v1","role":role,"nonce":nonce,"database_path_sha256":hashlib.sha256(str(path).encode()).hexdigest(),"database_identity_sha256":db}
for label,name in (("media","/data/media"),("packages","/packages/packages")):
 p=Path(name).resolve(); s=p.stat()
 if str(p)!=name or not p.is_dir(): raise ValueError("store")
 expected[label+"_path_sha256"]=hashlib.sha256(str(p).encode()).hexdigest()
 expected[label+"_identity_sha256"]=storage_identity(p)
if result!=expected: raise ValueError("identity")
if role=="mcp" and v.get("identity_only") is not True:
 sys.path.insert(0,"/lynewright/backend")
 import httpx
 from app.services.mcp_client import MCPClient
 class LocalClient(MCPClient):
  async def _pinned_transport(self): return httpx.AsyncHTTPTransport(retries=0)
 async def check():
  client=LocalClient("http://127.0.0.1:8001/mcp",v["token"],timeout=3)
  init=await client.initialize()
  if init.get("protocolVersion")!="2025-06-18" or init.get("serverInfo",{}).get("name")!="Lynewright" or await client.ping()!={}: raise ValueError("protocol")
 asyncio.run(check())
stores=hashlib.sha256(json.dumps({key:expected[key] for key in ("media_identity_sha256","packages_identity_sha256")},sort_keys=True,separators=(",", ":")).encode()).hexdigest()
print(json.dumps({"role":role,"nonce":nonce,"database_identity_sha256":db,"stores_sha256":stores,"mcp_authenticated":role=="mcp" and v.get("identity_only") is not True},sort_keys=True,separators=(",", ":")))
'''


def _identity(installation, generation):
    if any(not isinstance(x, str) or not _ID.fullmatch(x) for x in (installation, generation)):
        raise ValueError('Invalid managed generation identity')
    if sys.platform != 'linux' or os.getuid() == 0 or os.geteuid() != os.getuid():
        raise ValueError('Managed generation requires its non-root Linux account')
    import pwd
    account = pwd.getpwuid(os.getuid())
    home = Path(account.pw_dir)
    if not home.is_absolute() or home.resolve() != home or Path.home() != home:
        raise ValueError('Managed runtime home unavailable')
    registration = read_registration(installation)
    if registration['runtime_uid'] != os.getuid() or registration['runtime_account'] != account.pw_name:
        raise ValueError('Dedicated runtime identity changed')
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE:
        raise ValueError('Managed supervisor changed; restart required')
    root = home / '.local' / 'share' / 'lynewright-managed'
    _private_directory(root)
    return registration, root


def _configuration(root, installation):
    path = root / (installation + '.env')
    raw = owned_file(path, private=True, limit=4096)
    if path.stat().st_nlink != 1:
        raise ValueError('Private production configuration unavailable')
    try:
        lines = raw.decode('ascii').splitlines()
        values = dict(line.split('=', 1) for line in lines)
        if (len(lines) != 6 or set(values) != {'LYNEWRIGHT_SECRET_KEY', 'LYNEWRIGHT_PUBLIC_URL', 'LYNEWRIGHT_CORS_ORIGINS',
                                               'LYNEWRIGHT_BOOTSTRAP_EMAIL', 'LYNEWRIGHT_BOOTSTRAP_PASSWORD', 'LYNEWRIGHT_MANAGED_READINESS_KEY'}
                or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', values['LYNEWRIGHT_SECRET_KEY'])
                or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', values['LYNEWRIGHT_MANAGED_READINESS_KEY'])
                or values['LYNEWRIGHT_MANAGED_READINESS_KEY'] in {values['LYNEWRIGHT_SECRET_KEY'], values['LYNEWRIGHT_BOOTSTRAP_PASSWORD']}
                or not re.fullmatch(r'[A-Za-z0-9_.+\-]{1,64}@[A-Za-z0-9.-]{1,190}', values['LYNEWRIGHT_BOOTSTRAP_EMAIL'])
                or not re.fullmatch(r'[A-Za-z0-9_-]{24,128}', values['LYNEWRIGHT_BOOTSTRAP_PASSWORD'])
                or values['LYNEWRIGHT_PUBLIC_URL'] != values['LYNEWRIGHT_CORS_ORIGINS']):
            raise ValueError
        origin = urlsplit(values['LYNEWRIGHT_PUBLIC_URL'])
        if (origin.scheme != 'https' or not origin.hostname or origin.username or origin.password
                or origin.path or origin.query or origin.fragment or any(c.isspace() for c in values['LYNEWRIGHT_PUBLIC_URL'])):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError('Private production configuration unavailable') from None
    return path, hashlib.sha256(raw).hexdigest(), values


def _run(args, *, timeout=30):
    result = _command(args, timeout=timeout)
    if result.returncode or not isinstance(result.stdout, bytes) or len(result.stdout) > 1024 * 1024:
        raise ValueError('Managed runtime operation unverified')
    return result.stdout


def _json(args):
    try:
        return json.loads(_run(args))
    except (ValueError, TypeError):
        raise ValueError('Managed runtime observation unavailable') from None


def _guard(installation, generation, registration, root, config_digest):
    fresh, fresh_root = _identity(installation, generation)
    _, digest, private = _configuration(fresh_root, installation)
    if fresh != registration or fresh_root != root or digest != config_digest:
        raise ValueError('Managed generation configuration changed')
    try:
        facts = _json(['info', '--format=json'])
        images = _json(['image', 'inspect', '--format=json', registration['image_id']])
        image = images[0]
        env = image['Config'].get('Env') or []
        image_labels = image['Config'].get('Labels') or {}
        identity_protocol = _storage_protocol(registration)
        if (facts['host']['security']['rootless'] is not True or facts['host']['cgroupVersion'] != 'v2'
                or len(images) != 1 or str(image['Id']).removeprefix('sha256:') != registration['image_id'][7:]
                or image['Config']['Labels']['org.opencontainers.image.version'] != registration['target_version']
                or (identity_protocol == 'lynewright.ext4-storage-object.v2'
                    and image_labels.get('org.lynewright.storage-identity-protocol') != identity_protocol)
                or any(not isinstance(value, str) or value.startswith('LYNEWRIGHT_') for value in env)):
            raise ValueError
        base = dict(item.split('=', 1) for item in env)
        if len(base) != len(env):
            raise ValueError
    except (KeyError, TypeError, IndexError, ValueError):
        raise ValueError('Rootless runtime or registered image unverified') from None
    fixed = {**_FIXED_ENV}
    if identity_protocol == 'lynewright.ext4-storage-object.v2':
        fixed['LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL'] = identity_protocol
    return {**base, **private, **fixed}


def _journal(root, *, create=True):
    path = root / 'generations.sqlite3'
    if create:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.close(fd)
    owned_file(path, private=True, limit=1024 * 1024)
    db = sqlite3.connect(path if create else path.as_uri() + '?mode=ro', uri=not create, timeout=2, isolation_level=None)
    if create:
        db.execute('CREATE TABLE IF NOT EXISTS generations (installation TEXT, generation TEXT, phase TEXT NOT NULL, binding BLOB NOT NULL, resources BLOB NOT NULL, PRIMARY KEY (installation,generation))')
        db.execute('CREATE TABLE IF NOT EXISTS release_plans (installation TEXT, generation TEXT, source_generation TEXT NOT NULL, phase TEXT NOT NULL, binding BLOB NOT NULL, spec BLOB NOT NULL, PRIMARY KEY (installation,generation))')
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_release_plan_per_source ON release_plans(installation,source_generation)")
    return db


def _phase(db, installation, generation, phase, resources):
    result = db.execute('UPDATE generations SET phase=?,resources=? WHERE installation=? AND generation=?',
                        (phase, canonical(resources), installation, generation))
    if result.rowcount != 1:
        raise ValueError('Managed reservation unavailable')


def _labels(installation, generation, nonce):
    return {'lynewright.installation': installation, 'lynewright.generation': generation,
            'lynewright.reservation': nonce}


def register_network_peer(installation, source_generation, container_id, binding):
    """Journal one exact reachable-target container on a source network before it is started."""
    if (not _HEX.fullmatch(container_id) or not isinstance(binding, dict)
            or set(binding) != {'network', 'network_id', 'labels', 'image_id', 'role', 'launch_id'}
            or binding['role'] not in {'api', 'mcp'}):
        raise ValueError('Invalid network peer')
    _, root = _identity(installation, source_generation)
    with closing(_journal(root)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS network_peers (container_id TEXT PRIMARY KEY, installation TEXT NOT NULL,'
                   ' generation TEXT NOT NULL, binding BLOB NOT NULL)')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT installation,generation,binding FROM network_peers WHERE container_id=?', (container_id,)).fetchone()
        if row is None:
            db.execute('INSERT INTO network_peers VALUES (?,?,?,?)', (container_id, installation, source_generation, canonical(binding)))
        elif (row[0], row[1], bytes(row[2])) != (installation, source_generation, canonical(binding)):
            raise ValueError('Network peer changed')
        db.commit()


def known_network_peer(item, installation, generation, resources, store_paths):
    """A journaled target peer: exact id, network, labels, image and role, and no source-store mount."""
    _, root = _identity(installation, generation)
    with closing(_journal(root, create=False)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='network_peers'").fetchone():
            return False
        row = db.execute('SELECT binding FROM network_peers WHERE container_id=? AND installation=? AND generation=?',
                         (item.get('Id'), installation, generation)).fetchone()
    if row is None:
        return False
    binding = json.loads(row[0])
    labels = item.get('Config', {}).get('Labels') or {}
    networks = item['NetworkSettings']['Networks']
    if (binding['network'] != resources['network'] or binding['network_id'] != resources['network_id']
            or set(networks) != {binding['network']} or networks[binding['network']].get('NetworkID') != binding['network_id']
            or str(item.get('Image', '')).removeprefix('sha256:') != binding['image_id'].removeprefix('sha256:')
            or any(labels.get(k) != v for k, v in binding['labels'].items())
            or labels.get('lynewright.generation') == generation or labels.get('lynewright.role') != binding['role']
            or item['HostConfig'].get('PortBindings') not in (None, {}) or item['HostConfig'].get('Privileged') is not False):
        raise ValueError('Network peer changed')
    for mount in item['Mounts']:
        source = mount.get('Source')
        if (mount.get('Name') in {resources.get('data'), resources.get('packages')}
                or (isinstance(source, str) and source and any(
                    Path(source) == Path(p) or Path(source) in Path(p).parents or Path(p) in Path(source).parents
                    for p in store_paths))):
            raise ValueError('Network peer touches source stores')
    return True


def _launch_args(installation, generation, role, image_id, resources, env_path, nonce,
                 identity_protocol='device-inode.v1'):
    labels = _labels(installation, generation, nonce)
    if not isinstance(identity_protocol, str) or identity_protocol not in _STORAGE_PROTOCOLS:
        raise ValueError('Unsupported storage identity protocol')
    if identity_protocol == 'lynewright.ext4-storage-object.v2':
        images = _json(['image', 'inspect', '--format=json', image_id])
        try:
            if (len(images) != 1 or str(images[0]['Id']).removeprefix('sha256:') != image_id.removeprefix('sha256:')
                    or (images[0]['Config'].get('Labels') or {}).get('org.lynewright.storage-identity-protocol') != identity_protocol):
                raise ValueError
        except (KeyError, TypeError, IndexError, ValueError):
            raise ValueError('Registered image lacks storage identity capability') from None
    protocol_env = (['--env=LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL=' + identity_protocol]
                    if identity_protocol == 'lynewright.ext4-storage-object.v2' else [])
    return ['create', '--pull=never', '--name=lynewright-private-' + nonce + '-' + role,
        '--network=' + resources['network'], '--read-only', '--image-volume=ignore', '--cap-drop=ALL',
        '--security-opt=no-new-privileges', '--init=false', '--memory=1073741824', '--cpus=2', '--pids-limit=256',
        '--restart=no', '--log-driver=none', '--user=0:0', '--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16777216,mode=1777',
        '--volume=' + resources['data'] + ':/data:nocreate', '--volume=' + resources['packages'] + ':/packages:nocreate',
        '--env-file=' + str(env_path), *['--env=' + key + '=' + value for key, value in _FIXED_ENV.items()],
        *protocol_env,
        *['--label=' + key + '=' + value for key, value in labels.items()],
        '--label=lynewright.role=' + role, '--label=lynewright.service=' + role, '--entrypoint=python',
        image_id, *_COMMANDS[role]]


def _volume_root():
    return Path.home() / '.local' / 'share' / 'containers' / 'storage' / 'volumes'


def _seal_new_volume(path, name):
    """Restrict a freshly created default rootless local volume to its owner."""
    expected = _volume_root() / name / '_data'
    if path != expected or not path.is_absolute() or path.resolve() != path:
        raise ValueError('Unsupported rootless volume location')
    for directory in path.parents:
        info = directory.stat()
        if (info.st_uid not in {0, os.getuid()} or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            raise ValueError('Unsafe volume ancestry')
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('Unsafe new volume ownership')
        os.fchmod(fd, 0o700)
        after = os.fstat(fd)
        if after.st_uid != os.getuid() or stat.S_IMODE(after.st_mode) != 0o700 or (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError('Volume permission change unverified')
    finally:
        os.close(fd)


def _observe_volume(name, labels, expected=None, *, initialize=False, identity_protocol='device-inode.v1'):
    values = _json(['volume', 'inspect', '--format=json', name])
    try:
        value = values[0]
        if (len(values) != 1 or value['Name'] != name or value['Driver'] != 'local'
                or value.get('Options') not in (None, {}) or value['Labels'] != labels):
            raise ValueError
        path = Path(value['Mountpoint'])
        if path != _volume_root() / name / '_data':
            raise ValueError
        if initialize:
            _seal_new_volume(path, name)
        _private_directory(path)
        if os.name == 'posix':
            for directory in path.parents:
                ancestor = directory.stat()
                if (ancestor.st_uid not in {0, os.getuid()}
                        or (ancestor.st_mode & 0o022 and not ancestor.st_mode & stat.S_ISVTX)):
                    raise ValueError
        info = path.stat()
        created = value['CreatedAt']
        if not isinstance(created, str) or not created or len(created) > 128:
            raise ValueError
        if identity_protocol == 'lynewright.ext4-storage-object.v2':
            from backend.app.storage_identity import observe
            identity = hashlib.sha256(canonical({'protocol': identity_protocol, 'name': name, 'path': str(path),
                                                 'object': observe(path), 'created': created})).hexdigest()
        elif identity_protocol == 'device-inode.v1':
            identity = hashlib.sha256(canonical({'name': name, 'path': str(path), 'device': info.st_dev,
                                                 'inode': info.st_ino, 'created': created})).hexdigest()
        else:
            raise ValueError('Unsupported storage identity protocol')
        if expected is not None and identity != expected:
            raise ValueError
        return str(path), identity
    except (KeyError, TypeError, IndexError, ValueError):
        raise ValueError('Managed volume ownership unverified') from None


def _observe_network(name, network_id, labels):
    values = _json(['network', 'inspect', '--format=json', name])
    try:
        item = values[0]
        if (len(values) != 1 or item['name'] != name or item['id'] != network_id
                or item['driver'] != 'bridge' or item['internal'] is not True or item['labels'] != labels):
            raise ValueError
    except (KeyError, TypeError, IndexError, ValueError):
        raise ValueError('Managed network ownership unverified') from None


def _observe_container(container_id, role, registration, resources, labels, expected_env, volume_paths):
    values = _json(['container', 'inspect', '--format=json', container_id])
    try:
        item = values[0]
        host, config, state = item['HostConfig'], item['Config'], item['State']
        env = config['Env']
        parsed = dict(value.split('=', 1) for value in env)
        mounts = item['Mounts']
        actual = {(m['Name'], m['Destination'], m['Source'], m['RW'], m['Type']) for m in mounts}
        expected = {(resources['data'], '/data', volume_paths['data'], True, 'volume'),
                    (resources['packages'], '/packages', volume_paths['packages'], True, 'volume')}
        if (len(values) != 1 or item['Id'] != container_id or item['Image'].removeprefix('sha256:') != registration['image_id'][7:]
                or not labels_match(item, {**labels, 'lynewright.role': role, 'lynewright.service': role}, lambda: _json(['image', 'inspect', '--format=json', registration['image_id']])[0])
                or not entrypoint_matches(config['Entrypoint'], ['python']) or config['Cmd'] != _COMMANDS[role] or config['User'] != '0:0'
                or len(parsed) != len(env) or not environment_matches(env, expected_env, item)
                or host['NetworkMode'] not in {resources['network'], 'bridge'} or set(item['NetworkSettings']['Networks']) != {resources['network']}
                or host.get('PortBindings') not in (None, {}) or host.get('PublishAllPorts') is not False
                or not isinstance(item['NetworkSettings'].get('Ports') or {}, dict)
                or any(value not in (None, []) for value in (item['NetworkSettings'].get('Ports') or {}).values())
                or host.get('Privileged') is not False or host.get('ReadonlyRootfs') is not True
                or host.get('AutoRemove') is not False
                or host['PidMode'] not in ('', 'private') or host.get('Init') not in (None, False)
                or not all_capabilities_dropped(item, lambda: _json(['info', '--format=json']))
                or not any('no-new-privileges' in x for x in (host.get('SecurityOpt') or []))
                or (host.get('RestartPolicy') or {}).get('Name') not in {'', 'no'}
                or host.get('Memory') != 1073741824 or host.get('PidsLimit') != 256
                or not tmpfs_matches(host.get('Tmpfs'), {'/tmp': 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'})
                or not (host.get('NanoCpus') == 2000000000 or (host.get('CpuPeriod') == 100000 and host.get('CpuQuota') == 200000))
                or len(mounts) != 2 or actual != expected or state.get('Paused') is not False
                or state.get('Restarting') is not False or type(state.get('Running')) is not bool
                or type(state.get('Pid')) is not int or (state['Running'] != (state['Pid'] > 0))):
            raise ValueError
        started = state.get('StartedAt')
        if state['Running'] and (not isinstance(started, str) or not started or len(started) > 128):
            raise ValueError
        process = hashlib.sha256(canonical({'pid': state['Pid'], 'started': started})).hexdigest()
        return {'running': state['Running'], 'runtime_sha256': runtime_digest(item), 'process_sha256': process}
    except (KeyError, TypeError, ValueError, IndexError):
        raise ValueError('Managed container identity unverified') from None


def _observe(registration, resources, labels, expected_env, identity_protocol=None):
    protocol = _storage_protocol(registration) if identity_protocol is None else identity_protocol
    if protocol != _storage_protocol(registration):
        raise ValueError('Managed generation storage protocol changed')
    paths = {key: _observe_volume(resources[key], labels, resources[key + '_identity'],
                                  identity_protocol=protocol)[0] for key in ('data', 'packages')}
    _observe_network(resources['network'], resources['network_id'], labels)
    listed = _run(['ps', '--all', '--quiet', '--no-trunc']).decode('ascii').split()
    if len(listed) > 128 or len(set(listed)) != len(listed) or any(not _HEX.fullmatch(item) for item in listed):
        raise ValueError('Managed container inventory unverified')
    if not {resources['api'], resources['mcp']} <= set(listed):
        raise ValueError('Managed containers unavailable')
    if listed:
        inventory = _json(['container', 'inspect', '--format=json', *sorted(listed)])
        if not isinstance(inventory, list) or len(inventory) != len(listed) or {item.get('Id') for item in inventory} != set(listed):
            raise ValueError('Managed container inventory changed')
        for item in inventory:
            if item['Id'] in {resources['api'], resources['mcp']}:
                continue
            try:
                if resources['network'] in item['NetworkSettings']['Networks']:
                    from deployer.managed_ingress_launcher import known_consumer
                    if known_consumer(item, registration, resources, labels):
                        continue
                    if known_network_peer(item, labels['lynewright.installation'], labels['lynewright.generation'],
                                          resources, paths.values()):
                        continue
                mounts = item['Mounts']
                networks = item['NetworkSettings']['Networks']
                mode = item['HostConfig']['NetworkMode']
                if (not isinstance(mounts, list) or not isinstance(networks, dict) or not isinstance(mode, str)
                        or mode in {'host', 'container', 'pod', 'ns'} or mode.startswith(('container:', 'pod:', 'ns:', 'service:'))
                        or resources['network'] in networks):
                    raise ValueError
                for mount in mounts:
                    if not isinstance(mount, dict) or mount.get('Type') not in {'bind', 'volume', 'tmpfs'}:
                        raise ValueError
                    if mount.get('Type') in {'bind', 'volume'}:
                        source = mount.get('Source')
                        if not isinstance(source, str) or not Path(source).is_absolute() or Path(source).resolve() != Path(source):
                            raise ValueError
                        if (mount.get('Name') in {resources['data'], resources['packages']}
                                or any(Path(source) == Path(p) or Path(source) in Path(p).parents or Path(p) in Path(source).parents for p in paths.values())):
                            raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ValueError('Unregistered managed resource consumer') from None
    return {role: _observe_container(resources[role], role, registration, resources, labels, expected_env, paths)
            for role in ('api', 'mcp')}


def launch(installation: str, generation: str) -> dict:
    registration, root = _identity(installation, generation)
    identity_protocol = _storage_protocol(registration)
    env_path, config_digest, _ = _configuration(root, installation)
    expected_env = _guard(installation, generation, registration, root, config_digest)
    require_named_volume_nocreate(_json(['info', '--format=json']))
    nonce = secrets.token_hex(16)
    labels = _labels(installation, generation, nonce)
    resources = {}
    binding = {'registration': registration, 'config_sha256': config_digest, 'supervisor_sha256': _SOURCE,
               'storage_identity_protocol': identity_protocol, 'nonce': nonce}
    with closing(_journal(root)) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT count(*) FROM generations WHERE installation=?', (installation,)).fetchone()[0] >= 8:
            raise ValueError('Managed generation reservation limit reached')
        if db.execute('SELECT 1 FROM release_plans WHERE installation=? AND generation=?',
                      (installation, generation)).fetchone():
            raise ValueError('Managed generation reserved for target release')
        try:
            db.execute('INSERT INTO generations VALUES(?,?,?,?,?)', (installation, generation, 'reserved', canonical(binding), canonical(resources)))
        except sqlite3.IntegrityError:
            raise ValueError('Managed generation already reserved') from None
        db.commit()
        try:
            label_args = ['--label=' + key + '=' + value for key, value in labels.items()]
            for key in ('data', 'packages'):
                _guard(installation, generation, registration, root, config_digest)
                _phase(db, installation, generation, 'creating_' + key, resources)
                requested = 'lynewright-' + nonce + '-' + key
                name = _run(['volume', 'create', *label_args, requested]).decode('ascii').strip()
                if name != requested or not _RESOURCE.fullmatch(name) or name in resources.values():
                    raise ValueError('Managed volume identity unverified')
                resources[key] = name
                _phase(db, installation, generation, 'created_' + key, resources)
                _phase(db, installation, generation, 'securing_' + key, resources)
                _, resources[key + '_identity'] = _observe_volume(name, labels, initialize=True,
                                                                   identity_protocol=identity_protocol)
                _phase(db, installation, generation, 'verified_' + key, resources)
            _guard(installation, generation, registration, root, config_digest)
            _phase(db, installation, generation, 'creating_network', resources)
            requested = 'lynewright-' + nonce + '-network'
            name = _run(['network', 'create', '--internal', *label_args, requested]).decode('ascii').strip()
            if name != requested or not _RESOURCE.fullmatch(name):
                raise ValueError('Managed network identity unverified')
            resources['network'] = name
            network = _json(['network', 'inspect', '--format=json', name])[0]
            network_id = network['id']
            if not isinstance(network_id, str) or not _HEX.fullmatch(network_id):
                raise ValueError('Managed network identity unverified')
            resources['network_id'] = network_id
            _phase(db, installation, generation, 'created_network', resources)
            _observe_network(name, network_id, labels)
            for role in ('api', 'mcp'):
                _guard(installation, generation, registration, root, config_digest)
                for key in ('data', 'packages'):
                    _observe_volume(resources[key], labels, resources[key + '_identity'],
                                    identity_protocol=identity_protocol)
                _observe_network(name, network_id, labels)
                _phase(db, installation, generation, 'creating_' + role, resources)
                args = _launch_args(installation, generation, role, registration['image_id'], resources, env_path,
                                    nonce, identity_protocol)
                container_id = _run(args).decode('ascii').strip()
                if not _HEX.fullmatch(container_id):
                    raise ValueError('Managed container identity unverified')
                resources[role] = container_id
                _phase(db, installation, generation, 'created_' + role, resources)
            observed = _observe(registration, resources, labels, expected_env, identity_protocol)
            if any(value['running'] for value in observed.values()):
                raise ValueError('Managed containers unexpectedly running')
            for role in ('api', 'mcp'):
                expected_env = _guard(installation, generation, registration, root, config_digest)
                observed = _observe(registration, resources, labels, expected_env, identity_protocol)
                if observed[role]['running'] or (role == 'mcp' and not observed['api']['running']):
                    raise ValueError('Managed container unexpectedly running')
                _phase(db, installation, generation, 'starting_' + role, resources)
                _run(['start', resources[role]])
                _phase(db, installation, generation, 'started_' + role, resources)
                if role == 'api':
                    _phase(db, installation, generation, 'checking_api_startup', resources)
                    _run(['exec', resources['api'], 'python', '-I', '-c', _API_STARTUP], timeout=65)
                    expected_env = _guard(installation, generation, registration, root, config_digest)
                    observed = _observe(registration, resources, labels, expected_env, identity_protocol)
                    if not observed['api']['running'] or observed['mcp']['running']:
                        raise ValueError('Managed API startup unverified')
                    _phase(db, installation, generation, 'api_startup_checked', resources)
            expected_env = _guard(installation, generation, registration, root, config_digest)
            observed = _observe(registration, resources, labels, expected_env, identity_protocol)
            if not all(value['running'] for value in observed.values()):
                raise ValueError('Managed generation start unverified')
            _phase(db, installation, generation, 'running', resources)
        except BaseException:
            _phase(db, installation, generation, 'uncertain', resources)
            raise
    return {'installation_id': installation, 'generation_id': generation, 'status': 'running',
            'members': observed, 'cutover_authorized': False}


def observe(installation: str, generation: str) -> dict:
    registration, root = _identity(installation, generation)
    with closing(_journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?', (installation, generation)).fetchone()
    if row is None:
        raise ValueError('Managed generation unavailable')
    phase, binding_raw, resources_raw = row
    binding, resources = json.loads(binding_raw), json.loads(resources_raw)
    status = 'running' if phase == 'running' else 'uncertain'
    if binding['registration'] != registration or binding['supervisor_sha256'] != _SOURCE:
        raise ValueError('Managed generation binding changed')
    members = None
    try:
        expected_env = _guard(installation, generation, registration, root, binding['config_sha256'])
        members = _observe(registration, resources, _labels(installation, generation, binding['nonce']), expected_env,
                           binding.get('storage_identity_protocol', 'device-inode.v1'))
        if _guard(installation, generation, registration, root, binding['config_sha256']) != expected_env:
            raise ValueError('Managed generation configuration changed')
        if status == 'running' and not all(value['running'] for value in members.values()):
            status = 'uncertain'
    except (ValueError, KeyError, OSError):
        status = 'uncertain'
    return {'installation_id': installation, 'generation_id': generation, 'status': status,
            'members': members, 'replay_forbidden': True, 'cutover_authorized': False}


def verify_management_generation(config) -> dict:
    """Bind the management role registry to this supervisor's durable resources."""
    generation = config.generation
    if generation is None:
        raise ValueError('Managed generation unavailable')
    registration, root = _identity(config.installation_id, generation.id)
    with closing(_journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?',
                         (config.installation_id, generation.id)).fetchone()
    if row is None or row[0] != 'running':
        raise ValueError('Managed generation unavailable')
    binding, resources = json.loads(row[1]), json.loads(row[2])
    identity_protocol = _storage_protocol(registration)
    env_path, config_digest, _ = _configuration(root, config.installation_id)
    if (binding['registration'] != registration or binding['supervisor_sha256'] != _SOURCE
            or binding['config_sha256'] != config_digest
            or binding.get('storage_identity_protocol', 'device-inode.v1') != identity_protocol
            or (generation.storage_identity_protocol or 'device-inode.v1') != identity_protocol
            or set(resources) != {'data', 'data_identity', 'packages', 'packages_identity', 'network', 'network_id', 'api', 'mcp'}
            or {m.role: m.service_id for m in generation.members} != {'api': 'api', 'mcp': 'mcp', 'ingress': 'ingress'}
            or set(generation.volumes) != {resources['data'], resources['packages']}
            or generation.networks != [resources['network']]
            or any(m.container_id != resources[m.role] for m in generation.members if m.role in {'api', 'mcp'})):
        raise ValueError('Management generation contract changed')
    if generation.profile == 'managed-private-v1':
        if (generation.release_identity is None or generation.release_identity.kind != 'baseline'
                or generation.release_identity != baseline_release_identity(config.installation_id)):
            raise ValueError('Management baseline release identity changed')
    labels = _labels(config.installation_id, generation.id, binding['nonce'])
    paths = {key: _observe_volume(resources[key], labels, resources[key + '_identity'],
                                  identity_protocol=identity_protocol)[0] for key in ('data', 'packages')}
    _observe_network(resources['network'], resources['network_id'], labels)
    expected_env = _guard(config.installation_id, generation.id, registration, root, config_digest)
    return {'registration': registration, 'resources': resources, 'labels': labels,
            'expected_env': expected_env, 'volume_paths': paths}


def _target_release_spec(installation: str, source_generation: str, target_generation: str,
                         bundle_id: str, staging_root: Path, *, allow_stopped: bool = False) -> tuple[dict, dict]:
    if not _ID.fullmatch(target_generation) or target_generation == source_generation:
        raise ValueError('Target generation identity unavailable')
    registration, root = _identity(installation, source_generation)
    with closing(_journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?',
                         (installation, source_generation)).fetchone()
    if row is None or row[0] != 'running':
        raise ValueError('Baseline generation is not running')
    binding, resources = json.loads(row[1]), json.loads(row[2])
    env_path, config_digest, _ = _configuration(root, installation)
    identity_protocol = _storage_protocol(registration)
    if (binding['registration'] != registration or binding['supervisor_sha256'] != _SOURCE
            or binding.get('storage_identity_protocol', 'device-inode.v1') != identity_protocol
            or binding['config_sha256'] != config_digest
            or set(resources) != {'data', 'data_identity', 'packages', 'packages_identity', 'network', 'network_id', 'api', 'mcp'}):
        raise ValueError('Baseline generation binding changed')
    expected_env = _guard(installation, source_generation, registration, root, config_digest)
    states = [item['running'] for item in _observe(registration, resources,
              _labels(installation, source_generation, binding['nonce']), expected_env, identity_protocol).values()]
    if (not allow_stopped and not all(states)) or (allow_stopped and any(states) and not all(states)):
        raise ValueError('Baseline generation unavailable or ambiguous')

    data_path, _ = _observe_volume(resources['data'], _labels(installation, source_generation, binding['nonce']),
                                   resources['data_identity'], identity_protocol=identity_protocol)
    from deployer.management_schema_observer import observe_schema
    schema = observe_schema(Path(data_path) / 'lynewright.sqlite3')
    release = _verify_target_release(installation, bundle_id, staging_root,
                                    schema_version=schema['user_version'])
    images = _json(['image', 'inspect', '--format=json', release.image_id])
    if (len(images) != 1 or str(images[0].get('Id', '')).removeprefix('sha256:') != release.image_id[7:]
            or (images[0].get('Config', {}).get('Labels') or {}).get('org.opencontainers.image.version') != release.target_version):
        raise ValueError('Staged target image unavailable or changed')

    target_nonce = hashlib.sha256(canonical({'installation': installation, 'generation': target_generation,
        'source_binding': hashlib.sha256(row[1]).hexdigest(), 'bundle_id': bundle_id})).hexdigest()[:32]
    launch_specs = [{'role': role, 'service_id': role, 'container_id': None,
        'image_id': release.image_id, 'runtime_sha256': None,
        'argv': _launch_args(installation, target_generation, role, release.image_id, resources,
                             env_path, target_nonce, identity_protocol)} for role in ('api', 'mcp')]
    spec = {'protocol': 'lynewright.managed-generation-target-spec.v1', 'installation_id': installation,
        'source_generation': source_generation, 'target_generation': target_generation,
        'release_identity': release.model_dump(), 'runtime_account': registration['runtime_account'],
        'runtime_uid': registration['runtime_uid'], 'container_user': '0:0',
        'configuration_sha256': config_digest, 'environment_sha256': hashlib.sha256(canonical(expected_env)).hexdigest(),
        'storage_identity_protocol': identity_protocol,
        'network': {'name': resources['network'], 'id': resources['network_id']},
        'stores': [{'name': resources[key], 'identity': resources[key + '_identity'], 'destination': dest}
                   for key, dest in (('data', '/data'), ('packages', '/packages'))],
        'members': launch_specs, 'requires_generation_fence': True,
        'ingress': {'target_changes': 'none', 'cutover_authorized': False},
        'host_effects': 'inspection-only', 'launch_authorized': False, 'cutover_authorized': False}
    current_registration, current_root = _identity(installation, source_generation)
    if current_registration != registration or current_root != root:
        raise ValueError('Baseline installation identity changed')
    durable = {'installation_id': installation, 'source_generation': source_generation,
        'target_generation': target_generation, 'base_registration_sha256': release.base_registration_sha256,
        'source_binding_sha256': hashlib.sha256(row[1]).hexdigest(),
        'configuration_sha256': config_digest, 'supervisor_sha256': _SOURCE,
        'storage_identity_protocol': identity_protocol,
        'release_identity': release.model_dump(), 'target_spec_sha256': hashlib.sha256(canonical(spec)).hexdigest()}
    return durable, spec


def prepare_target_release(installation: str, source_generation: str, target_generation: str,
                           bundle_id: str, staging_root: Path) -> dict:
    """Durably bind a signed target to a fixed launch spec; does not launch it."""
    try:
        registration, root = _identity(installation, source_generation)
    except Exception:
        raise ValueError('Target installation unavailable') from None
    binding, spec = _target_release_spec(installation, source_generation, target_generation, bundle_id, staging_root)
    db = _journal(root)
    try:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM generations WHERE installation=? AND generation=?',
                      (installation, target_generation)).fetchone():
            raise ValueError('Target generation already exists')
        try:
            db.execute('INSERT INTO release_plans VALUES(?,?,?,?,?,?)',
                (installation, target_generation, source_generation, 'reserved', canonical(binding), canonical(spec)))
        except sqlite3.IntegrityError:
            raise ValueError('Target generation already reserved') from None
        db.commit()
        try:
            current_binding, current_spec = _target_release_spec(
                installation, source_generation, target_generation, bundle_id, staging_root)
            if current_binding != binding or current_spec != spec:
                raise ValueError('Target release changed during preparation')
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("UPDATE release_plans SET phase='prepared' WHERE installation=? AND generation=? AND phase='reserved'",
                                 (installation, target_generation))
            if changed.rowcount != 1:
                raise ValueError('Target release reservation changed')
            db.commit()
        except BaseException:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE release_plans SET phase='uncertain' WHERE installation=? AND generation=? AND phase='reserved'",
                       (installation, target_generation))
            db.commit()
            raise
    finally:
        db.close()
    return {'installation_id': installation, 'generation_id': target_generation, 'source_generation': source_generation,
        'status': 'prepared', 'release_identity': binding['release_identity'], 'launch_spec': spec,
        'launch_authorized': False, 'cutover_authorized': False}


def observe_target_release(installation: str, target_generation: str, staging_root: Path) -> dict:
    registration, root = _identity(installation, target_generation)
    with closing(_journal(root, create=False)) as db:
        row = db.execute('SELECT source_generation,phase,binding,spec FROM release_plans WHERE installation=? AND generation=?',
                         (installation, target_generation)).fetchone()
    if row is None:
        raise ValueError('Target generation plan unavailable')
    source_generation, phase, binding_raw, spec_raw = row
    binding, spec = json.loads(binding_raw), json.loads(spec_raw)
    if phase != 'prepared':
        return {'installation_id': installation, 'generation_id': target_generation, 'source_generation': source_generation,
                'status': 'uncertain', 'replay_forbidden': True, 'launch_authorized': False,
                'cutover_authorized': False}
    try:
        current_binding, current_spec = _target_release_spec(installation, source_generation, target_generation,
            binding['release_identity']['bundle_id'], staging_root, allow_stopped=True)
        if (binding != current_binding or spec != current_spec or registration != read_registration(installation)
                or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE):
            raise ValueError
    except Exception:
        with closing(_journal(root)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE release_plans SET phase='uncertain' WHERE installation=? AND generation=? AND phase='prepared'",
                       (installation, target_generation))
            db.commit()
        raise ValueError('Target release plan changed; claim retained') from None
    return {'installation_id': installation, 'generation_id': target_generation, 'source_generation': source_generation,
        'status': 'prepared', 'release_identity': binding['release_identity'], 'launch_spec': spec,
        'launch_authorized': False, 'cutover_authorized': False}


def readiness(installation: str, generation: str) -> dict:
    registration, root = _identity(installation, generation)
    identity_protocol = _storage_protocol(registration)
    with closing(_journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?', (installation, generation)).fetchone()
    if row is None or row[0] != 'running':
        raise ValueError('Managed generation readiness unavailable')
    binding, resources = json.loads(row[1]), json.loads(row[2])
    if (binding['registration'] != registration or binding['supervisor_sha256'] != _SOURCE
            or binding.get('storage_identity_protocol', 'device-inode.v1') != identity_protocol):
        raise ValueError('Managed generation binding changed')
    token_path = root / (installation + '.' + generation + '.mcp-token')
    from deployer.managed_readiness_provision import verify_credential, _token_identity
    token_identity = _token_identity(token_path, identity_protocol)
    token = owned_file(token_path, private=True, limit=4096)
    if _token_identity(token_path, identity_protocol) != token_identity or not re.fullmatch(rb'[A-Za-z0-9_.~+/-]{16,4096}', token):
        raise ValueError('Provisioned MCP readiness access unavailable')
    _, digest, private = _configuration(root, installation)
    if digest != binding['config_sha256']:
        raise ValueError('Managed generation configuration changed')
    expected = _guard(installation, generation, registration, root, digest)
    labels = _labels(installation, generation, binding['nonce'])
    before = _observe(registration, resources, labels, expected)
    if not all(item['running'] for item in before.values()):
        raise ValueError('Managed generation readiness unavailable')
    issued_state, issued_identity = verify_credential(installation, generation, registration, root, private, binding, resources, before, token_path)
    if (issued_identity != token_identity or _token_identity(token_path, identity_protocol) != token_identity
            or owned_file(token_path, private=True, limit=4096) != token):
        raise ValueError('Provisioned MCP readiness access changed')
    evidence = []
    for role in ('api', 'mcp'):
        nonce = secrets.token_hex(32)
        probe_input = {'role': role, 'nonce': nonce, 'key': private['LYNEWRIGHT_MANAGED_READINESS_KEY'],
                       'token': token.decode('ascii') if role == 'mcp' else ''}
        if identity_protocol != 'device-inode.v1':
            probe_input['storage_identity_protocol'] = identity_protocol
        request = canonical(probe_input)
        result = _bounded_probe(['exec', '--interactive', resources[role], 'python', '-I', '-c', _READINESS_PROBE], request, timeout=30)
        try:
            value = json.loads(result.stdout)
            if (result.returncode or not isinstance(value, dict)
                    or set(value) != {'role', 'nonce', 'database_identity_sha256', 'stores_sha256', 'mcp_authenticated'}
                    or value['role'] != role or value['nonce'] != nonce or value['mcp_authenticated'] is not (role == 'mcp')
                    or any(not isinstance(value[key], str) or not _HEX.fullmatch(value[key]) for key in ('database_identity_sha256', 'stores_sha256'))):
                raise ValueError
            evidence.append((value['database_identity_sha256'], value['stores_sha256']))
        except (ValueError, TypeError, KeyError):
            raise ValueError('Managed application readiness unverified') from None
        if _guard(installation, generation, registration, root, digest) != expected or _observe(registration, resources, labels, expected) != before:
            raise ValueError('Managed generation changed during readiness')
        if (_token_identity(token_path, identity_protocol) != token_identity
                or owned_file(token_path, private=True, limit=4096) != token):
            raise ValueError('Provisioned MCP readiness access changed')
    if evidence[0] != evidence[1]:
        raise ValueError('Managed services use different databases')
    if issued_state != {'database_identity_sha256': evidence[0][0], 'stores_sha256': evidence[0][1]}:
        raise ValueError('Managed readiness state changed since issuance')
    return {'installation_id': installation, 'generation_id': generation, 'status': 'ready',
            'database_identity_sha256': evidence[0][0], 'stores_sha256': evidence[0][1], 'members': before, 'mcp_authenticated': True,
            'replay_forbidden': True, 'cutover_authorized': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('launch', 'observe', 'readiness'))
    parser.add_argument('installation')
    parser.add_argument('generation')
    args = parser.parse_args()
    try:
        result = {'launch': launch, 'observe': observe, 'readiness': readiness}[args.action](args.installation, args.generation)
    except Exception:
        raise SystemExit('Managed generation unavailable or unverified') from None
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
