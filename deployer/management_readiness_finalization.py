"""Human-signed finalization of an already authenticated readiness candidate."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import secrets
import sqlite3
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer import management_readiness_refresh as refresh
from deployer.management_journal import canonical

POLICY = {
    "protocol": "lynewright.readiness-candidate-finalization.v1",
    "action": "adopt-exact-retained-authenticated-candidate",
    "candidate": "never-reissue; exact-parent-candidate-only",
    "old_credential": "revoke-exact-bound-token-before-publication",
    "reconcile": "read-only",
    "token_lifetime_seconds_max": 3600,
    "ingress_opened": False,
    "public_traffic_restored": False,
    "source_restarted": False,
}
_HEX = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[a-f0-9]{32}")
_TOKEN = re.compile(r"lwo_[A-Za-z0-9_-]{16,256}")
_SOURCE = hashlib.sha256(__import__("pathlib").Path(__file__).read_bytes()).hexdigest()


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _decision(intent, digest, choice="approve"):
    value = legacy._decision(intent, digest)
    value["decision"] = choice
    return value


def _table(db):
    legacy._table(db)
    db.execute("""CREATE TABLE IF NOT EXISTS readiness_finalizations (
        id TEXT PRIMARY KEY, nonce TEXT NOT NULL, installation TEXT NOT NULL,
        generation TEXT NOT NULL, parent_id TEXT NOT NULL, status TEXT NOT NULL,
        intent TEXT NOT NULL, digest TEXT NOT NULL, signature BLOB, evidence TEXT)""")


def validate_shape(intent):
    fields = {
        "protocol", "finalization_protocol", "policy", "policy_sha256", "finalizer_sha256",
        "id", "nonce", "installation_id", "generation_id", "audience", "approver_sha256",
        "expires_at", "cutover_authorized", "management_actor", "management_audience",
        "grant_sha256", "management_config_sha256", "parent_id", "parent_digest",
        "parent_source_sha256", "source_generation_sha256", "image_id", "config_sha256",
        "supervisor_sha256", "provisioner_sha256", "resources", "processes", "mcp_ip",
        "state_evidence", "environment_sha256", "destination", "scope", "grant_purpose",
        "max_token_seconds", "candidate_name", "candidate_sha256", "candidate_identity_sha256",
        "candidate_device", "candidate_inode", "candidate_size", "candidate_expires_at",
        "candidate_client_id", "previous", "ingress_state",
    }
    if set(intent) != fields or intent.get("protocol") != "lynewright.readiness-provision.v1" or intent.get("policy") != POLICY:
        raise ValueError("Invalid candidate finalization request")
    if (intent["finalization_protocol"] != POLICY["protocol"]
            or intent["policy_sha256"] != _sha(canonical(POLICY))
            or intent["finalizer_sha256"] != _SOURCE
            or intent["scope"] != ["system:read"] or intent["grant_purpose"] != "private-managed-readiness"
            or intent["max_token_seconds"] != 3600 or intent["cutover_authorized"] is not False
            or type(intent["expires_at"]) is not int
            or type(intent["candidate_expires_at"]) is not int
            or not int(time.time()) < intent["expires_at"] <= int(time.time()) + 300
            or intent["candidate_expires_at"] <= time.time()
            or type(intent["candidate_device"]) is not int or type(intent["candidate_inode"]) is not int
            or type(intent["candidate_size"]) is not int or intent["candidate_size"] < 1
            or intent["candidate_name"] != f".{intent['destination']}.{intent['parent_id']}.candidate"
            or intent["destination"] != f"{intent['installation_id']}.{intent['generation_id']}.mcp-token"
            or not all(isinstance(intent[k], str) and _ID.fullmatch(intent[k]) for k in ("id", "parent_id", "nonce"))
            or not all(isinstance(intent[k], str) and _HEX.fullmatch(intent[k]) for k in (
                "parent_digest", "parent_source_sha256", "source_generation_sha256", "config_sha256",
                "supervisor_sha256", "provisioner_sha256", "environment_sha256", "approver_sha256",
                "grant_sha256", "management_config_sha256", "candidate_sha256",
                "candidate_identity_sha256"))
            or not isinstance(intent["candidate_client_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", intent["candidate_client_id"])
            or not isinstance(intent["management_actor"], str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["management_actor"])):
        raise ValueError("Invalid candidate finalization request")
    refresh.validate_renewal_shape({
        "source_resume_id": None, "source_resume_digest": None,
        "previous": {"exists": True}, "ingress_state": intent["ingress_state"]
    })
    # Reuse the exact signed-generation shape checks without depending on old source code.
    if (not isinstance(intent["resources"], dict) or set(intent["resources"]) !=
            {"data", "data_identity", "packages", "packages_identity", "network", "network_id", "api", "mcp"}
            or not isinstance(intent["processes"], dict) or set(intent["processes"]) != {"api", "mcp"}
            or not isinstance(intent["state_evidence"], dict)
            or set(intent["state_evidence"]) != {"database_identity_sha256", "stores_sha256"}):
        raise ValueError("Invalid candidate finalization request")
    previous = intent["previous"]
    if (not isinstance(previous, dict) or set(previous) != {"exists", "identity_sha256", "token_sha256",
            "operation_id", "intent_sha256", "client_id", "expires_at", "access_status"}
            or type(previous["exists"]) is not bool
            or (previous["exists"] and (not all(isinstance(previous[k], str) and _HEX.fullmatch(previous[k])
                    for k in ("identity_sha256", "token_sha256", "intent_sha256"))
                or not isinstance(previous["operation_id"], str) or not _ID.fullmatch(previous["operation_id"])
                or not isinstance(previous["client_id"], str)
                or type(previous["expires_at"]) is not int
                or previous["access_status"] not in (200, 401)))
            or (not previous["exists"] and any(previous[k] is not None for k in (
                "identity_sha256", "token_sha256", "operation_id", "intent_sha256", "client_id",
                "expires_at", "access_status")))):
        raise ValueError("Invalid candidate finalization request")


class ReadinessFinalizationManager:
    def __init__(self, identity, journal_factory):
        self.identity, self.journal_factory = identity, journal_factory

    def _authorize(self, config, client):
        refresh.ReadinessRefreshManager(self.identity, self.journal_factory)._authorize(config, client)

    def _root(self, config):
        return refresh._state(config.installation_id, config.generation.id)[1]

    def _parent(self, root, config, client, operation_id):
        if not isinstance(operation_id, str) or not _ID.fullmatch(operation_id):
            raise ValueError("Candidate finalization unavailable")
        with closing(supervisor._journal(root, create=False)) as db:
            legacy._table(db)
            row = legacy._row(db, operation_id)
        intent = json.loads(row["intent"])
        evidence = json.loads(row["evidence"] or "null")
        digest = refresh._intent_digest(intent)
        previous = intent.get("previous")
        if (row["status"] != "uncertain" or row["installation"] != config.installation_id
                or row["generation"] != config.generation.id or row["digest"] != digest
                or intent.get("id") != operation_id or intent.get("nonce") != row["nonce"]
                or intent.get("protocol") != "lynewright.readiness-provision.v1"
                or intent.get("refresh_protocol") not in (refresh.POLICY["protocol"], refresh.RENEWAL_POLICY["protocol"])
                or intent.get("policy") != refresh.policy_for(intent)
                or intent.get("policy_sha256") != _sha(canonical(intent["policy"]))
                or not isinstance(intent.get("refresh_source_sha256"), str)
                or not _HEX.fullmatch(intent["refresh_source_sha256"])
                or intent.get("management_actor") != client.id
                or intent.get("management_audience") != config.audience
                or intent.get("grant_sha256") != _sha(canonical(client.model_dump()))
                or intent.get("management_config_sha256") != _sha(legacy.owned_file(self.identity.path, private=True, limit=65536))
                or not isinstance(evidence, dict) or evidence.get("phase") != "new_credential_authenticated"
                or not isinstance(previous, dict)):
            raise ValueError("Retained readiness candidate unavailable")
        try:
            Ed25519PublicKey.from_public_bytes(refresh._approver()).verify(
                row["signature"], canonical(legacy._decision(intent, digest)))
        except (InvalidSignature, TypeError, ValueError):
            raise ValueError("Parent readiness approval unavailable") from None
        return row, intent, evidence, digest

    def _check(self, token, parent_id, expected=None):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = self._root(config)
        parent_row, parent, evidence, parent_digest = self._parent(root, config, client, parent_id)
        state = refresh._state(config.installation_id, config.generation.id)
        registration, _, private, binding, resources, processes, ip, state_evidence, env_sha = state
        ingress = refresh._closed_ingress(config)
        candidate_name = f".{parent['destination']}.{parent_id}.candidate"
        candidate = root / candidate_name
        raw = legacy.owned_file(candidate, private=True, limit=4096)
        candidate_stat = candidate.stat(follow_symlinks=False)
        candidate_digest = _sha(raw)
        candidate_identity = legacy._token_identity(candidate)
        previous = parent.get("previous")
        target = root / parent["destination"]
        if previous.get("exists"):
            old_raw = legacy.owned_file(target, private=True, limit=4096)
            old_identity = legacy._token_identity(target)
            if (old_identity != previous.get("identity_sha256") or _sha(old_raw) != previous.get("token_sha256")):
                raise ValueError("Previous readiness credential changed")
        elif target.exists() or target.is_symlink():
            raise ValueError("Unexpected existing readiness credential")
        expected_fields = {
            "management_actor": client.id, "management_audience": config.audience,
            "grant_sha256": _sha(canonical(client.model_dump())),
            "management_config_sha256": _sha(legacy.owned_file(self.identity.path, private=True, limit=65536)),
            "source_generation_sha256": refresh.contract_digest(config),
            "image_id": registration["image_id"], "config_sha256": binding["config_sha256"],
            "resources": resources, "processes": processes, "mcp_ip": ip,
            "state_evidence": state_evidence, "environment_sha256": env_sha,
        }
        if any(parent.get(key) != value for key, value in expected_fields.items()):
            raise ValueError("Source generation changed since candidate issuance")
        if (evidence.get("candidate_name") != candidate_name
                or not _TOKEN.fullmatch(raw.decode("ascii"))
                or candidate_digest != evidence.get("token_sha256")
                or candidate_identity != evidence.get("candidate_identity_sha256")
                or candidate_stat.st_dev != evidence.get("candidate_device")
                or candidate_stat.st_ino != evidence.get("candidate_inode")
                or candidate_stat.st_size != evidence.get("candidate_size")
                or type(evidence.get("expires_at")) is not int or evidence["expires_at"] <= time.time()
                or not isinstance(evidence.get("client_id"), str)):
            raise ValueError("Retained readiness candidate changed or expired")
        refresh._probe(config.installation_id, config.generation.id, parent, raw.decode("ascii"))
        facts = {"parent_id": parent_id, "parent_digest": parent_digest,
            "parent_source_sha256": parent["refresh_source_sha256"], "candidate_name": candidate_name,
            "candidate_sha256": candidate_digest, "candidate_identity_sha256": candidate_identity,
            "candidate_device": candidate_stat.st_dev, "candidate_inode": candidate_stat.st_ino,
            "candidate_size": candidate_stat.st_size, "candidate_expires_at": evidence["expires_at"],
            "candidate_client_id": evidence["client_id"], "previous": previous, "ingress_state": ingress,
            **expected_fields}
        if expected is not None and facts != expected:
            raise ValueError("Finalization bindings changed")
        return config, client, root, parent_row, parent, evidence, candidate, facts

    def prepare(self, token, parent_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        checked = self._check(token, parent_id)
        _, _, root, _, parent, _, _, facts = checked
        operation_id, nonce = secrets.token_hex(16), secrets.token_hex(32)
        intent = {
            "protocol": "lynewright.readiness-provision.v1", "finalization_protocol": POLICY["protocol"],
            "policy": POLICY, "policy_sha256": _sha(canonical(POLICY)), "finalizer_sha256": _SOURCE,
            "id": operation_id, "nonce": nonce, "installation_id": config.installation_id,
            "generation_id": config.generation.id, "audience": parent["audience"],
            "approver_sha256": hashlib.sha256(refresh._approver()).hexdigest(),
            "expires_at": int(time.time()) + 300, "cutover_authorized": False,
            "scope": ["system:read"], "grant_purpose": "private-managed-readiness", "max_token_seconds": 3600,
            "destination": parent["destination"],
            "supervisor_sha256": parent["supervisor_sha256"], "provisioner_sha256": parent["provisioner_sha256"],
            **facts,
        }
        validate_shape(intent)
        # The uncertain parent is the one permitted active claim. A second finalizer is refused.
        with closing(supervisor._journal(root)) as db:
            _table(db)
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("SELECT id,status FROM readiness_provisions WHERE installation=? AND generation=? "
                "AND status IN ('pending','approved','issuing','publishing','uncertain')", (config.installation_id, config.generation.id)).fetchall()
            final_active = db.execute("SELECT 1 FROM readiness_finalizations WHERE installation=? AND generation=? "
                "AND status IN ('pending','approved','issuing','publishing','uncertain')", (config.installation_id, config.generation.id)).fetchone()
            if active != [(parent_id, "uncertain")] or final_active:
                raise ValueError("Candidate finalization already active or unsupported")
            if db.execute("SELECT count(*) FROM readiness_finalizations WHERE installation=?", (config.installation_id,)).fetchone()[0] >= 32:
                raise ValueError("Candidate finalization limit reached")
            digest = refresh._intent_digest(intent)
            db.execute("INSERT INTO readiness_finalizations(id,nonce,installation,generation,parent_id,status,intent,digest) VALUES(?,?,?,?,?,?,?,?)",
                (operation_id, nonce, config.installation_id, config.generation.id, parent_id, "pending", canonical(intent), digest))
            db.commit()
        return {"id": operation_id, "status": "pending", "intent": intent, "digest": digest, "policy": POLICY}

    def _row(self, root, operation_id):
        if not isinstance(operation_id, str) or not _ID.fullmatch(operation_id):
            raise ValueError("Candidate finalization unavailable")
        with closing(supervisor._journal(root, create=False)) as db:
            _table(db)
            row = db.execute("SELECT * FROM readiness_finalizations WHERE id=?", (operation_id,)).fetchone()
        if row is None:
            raise ValueError("Candidate finalization unavailable")
        return row

    def get(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        row = self._row(self._root(config), operation_id)
        intent = json.loads(row["intent"])
        if row["installation"] != config.installation_id or row["generation"] != config.generation.id or intent.get("management_actor") != client.id:
            raise ValueError("Candidate finalization unavailable")
        return {"id": row["id"], "status": row["status"], "evidence": json.loads(row["evidence"] or "null"),
                "replay_forbidden": row["status"] in {"issuing", "publishing", "uncertain", "verified"}}

    def decide(self, token, operation_id, choice, signature_hex):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = self._root(config)
        with closing(supervisor._journal(root)) as db:
            _table(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM readiness_finalizations WHERE id=?", (operation_id,)).fetchone()
            if row is None:
                raise ValueError("Candidate finalization unavailable")
            intent = json.loads(row["intent"])
            if (row["status"] != "pending" or intent.get("management_actor") != client.id
                    or row["installation"] != config.installation_id or row["generation"] != config.generation.id
                    or intent.get("expires_at", 0) <= time.time() or refresh._intent_digest(intent) != row["digest"]
                    or not isinstance(signature_hex, str) or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)
                    or choice not in {"approve", "refuse", "cancel"}):
                raise ValueError("Candidate finalization decision unavailable")
            decision = _decision(intent, row["digest"], choice)
            try:
                Ed25519PublicKey.from_public_bytes(refresh._approver()).verify(bytes.fromhex(signature_hex), canonical(decision))
            except (InvalidSignature, ValueError):
                raise ValueError("Invalid candidate finalization decision") from None
            status = {"approve": "approved", "refuse": "refused", "cancel": "cancelled"}[choice]
            db.execute("UPDATE readiness_finalizations SET status=?,signature=? WHERE id=? AND status='pending'",
                (status, bytes.fromhex(signature_hex), operation_id))
            db.commit()
        return {"id": operation_id, "status": status}

    def _approved(self, row, config, client, *, expired=False):
        intent = json.loads(row["intent"])
        validate_shape(intent)
        if (intent.get("expires_at", 0) <= time.time() and not expired
                or row["status"] not in ({"approved", "issuing", "publishing", "uncertain", "verified"} if expired else {"approved", "issuing", "publishing"})
                or intent.get("id") != row["id"] or intent.get("nonce") != row["nonce"]
                or row["installation"] != config.installation_id or row["generation"] != config.generation.id
                or intent.get("management_actor") != client.id
                or intent.get("grant_sha256") != _sha(canonical(client.model_dump()))
                or intent.get("management_config_sha256") != _sha(legacy.owned_file(self.identity.path, private=True, limit=65536))
                or intent.get("approver_sha256") != hashlib.sha256(refresh._approver()).hexdigest()
                or refresh._intent_digest(intent) != row["digest"]
                or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE):
            raise ValueError("Candidate finalization approval changed")
        try:
            Ed25519PublicKey.from_public_bytes(refresh._approver()).verify(row["signature"], _decision(intent, row["digest"]))
        except (InvalidSignature, TypeError, ValueError):
            raise ValueError("Candidate finalization approval invalid") from None
        return intent

    def apply(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = self._root(config)
        with refresh.ReadinessRefreshManager.generation_lock(root, config.installation_id, config.generation.id):
            row = self._row(root, operation_id)
            self._approved(row, config, client)
            intent = json.loads(row["intent"])
            parent_id = intent["parent_id"]
            checked = self._check(token, parent_id, self._facts(intent))
            _, _, _, parent_row, parent, parent_evidence, candidate, _ = checked
            evidence = {"phase": "candidate_adopted", "candidate_name": intent["candidate_name"],
                "candidate_sha256": intent["candidate_sha256"], "failure_category": None,
                "approval_expired_at_failure": False}
            with closing(supervisor._journal(root)) as db:
                _table(db)
                db.execute("BEGIN IMMEDIATE")
                current = db.execute("SELECT status FROM readiness_finalizations WHERE id=?", (operation_id,)).fetchone()
                if current is None or current[0] != "approved":
                    raise ValueError("Candidate finalization already claimed")
                db.execute("UPDATE readiness_finalizations SET status='issuing',evidence=? WHERE id=? AND status='approved'",
                    (canonical(evidence), operation_id))
                db.commit()
            try:
                # Candidate bytes and source identities are rechecked before every irreversible boundary.
                self._check(token, parent_id, self._facts(intent))
                evidence["phase"] = "revoking_previous"
                self._set(root, operation_id, "issuing", evidence)
                if intent["previous"]["exists"]:
                    refresh.ReadinessRefreshManager._revoke_previous(parent["resources"],
                        self._root(config) / parent["destination"], intent["previous"])
                    evidence.update(old_access_rejected=True, revocation_endpoint_accepted=True)
                else:
                    evidence.update(old_access_rejected=None, revocation_endpoint_accepted=None)
                evidence["phase"] = "previous_revoked"
                self._set(root, operation_id, "publishing", evidence)
                self._check(token, parent_id, self._facts(intent))
                evidence["phase"] = "publishing_candidate"
                self._set(root, operation_id, "publishing", evidence)
                refresh.ReadinessRefreshManager._publish(candidate, self._root(config) / parent["destination"],
                    intent["previous"], {"token_sha256": intent["candidate_sha256"]})
                evidence["phase"] = "published"
                evidence["token_sha256"] = intent["candidate_sha256"]
                evidence["token_file_identity"] = legacy._token_identity(self._root(config) / parent["destination"])
                self._set(root, operation_id, "publishing", evidence)
                self._check(token, parent_id, self._facts(intent))
                ready = supervisor.readiness(config.installation_id, config.generation.id)
                if (ready.get("status") != "ready" or ready.get("mcp_authenticated") is not True
                        or ready.get("database_identity_sha256") != intent["state_evidence"]["database_identity_sha256"]
                        or ready.get("stores_sha256") != intent["state_evidence"]["stores_sha256"]):
                    raise ValueError("Finalized readiness unavailable")
                evidence.update({"phase": "verified", "client_id": intent["candidate_client_id"],
                    "expires_at": intent["candidate_expires_at"], "token_file_identity": legacy._token_identity(self._root(config) / parent["destination"]),
                    "token_sha256": intent["candidate_sha256"], "cutover_authorized": False,
                    "public_traffic_restored": False, "ingress_opened": False})
                with closing(supervisor._journal(root)) as db:
                    _table(db)
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute("SELECT * FROM readiness_finalizations WHERE id=?", (operation_id,)).fetchone()
                    self._approved(current, config, client)
                    # Promote the original signed issuance receipt; it remains signed under its original source hash.
                    old_evidence = dict(parent_evidence)
                    old_evidence.update({"phase": "verified", "token_file_identity": evidence["token_file_identity"],
                        "token_sha256": evidence["token_sha256"], "finalized_by": operation_id,
                        "finalization_digest": current["digest"]})
                    db.execute("UPDATE readiness_provisions SET status='verified',evidence=? WHERE id=? AND status='uncertain'",
                        (canonical(old_evidence), parent_id))
                    db.execute("UPDATE readiness_finalizations SET status='verified',evidence=? WHERE id=? AND status='publishing'",
                        (canonical(evidence), operation_id))
                    db.commit()
                return {"id": operation_id, "status": "verified", "parent_id": parent_id,
                    "candidate_sha256": intent["candidate_sha256"], "old_access_rejected": evidence["old_access_rejected"],
                    "mcp_authenticated": True, "cutover_authorized": False}
            except BaseException as exc:
                category = self._failure_category(evidence.get("phase"), exc, intent)
                evidence.update({"failure_category": category,
                    "approval_expired_at_failure": intent["expires_at"] <= time.time()})
                self._mark_uncertain(root, operation_id, evidence)
                raise

    @staticmethod
    def _facts(intent):
        return {key: intent[key] for key in (
            "parent_id", "parent_digest", "parent_source_sha256", "candidate_name", "candidate_sha256",
            "candidate_identity_sha256", "candidate_device", "candidate_inode", "candidate_size",
            "candidate_expires_at", "candidate_client_id", "previous", "ingress_state", "management_actor",
            "management_audience", "grant_sha256", "management_config_sha256", "source_generation_sha256",
            "image_id", "config_sha256", "resources", "processes", "mcp_ip", "state_evidence", "environment_sha256")}

    @staticmethod
    def _failure_category(phase, exc, intent):
        if intent["expires_at"] <= time.time():
            return "approval_expired"
        if phase == "revoking_previous":
            return "revocation_outcome_uncertain"
        if phase in {"previous_revoked", "publishing_candidate"}:
            return "publication_outcome_uncertain"
        if phase == "published":
            return "published_credential_unverified"
        message = str(exc).lower()
        if "candidate" in message:
            return "candidate_changed_or_unavailable"
        if "ingress" in message:
            return "ingress_changed"
        if "generation" in message or "source" in message:
            return "source_changed"
        if "previous" in message or "credential" in message:
            return "previous_credential_changed"
        return "precondition_failed"

    @staticmethod
    def _set(root, operation_id, status, evidence):
        with closing(supervisor._journal(root)) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE readiness_finalizations SET status=?,evidence=? WHERE id=? AND status IN ('issuing','publishing')",
                (status, canonical(evidence), operation_id)).rowcount
            if changed != 1:
                raise ValueError("Candidate finalization claim changed")
            db.commit()

    @staticmethod
    def _mark_uncertain(root, operation_id, evidence):
        with closing(supervisor._journal(root)) as db:
            db.execute("BEGIN IMMEDIATE")
            evidence["replay_forbidden"] = True
            db.execute("UPDATE readiness_finalizations SET status='uncertain',evidence=? WHERE id=? AND status IN ('issuing','publishing')",
                (canonical(evidence), operation_id))
            db.commit()

    def reconcile(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        root = self._root(config)
        with refresh.ReadinessRefreshManager.generation_lock(root, config.installation_id, config.generation.id):
            row = self._row(root, operation_id)
            self._approved(row, config, client, expired=True)
            intent = json.loads(row["intent"])
            evidence = json.loads(row["evidence"] or "{}")
            # Observation only: never retry revocation or move candidate bytes.
            try:
                candidate = root / intent["candidate_name"]
                target = root / intent["destination"]
                candidate_ok = candidate.exists() and _sha(legacy.owned_file(candidate, private=True, limit=4096)) == intent["candidate_sha256"]
                target_ok = target.exists() and _sha(legacy.owned_file(target, private=True, limit=4096)) == intent["candidate_sha256"]
                previous = intent["previous"]
                old_present = previous["exists"] and target.exists() and _sha(legacy.owned_file(target, private=True, limit=4096)) == previous["token_sha256"]
                return {"id": operation_id, "status": row["status"], "phase": evidence.get("phase"),
                    "candidate_present": candidate_ok, "candidate_published": target_ok,
                    "previous_token_still_present": old_present, "claim_held": row["status"] == "uncertain",
                    "replay_forbidden": True, "failure_category": evidence.get("failure_category"),
                    "approval_expired_at_failure": evidence.get("approval_expired_at_failure")}
            except Exception:
                return {"id": operation_id, "status": row["status"], "phase": evidence.get("phase"),
                    "candidate_present": False, "candidate_published": False, "previous_token_still_present": None,
                    "claim_held": True, "replay_forbidden": True,
                    "failure_category": evidence.get("failure_category"),
                    "approval_expired_at_failure": evidence.get("approval_expired_at_failure")}
