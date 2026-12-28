"""Human-signed restart of one retained, closed managed ingress container."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import secrets
import sqlite3
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer import managed_ingress_launcher as launcher
from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer.management_generation import GenerationHost, contract_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_config import owned_file
from deployer.management_readiness_refresh import ReadinessRefreshManager, _sha, _source_resume

POLICY = {"protocol": "lynewright.closed-ingress-restart.v1", "effect": "start-exact-registered-stopped-container",
    "health": "new-closed-boot-zero-inflight-and-authenticated-target-probe", "replay": False,
    "create": False, "remove": False, "replace": False, "traffic_activation": False,
    "network_or_data_change": False, "rollback": "none-safe-refusal"}
_SOURCE = _sha(Path(__file__).read_bytes())


def _trust(config):
    return _sha(canonical({"approver_public_key": config.approver_public_key,
        "release_public_key": config.release_public_key, "builder_public_key": config.builder_public_key}))


class IngressRestartManager:
    def __init__(self, identity, host, journal_factory, inspector, readiness):
        self.identity, self.host, self.journal_factory = identity, host, journal_factory
        self.inspector, self.readiness = inspector, readiness

    def _authorize(self, config, client):
        generation = config.generation
        members = {member.role: member for member in generation.members} if generation else {}
        if (generation is None or generation.profile != "managed-private-v1" or set(members) != {"ingress", "api", "mcp"}
                or not config.approver_public_key or not client.ingress_restart or not client.generation_source_resume
                or not client.readiness_refresh
                or not {member.service_id for member in members.values()} <= set(client.services)):
            raise ValueError("Ingress restart unavailable")
        return generation, members

    @staticmethod
    def _storage_protocol(config, registration=None):
        configured = getattr(config.generation, 'storage_identity_protocol', None) or 'device-inode.v1'
        registered = supervisor._storage_protocol(registration) if registration is not None else configured
        if configured != registered:
            raise ValueError('Ingress restart storage protocol changed')
        return registered

    def _source_resume(self, config, client, operation_id):
        return _source_resume(self.identity, config, client, self.journal_factory(config), operation_id)

    def _physical(self, config, members, *, running=False):
        registration, root, ingress, binding, resources, expected_env = launcher._facts(config.installation_id, config.generation.id)
        self._storage_protocol(config, registration)
        with closing(supervisor._journal(root, create=False)) as db:
            row = db.execute("SELECT phase,binding,container_id FROM ingress_containers WHERE installation=? AND generation=?",
                (config.installation_id, config.generation.id)).fetchone()
        if row is None or row[0] not in {"created", "starting", "started", "running"} or not row[2]:
            raise ValueError("Registered ingress unavailable")
        ingress_binding = json.loads(row[1])
        cid = row[2]
        if (ingress_binding.get("container_id") != cid or members["ingress"].container_id != cid
                or ingress_binding.get("launcher_sha256") != launcher._SOURCE):
            raise ValueError("Registered ingress binding changed")
        launcher._image(ingress)
        observation = self.host.observe(config)
        observed = observation["members"].get(cid)
        running_ok = observed is not None and (observed.get("running") is running or running == "either")
        if (observation.get("contract_sha256") != contract_digest(config) or observed is None
                or observed.get("role") != "ingress" or observed.get("service_id") != members["ingress"].service_id
                or not running_ok or (not running and observed.get("traffic") != "process-stopped")):
            raise ValueError("Ingress ownership or runtime state unverified")
        values = launcher.generation._json(["container", "inspect", "--format=json", cid])
        if len(values) != 1 or not launcher.known_consumer(values[0], registration, resources,
                launcher.generation._labels(config.installation_id, config.generation.id, binding["nonce"])):
            raise ValueError("Ingress ownership unverified")
        state = launcher._inspect(values[0], ingress, resources, ingress_binding, launcher._image(ingress))
        if state["running"] != running and running != "either":
            raise ValueError("Ingress runtime state changed")
        service = next((item for item in config.services if item.id == members["ingress"].service_id), None)
        if service is None or self.inspector.inspect(service).get("ownership_verified") is not True:
            raise ValueError("First-party ingress service ownership unverified")
        result = {"registration": ingress, "binding": ingress_binding, "runtime": state["runtime_sha256"],
            "container_id": cid, "root": root, "resources": resources}
        return result

    def _refresh_proof(self, token, config, client, operation_id):
        self.readiness.verify(token, operation_id)
        root = self._physical_root(config)
        with closing(supervisor._journal(root, create=False)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM readiness_provisions WHERE id=? AND installation=? AND generation=?",
                (operation_id, config.installation_id, config.generation.id)).fetchone()
        if row is None or row["status"] != "verified":
            raise ValueError("Verified readiness refresh unavailable")
        intent = self.readiness._approved(row, config, client, allow_expired=True)
        evidence = json.loads(row["evidence"])
        if (evidence.get("expires_at", 0) <= time.time()
                or not isinstance(evidence.get("token_file_identity"), str)
                or not isinstance(evidence.get("token_sha256"), str)):
            raise ValueError("Readiness credential expired")
        if (intent.get("source_resume_id") is None or intent.get("management_actor") != client.id
                or intent.get("management_audience") != config.audience):
            raise ValueError("Readiness refresh binding changed")
        proof_digest = _sha(canonical({key: evidence[key] for key in ("token_file_identity", "token_sha256", "expires_at")}))
        return row, intent, proof_digest

    @staticmethod
    def _physical_root(config):
        return launcher._facts(config.installation_id, config.generation.id)[1]

    def prepare(self, token, source_resume_id, refresh_id):
        config, client = self.identity.authenticate(token)
        generation, members = self._authorize(config, client)
        resume = self._source_resume(config, client, source_resume_id)
        physical = self._physical(config, members)
        refresh, refresh_intent, readiness_evidence_sha256 = self._refresh_proof(token, config, client, refresh_id)
        if (refresh_intent.get("source_resume_id") != source_resume_id
                or refresh_intent.get("source_resume_digest") != resume["digest"]):
            raise ValueError("Readiness refresh does not follow this source resume")
        service_ids = sorted(member.service_id for member in members.values())
        raw_config = owned_file(self.identity.path, private=True, limit=65536)
        policy_sha = _sha(canonical(POLICY))
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "generation_ingress_restart",
            "services": [members["ingress"].service_id], "release_digest": "sha256:" + "0" * 64,
            "rollback_digest": "sha256:" + "0" * 64, "expected_version": generation.id,
            "installation_id": config.installation_id, "audience": config.audience,
            "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300,
            "generation_id": generation.id, "generation_sha256": contract_digest(config),
            "container_id": physical["container_id"], "launcher_sha256": launcher._SOURCE,
            "image_registration_sha256": _sha(canonical(physical["registration"])),
            "ingress_binding_sha256": _sha(canonical(physical["binding"])),
            "runtime_sha256": physical["runtime"], "source_resume_id": source_resume_id,
            "source_resume_digest": resume["digest"], "refresh_id": refresh_id,
            "refresh_digest": refresh["digest"], "readiness_evidence_sha256": readiness_evidence_sha256,
            "service_config_sha256": _sha(canonical([s.model_dump() for s in config.services if s.id in service_ids])),
            "trust_sha256": _trust(config), "management_actor": client.id,
            "grant_sha256": _sha(canonical(client.model_dump())), "management_config_sha256": _sha(raw_config),
            "ingress_restart_sha256": _SOURCE, "approver_public_key": config.approver_public_key,
            "policy": POLICY, "policy_sha256": policy_sha}
        if self._storage_protocol(config) == 'lynewright.ext4-storage-object.v2':
            intent['storage_identity_protocol'] = 'lynewright.ext4-storage-object.v2'
        result = self.journal_factory(config).create(client.id, intent)
        return result | {"policy": POLICY, "cutover_authorized": False, "traffic_activation": False}

    def _approved(self, token, operation_id, allowed, *, running=False):
        config, client = self.identity.authenticate(token)
        generation, members = self._authorize(config, client)
        journal = self.journal_factory(config)
        record = journal.get(client.id, operation_id)
        intent = record["intent"]
        if (record["status"] not in allowed or intent.get("action") != "generation_ingress_restart"
                or intent.get("id") != operation_id or intent.get("actor") != client.id
                or intent.get("management_actor") != client.id or intent.get("generation_id") != generation.id
                or intent.get("generation_sha256") != contract_digest(config)
                or intent.get('storage_identity_protocol', 'device-inode.v1') != self._storage_protocol(config)
                or intent.get("grant_sha256") != _sha(canonical(client.model_dump()))
                or intent.get("management_config_sha256") != _sha(owned_file(self.identity.path, private=True, limit=65536))
                or intent.get("trust_sha256") != _trust(config) or intent.get("approver_public_key") != config.approver_public_key
                or intent.get("ingress_restart_sha256") != _sha(Path(__file__).read_bytes())
                or (record["status"] in {"pending", "approved", "executing"} and intent["expires_at"] <= time.time())):
            raise ValueError("Ingress restart authorization changed")
        if record["status"] in {"approved", "executing", "uncertain", "verified"}:
            journal.verify_approval(client.id, operation_id, status=record["status"], allow_expired=True)
        self._source_resume(config, client, intent["source_resume_id"])
        resume = journal.verify_history(client.id, intent["source_resume_id"], "generation_source_resume", {"verified"})
        if resume["digest"] != intent["source_resume_digest"]:
            raise ValueError("Source resume approval changed")
        physical = self._physical(config, members, running=running)
        refresh_row, refresh_intent = self._refresh_row(config, client, intent["refresh_id"])
        self.readiness._approved(refresh_row, config, client, allow_expired=True)
        refresh_evidence = json.loads(refresh_row["evidence"])
        refresh_evidence_digest = _sha(canonical({key: refresh_evidence[key]
            for key in ("token_file_identity", "token_sha256", "expires_at")}))
        if (refresh_row["digest"] != intent["refresh_digest"]
                or refresh_evidence_digest != intent["readiness_evidence_sha256"]
                or refresh_evidence.get("expires_at", 0) <= time.time()
                or refresh_intent.get("source_resume_id") != intent["source_resume_id"]
                or refresh_intent.get("source_resume_digest") != intent["source_resume_digest"]
                or _sha(canonical(physical["registration"])) != intent["image_registration_sha256"]
                or _sha(canonical(physical["binding"])) != intent["ingress_binding_sha256"]
                or physical["runtime"] != intent["runtime_sha256"] or physical["container_id"] != intent["container_id"]
                or _sha(canonical([s.model_dump() for s in config.services if s.id in {m.service_id for m in members.values()}])) != intent["service_config_sha256"]):
            raise ValueError("Approved ingress configuration changed")
        return config, client, journal, record, intent, physical

    def _refresh_row(self, config, client, operation_id):
        root = self._physical_root(config)
        with closing(supervisor._journal(root, create=False)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM readiness_provisions WHERE id=? AND installation=? AND generation=? AND status='verified'",
                (operation_id, config.installation_id, config.generation.id)).fetchone()
        if row is None:
            raise ValueError("Readiness refresh unavailable")
        return row, json.loads(row["intent"])

    def decide(self, token, operation_id, choice, signature_hex):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        record = self.journal_factory(config).get(client.id, operation_id)
        if record["intent"].get("action") != "generation_ingress_restart":
            raise ValueError("Ingress restart unavailable")
        digest = hashlib.sha256(canonical(record["intent"])).hexdigest()
        decision = expected_decision(record["intent"], digest, choice)
        try:
            signature = bytes.fromhex(signature_hex)
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(config.approver_public_key)).verify(signature, canonical(decision))
        except (InvalidSignature, ValueError, TypeError):
            raise ValueError("Invalid ingress restart signature") from None
        return self.journal_factory(config).decide(client.id, operation_id, decision, signature)

    def get(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        self._authorize(config, client)
        record = self.journal_factory(config).get(client.id, operation_id)
        if record["intent"].get("action") != "generation_ingress_restart":
            raise ValueError("Ingress restart unavailable")
        try:
            evidence = json.loads(record["evidence"]) if record["evidence"] else None
        except (ValueError, TypeError):
            evidence = None
        allowed = {"container_id", "runtime_sha256", "boot_id", "boot_revision", "ingress_status", "active_target",
            "inflight", "drain_verified", "source_readiness", "target_probe", "token_sha256",
            "cutover_authorized", "traffic_activation", "replay_forbidden", "token_file_identity", "token_expires_at"}
        if (not isinstance(evidence, dict) or set(evidence) != allowed or len(canonical(evidence)) > 4096
                or any(not isinstance(evidence.get(key), str) or len(evidence[key]) > 128
                    for key in ("container_id", "runtime_sha256", "boot_id", "ingress_status", "source_readiness", "target_probe", "token_sha256", "token_file_identity"))
                or type(evidence.get("token_expires_at")) is not int or type(evidence.get("boot_revision")) is not int
                or type(evidence.get("inflight")) is not int or any(type(evidence.get(key)) is not bool
                    for key in ("active_target", "drain_verified", "cutover_authorized", "traffic_activation", "replay_forbidden"))):
            evidence = None
        record["evidence"] = evidence
        return record | {"cutover_authorized": False, "traffic_activation": False,
            "replay_forbidden": record["status"] in {"executing", "uncertain", "verified"}}

    def apply(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        generation, _ = self._authorize(config, client)
        root = self._physical_root(config)
        with ReadinessRefreshManager.generation_lock(root, config.installation_id, generation.id):
            return self._apply_locked(token, operation_id)

    def _apply_locked(self, token, operation_id):
        config, client, journal, record, intent, physical = self._approved(token, operation_id, {"approved"})
        if intent["expires_at"] <= time.time():
            raise ValueError("Ingress restart approval expired")
        journal.claim(client.id, operation_id)
        try:
            # Recheck grants, receipts, stopped ownership, config and credential immediately before the only host effect.
            config, client, journal, record, intent, physical = self._approved(token, operation_id, {"executing"})
            self.readiness.verify(token, intent["refresh_id"])
            if intent["expires_at"] <= time.time():
                raise ValueError("Ingress restart approval expired")
            launcher.generation._run(["start", physical["container_id"]])
            return self._verify_and_finish(token, operation_id, allow_uncertain=False)
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    def _verify_and_finish(self, token, operation_id, *, allow_uncertain):
        config, client, journal, record, intent, physical = self._approved(token, operation_id,
            {"executing", "uncertain"} if allow_uncertain else {"executing"}, running=True)
        observation = self.host.observe(config)
        member = observation["members"].get(physical["container_id"])
        values = launcher.generation._json(["container", "inspect", "--format=json", physical["container_id"]])
        if len(values) != 1 or member is None or member.get("running") is not True:
            raise ValueError("Ingress start observation unavailable")
        runtime = launcher._inspect(values[0], physical["registration"], physical["resources"], physical["binding"], launcher._image(physical["registration"]))
        if runtime["running"] is not True:
            raise ValueError("Ingress start unverified")
        live = launcher.live(config.installation_id, config.generation.id)
        if (live["status"] != "closed" or live["active_target"] is not None or live["inflight"] != 0
                or live["drain_verified"] is not True or live["revision"] != 1
                or live["last_close"] is not None or live["last_activation"] is not None
                or live["cutover_authorized"] is not False):
            raise ValueError("Fresh ingress boot is not safely closed")
        readiness_row, refresh_intent = self._refresh_row(config, client, intent["refresh_id"])
        self.readiness._approved(readiness_row, config, client, allow_expired=True)
        evidence = json.loads(readiness_row["evidence"])
        token_path = physical["root"] / refresh_intent["destination"]
        raw_token = owned_file(token_path, private=True, limit=4096)
        storage_protocol = self._storage_protocol(config)
        if (evidence.get("token_file_identity") != legacy._token_identity(token_path, storage_protocol)
                or evidence.get("token_sha256") != _sha(raw_token)
                or evidence.get("expires_at", 0) <= time.time()):
            raise ValueError("Readiness credential changed or expired")
        self._verify_live_health(config, client, intent, physical, live)
        # Re-read authorization and the health generation after probes, before committing success.
        config, client, journal, _, intent, current_physical = self._approved(token, operation_id,
            {"executing", "uncertain"} if allow_uncertain else {"executing"}, running=True)
        live_after = launcher.live(config.installation_id, config.generation.id)
        if (current_physical["container_id"] != physical["container_id"]
                or (live_after["boot_id"], live_after["revision"], live_after["status"], live_after["active_target"], live_after["inflight"])
                    != (live["boot_id"], live["revision"], "closed", None, 0)
                or live_after["drain_verified"] is not True):
            raise ValueError("Ingress state changed during health verification")
        readiness_row, refresh_intent = self._refresh_row(config, client, intent["refresh_id"])
        proof = json.loads(readiness_row["evidence"])
        token_path = current_physical["root"] / refresh_intent["destination"]
        raw_token = owned_file(token_path, private=True, limit=4096)
        if (proof.get("expires_at", 0) <= time.time() or proof.get("token_sha256") != _sha(raw_token)
                or proof.get("token_file_identity") != legacy._token_identity(token_path, storage_protocol)):
            raise ValueError("Readiness credential changed during health verification")
        result = {"container_id": physical["container_id"], "runtime_sha256": runtime["runtime_sha256"],
            "boot_id": live["boot_id"], "boot_revision": live["revision"], "ingress_status": "closed", "active_target": False,
            "inflight": 0, "drain_verified": True, "source_readiness": "authenticated",
            "target_probe": "verified", "token_sha256": _sha(raw_token), "cutover_authorized": False,
            "traffic_activation": False, "replay_forbidden": True,
            "token_file_identity": legacy._token_identity(token_path, storage_protocol), "token_expires_at": evidence["expires_at"]}

        def final_check():
            fresh, current_client, _, _, _, current_physical = self._approved(token, operation_id,
                {"executing", "uncertain"} if allow_uncertain else {"executing"}, running=True)
            current_live = launcher.live(fresh.installation_id, fresh.generation.id)
            current_row, current_refresh = self._refresh_row(fresh, current_client, intent["refresh_id"])
            current_evidence = json.loads(current_row["evidence"])
            current_path = current_physical["root"] / current_refresh["destination"]
            current_token = owned_file(current_path, private=True, limit=4096)
            if (current_physical["container_id"] != result["container_id"]
                    or (current_live["boot_id"], current_live["revision"], current_live["status"], current_live["active_target"], current_live["inflight"])
                        != (result["boot_id"], result["boot_revision"], "closed", None, 0)
                    or current_live["drain_verified"] is not True
                    or current_evidence.get("expires_at", 0) <= time.time()
                    or current_evidence.get("token_file_identity") != result["token_file_identity"]
                    or current_evidence.get("token_sha256") != _sha(current_token)
                    or current_evidence.get("token_sha256") != result["token_sha256"]
                    or legacy._token_identity(current_path, storage_protocol) != result["token_file_identity"]):
                raise ValueError("Ingress authorization or health changed before commit")

        return journal.finish_ingress_restart(client.id, operation_id, result, reconcile=allow_uncertain,
            before_commit=final_check)

    def verify(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        root = self._physical_root(config)
        with ReadinessRefreshManager.generation_lock(root, config.installation_id, config.generation.id):
            return self._verify_locked(token, operation_id)

    def _verify_locked(self, token, operation_id):
        record = self.get(token, operation_id)
        if record["status"] != "verified":
            raise ValueError("Ingress restart is not verified")
        config, client, journal, _, _, physical = self._approved(token, operation_id, {"verified"}, running=True)
        evidence = record["evidence"]
        observation = self.host.observe(config)
        member = observation["members"].get(physical["container_id"])
        live = launcher.live(config.installation_id, config.generation.id)
        if (member is None or member.get("running") is not True or live["boot_id"] != evidence.get("boot_id")
                or live["status"] != "closed" or live["active_target"] is not None or live["inflight"] != 0
                or live["drain_verified"] is not True or live["revision"] != evidence.get("boot_revision")):
            raise ValueError("Verified ingress state changed")
        self._verify_live_health(config, client, record["intent"], physical, live)
        _, _, _, _, _, current_physical = self._approved(token, operation_id, {"verified"}, running=True)
        current_live = launcher.live(config.installation_id, config.generation.id)
        if (current_physical["container_id"] != physical["container_id"]
                or (current_live["boot_id"], current_live["revision"], current_live["status"], current_live["active_target"])
                    != (live["boot_id"], live["revision"], "closed", None)):
            raise ValueError("Ingress state changed during verification")
        return record | {"evidence": evidence, "cutover_authorized": False, "traffic_activation": False}

    def _verify_live_health(self, config, client, intent, physical, live):
        row, refresh_intent = self._refresh_row(config, client, intent["refresh_id"])
        self.readiness._approved(row, config, client, allow_expired=True)
        proof = json.loads(row["evidence"])
        token_path = physical["root"] / refresh_intent["destination"]
        raw = owned_file(token_path, private=True, limit=4096)
        storage_protocol = self._storage_protocol(config)
        if (proof.get("expires_at", 0) <= time.time() or proof.get("token_sha256") != _sha(raw)
                or proof.get("token_file_identity") != legacy._token_identity(token_path, storage_protocol)):
            raise ValueError("Readiness credential unavailable")
        ready = supervisor.readiness(config.installation_id, config.generation.id)
        probe = launcher.probe(config.installation_id, config.generation.id)
        if (ready.get("status") != "ready" or ready.get("mcp_authenticated") is not True
                or ready.get("database_identity_sha256") != refresh_intent["state_evidence"].get("database_identity_sha256")
                or ready.get("stores_sha256") != refresh_intent["state_evidence"].get("stores_sha256")
                or probe.get("status") != "verified" or probe.get("activation_authorized") is not False
                or probe.get("boot_id") != live["boot_id"]):
            raise ValueError("Ingress authenticated health unverified")

    def reconcile(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        root = self._physical_root(config)
        with ReadinessRefreshManager.generation_lock(root, config.installation_id, config.generation.id):
            self._approved(token, operation_id, {"uncertain"}, running="either")
            # Reconcile observes only. Never issues another start for an uncertain operation.
            try:
                return self._verify_and_finish(token, operation_id, allow_uncertain=True)
            except Exception:
                return {"id": operation_id, "status": "uncertain", "claim_held": True,
                    "replay_forbidden": True, "traffic_activation": False}
