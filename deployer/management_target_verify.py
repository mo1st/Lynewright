"""Signed, read-only authentication checks on an already launched private target."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature

from deployer import managed_generation_supervisor as supervisor
from deployer.management_config import owned_file
from deployer.management_journal import canonical, expected_decision, validate_intent

POLICY = {"protocol": "lynewright.private-target-verification.v1", "network": "none",
    "credential_origin": "source-snapshot", "scope": ["system:read"],
    "effects": "read-only-target-localhost-mcp-initialize-and-ping", "credential_issuance": False,
    "timeout_seconds": 30, "output_bytes": 4096, "semantic_compatibility": False,
    "source_resume_authorized": False, "rollback_authorized": False, "cutover_authorized": False,
    "replay": False}
COMPATIBILITY = {"status": "not-established", "schema_semantics_verified": False,
                 "mutable_store_semantics_verified": False}
EXTRA_FIELDS = {"parent_launch_id", "parent_launch_digest", "launch_evidence_sha256",
    "materialization_id", "materialization_digest", "manifest_sha256", "target_generation",
    "source_generation", "image_id", "fence_id", "fence_digest", "source_generation_sha256",
    "target_members", "storage_identity_protocol", "credential", "config_sha256", "trust_sha256",
    "grant_sha256", "verifier_sha256", "probe_sha256", "policy", "policy_sha256", "approver_public_key"}
_CREDENTIAL_FIELDS = {"operation_id", "intent_sha256", "token_sha256", "identity_sha256", "client_id", "expires_at"}
_HEX = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_PROTOCOLS = {"device-inode.v1", "lynewright.ext4-storage-object.v2"}
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

# Check exact effective scope in the cloned DB, without initializing application services.
_PROBE = r'''import io,json,sqlite3,sys,time,hashlib
_target_verify_raw=sys.stdin.read(16385)
if len(_target_verify_raw)>16384: raise ValueError("input limit")
_target_verify_packet=json.loads(_target_verify_raw)
def _target_verify_scope():
 db=sqlite3.connect("file:/data/lynewright.sqlite3?mode=ro",uri=True,timeout=2)
 try:
  db.execute("PRAGMA query_only=ON")
  row=db.execute("SELECT t.scopes_json,g.approved_scopes_json,g.client_id,t.resource,t.expires_at_epoch,t.revoked_at_epoch,g.revoked_at FROM mcp_oauth_access_tokens t JOIN mcp_oauth_grants g ON g.grant_id=t.grant_id WHERE t.token_hash=?",(hashlib.sha256(_target_verify_packet["token"].encode()).hexdigest(),)).fetchone()
  if (row is None or json.loads(row[0])!=["system:read"] or json.loads(row[1])!=["system:read"]
      or row[2]!=_target_verify_packet["client_id"] or row[3]!=_target_verify_packet["audience"]
      or row[4]<=time.time() or row[5] is not None or row[6] is not None): raise ValueError("credential scope")
 finally: db.close()
_target_verify_scope()
sys.stdin=io.StringIO(_target_verify_raw)
''' + supervisor._READINESS_PROBE + "\n_target_verify_scope()\n"


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def validate_verification(intent):
    """Validate the operation-specific shape; journal validates common intent fields."""
    digests = ("parent_launch_digest", "launch_evidence_sha256", "materialization_digest", "manifest_sha256",
        "fence_digest", "source_generation_sha256", "config_sha256", "trust_sha256", "grant_sha256",
        "verifier_sha256", "probe_sha256", "policy_sha256", "approver_public_key")
    credential = intent.get("credential")
    if (any(not isinstance(intent.get(k), str) or not _HEX.fullmatch(intent[k]) for k in digests)
            or any(not isinstance(intent.get(k), str) or not _ID.fullmatch(intent[k]) for k in
                   ("parent_launch_id", "materialization_id", "fence_id", "target_generation", "source_generation"))
            or not isinstance(intent.get("image_id"), str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent["image_id"])
            or intent.get("storage_identity_protocol") not in _PROTOCOLS
            or intent.get("policy") != POLICY or intent.get("policy_sha256") != _sha(canonical(POLICY))
            or not isinstance(intent.get("target_members"), dict) or set(intent["target_members"]) != {"api", "mcp"}
            or any(not isinstance(cid, str) or not _HEX.fullmatch(cid) for cid in intent["target_members"].values())
            or len(set(intent["target_members"].values())) != 2
            or not isinstance(credential, dict) or set(credential) != _CREDENTIAL_FIELDS
            or any(not isinstance(credential.get(k), str) or not _HEX.fullmatch(credential[k]) for k in
                   ("intent_sha256", "token_sha256", "identity_sha256"))
            or any(not isinstance(credential.get(k), str) or not _ID.fullmatch(credential[k]) for k in ("operation_id", "client_id"))
            or type(credential.get("expires_at")) is not int):
        raise ValueError("Invalid target verification binding")


def validate_evidence(evidence, intent):
    fields = {"operation_id", "parent_launch_id", "parent_launch_digest", "target_generation", "members",
        "readiness", "credential", "storage_identity_protocol", "mcp_authenticated", "credential_origin",
        "semantic_compatibility", "cutover_authorized", "source_resume_authorized", "rollback_authorized",
        "target_content_unchanged", "compatibility"}
    ready = evidence.get("readiness") if isinstance(evidence, dict) else None
    if (not isinstance(evidence, dict) or set(evidence) != fields
            or evidence["operation_id"] != intent["id"]
            or any(evidence[k] != intent[k] for k in ("parent_launch_id", "parent_launch_digest", "target_generation",
                                                     "credential", "storage_identity_protocol"))
            or evidence["members"] != intent["target_members"] or evidence["mcp_authenticated"] is not True
            or evidence["credential_origin"] != "source-snapshot" or evidence["compatibility"] != COMPATIBILITY
            or any(evidence[k] is not False for k in ("semantic_compatibility", "cutover_authorized",
                "source_resume_authorized", "rollback_authorized", "target_content_unchanged"))
            or not isinstance(ready, dict) or set(ready) != {"role", "nonce", "database_identity_sha256", "stores_sha256", "mcp_authenticated"}
            or ready.get("role") != "mcp" or ready.get("mcp_authenticated") is not True
            or any(not isinstance(ready.get(k), str) or not _HEX.fullmatch(ready[k]) for k in
                   ("nonce", "database_identity_sha256", "stores_sha256"))):
        raise ValueError("Invalid target verification evidence")


def source_credential(config, parent):
    """Read signed historical provenance; this does not assert source processes are live."""
    from deployer import managed_readiness_provision as provision
    from deployer.management_readiness_refresh import _latest_proof, _check_previous_token_digest
    installation, generation = config.installation_id, parent["source_generation"]
    registration, root = supervisor._identity(installation, generation)
    _, digest, private = supervisor._configuration(root, installation)
    protocol = supervisor._storage_protocol(registration)
    approver = provision._approver()
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute("SELECT binding,resources FROM generations WHERE installation=? AND generation=?",
                         (installation, generation)).fetchone()
        proof = _latest_proof(db, installation, generation, approver, protocol)
    if row is None or proof is None:
        raise ValueError("Signed snapshot readiness credential unavailable")
    binding, resources = json.loads(row[0]), json.loads(row[1])
    receipt, intent, evidence, proof_digest = proof
    token_path = root / f"{installation}.{generation}.mcp-token"
    token = owned_file(token_path, private=True, limit=4096)
    identity = provision._token_identity(token_path, protocol)
    if (not re.fullmatch(rb"lwo_[A-Za-z0-9_-]{16,256}", token)
            or binding.get("registration") != registration or binding.get("config_sha256") != digest
            or intent.get("resources") != resources or intent.get("config_sha256") != digest
            or intent.get("audience") != private["LYNEWRIGHT_PUBLIC_URL"] + "/mcp"
            or intent.get("image_id") != registration["image_id"]
            or intent.get("supervisor_sha256") != supervisor._SOURCE
            or intent.get("provisioner_sha256") != provision._SOURCE
            or intent.get("approver_sha256") != _sha(approver)
            or intent.get("scope") != ["system:read"]
            or intent.get("grant_purpose") != "private-managed-readiness"
            or intent.get("max_token_seconds") != 3600
            or intent.get("cutover_authorized") is not False
            or evidence.get("token_file_identity") != identity
            or evidence["expires_at"] <= time.time()):
        raise ValueError("Signed snapshot readiness credential changed or expired")
    # Initial v1 receipts bind the protected file identity only; recorded digests, refreshes and v2 must match bytes.
    _check_previous_token_digest(intent, evidence, _sha(token))
    if (provision._token_identity(token_path, protocol) != identity
            or owned_file(token_path, private=True, limit=4096) != token
            or _sha(Path(provision.__file__).read_bytes()) != provision._SOURCE):
        raise ValueError("Signed snapshot readiness credential changed")
    reference = {"operation_id": receipt["id"], "intent_sha256": proof_digest, "token_sha256": _sha(token),
        "identity_sha256": identity, "client_id": evidence["client_id"], "expires_at": evidence["expires_at"]}
    return {"binding": reference, "token": token.decode("ascii"), "key": private["LYNEWRIGHT_MANAGED_READINESS_KEY"],
            "audience": intent["audience"]}


def authenticated_probe(parent, live, credential):
    nonce = secrets.token_hex(32)
    packet = {"role": "mcp", "nonce": nonce, "token": credential["token"], "key": credential["key"],
        "client_id": credential["binding"]["client_id"], "audience": credential["audience"],
        "storage_identity_protocol": parent.get("storage_identity_protocol", "device-inode.v1")}
    result = supervisor._bounded_probe(["exec", "--interactive", live["members"]["mcp"], "python", "-I", "-c", _PROBE],
        canonical(packet), timeout=POLICY["timeout_seconds"])
    try:
        ready = json.loads(result.stdout)
        expected = live["readiness"]["mcp"]
        if (result.returncode or len(result.stdout) > POLICY["output_bytes"] or not isinstance(ready, dict)
                or set(ready) != {"role", "nonce", "database_identity_sha256", "stores_sha256", "mcp_authenticated"}
                or ready["role"] != "mcp" or ready["nonce"] != nonce or ready["mcp_authenticated"] is not True
                or any(ready.get(k) != expected.get(k) for k in ("database_identity_sha256", "stores_sha256"))):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise ValueError("Target authenticated MCP readiness unverified") from None
    return ready


class TargetVerificationManager:
    def __init__(self, identity, launches, journal_factory, probe=None, credential=None):
        self.identity, self.launches, self.journal_factory = identity, launches, journal_factory
        self.probe, self.credential = probe or authenticated_probe, credential or source_credential

    def _authorize(self, config, client):
        services = sorted(m.service_id for m in config.generation.members) if config.generation else []
        if (not getattr(client, "generation_target_verify", False) or not client.generation_launch
                or not client.generation_materialize or not client.generation_fence
                or not services or config.generation.profile != "managed-private-v1"
                or not set(services) <= set(client.services) or not config.approver_public_key
                or _sha(Path(__file__).read_bytes()) != _SOURCE
                or _sha(Path(supervisor.__file__).read_bytes()) != supervisor._SOURCE):
            raise ValueError("Target verification unavailable or authorization changed")
        return services

    def _bound(self, config, client, launch_id):
        services = self._authorize(config, client)
        journal = self.journal_factory(config)
        record = journal.verify_generation_launch(client.id, launch_id)
        parent = record["intent"]
        live = self.launches.verify(config, client, launch_id)
        if (record["status"] != "verified" or parent["services"] != services
                or parent["source_generation"] != config.generation.id
                or live.get("status") != "verified" or live.get("target_generation") != parent["target_generation"]):
            raise ValueError("Verified private target unavailable")
        credential = self.credential(config, parent)
        grant = {k: getattr(client, k) for k in ("id", "services", "generation_target_verify", "generation_launch",
                                                "generation_materialize", "generation_fence")}
        trust = {k: getattr(config, k) for k in ("approver_public_key", "release_public_key", "builder_public_key")}
        fields = {"parent_launch_id": launch_id, "parent_launch_digest": record["digest"],
            "launch_evidence_sha256": _sha(canonical(live)),
            **{k: parent[k] for k in ("materialization_id", "materialization_digest", "manifest_sha256", "target_generation",
                "source_generation", "image_id", "fence_id", "fence_digest", "source_generation_sha256")},
            "target_members": live["members"], "storage_identity_protocol": parent.get("storage_identity_protocol", "device-inode.v1"),
            "credential": credential["binding"], "config_sha256": _sha(owned_file(self.identity.path, private=True, limit=65536)),
            "trust_sha256": _sha(canonical(trust)), "grant_sha256": _sha(canonical(grant)), "verifier_sha256": _SOURCE,
            "probe_sha256": _sha(_PROBE.encode()), "policy": POLICY, "policy_sha256": _sha(canonical(POLICY)),
            "approver_public_key": config.approver_public_key}
        validate_verification(fields)
        if fields["credential"]["expires_at"] <= time.time():
            raise ValueError("Snapshot readiness credential expired")
        return record, live, credential, fields

    def prepare(self, token, launch_id):
        config, client = self.identity.authenticate(token)
        record, _, _, bound = self._bound(config, client, launch_id)
        parent = record["intent"]
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "generation_target_verify",
            "services": parent["services"], **{k: parent[k] for k in ("release_digest", "rollback_digest", "expected_version")},
            "installation_id": config.installation_id, "audience": config.audience, "nonce": secrets.token_hex(32),
            "expires_at": min(int(time.time()) + 300, bound["credential"]["expires_at"]), **bound}
        return self.journal_factory(config).create(client.id, intent) | {"policy": POLICY, "cutover_authorized": False}

    def _check(self, token, operation_id, status=None):
        config, client = self.identity.authenticate(token)
        journal = self.journal_factory(config)
        record = (journal.verify_approval(client.id, operation_id, status=status) if status else journal.get(client.id, operation_id))
        intent = record["intent"]
        if intent.get("action") != "generation_target_verify":
            raise ValueError("Target verification unavailable")
        self._authorize(config, client)
        validate_intent(intent, journal.allowed_services, config.installation_id, config.audience)
        validate_verification(intent)
        grant = {k: getattr(client, k) for k in ("id", "services", "generation_target_verify", "generation_launch",
                                                "generation_materialize", "generation_fence")}
        trust = {k: getattr(config, k) for k in ("approver_public_key", "release_public_key", "builder_public_key")}
        if (intent["actor"] != client.id or intent["id"] != operation_id or record["digest"] != _sha(canonical(intent))
                or intent["config_sha256"] != _sha(owned_file(self.identity.path, private=True, limit=65536))
                or intent["grant_sha256"] != _sha(canonical(grant)) or intent["trust_sha256"] != _sha(canonical(trust))
                or intent["approver_public_key"] != config.approver_public_key
                or intent["verifier_sha256"] != _SOURCE or intent["probe_sha256"] != _sha(_PROBE.encode())):
            raise ValueError("Target verification authorization changed")
        if status is None and record["status"] != "pending":
            if record["status"] in {"refused", "cancelled"} or (record["status"] == "expired" and
                    record["decision"].get("decision") in {"refuse", "cancel"}):
                choice = record["decision"].get("decision")
                if record["status"] in {"refused", "cancelled"} and choice != {"refused": "refuse", "cancelled": "cancel"}[record["status"]]:
                    raise ValueError("Target verification decision changed")
                with journal._db() as db:
                    row = db.execute("SELECT signature FROM operations WHERE id=? AND actor=?", (operation_id, client.id)).fetchone()
                try:
                    if record["decision"] != expected_decision(intent, record["digest"], choice):
                        raise ValueError
                    journal.approver.verify(row["signature"], canonical(record["decision"]))
                except (InvalidSignature, TypeError, ValueError):
                    raise ValueError("Target verification decision changed") from None
            else:
                record = journal.verify_history(client.id, operation_id, "generation_target_verify",
                                                {"approved", "executing", "uncertain", "verified", "expired"})
        return config, client, journal, record

    def decide(self, token, operation_id, choice, signature_hex):
        config, client, journal, record = self._check(token, operation_id)
        if choice not in {"approve", "refuse", "cancel"}:
            raise ValueError("Invalid target verification decision")
        if choice == "approve":
            self._current(token, operation_id, None)
        try:
            signature = bytes.fromhex(signature_hex)
        except (TypeError, ValueError):
            raise ValueError("Invalid target verification signature") from None
        return journal.decide(client.id, operation_id, expected_decision(record["intent"], record["digest"], choice), signature)

    def get(self, token, operation_id):
        _, _, _, record = self._check(token, operation_id)
        if record["status"] == "verified":
            try:
                validate_evidence(json.loads(record["evidence"]), record["intent"])
            except (ValueError, TypeError):
                raise ValueError("Target verification evidence changed") from None
        return record | {"cutover_authorized": False, "semantic_compatibility": False, "replay_forbidden": record["status"] != "pending"}

    def _current(self, token, operation_id, status):
        config, client, journal, record = self._check(token, operation_id, status)
        intent = record["intent"]
        if intent["expires_at"] <= time.time():
            raise ValueError("Target verification approval expired")
        parent, live, credential, fields = self._bound(config, client, intent["parent_launch_id"])
        if any(intent[k] != fields[k] for k in EXTRA_FIELDS):
            raise ValueError("Target verification binding changed")
        return journal, client, record, parent["intent"], live, credential

    def apply(self, token, operation_id):
        journal, client, record, parent, live, credential = self._current(token, operation_id, "approved")
        journal.claim_target_verification(client.id, operation_id)
        try:
            journal, client, record, parent, live, credential = self._current(token, operation_id, "executing")
            ready = self.probe(parent, live, credential)
            self._current(token, operation_id, "executing")
            intent = record["intent"]
            evidence = {"operation_id": operation_id, "parent_launch_id": intent["parent_launch_id"],
                "parent_launch_digest": intent["parent_launch_digest"], "target_generation": intent["target_generation"],
                "members": intent["target_members"], "readiness": ready, "credential": intent["credential"],
                "storage_identity_protocol": intent["storage_identity_protocol"], "mcp_authenticated": True,
                "credential_origin": "source-snapshot", "semantic_compatibility": False, "cutover_authorized": False,
                "source_resume_authorized": False, "rollback_authorized": False, "target_content_unchanged": False,
                "compatibility": COMPATIBILITY}
            validate_evidence(evidence, intent)
            return journal.finish_target_verification(client.id, operation_id, evidence,
                before_commit=lambda: self._current(token, operation_id, "executing"))
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    def reconcile(self, token, operation_id):
        _, client, journal, record = self._check(token, operation_id)
        if record["status"] == "executing":
            journal.mark_uncertain(client.id, operation_id)
        return self.get(token, operation_id)
