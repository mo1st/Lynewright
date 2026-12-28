"""Independently approve and retain a private v2 copy of a fenced legacy source."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from deployer import management_storage_activation_adapter as adapter
from deployer.management_config import owned_file
from deployer.management_journal import expected_decision
from deployer.management_readiness_refresh import ReadinessRefreshManager
from deployer.management_storage_fence_release import MigrationFenceReleaseManager, RELEASE_FIELDS
from deployer.management_storage_migration import _AttestedSourceHost, _verified_source, sha


ACTION = "storage_migration_stage"
FIELDS = RELEASE_FIELDS | {"snapshot_contract"}
POLICY = "lynewright.stage-private-v2-storage-copy.v1"
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def validate_stage(intent):
    contract = intent["snapshot_contract"]
    fields = {"generation_contract_sha256", "observation_sha256", "stores", "volume_identity",
              "database_file_identity_sha256", "adapter_sha256", "snapshot_adapter_sha256", "policy"}
    if (intent["policy"] != POLICY or intent["verifier_sha256"] != _SOURCE
            or intent["generation_id"] != intent["expected_version"]
            or intent["release_digest"] != "sha256:" + "0" * 64
            or intent["rollback_digest"] != "sha256:" + "0" * 64
            or any(not isinstance(intent[k], str) or not re.fullmatch(pattern, intent[k]) for k, pattern in (
                ("generation_id", r"[a-z][a-z0-9-]{0,47}"), ("fence_id", r"[a-f0-9]{32}"),
                ("attestation_id", r"[a-f0-9]{32}")))
            or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[k])
                   for k in RELEASE_FIELDS - {"policy", "generation_id", "fence_id", "attestation_id"})
            or not isinstance(contract, dict) or set(contract) != fields or contract["policy"] != adapter.POLICY
            or contract["adapter_sha256"] != adapter.ADAPTER_SHA256
            or contract["snapshot_adapter_sha256"] != adapter.snapshots._ADAPTER_SHA256
            or contract["generation_contract_sha256"] != intent["generation_sha256"]
            or contract["observation_sha256"] != intent["observation_sha256"]):
        raise ValueError("Invalid private storage staging request")


class MigrationStageManager:
    def __init__(self, adoptions):
        self.adoptions = adoptions
        self.releases = MigrationFenceReleaseManager(adoptions)

    def _authorize(self, token):
        config, client = self.releases.fences._authorize(token)
        if not client.generation_snapshot or not config.snapshot_stores:
            raise ValueError("Private storage staging requires snapshot access")
        return config, client

    def _binding(self, token, fence_id):
        config, client = self._authorize(token)
        journal = self.adoptions.journal_factory(config)
        _, _, release = self.releases._binding(token, fence_id, journal)
        config, client, _, _, _, anchor, _ = _verified_source(self.adoptions, token, release["attestation_id"], journal)
        contract = adapter.source_contract(config, _AttestedSourceHost(anchor))
        return client, journal, release | {"action": ACTION, "policy": POLICY, "verifier_sha256": _SOURCE,
                                           "snapshot_contract": contract}

    def prepare(self, token, fence_id):
        client, journal, binding = self._binding(token, fence_id)
        return journal.create(client.id, binding | {"id": secrets.token_hex(16), "nonce": secrets.token_hex(32),
                                                    "expires_at": min(int(time.time()) + 300, client.expires_at)})

    def _record(self, token, operation_id):
        config, client = self._authorize(token)
        journal = self.adoptions.journal_factory(config)
        record = journal.get(client.id, operation_id)
        if record["intent"]["action"] != ACTION or record["intent"]["generation_id"] != config.generation.id:
            raise ValueError("Private storage staging operation unavailable")
        return config, client, journal, record

    def _check(self, token, intent):
        client, journal, binding = self._binding(token, intent["fence_id"])
        if (binding != {key: value for key, value in intent.items() if key not in {"id", "nonce", "expires_at"}}
                or not time.time() < intent["expires_at"] <= min(time.time() + 300, client.expires_at)):
            raise ValueError("Private storage staging authorization changed")
        return client, journal

    def decide(self, token, operation_id, choice, signature_hex):
        _, _, _, record = self._record(token, operation_id)
        client, journal = self._check(token, record["intent"])
        if (choice not in {"approve", "refuse", "cancel"} or not isinstance(signature_hex, str)
                or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)):
            raise ValueError("Invalid private storage staging decision")
        return journal.decide(client.id, operation_id, expected_decision(record["intent"], record["digest"], choice),
                              bytes.fromhex(signature_hex))

    def _read_artifact(self, record):
        intent = record["intent"]
        return adapter.read_v2(self.adoptions.identity.path, record["id"], intent["fence_id"], intent["snapshot_contract"])

    def get(self, token, operation_id):
        _, client, journal, record = self._record(token, operation_id)
        if record["status"] == "captured":
            journal.verify_history(client.id, operation_id, ACTION, {"captured"})
            if self._read_artifact(record) != json.loads(record["evidence"]):
                raise ValueError("Retained private storage staging evidence changed")
        elif record["status"] == "failed":
            journal.verify_history(client.id, operation_id, ACTION, {"failed"})
        return record

    def apply(self, token, operation_id):
        self._record(token, operation_id)
        with ReadinessRefreshManager._operation_lock(self.adoptions.identity.path.parent, operation_id):
            return self._apply(token, operation_id)

    def _apply(self, token, operation_id):
        _, _, _, record = self._record(token, operation_id)
        if record["status"] == "captured":
            return self.get(token, operation_id)
        if record["status"] != "approved":
            raise ValueError("Private storage staging requires a fresh approved operation")
        intent = record["intent"]
        client, journal = self._check(token, intent)
        journal.claim_migration_stage(client.id, operation_id)

        def guard():
            config, current = self._authorize(token)
            if (current.id != client.id or sha(current.model_dump()) != intent["grant_sha256"]
                    or hashlib.sha256(owned_file(self.adoptions.identity.path, private=True, limit=65536)).hexdigest()
                        != intent["management_config_sha256"]
                    or config.generation.id != intent["generation_id"]):
                raise ValueError("Private storage staging grant changed")
            journal.verify_approval(current.id, operation_id, status="executing")

        try:
            guard()
            config, _, _, _, _, anchor, _ = _verified_source(self.adoptions, token, intent["attestation_id"], journal)
            if sha(anchor) != intent["anchor_sha256"]:
                raise ValueError("Private storage staging anchors changed")
            adapter.capture_v2(self.adoptions.identity.path, config, operation_id, intent["fence_id"],
                               intent["snapshot_contract"], _AttestedSourceHost(anchor), guard)
        except Exception:
            try:
                self._read_artifact(record)
            except adapter.StageReceiptMissing:
                journal.fail_migration_stage(client.id, operation_id)
            raise
        return self._reconcile(token, operation_id)

    def reconcile(self, token, operation_id):
        self._record(token, operation_id)
        with ReadinessRefreshManager._operation_lock(self.adoptions.identity.path.parent, operation_id):
            return self._reconcile(token, operation_id)

    def _reconcile(self, token, operation_id):
        _, client, journal, record = self._record(token, operation_id)
        if record["status"] in {"captured", "failed"}:
            return self.get(token, operation_id)
        journal.verify_history(client.id, operation_id, ACTION, {"executing"})
        try:
            evidence = self._read_artifact(record)
        except adapter.StageReceiptMissing:
            journal.fail_migration_stage(client.id, operation_id)
            return journal.get(client.id, operation_id)
        return journal.finish_migration_stage(client.id, operation_id, evidence)
