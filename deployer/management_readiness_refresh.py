"""Human-approved refresh of one private generation's short-lived MCP credential."""
from __future__ import annotations

from contextlib import closing
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer.management_config import owned_file
from deployer.management_generation import GenerationHost, contract_digest
from deployer.management_journal import canonical

POLICY = {
    "protocol": "lynewright.readiness-refresh.v1",
    "scope": ["system:read"],
    "token_lifetime_seconds_max": 3600,
    "oauth": "normal-login-registration-pkce-consent-token",
    "mcp": "authenticated-initialize-and-ping",
    "health": "fresh-hmac-process-and-store-identity",
    "replace": "one-exact-owner-only-generation-token-file",
    "revoke_previous_grant": "fixed-mcp-rfc7009-endpoint-with-exact-old-token-and-client-id",
    "reissue_after_uncertain": False,
    "ingress_opened": False,
    "public_traffic_restored": False,
    "source_restarted": False,
}
RENEWAL_POLICY = {**POLICY, "protocol": "lynewright.readiness-renewal.v1",
                  "basis": "unchanged-generation-with-human-adoption-of-stored-token",
                  "prior_token_provenance": "protected-local-receipt-not-token-byte-signature",
                  "ingress": "closed-and-drained-or-stopped"}
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_HEX = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[a-f0-9]{32}")
_CLIENT = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TOKEN = re.compile(r"lwo_[A-Za-z0-9_-]{16,256}")

_MCP_STATUS = r'''import json,sys,urllib.error,urllib.request
v=json.load(sys.stdin)
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): raise ValueError("redirect")
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
payload=json.dumps({"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"lynewright-readiness-refresh","version":"1"}}}).encode()
request=urllib.request.Request("http://127.0.0.1:8001/mcp",data=payload,headers={"Content-Type":"application/json","Accept":"application/json, text/event-stream","Authorization":"Bearer "+v["token"]},method="POST")
try:
 with opener.open(request,timeout=5) as response:
  status=response.status
  if len(response.read(8193))>8192: raise ValueError("response")
except urllib.error.HTTPError as exc:
 status=exc.code
 exc.read(8193)
if status not in (200,401): raise ValueError("unexpected MCP status")
print(json.dumps({"accepted":status==200,"status":status},separators=(",",":")))
'''

_MCP_REVOKE = r'''import json,sys,urllib.error,urllib.parse,urllib.request
v=json.load(sys.stdin); url="http://127.0.0.1:8001/revoke"
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs): raise ValueError("redirect")
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
body=urllib.parse.urlencode({"token":v["token"],"client_id":v["client_id"],"token_type_hint":"access_token"}).encode()
request=urllib.request.Request(url,data=body,headers={"Content-Type":"application/x-www-form-urlencoded"},method="POST")
with opener.open(request,timeout=5) as response:
 if response.status!=200 or response.read(1): raise ValueError("revocation")
payload=json.dumps({"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"lynewright-readiness-revocation-check","version":"1"}}}).encode()
request=urllib.request.Request("http://127.0.0.1:8001/mcp",data=payload,headers={"Content-Type":"application/json","Accept":"application/json, text/event-stream","Authorization":"Bearer "+v["token"]},method="POST")
try:
 with opener.open(request,timeout=5) as response:
  response.read(8193)
  rejected=response.status==401
except urllib.error.HTTPError as exc:
 rejected=exc.code==401
 exc.read(8193)
if not rejected: raise ValueError("old access token still accepted")
print(json.dumps({"revocation_endpoint_accepted":True,"old_access_rejected":True},separators=(",",":")))
'''


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _approver() -> bytes:
    value = legacy._approver()
    if len(value) != 32:
        raise ValueError("Independent readiness approver unavailable")
    return value


def _source_resume(identity, config, client, journal, operation_id):
    record = journal.verify_history(client.id, operation_id, "generation_source_resume", {"verified"})
    intent = record["intent"]
    members = {member.role: {"service_id": member.service_id, "container_id": member.container_id,
               "image_id": member.image_id, "runtime_sha256": member.runtime_sha256}
               for member in config.generation.members}
    evidence = json.loads(record["evidence"])
    if (intent.get("installation_id") != config.installation_id or intent.get("audience") != config.audience
            or intent.get("source_generation") != config.generation.id
            or intent.get("source_generation_sha256") != contract_digest(config)
            or intent.get("actor") != client.id or intent.get("source_members") != members
            or evidence.get("health") != "identity_verified" or evidence.get("mcp_authenticated") is not False
            or evidence.get("ingress_running") is not False or evidence.get("public_traffic_restored") is not False):
        raise ValueError("Verified private source-resume history unavailable")
    return record


def _ingress_stopped(config):
    observation = GenerationHost().observe(config)
    ingress = [item for item in observation["members"].values() if item.get("role") == "ingress"]
    if len(ingress) != 1 or ingress[0].get("running") is not False:
        raise ValueError("Private ingress must remain stopped")


def policy_for(intent):
    for policy in (POLICY, RENEWAL_POLICY):
        if intent.get("refresh_protocol") == policy["protocol"]:
            return policy
    raise ValueError("Unknown readiness refresh policy")


def validate_renewal_shape(intent):
    value = intent.get("ingress_state")
    if (intent.get("source_resume_id") is not None or intent.get("source_resume_digest") is not None
            or not isinstance(intent.get("previous"), dict) or intent["previous"].get("exists") is not True
            or not isinstance(value, dict) or not isinstance(value.get("container_id"), str)
            or not _HEX.fullmatch(value["container_id"]) or type(value.get("running")) is not bool):
        raise ValueError("Invalid unchanged-generation renewal")
    fields = {"container_id", "running"}
    if value["running"]:
        fields |= {"boot_id", "revision"}
        if (not isinstance(value.get("boot_id"), str) or not _ID.fullmatch(value["boot_id"])
                or type(value.get("revision")) is not int or value["revision"] < 1):
            raise ValueError("Invalid closed-ingress renewal proof")
    if set(value) != fields:
        raise ValueError("Invalid unchanged-generation renewal")


def _closed_ingress(config):
    observation = GenerationHost().observe(config)
    ingress = [v for v in observation["members"].values() if v.get("role") == "ingress"]
    if len(ingress) != 1 or type(ingress[0].get("running")) is not bool:
        raise ValueError("Private ingress state unavailable")
    member, = [m for m in config.generation.members if m.role == "ingress"]
    proof = {"container_id": member.container_id, "running": ingress[0]["running"]}
    if proof["running"]:
        from deployer.managed_ingress_launcher import live
        state = live(config.installation_id, config.generation.id)
        if (state["status"] != "closed" or state["active_target"] is not None or state["inflight"] != 0
                or state["drain_verified"] is not True):
            raise ValueError("Private ingress must remain closed and drained")
        proof.update(boot_id=state["boot_id"], revision=state["revision"])
    return proof


_V1_STORAGE = 'device-inode.v1'
_V2_STORAGE = 'lynewright.ext4-storage-object.v2'


def _credential_protocol(intent):
    if intent.get('protocol') == 'lynewright.readiness-provision.v1' and 'storage_identity_protocol' not in intent:
        return _V1_STORAGE
    if intent.get('protocol') == 'lynewright.readiness-provision.v2' and intent.get('storage_identity_protocol') == _V2_STORAGE:
        return _V2_STORAGE
    raise ValueError('Invalid readiness storage protocol')


def _renewal_anchor(root, config, intent):
    validate_renewal_shape(intent)
    previous = intent["previous"]
    with closing(supervisor._journal(root, create=False)) as db:
        row = legacy._row(db, previous["operation_id"])
    old, evidence = json.loads(row["intent"]), json.loads(row["evidence"] or "null")
    digest = _intent_digest(old)
    if (row["status"] != "verified" or row["installation"] != config.installation_id
            or row["generation"] != config.generation.id or row["digest"] != digest
            or digest != previous["intent_sha256"] or old.get("id") != row["id"]
            or old.get("nonce") != row["nonce"] or not isinstance(evidence, dict)
            or evidence.get("client_id") != previous["client_id"]
            or evidence.get("expires_at") != previous["expires_at"]
            or evidence.get("token_file_identity") != previous["identity_sha256"]
            or _credential_protocol(old) != _credential_protocol(intent)):
        raise ValueError("Previous signed readiness proof unavailable")
    _check_previous_token_digest(old, evidence, previous["token_sha256"])
    try:
        Ed25519PublicKey.from_public_bytes(_approver()).verify(row["signature"], canonical(legacy._decision(old, digest)))
    except (InvalidSignature, ValueError, TypeError):
        raise ValueError("Previous signed readiness proof invalid") from None
    fields = ("protocol", "installation_id", "generation_id", "audience", "admin_id", "image_id",
              "config_sha256", "supervisor_sha256", "provisioner_sha256", "resources", "processes", "mcp_ip",
              "state_evidence", "destination", "scope", "grant_purpose", "max_token_seconds", "approver_sha256")
    if any(old.get(key) != intent[key] for key in fields):
        raise ValueError("Readiness generation changed; recovery approval required")


def _check_previous_token_digest(intent, evidence, digest):
    # Initial provisioning retained inode/ctime/size identity only; refreshed proofs must also retain exact bytes.
    retained = evidence.get("token_sha256")
    if (retained is not None and retained != digest) or (retained is None and
            ("refresh_protocol" in intent or _credential_protocol(intent) == _V2_STORAGE)):
        raise ValueError("Previous readiness credential digest changed")


def _admin(resources, private):
    return legacy._admin(resources, private)


def _latest_proof(db, installation, generation, approver, identity_protocol=_V1_STORAGE):
    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT * FROM readiness_provisions WHERE installation=? AND generation=? AND status='verified' ORDER BY rowid DESC LIMIT 8",
                      (installation, generation)).fetchall()
    for row in rows:
        try:
            intent, evidence = json.loads(row["intent"]), json.loads(row["evidence"])
            digest = _sha(canonical(intent))
            if (digest != row["digest"] or intent.get("id") != row["id"] or intent.get("nonce") != row["nonce"]
                    or intent.get("installation_id") != installation or intent.get("generation_id") != generation
                    or _credential_protocol(intent) != identity_protocol
                    or intent.get("destination") != f"{installation}.{generation}.mcp-token"
                    or intent.get("scope") != ["system:read"]
                    or evidence.get("client_id") is None or not _CLIENT.fullmatch(evidence["client_id"])
                    or type(evidence.get("expires_at")) is not int
                    or not isinstance(evidence.get("token_file_identity"), str)
                    or not _HEX.fullmatch(evidence["token_file_identity"])):
                continue
            Ed25519PublicKey.from_public_bytes(approver).verify(row["signature"], canonical(legacy._decision(intent, digest)))
            return row, intent, evidence, digest
        except (InvalidSignature, ValueError, TypeError, KeyError):
            continue
    return None


def _previous(root, installation, generation, approver, identity_protocol=_V1_STORAGE):
    path = root / f"{installation}.{generation}.mcp-token"
    existed = path.exists() or path.is_symlink()
    if path.is_symlink():
        raise ValueError("Readiness credential storage unverified")
    raw = owned_file(path, private=True, limit=4096) if existed else None
    if raw is not None and not _TOKEN.fullmatch(raw.decode("ascii")):
        raise ValueError("Stored readiness credential format unavailable")
    identity = legacy._token_identity(path, identity_protocol) if existed else None
    digest = _sha(raw) if raw is not None else None
    with closing(supervisor._journal(root)) as db:
        legacy._table(db)
        previous = _latest_proof(db, installation, generation, approver, identity_protocol)
        if existed and (previous is None or previous[2]["token_file_identity"] != identity):
            raise ValueError("Unowned readiness credential file")
    if previous is not None and not existed:
        raise ValueError("Previously verified readiness credential file missing")
    if previous is None:
        if existed:
            raise ValueError("Readiness credential provenance unavailable")
        return {"exists": False, "identity_sha256": None, "token_sha256": None,
                "operation_id": None, "intent_sha256": None, "client_id": None,
                "expires_at": None}
    row, intent, evidence, proof_digest = previous
    if existed and (intent.get("destination") != path.name or evidence.get("token_file_identity") != identity):
        raise ValueError("Readiness credential provenance changed")
    _check_previous_token_digest(intent, evidence, digest)
    return {"exists": existed, "identity_sha256": identity, "token_sha256": digest,
            "operation_id": row["id"], "intent_sha256": proof_digest,
            "client_id": evidence["client_id"], "expires_at": evidence["expires_at"]}


def _state(installation, generation):
    registration, root, private, binding, resources, observed, ip, state = legacy._state(installation, generation)
    expected_env = supervisor._guard(installation, generation, registration, root, binding["config_sha256"])
    return registration, root, private, binding, resources, observed, ip, state, _sha(canonical(expected_env))


def _probe(installation, generation, intent, token):
    registration, root, private, binding, resources, observed, ip, state, env_sha = _state(installation, generation)
    protocol = _credential_protocol(intent)
    if (supervisor._storage_protocol(registration) != protocol
            or registration["image_id"] != intent["image_id"] or binding["config_sha256"] != intent["config_sha256"]
            or resources != intent["resources"] or observed != intent["processes"] or ip != intent["mcp_ip"]
            or state != intent["state_evidence"] or env_sha != intent["environment_sha256"]):
        raise ValueError("Readiness source identity changed")
    proofs = {}
    for role in ("api", "mcp"):
        nonce = secrets.token_hex(32)
        identity_only = role == "api"
        request = {"role": role, "nonce": nonce, "key": private["LYNEWRIGHT_MANAGED_READINESS_KEY"],
                   "token": "" if identity_only else token, "identity_only": identity_only}
        if protocol == _V2_STORAGE:
            request['storage_identity_protocol'] = protocol
        payload = canonical(request)
        result = supervisor._bounded_probe(["exec", "--interactive", resources[role], "python", "-I", "-c", supervisor._READINESS_PROBE], payload, timeout=30)
        try:
            value = json.loads(result.stdout)
            if (result.returncode or set(value) != {"role", "nonce", "database_identity_sha256", "stores_sha256", "mcp_authenticated"}
                    or value["role"] != role or value["nonce"] != nonce
                    or value["mcp_authenticated"] is not (role == "mcp")
                    or any(not isinstance(value[key], str) or not _HEX.fullmatch(value[key])
                           for key in ("database_identity_sha256", "stores_sha256"))):
                raise ValueError
            proofs[role] = {key: value[key] for key in ("database_identity_sha256", "stores_sha256")}
        except (ValueError, TypeError, KeyError):
            raise ValueError("Authenticated readiness proof unavailable") from None
    if proofs["api"] != proofs["mcp"] or proofs["api"] != intent["state_evidence"]:
        raise ValueError("Authenticated readiness state changed")
    return proofs["mcp"]


def _intent_digest(intent):
    return _sha(canonical(intent))


class ReadinessRefreshManager:
    def __init__(self, identity, journal_factory):
        self.identity, self.journal_factory = identity, journal_factory

    def _authorize(self, config, client):
        generation = config.generation
        if (generation is None or generation.profile != "managed-private-v1" or not client.readiness_refresh
                or not set(member.service_id for member in generation.members) <= set(client.services)):
            raise ValueError("Readiness refresh unavailable")

    @staticmethod
    def generation_lock(root, installation, generation):
        if (not isinstance(installation, str) or not supervisor._ID.fullmatch(installation)
                or not isinstance(generation, str) or not supervisor._ID.fullmatch(generation)):
            raise ValueError("Private generation identity unavailable")
        key = _sha(canonical({"installation": installation, "generation": generation}))[:32]
        return ReadinessRefreshManager._operation_lock(root, key)

    @staticmethod
    @contextmanager
    def _operation_lock(root, operation_id):
        if not _ID.fullmatch(operation_id):
            raise ValueError("Readiness refresh unavailable")
        path = root / f".readiness-refresh-{operation_id}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        locked = False
        try:
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
                    raise ValueError("Readiness refresh lock unavailable")
                if os.name == "nt":
                    import msvcrt
                    if info.st_size == 0:
                        os.write(fd, b"0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                raise ValueError("Readiness refresh operation is active") from None
            yield
        finally:
            try:
                if locked:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def prepare(self, token, source_resume_id=None):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        journal = self.journal_factory(config)
        renewal = source_resume_id is None
        policy = RENEWAL_POLICY if renewal else POLICY
        resume = None if renewal else _source_resume(self.identity, config, client, journal, source_resume_id)
        ingress_state = _closed_ingress(config) if renewal else None
        if not renewal:
            _ingress_stopped(config)
        registration, root, private, binding, resources, observed, ip, state, env_sha = _state(config.installation_id, config.generation.id)
        admin_id = _admin(resources, private)
        approver = _approver()
        protocol = supervisor._storage_protocol(registration)
        if (getattr(config.generation, 'storage_identity_protocol', None) or _V1_STORAGE) != protocol:
            raise ValueError('Configured readiness storage protocol changed')
        previous = _previous(root, config.installation_id, config.generation.id, approver, protocol)
        previous_status = None
        if previous["exists"]:
            previous_token = owned_file(root / f"{config.installation_id}.{config.generation.id}.mcp-token", private=True, limit=4096).decode("ascii")
            result = supervisor._bounded_probe(["exec", "--interactive", resources["mcp"], "python", "-I", "-c", _MCP_STATUS],
                                               canonical({"token": previous_token}), timeout=30)
            status = json.loads(result.stdout)
            if result.returncode or status not in ({"accepted": True, "status": 200}, {"accepted": False, "status": 401}):
                raise ValueError("Previous readiness credential status unavailable")
            previous_status = status["status"]
        elif supervisor.readiness(config.installation_id, config.generation.id).get("status") == "ready":
            raise ValueError("Existing readiness credential provenance unavailable")
        operation_id, nonce = secrets.token_hex(16), secrets.token_hex(32)
        intent = {
            "protocol": "lynewright.readiness-provision.v1", "refresh_protocol": policy["protocol"],
            "id": operation_id, "installation_id": config.installation_id, "generation_id": config.generation.id,
            "audience": private["LYNEWRIGHT_PUBLIC_URL"] + "/mcp", "admin_id": admin_id,
            "image_id": registration["image_id"], "config_sha256": binding["config_sha256"],
            "supervisor_sha256": supervisor._SOURCE, "provisioner_sha256": legacy._SOURCE,
            "resources": resources, "processes": observed, "mcp_ip": ip, "state_evidence": state,
            "destination": f"{config.installation_id}.{config.generation.id}.mcp-token",
            "scope": ["system:read"], "grant_purpose": "private-managed-readiness", "max_token_seconds": 3600,
            "approver_sha256": _sha(approver), "expires_at": int(time.time()) + 300,
            "nonce": nonce, "cutover_authorized": False,
            "management_actor": client.id, "management_audience": config.audience,
            "grant_sha256": _sha(canonical(client.model_dump())),
            "management_config_sha256": _sha(owned_file(self.identity.path, private=True, limit=65536)),
            "source_generation_sha256": contract_digest(config),
            "token_destination": f"{config.installation_id}.{config.generation.id}.mcp-token",
            "source_resume_id": source_resume_id, "source_resume_digest": resume["digest"] if resume else None,
            "environment_sha256": env_sha, "previous": {**previous, "access_status": previous_status},
            "new_client_name": "lynewright-readiness-" + operation_id,
            "refresh_source_sha256": _SOURCE, "policy": policy,
            "policy_sha256": _sha(canonical(policy)),
        }
        if protocol == _V2_STORAGE:
            intent.update(protocol='lynewright.readiness-provision.v2', storage_identity_protocol=protocol)
        if renewal:
            intent["ingress_state"] = ingress_state
            _renewal_anchor(root, config, intent)
            if _closed_ingress(config) != ingress_state:
                raise ValueError("Closed ingress changed during renewal preparation")
        if len(canonical(intent)) > 16384:
            raise ValueError("Readiness refresh intent too large")
        with closing(supervisor._journal(root)) as db:
            legacy._table(db)
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("SELECT 1 FROM readiness_provisions WHERE installation=? AND generation=? AND status IN ('pending','approved','issuing','publishing','uncertain') LIMIT 1",
                                (config.installation_id, config.generation.id)).fetchone()
            if active:
                raise ValueError("Readiness refresh already pending or uncertain")
            if db.execute("SELECT count(*) FROM readiness_provisions WHERE installation=?", (config.installation_id,)).fetchone()[0] >= 64:
                raise ValueError("Readiness refresh limit reached")
            db.execute("INSERT INTO readiness_provisions(id,nonce,installation,generation,status,intent,digest) VALUES(?,?,?,?,?,?,?)",
                       (operation_id, nonce, config.installation_id, config.generation.id, "pending", canonical(intent), _intent_digest(intent)))
            db.commit()
        return {"id": operation_id, "status": "pending", "intent": intent,
                "digest": _intent_digest(intent), "policy": policy, "cutover_authorized": False}

    def get(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        with closing(supervisor._journal(_state(config.installation_id, config.generation.id)[1], create=False)) as db:
            legacy._table(db)
            row = legacy._row(db, operation_id)
            intent = json.loads(row["intent"])
            if row["installation"] != config.installation_id or row["generation"] != config.generation.id or intent.get("management_actor") != client.id:
                raise ValueError("Readiness refresh unavailable")
            if intent.get("id") != operation_id or _intent_digest(intent) != row["digest"]:
                raise ValueError("Readiness refresh unavailable")
            evidence = self._public_evidence(row["evidence"])
            return {"id": operation_id, "status": row["status"], "evidence": evidence,
                    "policy": policy_for(intent), "replay_forbidden": row["status"] in {"issuing", "publishing", "uncertain", "verified"},
                    "cutover_authorized": False}

    @staticmethod
    def _public_evidence(raw):
        if not raw:
            return None
        value = json.loads(raw)
        allowed = {"phase", "candidate_name", "client_id", "token_sha256", "expires_at",
            "candidate_identity_sha256", "candidate_device", "candidate_inode", "candidate_size",
            "old_access_rejected", "revocation_endpoint_accepted", "token_file_identity",
            "cutover_authorized", "public_traffic_restored", "ingress_opened", "replay_forbidden"}
        result = {key: item for key, item in value.items() if key in allowed}
        if len(canonical(result)) > 4096:
            raise ValueError("Readiness evidence unavailable")
        return result

    def decide(self, token, operation_id, choice, signature_hex):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = _state(config.installation_id, config.generation.id)[1]
        with closing(supervisor._journal(root)) as db:
            legacy._table(db)
            db.execute("BEGIN IMMEDIATE")
            row = legacy._row(db, operation_id)
            intent = json.loads(row["intent"])
            if (row["status"] != "pending" or intent.get("management_actor") != client.id
                    or intent.get("installation_id") != config.installation_id or intent.get("management_audience") != config.audience
                    or _credential_protocol(intent) != (getattr(config.generation, 'storage_identity_protocol', None) or _V1_STORAGE)
                    or intent.get("expires_at", 0) <= time.time() or _intent_digest(intent) != row["digest"]
                    or not isinstance(signature_hex, str) or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)
                    or choice not in {"approve", "refuse", "cancel"}):
                raise ValueError("Readiness refresh decision unavailable")
            decision = legacy._decision(intent, row["digest"])
            decision["decision"] = choice
            try:
                Ed25519PublicKey.from_public_bytes(_approver()).verify(bytes.fromhex(signature_hex), canonical(decision))
            except (InvalidSignature, ValueError):
                raise ValueError("Invalid readiness refresh decision") from None
            status = {"approve": "approved", "refuse": "refused", "cancel": "cancelled"}[choice]
            db.execute("UPDATE readiness_provisions SET status=?,signature=? WHERE id=? AND status='pending'",
                       (status, bytes.fromhex(signature_hex), operation_id))
            db.commit()
        return {"id": operation_id, "status": status, "cutover_authorized": False}

    def _row(self, root, operation_id):
        with closing(supervisor._journal(root, create=False)) as db:
            legacy._table(db)
            return legacy._row(db, operation_id)

    def _set(self, root, operation_id, status, evidence):
        with closing(supervisor._journal(root)) as db:
            db.execute("BEGIN IMMEDIATE")
            allowed = "status='issuing'" if status == "issuing" else "status IN ('issuing','publishing')"
            changed = db.execute(f"UPDATE readiness_provisions SET status=?,evidence=? WHERE id=? AND {allowed}",
                                 (status, canonical(evidence), operation_id)).rowcount
            if changed != 1:
                raise ValueError("Readiness refresh claim changed")
            db.commit()

    def _approved(self, row, config, client, *, allow_expired=False):
        intent = json.loads(row["intent"])
        policy = policy_for(intent)
        if policy is RENEWAL_POLICY:
            validate_renewal_shape(intent)
        decision = legacy._decision(intent, row["digest"])
        decision["decision"] = "approve"
        allowed_statuses = {"approved", "issuing", "publishing"}
        if allow_expired:
            allowed_statuses.update({"uncertain", "verified"})
        if (intent.get("policy") != policy or intent.get("policy_sha256") != _sha(canonical(policy))
                or _credential_protocol(intent) != (getattr(config.generation, 'storage_identity_protocol', None) or _V1_STORAGE)
                or intent.get("refresh_source_sha256") != _SOURCE
                or _intent_digest(intent) != row["digest"] or row["status"] not in allowed_statuses
                or intent.get("id") != row["id"] or intent.get("nonce") != row["nonce"]
                or intent.get("management_actor") != client.id or intent.get("installation_id") != config.installation_id
                or intent.get("generation_id") != config.generation.id
                or intent.get("management_audience") != config.audience
                or intent.get("grant_sha256") != _sha(canonical(client.model_dump()))
                or intent.get("management_config_sha256") != _sha(owned_file(self.identity.path, private=True, limit=65536))
                or intent.get("source_generation_sha256") != contract_digest(config)
                or hashlib.sha256(_approver()).hexdigest() != intent.get("approver_sha256")
                or (not allow_expired and intent["expires_at"] <= time.time())
                or intent.get("provisioner_sha256") != legacy._SOURCE
                or hashlib.sha256(Path(legacy.__file__).read_bytes()).hexdigest() != legacy._SOURCE
                or intent.get("supervisor_sha256") != supervisor._SOURCE
                or hashlib.sha256(Path(supervisor.__file__).read_bytes()).hexdigest() != supervisor._SOURCE
                or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE):
            raise ValueError("Readiness refresh approval changed")
        try:
            Ed25519PublicKey.from_public_bytes(_approver()).verify(row["signature"], canonical(decision))
        except (InvalidSignature, ValueError, TypeError):
            raise ValueError("Readiness refresh approval invalid") from None
        return intent

    def apply(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = _state(config.installation_id, config.generation.id)[1]
        with self.generation_lock(root, config.installation_id, config.generation.id):
            return self._apply_locked(token, operation_id, root)

    def _apply_locked(self, token, operation_id, root):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        with closing(supervisor._journal(root)) as db:
            legacy._table(db)
            db.execute("BEGIN IMMEDIATE")
            row = legacy._row(db, operation_id)
            intent = self._approved(row, config, client)
            if row["status"] != "approved":
                raise ValueError("Readiness refresh already claimed")
            self._check(token, row)
            evidence = {"phase": "issuing", "candidate_name": f".{intent['destination']}.{operation_id}.candidate"}
            db.execute("UPDATE readiness_provisions SET status='issuing',evidence=? WHERE id=? AND status='approved'",
                       (canonical(evidence), operation_id))
            db.commit()
        try:
            row = self._row(root, operation_id)
            intent = self._approved(row, *self.identity.authenticate(token))
            config, client, root, private, resources, target, previous = self._check(token, row)
            issued_at = int(time.time())
            payload = canonical({"email": private["LYNEWRIGHT_BOOTSTRAP_EMAIL"],
                "password": private["LYNEWRIGHT_BOOTSTRAP_PASSWORD"], "admin_id": intent["admin_id"],
                "mcp_ip": intent["mcp_ip"], "origin": private["LYNEWRIGHT_PUBLIC_URL"], "operation": operation_id})
            result = supervisor._bounded_probe(["exec", "--interactive", resources["api"], "python", "-I", "-c", legacy._ISSUE], payload, timeout=60)
            value = json.loads(result.stdout)
            if (result.returncode or not isinstance(value, dict) or set(value) != {"access_token", "expires_in", "client_id"}
                    or not isinstance(value["access_token"], str) or not _TOKEN.fullmatch(value["access_token"])
                    or type(value["expires_in"]) is not int or not 1 <= value["expires_in"] <= 3600
                    or not isinstance(value["client_id"], str) or not _CLIENT.fullmatch(value["client_id"])):
                raise ValueError("Issued readiness credential unverified")
            expiry = issued_at + value["expires_in"]
            if expiry <= time.time():
                raise ValueError("Issued readiness credential expired")
            candidate = root / evidence["candidate_name"]
            self._write_candidate(candidate, value["access_token"].encode("ascii"))
            protocol = _credential_protocol(intent)
            candidate_stat = candidate.stat(follow_symlinks=False)
            evidence.update({"phase": "candidate_ready", "client_id": value["client_id"],
                "token_sha256": _sha(value["access_token"].encode("ascii")), "expires_at": expiry,
                "candidate_identity_sha256": legacy._token_identity(candidate, protocol),
                "candidate_size": candidate_stat.st_size})
            if protocol == _V1_STORAGE:
                evidence.update(candidate_device=candidate_stat.st_dev, candidate_inode=candidate_stat.st_ino)
            self._set(root, operation_id, "issuing", evidence)
            row = self._row(root, operation_id)
            self._approved(row, *self.identity.authenticate(token))
            config, client, root, private, resources, target, previous_now = self._check(token, row)
            if previous_now != previous:
                raise ValueError("Previous readiness credential changed")
            state = _probe(config.installation_id, config.generation.id, intent, value["access_token"])
            if state != intent["state_evidence"]:
                raise ValueError("Fresh authenticated readiness failed")
            evidence["phase"] = "new_credential_authenticated"
            self._set(root, operation_id, "publishing", evidence)
            self._before_revoke(token, operation_id)
            if previous["exists"]:
                self._revoke_previous(resources, target, previous, protocol)
                evidence.update({"old_access_rejected": True, "revocation_endpoint_accepted": True})
            else:
                evidence.update({"old_access_rejected": None, "revocation_endpoint_accepted": None})
            evidence["phase"] = "previous_revocation_recorded"
            self._set(root, operation_id, "publishing", evidence)
            self._before_revoke(token, operation_id)
            self._check_candidate(candidate, intent, evidence, value["access_token"])
            self._publish(candidate, target, previous, evidence, protocol)
            evidence["phase"] = "published"
            evidence["token_file_identity"] = legacy._token_identity(target, protocol)
            self._set(root, operation_id, "publishing", evidence)
            current = _probe(config.installation_id, config.generation.id, intent, value["access_token"])
            if (current != intent["state_evidence"]
                    or legacy._token_identity(target, protocol) != evidence["token_file_identity"]
                    or (protocol == _V2_STORAGE and _sha(owned_file(target, private=True, limit=4096)) != evidence["token_sha256"])):
                raise ValueError("Published readiness credential unverified")
            evidence.update({"phase": "published", "cutover_authorized": False,
                "public_traffic_restored": False, "ingress_opened": False})
            with closing(supervisor._journal(root)) as db:
                db.execute("BEGIN IMMEDIATE")
                row = legacy._row(db, operation_id)
                self._approved(row, *self.identity.authenticate(token))
                self._check(token, row, check_previous=False)
                proof = json.loads(row["intent"])
                proof["processes"] = intent["processes"]
                db.execute("UPDATE readiness_provisions SET status='verified',intent=?,evidence=? WHERE id=? AND status='publishing'",
                           (canonical(proof), canonical(evidence), operation_id))
                db.commit()
            # Reuse the provisioner's signed-proof readback and authenticated MCP probe.
            verified = supervisor.readiness(config.installation_id, config.generation.id)
            if verified.get("status") != "ready" or verified.get("mcp_authenticated") is not True:
                raise ValueError("Legacy readiness compatibility check failed")
            evidence["phase"] = "verified"
            with closing(supervisor._journal(root)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE readiness_provisions SET evidence=? WHERE id=? AND status='verified'",
                           (canonical(evidence), operation_id))
                db.commit()
            return {"id": operation_id, "status": "verified", "expires_at": expiry,
                    "client_id": value["client_id"], "old_access_rejected": evidence["old_access_rejected"],
                    "mcp_authenticated": True, "cutover_authorized": False}
        except BaseException:
            self._mark_uncertain(root, operation_id)
            raise

    def _check(self, token, row, *, check_previous=True, allow_expired=False):
        config, client, root, private, resources, target, previous = self._check_values(token, row, check_previous=check_previous, allow_expired=allow_expired)
        return config, client, root, private, resources, target, previous

    def _check_values(self, token, row, *, check_previous=True, allow_expired=False):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        intent = json.loads(row["intent"])
        self._approved(row, config, client, allow_expired=allow_expired)
        if (intent.get("management_actor") != client.id or intent.get("installation_id") != config.installation_id
                or intent.get("management_audience") != config.audience
                or intent.get("grant_sha256") != _sha(canonical(client.model_dump()))
                or intent.get("management_config_sha256") != _sha(owned_file(self.identity.path, private=True, limit=65536))):
            raise ValueError("Readiness refresh authorization changed")
        if policy_for(intent) is POLICY:
            resume = _source_resume(self.identity, config, client, self.journal_factory(config), intent["source_resume_id"])
            if resume["digest"] != intent["source_resume_digest"]:
                raise ValueError("Source resume approval changed")
            _ingress_stopped(config)
        elif _closed_ingress(config) != intent["ingress_state"]:
            raise ValueError("Closed ingress changed during renewal")
        current = _state(config.installation_id, config.generation.id)
        registration, root, private, binding, resources, observed, ip, state, env_sha = current
        protocol = _credential_protocol(intent)
        if supervisor._storage_protocol(registration) != protocol:
            raise ValueError('Readiness storage protocol changed')
        if policy_for(intent) is RENEWAL_POLICY:
            _renewal_anchor(root, config, intent)
        target = root / intent["destination"]
        approver = _approver()
        previous = (_previous(root, config.installation_id, config.generation.id, approver, protocol)
                    if check_previous else intent["previous"])
        if (intent["management_actor"] != client.id or intent["management_audience"] != config.audience
                or intent["grant_sha256"] != _sha(canonical(client.model_dump()))
                or intent["management_config_sha256"] != _sha(owned_file(self.identity.path, private=True, limit=65536))
                or intent["source_generation_sha256"] != contract_digest(config)
                or intent["audience"] != private["LYNEWRIGHT_PUBLIC_URL"] + "/mcp"
                or intent["image_id"] != registration["image_id"] or intent["config_sha256"] != binding["config_sha256"]
                or intent["resources"] != resources or intent["processes"] != observed or intent["mcp_ip"] != ip
                or intent["state_evidence"] != state or intent["environment_sha256"] != env_sha
                or (check_previous and intent["previous"] != {**previous, "access_status": intent["previous"].get("access_status")})
                or intent["token_destination"] != target.name
                or _admin(resources, private) != intent["admin_id"]):
            raise ValueError("Readiness refresh authorization changed")
        return config, client, root, private, resources, target, previous

    @staticmethod
    def _revoke_previous(resources, target, previous, identity_protocol=_V1_STORAGE):
        raw = owned_file(target, private=True, limit=4096)
        if _sha(raw) != previous["token_sha256"] or legacy._token_identity(target, identity_protocol) != previous["identity_sha256"]:
            raise ValueError("Previous readiness credential changed")
        payload = canonical({"token": raw.decode("ascii"), "client_id": previous["client_id"]})
        result = supervisor._bounded_probe(["exec", "--interactive", resources["mcp"], "python", "-I", "-c", _MCP_REVOKE], payload, timeout=30)
        try:
            if result.returncode or json.loads(result.stdout) != {"revocation_endpoint_accepted": True, "old_access_rejected": True}:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise ValueError("Previous readiness credential revocation unavailable") from None

    def _before_revoke(self, token, operation_id):
        config, _ = self.identity.authenticate(token)
        row = self._row(_state(config.installation_id, config.generation.id)[1], operation_id)
        self._check(token, row)

    @staticmethod
    def _write_candidate(path, raw):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
                raise ValueError("Readiness candidate storage unverified")
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)
        legacy._sync_directory(path.parent)

    @staticmethod
    def _check_candidate(candidate, intent, evidence, token):
        raw = owned_file(candidate, private=True, limit=4096)
        if (raw != token.encode("ascii") or _sha(raw) != evidence.get("token_sha256")
                or legacy._token_identity(candidate, _credential_protocol(intent)) != evidence.get("candidate_identity_sha256")
                or evidence.get("expires_at", 0) <= time.time()):
            raise ValueError("Readiness candidate changed")

    @staticmethod
    def _publish(candidate, target, previous, evidence, identity_protocol=_V1_STORAGE):
        if target.exists() or target.is_symlink():
            current = owned_file(target, private=True, limit=4096)
            if (previous["exists"] is not True or legacy._token_identity(target, identity_protocol) != previous["identity_sha256"]
                    or _sha(current) != previous["token_sha256"]):
                raise ValueError("Existing readiness credential changed")
        elif previous["exists"]:
            raise ValueError("Previous readiness credential disappeared")
        os.replace(candidate, target)
        legacy._sync_directory(target.parent)
        raw = owned_file(target, private=True, limit=4096)
        info = target.stat(follow_symlinks=False)
        if (not _TOKEN.fullmatch(raw.decode("ascii")) or _sha(raw) != evidence["token_sha256"]
                or (identity_protocol == _V2_STORAGE and legacy._token_identity(target, identity_protocol) != evidence.get('candidate_identity_sha256'))
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (os.name == "posix" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600))):
            raise ValueError("Published readiness credential storage unverified")

    def _mark_uncertain(self, root, operation_id):
        with closing(supervisor._journal(root)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT status,evidence FROM readiness_provisions WHERE id=?", (operation_id,)).fetchone()
            if row is not None and row["status"] in {"issuing", "publishing", "verified"}:
                evidence = json.loads(row["evidence"]) if row["evidence"] else {"phase": "issuing"}
                evidence["replay_forbidden"] = True
                db.execute("UPDATE readiness_provisions SET status='uncertain',evidence=? WHERE id=?",
                           (canonical(evidence), operation_id))
            db.commit()

    def reconcile(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = _state(config.installation_id, config.generation.id)[1]
        with self.generation_lock(root, config.installation_id, config.generation.id):
            return self._reconcile_locked(token, operation_id, root)

    def _reconcile_locked(self, token, operation_id, root):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        with closing(supervisor._journal(root)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = legacy._row(db, operation_id)
            if row["installation"] != config.installation_id or row["generation"] != config.generation.id:
                raise ValueError("Readiness refresh unavailable")
            self._approved(row, config, client, allow_expired=True)
            self._check(token, row, check_previous=False, allow_expired=True)
            if row["status"] in {"issuing", "publishing"}:
                evidence = json.loads(row["evidence"]) if row["evidence"] else {"phase": "issuing"}
                evidence["replay_forbidden"] = True
                db.execute("UPDATE readiness_provisions SET status='uncertain',evidence=? WHERE id=? AND status=?",
                           (canonical(evidence), operation_id, row["status"]))
                db.commit()
            else:
                db.rollback()
            row = legacy._row(db, operation_id)
        if row["status"] != "uncertain":
            raise ValueError("Readiness refresh is not uncertain")
        intent = self._approved(row, config, client, allow_expired=True)
        self._check(token, row, check_previous=False, allow_expired=True)
        evidence = json.loads(row["evidence"]) if row["evidence"] else {}
        target = root / intent["destination"]
        candidate = root / evidence.get("candidate_name", ".unavailable")
        # Reconciliation only authenticates persisted bytes; it never issues, revokes, or publishes.
        previous = intent["previous"]
        revocation_recorded = (evidence.get("revocation_endpoint_accepted") is True
            and evidence.get("old_access_rejected") is True) if previous["exists"] else (
            evidence.get("revocation_endpoint_accepted") is None and evidence.get("old_access_rejected") is None)
        if not revocation_recorded or evidence.get("phase") not in {"previous_revocation_recorded", "published"}:
            return {"id": operation_id, "status": "uncertain", "claim_held": True,
                    "replay_forbidden": True, "candidate_present": candidate.is_file(), "published": False}
        if evidence.get("phase") == "published":
            path = target
        elif not candidate.exists() and target.exists():
            path = target
        else:
            return {"id": operation_id, "status": "uncertain", "claim_held": True,
                    "replay_forbidden": True, "candidate_present": candidate.is_file(), "published": False}
        raw = owned_file(path, private=True, limit=4096)
        protocol = _credential_protocol(intent)
        if (not _TOKEN.fullmatch(raw.decode("ascii")) or _sha(raw) != evidence.get("token_sha256")
                or (protocol == _V2_STORAGE and legacy._token_identity(path, protocol) != evidence.get('candidate_identity_sha256'))
                or evidence.get("expires_at", 0) <= time.time()):
            return {"id": operation_id, "status": "uncertain", "claim_held": True,
                    "replay_forbidden": True, "candidate_present": candidate.is_file(), "published": path == target}
        state = _probe(config.installation_id, config.generation.id, intent, raw.decode("ascii"))
        if (state != intent["state_evidence"] or (protocol == _V2_STORAGE
                and (owned_file(path, private=True, limit=4096) != raw
                     or legacy._token_identity(path, protocol) != evidence.get("candidate_identity_sha256")))):
            return {"id": operation_id, "status": "uncertain", "claim_held": True,
                    "replay_forbidden": True, "candidate_present": candidate.is_file(), "published": path == target}
        if path != target:
            return {"id": operation_id, "status": "uncertain", "claim_held": True,
                    "replay_forbidden": True, "candidate_present": True, "published": False}
        evidence["phase"] = "published"
        evidence["token_file_identity"] = legacy._token_identity(target, protocol)
        evidence.update({"cutover_authorized": False, "public_traffic_restored": False, "ingress_opened": False})
        with closing(supervisor._journal(root)) as db:
            db.execute("BEGIN IMMEDIATE")
            current = legacy._row(db, operation_id)
            self._approved(current, config, client, allow_expired=True)
            self._check(token, current, check_previous=False, allow_expired=True)
            proof = json.loads(current["intent"])
            db.execute("UPDATE readiness_provisions SET status='verified',intent=?,evidence=? WHERE id=? AND status='uncertain'",
                       (canonical(proof), canonical(evidence), operation_id))
            db.commit()
        try:
            ready = supervisor.readiness(config.installation_id, config.generation.id)
            if ready.get("status") != "ready" or ready.get("mcp_authenticated") is not True:
                raise ValueError("Published readiness credential unavailable")
        except BaseException:
            self._mark_uncertain(root, operation_id)
            raise
        return {"id": operation_id, "status": "verified", "reconciled": True,
                "expires_at": evidence["expires_at"], "mcp_authenticated": True,
                "replay_forbidden": True, "cutover_authorized": False}

    def verify(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = _state(config.installation_id, config.generation.id)[1]
        row = self._row(root, operation_id)
        intent = self._approved(row, config, client, allow_expired=True)
        if row["status"] != "verified":
            raise ValueError("Readiness refresh not verified")
        self._check(token, row, check_previous=False, allow_expired=True)
        evidence = json.loads(row["evidence"])
        target = root / intent["destination"]
        raw = owned_file(target, private=True, limit=4096)
        protocol = _credential_protocol(intent)
        identity = legacy._token_identity(target, protocol)
        if (identity != evidence.get("token_file_identity") or _sha(raw) != evidence.get("token_sha256")
                or type(evidence.get("expires_at")) is not int or evidence["expires_at"] <= time.time()):
            raise ValueError("This readiness credential is no longer current")
        ready = supervisor.readiness(config.installation_id, config.generation.id)
        if (ready.get("status") != "ready" or ready.get("mcp_authenticated") is not True
                or ready.get("database_identity_sha256") != intent["state_evidence"]["database_identity_sha256"]
                or ready.get("stores_sha256") != intent["state_evidence"]["stores_sha256"]):
            raise ValueError("Authenticated readiness unavailable")
        self._check(token, row, check_previous=False, allow_expired=True)
        if (legacy._token_identity(target, protocol) != identity or evidence["expires_at"] <= time.time()
                or (protocol == _V2_STORAGE and owned_file(target, private=True, limit=4096) != raw)):
            raise ValueError("Readiness credential changed during verification")
        return {"id": operation_id, "status": "verified", "expires_at": evidence["expires_at"],
                "mcp_authenticated": True, "database_identity_sha256": ready["database_identity_sha256"],
                "stores_sha256": ready["stores_sha256"], "public_traffic_restored": False,
                "ingress_opened": False, "replay_forbidden": True, "cutover_authorized": False}
