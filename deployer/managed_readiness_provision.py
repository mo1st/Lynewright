"""Human-signed, one-shot private OAuth readiness credential provisioning."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer import managed_generation_supervisor as supervisor
from deployer.managed_profile_bootstrap import ROOT, _root_file, _sync_directory, _trust_keys
from deployer.management_config import owned_file
from deployer.management_journal import canonical

_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_SCOPE = ['system:read']
_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
_AUTH = r'''import json,sys,urllib.request
v=json.load(sys.stdin)
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): raise ValueError("redirect")
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
def post(path,payload,token=""):
 headers={"Content-Type":"application/json"}
 if token: headers["Authorization"]="Bearer "+token
 req=urllib.request.Request("http://127.0.0.1:8000"+path,data=json.dumps(payload).encode(),headers=headers,method="POST")
 with opener.open(req,timeout=5) as response:
  raw=response.read(8193)
  if len(raw)>8192: raise ValueError("response")
  return json.loads(raw) if raw else {}
login=post("/api/auth/login",{"email":v["email"],"password":v["password"]})
token=login["token"]; user=login["user"]
try:
 if type(user["id"]) is not int or user["id"]<=0 or user["role"]!="admin" or user["is_active"] is not True: raise ValueError("administrator")
 print(json.dumps({"admin_id":user["id"]},separators=(",", ":")))
finally:
 try: post("/api/auth/logout",{},token)
 except Exception: pass
'''
_ISSUE = r'''import base64,hashlib,json,secrets,sys,urllib.error,urllib.parse,urllib.request
v=json.load(sys.stdin)
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): return None
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
api="http://127.0.0.1:8000"; mcp="http://"+v["mcp_ip"]+":8001"
def request(base,path,method="GET",body=None,token="",form=False):
 headers={}; data=None
 if body is not None:
  data=(urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode())
  headers["Content-Type"]="application/x-www-form-urlencoded" if form else "application/json"
 if token: headers["Authorization"]="Bearer "+token
 req=urllib.request.Request(base+path,data=data,headers=headers,method=method)
 try: response=opener.open(req,timeout=5)
 except urllib.error.HTTPError as exc:
  if exc.code!=302: raise
  response=exc
 with response:
  raw=response.read(16385)
  if len(raw)>16384: raise ValueError("response")
  return response.status,response.headers,raw
def obj(raw): return json.loads(raw)
status,_,raw=request(api,"/api/auth/login","POST",{"email":v["email"],"password":v["password"]})
login=obj(raw); session=login["token"]; user=login["user"]
try:
 if status!=200 or user["id"]!=v["admin_id"] or user["role"]!="admin" or user["is_active"] is not True: raise ValueError("administrator")
 redirect="http://127.0.0.1:8765/callback"; resource=v["origin"]+"/mcp"
 verifier=secrets.token_urlsafe(48); challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
 status,_,raw=request(mcp,"/register","POST",{"client_name":"lynewright-readiness-"+v["operation"],"redirect_uris":[redirect],"token_endpoint_auth_method":"none","grant_types":["authorization_code","refresh_token"],"response_types":["code"],"scope":"system:read"})
 if status!=201: raise ValueError("registration")
 client=obj(raw)["client_id"]
 query=urllib.parse.urlencode({"client_id":client,"response_type":"code","redirect_uri":redirect,"state":v["operation"],"scope":"system:read","code_challenge":challenge,"code_challenge_method":"S256","resource":resource})
 status,headers,_=request(mcp,"/authorize?"+query)
 location=urllib.parse.urlsplit(headers["location"]); query=urllib.parse.parse_qs(location.query,strict_parsing=True)
 if status!=302 or location.scheme+"://"+location.netloc!=v["origin"] or location.path!="/mcp-connect" or set(query)!={"request"} or len(query["request"])!=1: raise ValueError("authorization")
 rid=query["request"][0]
 if not rid or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for c in rid): raise ValueError("request")
 status,_,raw=request(api,"/api/mcp-oauth/requests/"+rid+"/decision","POST",{"approved":True,"scopes":["system:read"],"confirm_writes":False},session)
 callback=urllib.parse.urlsplit(obj(raw)["redirect_to"]); query=urllib.parse.parse_qs(callback.query,strict_parsing=True)
 if status!=200 or callback.scheme+"://"+callback.netloc+callback.path!=redirect or query.get("state")!=[v["operation"]] or len(query.get("code",[]))!=1: raise ValueError("consent")
 status,_,raw=request(mcp,"/token","POST",{"grant_type":"authorization_code","client_id":client,"code":query["code"][0],"redirect_uri":redirect,"code_verifier":verifier,"resource":resource},form=True)
 result=obj(raw)
 if status!=200 or result.get("scope")!="system:read" or result.get("token_type","").lower()!="bearer" or type(result.get("expires_in")) is not int or not 1<=result["expires_in"]<=3600: raise ValueError("token")
 print(json.dumps({"access_token":result["access_token"],"expires_in":result["expires_in"],"client_id":client},separators=(",", ":")))
finally:
 try: request(api,"/api/auth/logout","POST",{},session)
 except Exception: pass
'''


def _approver():
    value = _root_file(ROOT / 'readiness-approver.pub', 65).decode('ascii').strip()
    if not re.fullmatch(r'[a-f0-9]{64}', value):
        raise ValueError('Independent readiness approver unavailable')
    key = bytes.fromhex(value)
    if key in _trust_keys():
        raise ValueError('Readiness approver must be independent of release trust')
    return key


def _table(db):
    db.execute('CREATE TABLE IF NOT EXISTS readiness_provisions (id TEXT PRIMARY KEY, nonce TEXT NOT NULL UNIQUE, installation TEXT NOT NULL, generation TEXT NOT NULL, status TEXT NOT NULL, intent BLOB NOT NULL, digest TEXT NOT NULL, signature BLOB, evidence BLOB)')


def _row(db, operation_id):
    if not isinstance(operation_id, str) or not re.fullmatch(r'[a-f0-9]{32}', operation_id):
        raise ValueError('Provisioning unavailable')
    db.row_factory = sqlite3.Row
    row = db.execute('SELECT * FROM readiness_provisions WHERE id=?', (operation_id,)).fetchone()
    if row is None:
        raise ValueError('Provisioning unavailable')
    return row


def _decision(intent, digest):
    version = 'v2' if intent.get('protocol') == 'lynewright.readiness-provision.v2' else 'v1'
    return {'protocol': 'lynewright.readiness-provision.decision.' + version, 'operation_id': intent['id'],
            'installation_id': intent['installation_id'], 'audience': intent['audience'], 'nonce': intent['nonce'],
            'expires_at': intent['expires_at'], 'intent_sha256': digest, 'decision': 'approve'}


def _state(installation, generation):
    registration, root = supervisor._identity(installation, generation)
    identity_protocol = supervisor._storage_protocol(registration)
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?', (installation, generation)).fetchone()
    if row is None or row[0] != 'running':
        raise ValueError('Private generation unavailable')
    binding, resources = json.loads(row[1]), json.loads(row[2])
    if binding['registration'] != registration or binding['supervisor_sha256'] != supervisor._SOURCE:
        raise ValueError('Private generation changed')
    _, digest, private = supervisor._configuration(root, installation)
    if digest != binding['config_sha256']:
        raise ValueError('Private generation configuration changed')
    env = supervisor._guard(installation, generation, registration, root, digest)
    observed = supervisor._observe(registration, resources, supervisor._labels(installation, generation, binding['nonce']), env)
    if not all(item['running'] for item in observed.values()):
        raise ValueError('Private generation unavailable')
    state_evidence = None
    for role in ('api', 'mcp'):
        nonce = secrets.token_hex(32)
        request = {'role': role, 'nonce': nonce, 'key': private['LYNEWRIGHT_MANAGED_READINESS_KEY'], 'token': '', 'identity_only': True}
        if identity_protocol != 'device-inode.v1':
            request['storage_identity_protocol'] = identity_protocol
        proof_input = canonical(request)
        proof_result = supervisor._bounded_probe(['exec', '--interactive', resources[role], 'python', '-I', '-c', supervisor._READINESS_PROBE], proof_input, timeout=30)
        try:
            proof = json.loads(proof_result.stdout)
            if (proof_result.returncode or set(proof) != {'role', 'nonce', 'database_identity_sha256', 'stores_sha256', 'mcp_authenticated'}
                    or proof['role'] != role or proof['nonce'] != nonce or proof['mcp_authenticated'] is not False
                    or any(not isinstance(proof[key], str) or not re.fullmatch(r'[a-f0-9]{64}', proof[key])
                           for key in ('database_identity_sha256', 'stores_sha256'))):
                raise ValueError
            current = {key: proof[key] for key in ('database_identity_sha256', 'stores_sha256')}
            if state_evidence is not None and current != state_evidence:
                raise ValueError
            state_evidence = current
        except (ValueError, TypeError, KeyError):
            raise ValueError('Private service state identity unavailable') from None
    inspected = supervisor._json(['container', 'inspect', '--format=json', resources['mcp']])
    try:
        ip = str(ipaddress.IPv4Address(inspected[0]['NetworkSettings']['Networks'][resources['network']]['IPAddress']))
        if len(inspected) != 1 or inspected[0]['Id'] != resources['mcp'] or not any(ipaddress.IPv4Address(ip) in network for network in _NETWORKS):
            raise ValueError
    except (KeyError, TypeError, ValueError, IndexError):
        raise ValueError('Private MCP address unavailable') from None
    if supervisor._guard(installation, generation, registration, root, digest) != env or supervisor._observe(registration, resources, supervisor._labels(installation, generation, binding['nonce']), env) != observed:
        raise ValueError('Private generation changed')
    return registration, root, private, binding, resources, observed, ip, state_evidence


def _admin(resources, private):
    raw = canonical({'email': private['LYNEWRIGHT_BOOTSTRAP_EMAIL'], 'password': private['LYNEWRIGHT_BOOTSTRAP_PASSWORD']})
    result = supervisor._bounded_probe(['exec', '--interactive', resources['api'], 'python', '-I', '-c', _AUTH], raw, timeout=30)
    try:
        value = json.loads(result.stdout)
        if result.returncode or set(value) != {'admin_id'} or type(value['admin_id']) is not int or value['admin_id'] <= 0:
            raise ValueError
        return value['admin_id']
    except (ValueError, TypeError, KeyError):
        raise ValueError('Application administrator authentication unavailable') from None


def prepare(installation: str, generation: str) -> dict:
    registration, root, private, binding, resources, observed, ip, state_evidence = _state(installation, generation)
    destination = installation + '.' + generation + '.mcp-token'
    if (root / destination).exists() or (root / destination).is_symlink():
        raise ValueError('Readiness credential already exists')
    admin_id = _admin(resources, private)
    if _state(installation, generation)[3:] != (binding, resources, observed, ip, state_evidence):
        raise ValueError('Private generation changed')
    approver = _approver()
    identity_protocol = supervisor._storage_protocol(registration)
    intent = {'protocol': ('lynewright.readiness-provision.v2' if identity_protocol != 'device-inode.v1'
                           else 'lynewright.readiness-provision.v1'), 'id': secrets.token_hex(16),
              'installation_id': installation, 'generation_id': generation,
              'audience': private['LYNEWRIGHT_PUBLIC_URL'] + '/mcp', 'admin_id': admin_id,
              'image_id': registration['image_id'], 'config_sha256': binding['config_sha256'],
              'supervisor_sha256': supervisor._SOURCE, 'provisioner_sha256': _SOURCE,
              'resources': resources, 'processes': observed, 'mcp_ip': ip, 'state_evidence': state_evidence, 'destination': destination,
              'scope': _SCOPE, 'grant_purpose': 'private-managed-readiness', 'max_token_seconds': 3600,
              'approver_sha256': hashlib.sha256(approver).hexdigest(), 'expires_at': int(time.time()) + 300,
              'nonce': secrets.token_hex(32), 'cutover_authorized': False}
    if identity_protocol != 'device-inode.v1':
        intent['storage_identity_protocol'] = identity_protocol
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    with closing(supervisor._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        for pending_id, pending_raw in db.execute("SELECT id,intent FROM readiness_provisions WHERE installation=? AND generation=? AND status IN ('pending','approved')", (installation, generation)).fetchall():
            if json.loads(pending_raw)['expires_at'] <= time.time():
                db.execute("UPDATE readiness_provisions SET status='expired' WHERE id=? AND status IN ('pending','approved')", (pending_id,))
        if db.execute("SELECT 1 FROM readiness_provisions WHERE installation=? AND generation=? AND status IN ('pending','approved','issuing','publishing','uncertain')", (installation, generation)).fetchone():
            raise ValueError('Readiness provisioning already pending or uncertain')
        previous = db.execute("SELECT evidence FROM readiness_provisions WHERE installation=? AND generation=? AND status='verified'", (installation, generation)).fetchall()
        if any(json.loads(item[0])['expires_at'] > time.time() for item in previous):
            raise ValueError('Previous readiness authorization has not expired')
        if db.execute('SELECT count(*) FROM readiness_provisions WHERE installation=?', (installation,)).fetchone()[0] >= 64:
            raise ValueError('Readiness provisioning limit reached')
        db.execute('INSERT INTO readiness_provisions(id,nonce,installation,generation,status,intent,digest) VALUES(?,?,?,?,?,?,?)',
                   (intent['id'], intent['nonce'], installation, generation, 'pending', canonical(intent), digest))
        db.commit()
    return {'id': intent['id'], 'status': 'pending', 'intent': intent, 'digest': digest, 'cutover_authorized': False}


def decide(installation: str, generation: str, operation_id: str, signature_hex: str) -> dict:
    _, root = supervisor._identity(installation, generation)
    if not isinstance(signature_hex, str) or not re.fullmatch(r'[a-f0-9]{128}', signature_hex):
        raise ValueError('Invalid human decision')
    with closing(supervisor._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        row = _row(db, operation_id)
        intent = json.loads(row['intent'])
        if (row['installation'] != installation or row['generation'] != generation or row['status'] != 'pending'
                or intent['expires_at'] <= time.time() or row['nonce'] != intent['nonce'] or hashlib.sha256(canonical(intent)).hexdigest() != row['digest']
                or hashlib.sha256(_approver()).hexdigest() != intent['approver_sha256']):
            raise ValueError('Readiness decision unavailable')
        try:
            Ed25519PublicKey.from_public_bytes(_approver()).verify(bytes.fromhex(signature_hex), canonical(_decision(intent, row['digest'])))
        except (InvalidSignature, ValueError):
            raise ValueError('Invalid human decision') from None
        db.execute("UPDATE readiness_provisions SET status='approved',signature=? WHERE id=?", (bytes.fromhex(signature_hex), operation_id))
        db.commit()
    return {'id': operation_id, 'status': 'approved', 'cutover_authorized': False}


def _approved(row, installation, generation):
    intent = json.loads(row['intent'])
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if (row['installation'] != installation or row['generation'] != generation or row['status'] not in {'approved', 'issuing', 'publishing'}
            or intent['id'] != row['id'] or intent['nonce'] != row['nonce'] or intent['installation_id'] != installation or intent['generation_id'] != generation
            or intent['scope'] != _SCOPE or intent['grant_purpose'] != 'private-managed-readiness' or intent['max_token_seconds'] != 3600
            or intent['cutover_authorized'] is not False or intent['expires_at'] <= time.time() or digest != row['digest']
            or intent['provisioner_sha256'] != _SOURCE or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE
            or hashlib.sha256(_approver()).hexdigest() != intent['approver_sha256']):
        raise ValueError('Readiness approval changed')
    try:
        Ed25519PublicKey.from_public_bytes(_approver()).verify(row['signature'], canonical(_decision(intent, digest)))
    except (InvalidSignature, ValueError, TypeError):
        raise ValueError('Readiness approval invalid') from None
    return intent


def _check(intent):
    registration, root, private, binding, resources, observed, ip, state_evidence = _state(intent['installation_id'], intent['generation_id'])
    identity_protocol = supervisor._storage_protocol(registration)
    expected_protocol = ('lynewright.readiness-provision.v2' if identity_protocol != 'device-inode.v1'
                         else 'lynewright.readiness-provision.v1')
    if (intent.get('protocol') != expected_protocol
            or intent.get('storage_identity_protocol', 'device-inode.v1') != identity_protocol
            or intent['audience'] != private['LYNEWRIGHT_PUBLIC_URL'] + '/mcp' or intent['image_id'] != registration['image_id']
            or intent['config_sha256'] != binding['config_sha256'] or intent['supervisor_sha256'] != supervisor._SOURCE
            or intent['resources'] != resources or intent['processes'] != observed or intent['mcp_ip'] != ip or intent['state_evidence'] != state_evidence
            or intent['destination'] != intent['installation_id'] + '.' + intent['generation_id'] + '.mcp-token'
            or _admin(resources, private) != intent['admin_id']):
        raise ValueError('Readiness provisioning binding changed')
    if _state(intent['installation_id'], intent['generation_id']) != (registration, root, private, binding, resources, observed, ip, state_evidence):
        raise ValueError('Private generation changed during authentication')
    return root, private, resources


def _token_identity(path, identity_protocol='device-inode.v1'):
    info = path.stat(follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (os.name == 'posix' and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600))):
        raise ValueError('Readiness credential storage unverified')
    if identity_protocol == 'lynewright.ext4-storage-object.v2':
        from backend.app.storage_identity import identity_digest
        identity = identity_digest(path)
        after = path.stat(follow_symlinks=False)
        if (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink) != (
                after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_gid, after.st_nlink):
            raise ValueError('Readiness credential storage changed')
        return identity
    if identity_protocol != 'device-inode.v1':
        raise ValueError('Unsupported readiness identity protocol')
    return hashlib.sha256(canonical({'device': info.st_dev, 'inode': info.st_ino,
                                     'ctime_ns': info.st_ctime_ns, 'size': info.st_size})).hexdigest()


def apply(installation: str, generation: str, operation_id: str) -> dict:
    _, root = supervisor._identity(installation, generation)
    with closing(supervisor._journal(root)) as db:
        _table(db)
        row = _row(db, operation_id)
        intent = _approved(row, installation, generation)
        if row['status'] != 'approved':
            raise ValueError('Readiness provisioning already claimed')
        _check(intent)
        db.execute('BEGIN IMMEDIATE')
        row = _row(db, operation_id)
        intent = _approved(row, installation, generation)
        if row['status'] != 'approved':
            raise ValueError('Readiness provisioning already claimed')
        db.execute("UPDATE readiness_provisions SET status='issuing' WHERE id=?", (operation_id,))
        db.commit()
        try:
            _approved(_row(db, operation_id), installation, generation)
            root, private, resources = _check(intent)
            _approved(_row(db, operation_id), installation, generation)
            target = root / intent['destination']
            if target.exists() or target.is_symlink():
                raise ValueError('Readiness credential already exists')
            payload = canonical({'email': private['LYNEWRIGHT_BOOTSTRAP_EMAIL'], 'password': private['LYNEWRIGHT_BOOTSTRAP_PASSWORD'],
                                 'admin_id': intent['admin_id'], 'mcp_ip': intent['mcp_ip'],
                                 'origin': private['LYNEWRIGHT_PUBLIC_URL'], 'operation': operation_id})
            issued_before = int(time.time())
            result = supervisor._bounded_probe(['exec', '--interactive', resources['api'], 'python', '-I', '-c', _ISSUE], payload, timeout=60)
            value = json.loads(result.stdout)
            if (result.returncode or not isinstance(value, dict) or set(value) != {'access_token', 'expires_in', 'client_id'}
                    or not isinstance(value['access_token'], str) or not re.fullmatch(r'lwo_[A-Za-z0-9_-]{16,256}', value['access_token'])
                    or type(value['expires_in']) is not int or not 1 <= value['expires_in'] <= 3600
                    or not isinstance(value['client_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value['client_id'])):
                raise ValueError('Issued readiness credential unverified')
            _approved(_row(db, operation_id), installation, generation)
            _check(intent)
            _approved(_row(db, operation_id), installation, generation)
            evidence = {'client_id': value['client_id'], 'expires_at': issued_before + value['expires_in']}
            if evidence['expires_at'] <= time.time():
                raise ValueError('Issued readiness credential expired')
            db.execute("UPDATE readiness_provisions SET status='publishing',evidence=? WHERE id=?", (canonical(evidence), operation_id))
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                os.fchmod(fd, 0o600)
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
                    raise ValueError('Readiness credential storage unverified')
                with os.fdopen(fd, 'wb', closefd=False) as stream:
                    stream.write(value['access_token'].encode('ascii'))
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                os.close(fd)
            _sync_directory(root)
            identity = _token_identity(target, intent.get('storage_identity_protocol', 'device-inode.v1'))
            if supervisor.owned_file(target, private=True, limit=4096) != value['access_token'].encode('ascii'):
                raise ValueError('Readiness credential storage unverified')
            _approved(_row(db, operation_id), installation, generation)
            _check(intent)
            _approved(_row(db, operation_id), installation, generation)
            if _token_identity(target, intent.get('storage_identity_protocol', 'device-inode.v1')) != identity:
                raise ValueError('Readiness credential storage changed')
            published_token = supervisor.owned_file(target, private=True, limit=4096)
            if published_token != value['access_token'].encode('ascii'):
                raise ValueError('Readiness credential storage changed')
            evidence['token_file_identity'] = identity
            if intent['protocol'] == 'lynewright.readiness-provision.v2':
                evidence['token_sha256'] = hashlib.sha256(value['access_token'].encode('ascii')).hexdigest()
            db.execute("UPDATE readiness_provisions SET status='verified',evidence=? WHERE id=? AND status='publishing'", (canonical(evidence), operation_id))
            return {'id': operation_id, 'status': 'verified', 'expires_at': evidence['expires_at'], 'cutover_authorized': False}
        except BaseException:
            db.execute("UPDATE readiness_provisions SET status='uncertain' WHERE id=? AND status IN ('issuing','publishing')", (operation_id,))
            raise


def get(installation: str, generation: str, operation_id: str) -> dict:
    _, root = supervisor._identity(installation, generation)
    with closing(supervisor._journal(root, create=False)) as db:
        row = _row(db, operation_id)
        if row['installation'] != installation or row['generation'] != generation:
            raise ValueError('Provisioning unavailable')
        status = 'uncertain' if row['status'] in {'issuing', 'publishing'} else row['status']
        evidence = json.loads(row['evidence']) if row['evidence'] else None
        return {'id': operation_id, 'status': status, 'evidence': evidence,
                'replay_forbidden': status == 'uncertain', 'cutover_authorized': False}


def verify_credential(installation, generation, registration, root, private, binding, resources, observed, token_path):
    """Require the current file to be the result of a completed signed issuance."""
    identity_protocol = supervisor._storage_protocol(registration)
    expected_protocol = ('lynewright.readiness-provision.v2' if identity_protocol != 'device-inode.v1'
                         else 'lynewright.readiness-provision.v1')
    identity = _token_identity(token_path, identity_protocol)
    token_bytes = owned_file(token_path, private=True, limit=4096)
    token_digest = hashlib.sha256(token_bytes).hexdigest()
    if _token_identity(token_path, identity_protocol) != identity:
        raise ValueError('Signed readiness credential unavailable')
    try:
        with closing(supervisor._journal(root, create=False)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM readiness_provisions WHERE installation=? AND generation=? AND status='verified'", (installation, generation)).fetchall()
    except sqlite3.Error:
        raise ValueError('Signed readiness credential unavailable') from None
    for row in rows:
        intent, evidence = json.loads(row['intent']), json.loads(row['evidence'])
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        if (digest != row['digest'] or intent.get('id') != row['id'] or intent.get('nonce') != row['nonce'] or intent.get('installation_id') != installation
                or intent.get('generation_id') != generation or intent.get('protocol') != expected_protocol
                or intent.get('storage_identity_protocol', 'device-inode.v1') != identity_protocol
                or intent.get('image_id') != registration['image_id']
                or intent.get('audience') != private['LYNEWRIGHT_PUBLIC_URL'] + '/mcp'
                or intent.get('config_sha256') != binding['config_sha256'] or intent.get('supervisor_sha256') != supervisor._SOURCE
                or intent.get('provisioner_sha256') != _SOURCE or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE
                or intent.get('resources') != resources or intent.get('processes') != observed
                or intent.get('scope') != _SCOPE or intent.get('grant_purpose') != 'private-managed-readiness'
                or intent.get('max_token_seconds') != 3600 or intent.get('cutover_authorized') is not False
                or intent.get('destination') != token_path.name or evidence.get('token_file_identity') != identity
                or (expected_protocol == 'lynewright.readiness-provision.v2'
                    and evidence.get('token_sha256') != token_digest)
                or type(evidence.get('expires_at')) is not int or evidence['expires_at'] <= time.time()
                or hashlib.sha256(_approver()).hexdigest() != intent.get('approver_sha256')):
            continue
        try:
            Ed25519PublicKey.from_public_bytes(_approver()).verify(row['signature'], canonical(_decision(intent, digest)))
        except (InvalidSignature, ValueError, TypeError):
            continue
        return intent['state_evidence'], identity
    raise ValueError('Signed readiness credential unavailable or expired')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'decide', 'apply', 'get'))
    parser.add_argument('installation')
    parser.add_argument('generation')
    parser.add_argument('operation_id', nargs='?')
    parser.add_argument('--signature')
    args = parser.parse_args()
    try:
        if args.action == 'prepare' and not args.operation_id and not args.signature:
            result = prepare(args.installation, args.generation)
        elif args.action == 'decide' and args.operation_id and args.signature:
            result = decide(args.installation, args.generation, args.operation_id, args.signature)
        elif args.action in {'apply', 'get'} and args.operation_id and not args.signature:
            result = (apply if args.action == 'apply' else get)(args.installation, args.generation, args.operation_id)
        else:
            raise ValueError('Invalid action')
    except Exception:
        raise SystemExit('Readiness provisioning unavailable or unverified') from None
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
