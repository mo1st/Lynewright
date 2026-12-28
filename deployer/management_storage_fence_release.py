"""Abandon an exact stopped-source fence with independent approval."""
import hashlib
from pathlib import Path
import re
import secrets
import time

from deployer.management_journal import expected_decision
from deployer.management_storage_migration import FENCE_FIELDS, MigrationFenceManager


RELEASE_ACTION = "storage_migration_fence_release"
RELEASE_POLICY = "lynewright.abandon-stopped-storage-source-fence.v1"
RELEASE_FIELDS = FENCE_FIELDS | {"fence_id", "fence_sha256"}
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_IDS = {"attestation_id", "fence_id"}
_DIGESTS = RELEASE_FIELDS - _IDS - {"generation_id", "policy"}
_PARENT_FIELDS = FENCE_FIELDS - {"management_config_sha256", "grant_sha256", "verifier_sha256", "policy"}


def validate_release(intent):
    if (intent["policy"] != RELEASE_POLICY or intent["verifier_sha256"] != _SOURCE
            or intent["generation_id"] != intent["expected_version"]
            or not isinstance(intent["generation_id"], str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["generation_id"])
            or intent["release_digest"] != "sha256:" + "0" * 64
            or intent["rollback_digest"] != "sha256:" + "0" * 64
            or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{32}", intent[k]) for k in _IDS)
            or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[k]) for k in _DIGESTS)):
        raise ValueError("Invalid stopped-source migration fence release")


class MigrationFenceReleaseManager:
    def __init__(self, adoptions):
        self.fences = MigrationFenceManager(adoptions)

    def _authorize(self, token):
        if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE:
            raise ValueError("Stopped-source migration fence release unavailable")
        return self.fences._authorize(token)

    def _binding(self, token, fence_id, journal=None):
        config, client = self._authorize(token)
        if journal is None:
            journal = self.fences.adoptions.journal_factory(config)
        parent = journal.verify_fence_claim(client.id, fence_id, migration_only=True)
        _, _, current = self.fences._binding(token, parent["intent"]["attestation_id"], journal)
        if (any(current[key] != parent["intent"][key] for key in _PARENT_FIELDS | {"services", "actor"})
                or journal.verify_fence_claim(client.id, fence_id, migration_only=True) != parent):
            raise ValueError("Stopped-source migration fence changed")
        return client, journal, current | {
            "action": RELEASE_ACTION,
            "policy": RELEASE_POLICY,
            "verifier_sha256": _SOURCE,
            "fence_id": fence_id,
            "fence_sha256": parent["digest"],
        }

    def prepare(self, token, fence_id):
        client, journal, binding = self._binding(token, fence_id)
        return journal.create(client.id, binding | {
            "id": secrets.token_hex(16), "nonce": secrets.token_hex(32),
            "expires_at": min(int(time.time()) + 300, client.expires_at),
        })

    def _check(self, token, intent, journal=None):
        client, journal, binding = self._binding(token, intent["fence_id"], journal)
        now = time.time()
        if (binding != {key: value for key, value in intent.items() if key not in {"id", "nonce", "expires_at"}}
                or not now < intent["expires_at"] <= min(now + 300, client.expires_at)):
            raise ValueError("Stopped-source migration fence release authorization changed")
        return client, journal

    def _record(self, token, operation_id):
        config, client = self._authorize(token)
        journal = self.fences.adoptions.journal_factory(config)
        record = journal.get(client.id, operation_id)
        intent = record["intent"]
        if (intent["action"] != RELEASE_ACTION or intent["generation_id"] != config.generation.id
                or intent["services"] != sorted(member.service_id for member in config.generation.members)):
            raise ValueError("Stopped-source migration fence release unavailable")
        if record["status"] == "released":
            record = journal.verify_migration_fence_release(client.id, operation_id)
        return client, journal, record

    def get(self, token, operation_id):
        return self._record(token, operation_id)[2]

    def decide(self, token, operation_id, choice, signature_hex):
        _, journal, record = self._record(token, operation_id)
        if (choice not in {"approve", "refuse", "cancel"} or not isinstance(signature_hex, str)
                or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)):
            raise ValueError("Invalid migration fence release decision")
        client, _ = self._check(token, record["intent"], journal)
        return journal.decide(client.id, operation_id, expected_decision(record["intent"], record["digest"], choice),
                              bytes.fromhex(signature_hex))

    def apply(self, token, operation_id):
        client, journal, record = self._record(token, operation_id)
        if record["status"] == "released":
            return record
        if record["status"] != "approved":
            raise ValueError("Stopped-source migration fence release is not approved")
        return journal.commit_migration_fence_release(
            client.id, operation_id, lambda intent: self._check(token, intent, journal))
