import concurrent.futures
import hashlib
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer.management_journal import ManagementJournal, canonical, expected_decision


class ManagementJournalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.path = Path(self.directory.name) / "journal.db"
        self.journal = self.open()

    def open(self):
        return ManagementJournal(self.path, allowed_services=frozenset({"api", "mcp"}), approver_key=self.public,
                                 installation_id="install-a", audience="https://management.example/mcp")

    def intent(self, operation_id="one"):
        return {"id": operation_id, "actor": "management-client", "action": "promote", "services": ["api"],
                "release_digest": "sha256:" + "a" * 64, "expected_version": "v1",
                "rollback_digest": "sha256:" + "b" * 64, "expires_at": int(time.time()) + 300,
                "installation_id": "install-a", "audience": "https://management.example/mcp",
                "nonce": hashlib.sha256(operation_id.encode()).hexdigest()}

    def approve(self, operation_id="one"):
        record = self.journal.get("management-client", operation_id)
        decision = expected_decision(record["intent"], record["digest"], "approve")
        return self.journal.decide("management-client", operation_id, decision, self.key.sign(canonical(decision)))

    def test_ownership_allowlist_and_exact_signature(self):
        with self.assertRaises(ValueError):
            self.journal.create("management-client", self.intent() | {"services": ["foreign"]})
        record = self.journal.create("management-client", self.intent())
        with self.assertRaises(ValueError):
            self.open().get("tenant-client", "one")
        decision = expected_decision(record["intent"], record["digest"], "approve")
        signature = self.key.sign(canonical(decision))
        with self.assertRaises(ValueError):
            self.journal.decide("management-client", "one", decision | {"intent_sha256": "0" * 64}, signature)
        with self.assertRaises(ValueError):
            self.journal.decide("management-client", "one", decision, Ed25519PrivateKey.generate().sign(canonical(decision)))
        self.assertEqual(self.approve()["status"], "approved")
        self.assertEqual(self.open().get("management-client", "one")["status"], "approved")

    def test_concurrent_and_uncertain_claims_do_not_replay(self):
        self.journal.create("management-client", self.intent())
        self.approve()
        def claim():
            try:
                return self.open().claim("management-client", "one")["status"]
            except ValueError:
                return "blocked"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(lambda _: claim(), range(2))), ["executing", "blocked"])
        self.assertEqual(self.open().mark_uncertain("management-client", "one")["status"], "uncertain")
        with self.assertRaises(ValueError):
            self.open().claim("management-client", "one")
        self.journal.create("management-client", self.intent("two"))
        self.approve("two")
        with self.assertRaisesRegex(ValueError, "already claimed"):
            self.journal.claim("management-client", "two")

    def test_reused_id_and_expired_approval_fail_closed(self):
        intent = self.intent()
        self.journal.create("management-client", intent)
        with self.assertRaises(ValueError):
            self.journal.create("management-client", intent | {"expected_version": "v2"})
        self.approve()
        with patch("deployer.management_journal.time.time", return_value=intent["expires_at"]):
            self.assertEqual(self.journal.claim("management-client", "one")["status"], "expired")

    def test_decision_rejects_intent_changed_after_request(self):
        record = self.journal.create("management-client", self.intent())
        decision = expected_decision(record["intent"], record["digest"], "approve")
        signature = self.key.sign(canonical(decision))
        changed = record["intent"] | {"expected_version": "v2"}
        with self.journal._db() as db:
            db.execute("UPDATE operations SET intent=? WHERE id=?", (canonical(changed), record["id"]))
        with self.assertRaisesRegex(ValueError, "Intent changed"):
            self.journal.decide("management-client", record["id"], decision, signature)

    def test_domain_nonce_and_expiry_are_signed_and_nonce_cannot_be_reused(self):
        intent = self.intent()
        record = self.journal.create("management-client", intent)
        self.assertEqual(self.journal.create("management-client", intent)["digest"], record["digest"])
        with self.assertRaises(ValueError):
            self.journal.create("management-client", self.intent("other") | {"nonce": intent["nonce"]})
        with self.assertRaises(ValueError):
            self.journal.get("management-client", "other")
        decision = expected_decision(intent, record["digest"], "approve")
        signature = self.key.sign(canonical(decision))
        for field, value in (("installation_id", "install-b"), ("audience", "https://other.example/mcp"),
                             ("nonce", "f" * 64), ("expires_at", intent["expires_at"] + 1),
                             ("protocol", "other")):
            with self.assertRaises(ValueError):
                self.journal.decide("management-client", "one", decision | {field: value}, signature)
        self.assertEqual(self.journal.decide("management-client", "one", decision, signature)["status"], "approved")
        other = ManagementJournal(self.path, allowed_services=frozenset({"api", "mcp"}), approver_key=self.public,
                                  installation_id="install-b", audience="https://management.example/mcp")
        with self.assertRaises(ValueError):
            other.get("management-client", "one")
        with self.assertRaises(ValueError):
            other.claim("management-client", "one")

    def test_two_operations_cannot_race_to_reuse_one_nonce(self):
        first = self.intent("one")
        second = self.intent("two") | {"nonce": first["nonce"]}
        def create(intent):
            try:
                return self.open().create("management-client", intent)["id"]
            except ValueError:
                return "blocked"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, (first, second)))
        self.assertEqual(results.count("blocked"), 1)
        self.assertEqual(len(set(results) - {"blocked"}), 1)

    def test_foreign_installation_cannot_mark_claim_uncertain(self):
        self.journal.create("management-client", self.intent())
        self.approve()
        self.journal.claim("management-client", "one")
        foreign = ManagementJournal(self.path, allowed_services=frozenset({"api", "mcp"}), approver_key=self.public,
                                    installation_id="install-b", audience="https://management.example/mcp")
        with self.assertRaises(ValueError):
            foreign.mark_uncertain("management-client", "one")
        self.assertEqual(self.journal.get("management-client", "one")["status"], "executing")


if __name__ == "__main__":
    unittest.main()
