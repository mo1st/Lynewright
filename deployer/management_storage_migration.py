"""Verify the retained source of a possible storage migration without changing it."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from backend.app import storage_identity
from deployer import managed_generation_supervisor as supervisor
from deployer.management_generation import GenerationHost, contract_value
from deployer.management_storage_adoption import sha
from deployer.management_journal import expected_decision

# Frozen pre-migration adapter. Accepted only for a retained migration fence.
_LEGACY_FENCE_ADAPTER = "5a624d5fa3d25e5f375be3264c6b39d1ef33e298a6dccc1f3696008287f1ba22"
FENCE_ACTION = "storage_migration_fence"
FENCE_POLICY = "lynewright.claim-already-stopped-storage-source.v1"
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_FENCE_DIGESTS = {
    "generation_sha256", "attestation_sha256", "anchor_sha256", "observation_sha256",
    "management_config_sha256", "grant_sha256", "verifier_sha256", "approver_public_key",
}
FENCE_FIELDS = _FENCE_DIGESTS | {"attestation_id", "generation_id", "policy"}


def validate_fence(intent):
    if (intent["policy"] != FENCE_POLICY or intent["verifier_sha256"] != _SOURCE
            or intent["generation_id"] != intent["expected_version"]
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["generation_id"])
            or not re.fullmatch(r"[a-f0-9]{32}", intent["attestation_id"])
            or intent["release_digest"] != "sha256:" + "0" * 64
            or intent["rollback_digest"] != "sha256:" + "0" * 64
            or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[k])
                   for k in _FENCE_DIGESTS)):
        raise ValueError("Invalid stopped-source migration fence")


class _AttestedSourceHost(GenerationHost):
    def __init__(self, anchor):
        self.anchor = anchor

    def observe(self, config, *, include_paths=False):
        result = super().observe(config, include_paths=True)
        if result["_volume_paths"] != self.volume_paths:
            raise ValueError("Attested source mount paths changed")
        if not include_paths:
            del result["_volume_paths"]
        return result

    def _verify_managed(self, config):
        installation, generation = config.installation_id, config.generation
        registration, root = supervisor._identity(installation, generation.id)
        with closing(supervisor._journal(root, create=False)) as db:
            row = db.execute("SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?",
                             (installation, generation.id)).fetchone()
        if row is None or row[0] != "running":
            raise ValueError("Attested source generation unavailable")
        binding, resources = json.loads(row[1]), json.loads(row[2])
        _, config_digest, _ = supervisor._configuration(root, installation)
        if (installation != self.anchor["installation_id"] or generation.id != self.anchor["generation_id"]
                or sha(binding) != self.anchor["retained_binding_sha256"]
                or sha(resources) != self.anchor["retained_resources_sha256"]
                or binding["registration"] != registration or binding["supervisor_sha256"] != supervisor._SOURCE
                or binding["config_sha256"] != config_digest
                or supervisor._storage_protocol(registration) != "device-inode.v1"
                or binding.get("storage_identity_protocol", "device-inode.v1") != "device-inode.v1"
                or generation.storage_identity_protocol not in (None, "device-inode.v1")
                or set(resources) != {"data", "data_identity", "packages", "packages_identity", "network", "network_id", "api", "mcp"}
                or {m.role: m.service_id for m in generation.members} != {"api": "api", "mcp": "mcp", "ingress": "ingress"}
                or set(generation.volumes) != {resources["data"], resources["packages"]}
                or generation.networks != [resources["network"]]
                or any(m.container_id != resources[m.role] for m in generation.members if m.role in {"api", "mcp"})
                or generation.release_identity != supervisor.baseline_release_identity(installation)):
            raise ValueError("Attested managed generation binding changed")
        labels = supervisor._labels(installation, generation.id, binding["nonce"])
        self.volume_paths = {}
        for item in self.anchor["volumes"]:
            role = item["role"]
            if resources[role] != item["volume"] or resources[role + "_identity"] != item["retained_v1"]:
                raise ValueError("Attested source volume binding changed")
            path, _ = supervisor._observe_volume(item["volume"], labels, item["proposed_v2"],
                                                identity_protocol=storage_identity.PROTOCOL)
            if storage_identity.observe(Path(path)) != item["object"]:
                raise ValueError("Attested source storage object changed")
            self.volume_paths[item["volume"]] = path
        supervisor._observe_network(resources["network"], resources["network_id"], labels)
        supervisor._guard(installation, generation.id, registration, root, config_digest)

def _anchor(preview):
    return {
        **{key: preview[key] for key in (
            "installation_id", "generation_id", "retained_binding_sha256", "retained_resources_sha256",
            "inspector_sha256", "object_identity_sha256",
        )},
        "volumes": sorted(
            ({key: item[key] for key in ("role", "volume", "retained_v1", "proposed_v2", "object")}
             for item in preview["volumes"]), key=lambda item: item["role"],
        ),
    }


def _verified_source(adoptions, token, attestation_id, journal=None):
    config, client = adoptions.authorize(token)
    if journal is None:
        journal = adoptions.journal_factory(config)
    attestation = journal.get(client.id, attestation_id)
    receipt = journal.verify_storage_attestation(client.id, attestation_id)
    intent = attestation["intent"]
    if (receipt["intent_sha256"] != attestation["digest"]
            or intent["generation_contract"] != config.generation.model_dump()):
        raise ValueError("Attested generation changed")
    anchor = _anchor(intent["preview"])
    current = adoptions.inspector.inspect(token)["preview"]
    if _anchor(current) != anchor:
        raise ValueError("Attested storage anchors changed")
    return config, client, journal, intent, receipt, anchor, current


def _observe_stopped(config, anchor, remapped):
    host = _AttestedSourceHost(anchor) if remapped else GenerationHost()
    observed = host.observe(config)
    if (observed["contract_sha256"] != sha(contract_value(config))
            or set(observed["members"]) != {member.container_id for member in config.generation.members}
            or any(item["running"] is not False for item in observed["members"].values())):
        raise ValueError("Attested source is not fenced")
    return observed


def preflight(adoptions, token, attestation_id, fence_id=None):
    config, client, journal, intent, receipt, anchor, current = _verified_source(adoptions, token, attestation_id)

    blockers = []
    fence_digest = None
    remapped = not all(item["legacy_matches"] for item in current["volumes"])
    if fence_id is None:
        if remapped:
            blockers.append("legacy_storage_identity_mismatch")
        blockers.append("signed_source_fence_required")
    elif not client.generation_fence:
        raise ValueError("Source fence inspection unavailable")
    else:
        fence = journal.verify_fence_claim(client.id, fence_id)
        if (fence["intent"]["action"] == FENCE_ACTION
                and (fence["intent"]["attestation_id"] != attestation_id
                     or fence["intent"]["attestation_sha256"] != receipt["intent_sha256"]
                     or fence["intent"]["anchor_sha256"] != sha(anchor))):
            raise ValueError("Source fence belongs to a different attestation")
        contract = contract_value(config)
        current_contract_digest = sha(contract)
        if (fence["intent"]["generation_id"] != config.generation.id
                or fence["intent"]["generation_sha256"] not in {
                    current_contract_digest, sha(contract | {"adapter_sha256": _LEGACY_FENCE_ADAPTER})
                }
                or fence["intent"]["services"] != intent["services"]):
            raise ValueError("Source fence does not cover the attested generation")
        fence_digest = fence["digest"]
        observed = _observe_stopped(config, anchor, remapped)
        if fence["intent"]["action"] == FENCE_ACTION and sha(observed) != fence["intent"]["observation_sha256"]:
            raise ValueError("Stopped-source observation changed")

    fresh_config, fresh_client = adoptions.authorize(token)
    if (fresh_config.generation.model_dump() != intent["generation_contract"]
            or fresh_client.model_dump() != client.model_dump()
            or adoptions.inspector.inspect(token)["preview"] != current
            or journal.verify_storage_attestation(client.id, attestation_id) != receipt
            or (fence_id is not None and journal.verify_fence_claim(client.id, fence_id)["digest"] != fence_digest)):
        raise ValueError("Migration source changed during preflight")
    return {
        "status": "source_blocked" if blockers else "source_verified",
        "generation_id": config.generation.id,
        "attestation_id": attestation_id,
        "attestation_sha256": receipt["intent_sha256"],
        "anchor_sha256": sha(anchor),
        "fence_id": fence_id,
        "fence_sha256": fence_digest,
        "legacy_storage_remapped": remapped,
        "blockers": blockers,
        "activation_authorized": False,
    }


class MigrationFenceManager:
    def __init__(self, adoptions):
        self.adoptions = adoptions

    def _authorize(self, token):
        config, client = self.adoptions.authorize(token)
        if not client.generation_fence or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE:
            raise ValueError("Stopped-source migration fence unavailable")
        return config, client

    def _binding(self, token, attestation_id, journal=None):
        self._authorize(token)
        config, client, journal, parent, receipt, anchor, preview = _verified_source(self.adoptions, token, attestation_id, journal)
        if not client.generation_fence or all(item["legacy_matches"] for item in preview["volumes"]):
            raise ValueError("Stopped-source migration fence requires a remapped legacy source")
        observed = _observe_stopped(config, anchor, remapped=True)
        fresh = _verified_source(self.adoptions, token, attestation_id, journal)
        if fresh[1].model_dump() != client.model_dump() or fresh[4:] != (receipt, anchor, preview):
            raise ValueError("Migration source changed during stopped-runtime observation")
        binding = {
            "actor": client.id, "action": FENCE_ACTION, "installation_id": config.installation_id,
            "audience": config.audience, "services": parent["services"], "generation_id": config.generation.id,
            "generation_sha256": observed["contract_sha256"], "expected_version": config.generation.id,
            "attestation_id": attestation_id, "attestation_sha256": receipt["intent_sha256"],
            "anchor_sha256": sha(anchor), "observation_sha256": sha(observed),
            "management_config_sha256": preview["management_config_sha256"], "grant_sha256": preview["grant_sha256"],
            "approver_public_key": config.approver_public_key, "verifier_sha256": _SOURCE, "policy": FENCE_POLICY,
            "release_digest": "sha256:" + "0" * 64, "rollback_digest": "sha256:" + "0" * 64,
        }
        return client, journal, binding

    def prepare(self, token, attestation_id):
        client, journal, binding = self._binding(token, attestation_id)
        intent = binding | {"id": secrets.token_hex(16), "nonce": secrets.token_hex(32),
                            "expires_at": min(int(time.time()) + 300, client.expires_at)}
        return journal.create(client.id, intent)

    def _check(self, token, intent, journal=None):
        client, journal, binding = self._binding(token, intent["attestation_id"], journal)
        if (binding != {key: value for key, value in intent.items() if key not in {"id", "nonce", "expires_at"}}
                or not time.time() < intent["expires_at"] <= min(time.time() + 300, client.expires_at)):
            raise ValueError("Stopped-source migration fence authorization changed")
        return client, journal

    def get(self, token, operation_id):
        config, client = self._authorize(token)
        journal = self.adoptions.journal_factory(config)
        record = journal.get(client.id, operation_id)
        intent = record["intent"]
        if (intent["action"] != FENCE_ACTION or intent["generation_id"] != config.generation.id
                or intent["services"] != sorted(member.service_id for member in config.generation.members)):
            raise ValueError("Stopped-source migration fence unavailable")
        if record["status"] == "fenced":
            journal.verify_fence_claim(client.id, operation_id)
        return record

    def decide(self, token, operation_id, choice, signature_hex):
        record = self.get(token, operation_id)
        client, journal = self._check(token, record["intent"])
        if (choice not in {"approve", "refuse", "cancel"} or not isinstance(signature_hex, str)
                or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)):
            raise ValueError("Invalid migration fence decision")
        return journal.decide(client.id, operation_id, expected_decision(record["intent"], record["digest"], choice),
                              bytes.fromhex(signature_hex))

    def apply(self, token, operation_id):
        config, client = self._authorize(token)
        journal = self.adoptions.journal_factory(config)
        record = self.get(token, operation_id)
        if record["status"] == "fenced":
            return record
        if record["status"] != "approved":
            raise ValueError("Stopped-source migration fence is not approved")
        return journal.commit_migration_fence(client.id, operation_id, lambda intent: self._check(token, intent, journal))
