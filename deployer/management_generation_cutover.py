"""Signed single-shot traffic cutover to a verified private target, and compatibility-gated rollback.

Cutover needs two human signatures: the management decision for this exact operation, then a
separate ingress-key signature over the durable admission whose boot and revision exist only
after the closed ingress has started. Rollback never restores data; it refuses when either store
changed after cutover and otherwise hands the writer back so the existing signed retire/resume,
ingress-restart and activation flows can return traffic to the untouched source.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from deployer import management_data_compatibility as compat
from deployer.management_config import owned_file
from deployer.management_journal import canonical, expected_decision, validate_intent

POLICY = {"protocol": "lynewright.generation-cutover.v1", "compatibility": compat.COMPATIBILITY_CLASS,
          "traffic": "durable-ingress-admission-v2", "admission_signature": "separate-ingress-key",
          "writer": "exclusive-epoch-handoff", "source": "remains-stopped-and-fenced",
          "renew_seconds": 5, "admission_max_seconds": 2592000, "data_migrated": False, "replay": False}
ROLLBACK_POLICY = {"protocol": "lynewright.generation-rollback.v1", "rule": "no-store-changed-since-cutover",
                   "effects": ["close-ingress-admission", "stop-ingress", "stop-target-api-mcp"],
                   "post_cutover_writes": "refuse", "data_restore": False,
                   "source_resume": "separate-signed-recovery", "traffic": "closed-until-separate-source-admission",
                   "replay": False}
_COMMON = {"target_generation", "source_generation", "target_members", "ingress_container_id", "writer_epoch",
           "config_sha256", "trust_sha256", "grant_sha256", "cutover_sha256", "policy", "policy_sha256",
           "approver_public_key"}
CUTOVER_FIELDS = _COMMON | {"parent_verification_id", "parent_verification_digest", "parent_launch_id",
                            "parent_launch_digest", "fence_id", "fence_digest", "compatibility", "compatibility_sha256"}
ROLLBACK_FIELDS = _COMMON | {"parent_cutover_id", "parent_cutover_digest", "cutover_evidence_sha256"}
_GRANTS = {"generation_cutover": ("generation_cutover", "generation_target_verify", "generation_launch",
                                  "generation_materialize", "generation_fence"),
           "generation_rollback": ("generation_rollback", "generation_cutover", "generation_launch", "generation_fence")}
_HEX = re.compile(r"[a-f0-9]{64}")
_OP = re.compile(r"[a-f0-9]{32}")
_GEN = re.compile(r"[a-z][a-z0-9-]{0,47}")
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def fields_for(action: str) -> frozenset:
    return frozenset(CUTOVER_FIELDS if action == "generation_cutover" else ROLLBACK_FIELDS)


def _schema_binding(evidence: dict) -> dict:
    return {k: evidence[k] for k in ("class", "source_snapshot", "target", "release_schema")}


def validate_operation(intent: dict) -> None:
    """Operation-specific shape; the journal validates the common fields."""
    action = intent.get("action")
    policy = POLICY if action == "generation_cutover" else ROLLBACK_POLICY
    digests = ["config_sha256", "trust_sha256", "grant_sha256", "cutover_sha256", "policy_sha256", "approver_public_key"]
    ids = ["target_generation", "source_generation"]
    if action == "generation_cutover":
        digests += ["parent_verification_digest", "parent_launch_digest", "fence_digest", "compatibility_sha256"]
        operations = ["parent_verification_id", "parent_launch_id", "fence_id"]
    else:
        digests += ["parent_cutover_digest", "cutover_evidence_sha256"]
        operations = ["parent_cutover_id"]
    members = intent.get("target_members")
    if (action not in _GRANTS or set(intent) - {"id", "actor", "action", "services", "release_digest", "rollback_digest",
                                                  "expected_version", "installation_id", "audience", "nonce",
                                                  "expires_at"} != fields_for(action)
            or any(not isinstance(intent.get(k), str) or not _HEX.fullmatch(intent[k]) for k in digests)
            or any(not isinstance(intent.get(k), str) or not _OP.fullmatch(intent[k]) for k in operations)
            or any(not isinstance(intent.get(k), str) or not _GEN.fullmatch(intent[k]) for k in ids)
            or intent["source_generation"] == intent["target_generation"]
            or not isinstance(intent.get("ingress_container_id"), str) or not _HEX.fullmatch(intent["ingress_container_id"])
            or type(intent.get("writer_epoch")) is not int or intent["writer_epoch"] < 0
            or not isinstance(members, dict) or set(members) != {"api", "mcp"} or len(set(members.values())) != 2
            or any(not isinstance(v, str) or not _HEX.fullmatch(v) for v in members.values())
            or intent.get("policy") != policy or intent["policy_sha256"] != _sha(canonical(policy))):
        raise ValueError("Invalid generation cutover binding")
    if action == "generation_cutover" and (not isinstance(intent.get("compatibility"), dict)
            or intent["compatibility_sha256"] != _sha(canonical(intent["compatibility"]))):
        raise ValueError("Invalid generation cutover binding")
    if action == "generation_rollback" and intent["writer_epoch"] < 2:
        raise ValueError("Invalid generation cutover binding")


def _tables(db):
    compat.ensure_writer_table(db)
    db.execute("CREATE TABLE IF NOT EXISTS generation_cutovers (operation_id TEXT PRIMARY KEY,"
               " target_generation TEXT NOT NULL UNIQUE, phase TEXT NOT NULL, resources BLOB NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS generation_rollbacks (operation_id TEXT PRIMARY KEY,"
               " cutover_id TEXT NOT NULL UNIQUE, phase TEXT NOT NULL, resources BLOB NOT NULL)")


def admission_intent(config, intent, live, ingress, target, now=None) -> dict:
    """The exact durable ingress admission the separate ingress key must sign."""
    now = int(time.time()) if now is None else now
    return {"protocol": "lynewright.private-ingress-durable-admission.v2", "purpose": "private-ingress-durable-admission",
            "installation": config.installation_id, "generation": intent["target_generation"],
            "audience": target["origin"], "actor": intent["actor"], "operation_id": intent["id"],
            "nonce": _sha(("cutover-admission:" + intent["nonce"]).encode()), "boot_id": live["boot_id"],
            "expected_revision": live["revision"], "ingress": {"container_id": ingress["container_id"],
                                                                 "startup": ingress["startup"]},
            "target": target, "host_binding_sha256": _sha(canonical({"cutover": intent["id"], "digest": _sha(canonical(intent))})),
            "issued_at": now, "expires_at": now + 300, "mode": "durable",
            "renew_seconds": POLICY["renew_seconds"], "admission_max_seconds": POLICY["admission_max_seconds"]}


class _Base:
    action = ""

    def __init__(self, identity, journal_factory, host):
        self.identity, self.journal_factory, self.host = identity, journal_factory, host

    def _grant(self, client):
        return {k: getattr(client, k, False) for k in ("id", "services", *_GRANTS[self.action])}

    def _authorize(self, config, client):
        services = sorted(m.service_id for m in config.generation.members) if config.generation else []
        if (any(getattr(client, name, False) is not True for name in _GRANTS[self.action])
                or not services or config.generation.profile != "managed-private-v1"
                or not set(services) <= set(client.services) or not config.approver_public_key
                or _sha(Path(__file__).read_bytes()) != _SOURCE):
            raise ValueError("Generation cutover unavailable or authorization changed")
        return services

    def _bindings(self, config, client):
        trust = {k: getattr(config, k) for k in ("approver_public_key", "release_public_key", "builder_public_key")}
        return {"config_sha256": _sha(owned_file(self.identity.path, private=True, limit=65536)),
                "trust_sha256": _sha(canonical(trust)), "grant_sha256": _sha(canonical(self._grant(client))),
                "cutover_sha256": _SOURCE, "approver_public_key": config.approver_public_key}

    def _create(self, config, client, parent_intent, fields, policy):
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": self.action,
                  "services": parent_intent["services"], "release_digest": parent_intent["release_digest"],
                  "rollback_digest": parent_intent["rollback_digest"], "expected_version": parent_intent["expected_version"],
                  "installation_id": config.installation_id, "audience": config.audience,
                  "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300,
                  **fields, **self._bindings(config, client), "policy": policy, "policy_sha256": _sha(canonical(policy))}
        validate_operation(intent)
        return self.journal_factory(config).create(client.id, intent)

    def _record(self, token, operation_id, status=None):
        config, client = self.identity.authenticate(token)
        journal = self.journal_factory(config)
        record = (journal.verify_approval(client.id, operation_id, status=status, allow_expired=status != "approved")
                  if status else journal.get(client.id, operation_id))
        intent = record["intent"]
        if intent.get("action") != self.action:
            raise ValueError("Generation cutover unavailable")
        self._authorize(config, client)
        validate_intent(intent, journal.allowed_services, config.installation_id, config.audience)
        if (intent["actor"] != client.id or record["digest"] != _sha(canonical(intent))
                or any(intent[k] != v for k, v in self._bindings(config, client).items())):
            raise ValueError("Generation cutover authorization changed")
        return config, client, journal, record

    def decide(self, token, operation_id, choice, signature_hex):
        config, client, journal, record = self._record(token, operation_id)
        if choice not in {"approve", "refuse", "cancel"}:
            raise ValueError("Invalid generation cutover decision")
        if choice == "approve":
            self._fresh(config, client, record["intent"])
        try:
            signature = bytes.fromhex(signature_hex)
        except (TypeError, ValueError):
            raise ValueError("Invalid generation cutover signature") from None
        return journal.decide(client.id, operation_id, expected_decision(record["intent"], record["digest"], choice), signature)

    def _row(self, db, table, operation_id):
        row = db.execute(f"SELECT phase,resources FROM {table} WHERE operation_id=?", (operation_id,)).fetchone()
        return None if row is None else {"phase": row[0], "resources": json.loads(row[1])}

    def _claim(self, journal, actor, operation_id, table, key, value, resources):
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            journal._verify_signed_record(row, self.action, "approved", allow_expired=False)
            try:
                db.execute(f"INSERT INTO {table}(operation_id,{key},phase,resources) VALUES(?,?,?,?)",
                           (operation_id, value, "claimed", canonical(resources)))
            except Exception:
                raise ValueError("Generation cutover already claimed") from None
            if db.execute("UPDATE operations SET status='executing' WHERE id=? AND actor=? AND status='approved'",
                          (operation_id, actor)).rowcount != 1:
                raise ValueError("Generation cutover claim changed")
            db.commit()

    def _phase(self, journal, table, operation_id, phase, resources, expected=None):
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            if db.execute(f"UPDATE {table} SET phase=?,resources=? WHERE operation_id=?"
                          " AND phase NOT IN ('verified','refused','uncertain') AND (? IS NULL OR phase=?)",
                          (phase, canonical(resources), operation_id, expected, expected)).rowcount != 1:
                raise ValueError("Generation cutover claim changed")
            db.commit()

    def _uncertain(self, journal, client, operation_id, table):
        journal.mark_uncertain(client.id, operation_id)
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            db.execute(f"UPDATE {table} SET phase='uncertain' WHERE operation_id=? AND phase NOT IN ('verified','refused')",
                       (operation_id,))
            db.commit()

    def _finish(self, journal, actor, operation_id, table, phase, status, evidence, writer=None, before_commit=None):
        raw = canonical(evidence)
        if len(raw) > 16384:
            raise ValueError("Generation cutover evidence too large")
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            journal._verify_signed_record(row, self.action, "executing")
            if before_commit is not None:
                before_commit()
            if writer is not None:
                writer(db)
            if db.execute(f"UPDATE {table} SET phase=? WHERE operation_id=? AND phase NOT IN ('verified','refused','uncertain')",
                          (phase, operation_id)).rowcount != 1:
                raise ValueError("Generation cutover claim changed")
            db.execute("UPDATE operations SET status=?,evidence=? WHERE id=? AND actor=? AND status='executing'",
                       (status, raw.decode(), operation_id, actor))
            db.commit()
        return journal.get(actor, operation_id)


class CutoverManager(_Base):
    action = "generation_cutover"

    def __init__(self, identity, journal_factory, host, launches=None):
        super().__init__(identity, journal_factory, host)
        self.launches = launches

    def _parents(self, config, client, verification_id):
        from deployer.management_generation_launch import REACHABLE_POLICY
        from deployer.management_target_verify import validate_evidence
        services = self._authorize(config, client)
        journal = self.journal_factory(config)
        verification = journal.verify_history(client.id, verification_id, "generation_target_verify", {"verified"})
        validate_evidence(json.loads(verification["evidence"]), verification["intent"])
        launch_id = verification["intent"]["parent_launch_id"]
        launch = journal.verify_generation_launch(client.id, launch_id)
        live = self.host.target(config, client, launch_id)
        if (launch["intent"]["launch_policy"] != REACHABLE_POLICY or launch["intent"]["services"] != services
                or launch["intent"]["source_generation"] != config.generation.id
                or verification["intent"]["parent_launch_digest"] != launch["digest"]
                or live.get("members") != verification["intent"]["target_members"]):
            raise ValueError("Reachable verified private target unavailable")
        return journal, verification, launch, live

    def _observed(self, config, client, launch, live):
        stores = self.host.observe_stores(config, client, launch["intent"], live)
        release = self.host.release_schema(config, client, launch["intent"])
        return compat.cutover_compatibility(stores["source"], stores["target"], release)

    def _fields(self, config, client, verification_id):
        journal, verification, launch, live = self._parents(config, client, verification_id)
        evidence = self._observed(config, client, launch, live)
        ingress = self.host.ingress(config)
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            writer = compat.current_writer(db, config.installation_id)
            db.commit()
        if writer is not None and writer["generation"] != config.generation.id:
            raise ValueError("Exclusive writer is not the fenced source")
        parent = launch["intent"]
        schema = _schema_binding(evidence)
        return verification, {"parent_verification_id": verification_id, "parent_verification_digest": verification["digest"],
                "parent_launch_id": parent["id"], "parent_launch_digest": launch["digest"],
                "target_generation": parent["target_generation"], "source_generation": parent["source_generation"],
                "target_members": live["members"], "fence_id": parent["fence_id"], "fence_digest": parent["fence_digest"],
                "ingress_container_id": ingress["container_id"], "writer_epoch": 0 if writer is None else writer["epoch"],
                "compatibility": schema, "compatibility_sha256": _sha(canonical(schema))}

    def _fresh(self, config, client, intent):
        _, fields = self._fields(config, client, intent["parent_verification_id"])
        if any(intent[k] != v for k, v in fields.items()):
            raise ValueError("Generation cutover binding changed")

    def prepare(self, token, verification_id):
        config, client = self.identity.authenticate(token)
        verification, fields = self._fields(config, client, verification_id)
        record = self._create(config, client, verification["intent"], fields, POLICY)
        return record | {"cutover_authorized": False, "admission_signature_required": True}

    def get(self, token, operation_id):
        config, _, journal, record = self._record(token, operation_id)
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            claim = self._row(db, "generation_cutovers", operation_id)
            writer = compat.current_writer(db, config.installation_id)
            db.commit()
        return record | {"claim": claim, "writer": writer, "replay_forbidden": record["status"] != "pending"}

    def apply(self, token, operation_id):
        """Start the exact closed source ingress and return the admission to sign; no traffic opens."""
        config, client, journal, record = self._record(token, operation_id, "approved")
        intent = record["intent"]
        self._fresh(config, client, intent)
        self._claim(journal, client.id, operation_id, "generation_cutovers", "target_generation",
                    intent["target_generation"], {"ingress_container_id": intent["ingress_container_id"]})
        try:
            ingress = self.host.ingress(config)
            if ingress["container_id"] != intent["ingress_container_id"]:
                raise ValueError("Ingress identity changed")
            if not ingress["running"]:
                self._phase(journal, "generation_cutovers", operation_id, "starting_ingress", {"ingress_container_id": ingress["container_id"]})
                self.host.start_ingress(config, ingress["container_id"])
            live = self.host.ingress_live(config)
            if (live["status"] != "closed" or live["inflight"] != 0 or live["drain_verified"] is not True
                    or (live["last_activation"] and live["last_activation"]["phase"] in {"active", "draining", "uncertain"})):
                raise ValueError("Ingress is not closed and drained")
            launch = journal.verify_generation_launch(client.id, intent["parent_launch_id"])
            target = self.host.endpoint(config, launch["intent"], self.host.target(config, client, intent["parent_launch_id"]))
            admission = admission_intent(config, intent, live, self.host.ingress(config), target)
            self._phase(journal, "generation_cutovers", operation_id, "admission_pending",
                        {"ingress_container_id": ingress["container_id"], "admission": admission,
                         "admission_sha256": _sha(canonical(admission))})
        except BaseException:
            self._uncertain(journal, client, operation_id, "generation_cutovers")
            raise
        return {"id": operation_id, "status": "admission_pending", "admission": admission,
                "admission_sha256": _sha(canonical(admission)), "traffic_open": False}

    def admit(self, token, operation_id, admission_signature):
        """Verify the separately signed admission, recheck everything, open traffic, move the writer."""
        config, client, journal, record = self._record(token, operation_id, "executing")
        intent = record["intent"]
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            claim = self._row(db, "generation_cutovers", operation_id)
            db.commit()
        if claim is None or claim["phase"] != "admission_pending":
            raise ValueError("Cutover admission unavailable")
        admission = claim["resources"]["admission"]
        self.host.verify_admission(config, admission, admission_signature)
        self._phase(journal, "generation_cutovers", operation_id, "admitting", claim["resources"], "admission_pending")
        attempted = False
        try:
            self._fresh_after_claim(config, client, intent)
            journal_, verification, launch, live_target = self._parents(config, client, intent["parent_verification_id"])
            # The rollback baseline is the target before any traffic can reach it.
            before = self._observed(config, client, launch, live_target)
            if _schema_binding(before) != intent["compatibility"]:
                raise compat.CompatibilityRefused("schema_mismatch", before)
            attempted = True
            opened = self.host.admit(config, admission, admission_signature)
            after = self._observed(config, client, launch, self.host.target(config, client, intent["parent_launch_id"]))
            if _schema_binding(after) != intent["compatibility"]:
                raise ValueError("Target schema changed during cutover")
            evidence = {"operation_id": operation_id, "target_generation": intent["target_generation"],
                        "source_generation": intent["source_generation"], "members": intent["target_members"],
                        "admission_sha256": claim["resources"]["admission_sha256"], "ingress": opened,
                        "compatibility": before, "compatibility_sha256": compat.evidence_sha256(before),
                        "target_written_during_cutover": after["target_content_sha256"] != before["target_content_sha256"],
                        "writer": {"generation": intent["target_generation"], "epoch": max(intent["writer_epoch"], 1) + 1},
                        "source_stopped_and_fenced": True, "data_migrated": False, "rollback_authorized": False}

            def move_writer(db):
                if intent["writer_epoch"] == 0:
                    compat.seed_writer(db, config.installation_id, intent["source_generation"], intent["fence_id"])
                compat.transfer_writer(db, config.installation_id, source=intent["source_generation"],
                                       target=intent["target_generation"], operation_id=operation_id,
                                       expected_epoch=max(intent["writer_epoch"], 1))

            return self._finish(journal, client.id, operation_id, "generation_cutovers", "verified", "verified",
                                evidence, writer=move_writer,
                                before_commit=lambda: self._fresh_after_claim(config, client, intent))
        except BaseException:
            if attempted:
                self._close_unrecorded(config, operation_id)
            self._uncertain(journal, client, operation_id, "generation_cutovers")
            raise

    def _close_unrecorded(self, config, operation_id):
        """Traffic must never stay open to a target the writer ledger does not name. Best effort; reconcile repeats it."""
        try:
            live = self.host.ingress_live(config)
            active = live.get("last_activation") or {}
            if active.get("id") == operation_id and active.get("phase") in {"active", "draining"}:
                self.host.close_admission(config, live, _sha(("cutover-close:" + operation_id).encode())[:32])
        except Exception:
            pass

    def _fresh_after_claim(self, config, client, intent):
        self._authorize(config, client)
        if any(intent[k] != v for k, v in self._bindings(config, client).items()):
            raise ValueError("Generation cutover authorization changed")
        ingress = self.host.ingress(config)
        if ingress["container_id"] != intent["ingress_container_id"] or not ingress["running"]:
            raise ValueError("Ingress identity changed")
        if self.host.target(config, client, intent["parent_launch_id"]).get("members") != intent["target_members"]:
            raise ValueError("Target identity changed")
        if self.host.source_running(config):
            raise ValueError("Source is no longer stopped and fenced")

    def reconcile(self, token, operation_id):
        _, client, journal, record = self._record(token, operation_id)
        if record["status"] == "executing":
            with journal._db() as db:
                db.execute("BEGIN IMMEDIATE")
                _tables(db)
                claim = self._row(db, "generation_cutovers", operation_id)
                db.commit()
            if claim is None or claim["phase"] != "admission_pending":
                self._uncertain(journal, client, operation_id, "generation_cutovers")
        state = self.get(token, operation_id)
        if state["status"] == "uncertain":
            # Observe only, never reopen: close any admission this operation left open without a ledger move.
            self._close_unrecorded(self.identity.authenticate(token)[0], operation_id)
            state = self.get(token, operation_id)
        return state


class RollbackManager(_Base):
    action = "generation_rollback"

    def _parent(self, config, client, cutover_id, db=None):
        self._authorize(config, client)
        journal = self.journal_factory(config)
        cutover = journal.verify_history(client.id, cutover_id, "generation_cutover", {"verified"})
        evidence = json.loads(cutover["evidence"])
        if db is not None:  # inside the caller's outcome transaction
            writer = compat.current_writer(db, config.installation_id)
        else:
            with journal._db() as own:
                own.execute("BEGIN IMMEDIATE")
                _tables(own)
                writer = compat.current_writer(own, config.installation_id)
                own.commit()
        intent = cutover["intent"]
        if (writer is None or writer["generation"] != intent["target_generation"] or writer["operation_id"] != cutover_id
                or writer["epoch"] != evidence["writer"]["epoch"] or intent["source_generation"] != config.generation.id):
            raise ValueError("Cutover is not the current exclusive writer")
        return journal, cutover, evidence, writer

    def _fresh(self, config, client, intent, db=None):
        _, cutover, evidence, writer = self._parent(config, client, intent["parent_cutover_id"], db)
        if (cutover["digest"] != intent["parent_cutover_digest"] or writer["epoch"] != intent["writer_epoch"]
                or compat.evidence_sha256(evidence) != intent["cutover_evidence_sha256"]):
            raise ValueError("Generation rollback binding changed")
        return cutover, evidence

    def prepare(self, token, cutover_id):
        config, client = self.identity.authenticate(token)
        _, cutover, evidence, writer = self._parent(config, client, cutover_id)
        parent = cutover["intent"]
        self._gate(config, client, parent, evidence, target_stopped=None)
        fields = {"parent_cutover_id": cutover_id, "parent_cutover_digest": cutover["digest"],
                  "cutover_evidence_sha256": compat.evidence_sha256(evidence),
                  **{k: parent[k] for k in ("target_generation", "source_generation", "target_members", "ingress_container_id")},
                  "writer_epoch": writer["epoch"]}
        return self._create(config, client, parent, fields, ROLLBACK_POLICY) | {"traffic_restored_by_rollback": False}

    def _gate(self, config, client, parent, evidence, *, target_stopped):
        """Compatibility gate. A running target is checked for divergence only (no stop proof)."""
        launch = self.journal_factory(config).verify_generation_launch(client.id, parent["parent_launch_id"])
        stores = self.host.observe_stores(config, client, launch["intent"], {"members": parent["target_members"]})
        return compat.rollback_compatibility(evidence["compatibility"], stores["source"], stores["target"],
                                             target_stopped=True if target_stopped is None else target_stopped,
                                             cutover_sha256=evidence["compatibility_sha256"])

    def get(self, token, operation_id):
        config, _, journal, record = self._record(token, operation_id)
        with journal._db() as db:
            db.execute("BEGIN IMMEDIATE")
            _tables(db)
            claim = self._row(db, "generation_rollbacks", operation_id)
            writer = compat.current_writer(db, config.installation_id)
            db.commit()
        return record | {"claim": claim, "writer": writer, "replay_forbidden": record["status"] != "pending"}

    def apply(self, token, operation_id):
        config, client, journal, record = self._record(token, operation_id, "approved")
        intent = record["intent"]
        cutover, evidence = self._fresh(config, client, intent)
        try:
            self._gate(config, client, cutover["intent"], evidence, target_stopped=None)
        except compat.CompatibilityRefused as refused:
            return {"id": operation_id, "status": "refused_before_effect", "reason": refused.reason,
                    "evidence": refused.evidence, "traffic_changed": False}
        self._claim(journal, client.id, operation_id, "generation_rollbacks", "cutover_id", intent["parent_cutover_id"], {})
        steps = {}
        try:
            live = self.host.ingress_live(config)
            self._phase(journal, "generation_rollbacks", operation_id, "closing_admission", steps)
            steps["close"] = self.host.close_admission(config, live, operation_id)
            try:
                self._gate(config, client, cutover["intent"], evidence, target_stopped=None)
            except compat.CompatibilityRefused as refused:
                # Writes raced the close. Keep the target running and the writer unchanged.
                result = {"operation_id": operation_id, "outcome": "refused_incompatible_data",
                          "reason": refused.reason, "compatibility": refused.evidence, "steps": steps,
                          "target_running": True, "traffic": "closed", "writer_unchanged": True,
                          "data_restored": False, "readmission": "requires-new-signed-durable-admission"}
                return self._finish(journal, client.id, operation_id, "generation_rollbacks", "refused", "refused", result)
            self._phase(journal, "generation_rollbacks", operation_id, "stopping", steps)
            steps["ingress_stopped"] = self.host.stop_ingress(config, intent["ingress_container_id"])
            steps["target_stopped"] = self.host.stop_target(config, intent["target_members"])
            try:
                final = self._gate(config, client, cutover["intent"], evidence, target_stopped=steps["target_stopped"] is True)
            except compat.CompatibilityRefused as refused:
                result = {"operation_id": operation_id, "outcome": "refused_incompatible_data_after_stop",
                          "reason": refused.reason, "compatibility": refused.evidence, "steps": steps,
                          "target_running": False, "traffic": "closed", "writer_unchanged": True,
                          "data_restored": False, "recovery": "operator-review-required"}
                return self._finish(journal, client.id, operation_id, "generation_rollbacks", "refused", "refused", result)
            result = {"operation_id": operation_id, "outcome": "writer_returned_to_source", "compatibility": final,
                      "steps": steps, "target_running": False, "traffic": "closed", "data_restored": False,
                      "writer": {"generation": intent["source_generation"], "epoch": intent["writer_epoch"] + 1},
                      "next": ["generation_target_retire", "generation_source_resume", "generation_ingress_restart",
                               "ingress_activation"]}

            def return_writer(db):
                self._fresh(config, client, intent, db)
                compat.transfer_writer(db, config.installation_id, source=intent["target_generation"],
                                       target=intent["source_generation"], operation_id=operation_id,
                                       expected_epoch=intent["writer_epoch"])

            return self._finish(journal, client.id, operation_id, "generation_rollbacks", "verified", "verified",
                                result, writer=return_writer)
        except BaseException:
            self._uncertain(journal, client, operation_id, "generation_rollbacks")
            raise

    def reconcile(self, token, operation_id):
        _, client, journal, record = self._record(token, operation_id)
        if record["status"] == "executing":
            self._uncertain(journal, client, operation_id, "generation_rollbacks")
        return self.get(token, operation_id)


class CutoverHost:
    """Real host effects for the managers. Each step re-derives exact recorded identities.

    Not yet exercised on a native host; the managers above are covered with a host double.
    """

    def __init__(self, launches, generation_host):
        self.launches, self.generation_host = launches, generation_host

    def target(self, config, client, launch_id):
        return self.launches.verify(config, client, launch_id)

    def _target_volumes(self, config, client, launch_intent):
        from deployer import managed_generation_supervisor as supervisor
        from deployer import management_generation_launch as launch
        journal = self.launches.journal_factory(config)
        materialization = journal.verify_history(client.id, launch_intent["materialization_id"],
                                                 "generation_materialize", {"materialized"})
        path = (self.launches.identity.path.parent / "target-state-materializations"
                / launch_intent["materialization_id"] / "manifest.json")
        raw = owned_file(path, private=True, limit=2097152)
        if _sha(raw) != launch_intent["manifest_sha256"]:
            raise ValueError("Target store manifest changed")
        manifest = json.loads(raw)
        protocol = launch_intent.get("storage_identity_protocol", "device-inode.v1")
        labels = supervisor._labels(config.installation_id, launch_intent["target_generation"],
                                    materialization["intent"]["nonce"][:32])
        return materialization, {item["role"]: launch._resolve_target_volume(self.launches.materializer.host, item, labels, protocol)
                                 for item in manifest["volumes"]}

    def observe_stores(self, config, client, launch_intent, live):
        sqlite = [store for store in config.snapshot_stores if store.kind == "sqlite"]
        if len(sqlite) != 1:
            raise ValueError("Exactly one registered SQLite store is supported")
        paths = self.generation_host.observe(config, include_paths=True)["_volume_paths"]
        source = Path(paths[sqlite[0].volume]) / sqlite[0].name
        _, volumes = self._target_volumes(config, client, launch_intent)
        target = Path(volumes["data"]["path"]) / "lynewright.sqlite3"
        return {"source": compat.observe_store(source), "target": compat.observe_store(target)}

    def release_schema(self, config, client, launch_intent):
        materialization, _ = self._target_volumes(config, client, launch_intent)
        identity = self.launches.materializer._bound(config, client, materialization["intent"],
                                                     closed_ingress_may_run=True)["target_identity"]
        if _sha(canonical(identity)) != launch_intent["release_identity_sha256"]:
            raise ValueError("Target release identity changed")
        return {k: identity[k] for k in ("schema_effect", "schema_min", "schema_max")}

    def _ingress_row(self, config):
        from contextlib import closing
        from deployer import managed_generation_supervisor as supervisor
        _, root = supervisor._identity(config.installation_id, config.generation.id)
        with closing(supervisor._journal(root, create=False)) as db:
            row = db.execute("SELECT binding,container_id FROM ingress_containers WHERE installation=? AND generation=?",
                             (config.installation_id, config.generation.id)).fetchone()
        if row is None:
            raise ValueError("Ingress reservation unavailable")
        return json.loads(row[0]), row[1]

    def ingress(self, config):
        from deployer import managed_ingress_launcher as launcher
        binding, container_id = self._ingress_row(config)
        state = launcher.observe(config.installation_id, config.generation.id)
        if state["container_id"] != container_id:
            raise ValueError("Ingress identity changed")
        return {"container_id": container_id, "running": state["status"] == "running", "startup": binding["startup"]}

    def start_ingress(self, config, container_id):
        from deployer import managed_generation_supervisor as supervisor
        supervisor._run(["start", container_id], timeout=40)
        for _ in range(30):  # the controller socket appears shortly after the process starts
            try:
                if self.ingress(config)["running"] and self.ingress_live(config)["status"] == "closed":
                    return
            except ValueError:
                pass
            time.sleep(1)
        raise ValueError("Closed ingress start unverified")

    def ingress_live(self, config):
        from deployer import managed_ingress_launcher as launcher
        return launcher.live(config.installation_id, config.generation.id)

    def endpoint(self, config, launch_intent, live):
        from deployer import managed_generation_supervisor as supervisor
        from deployer import management_generation_launch as launch
        network = launch.launch_network(config.installation_id, launch_intent)
        ips = {}
        for role, cid in live["members"].items():
            item = supervisor._json(["container", "inspect", "--format=json", cid])[0]
            attached = item["NetworkSettings"]["Networks"][network["name"]]
            if attached["NetworkID"] != network["id"] or not launch._private_address(attached["IPAddress"]):
                raise ValueError("Target network identity changed")
            ips[role] = attached["IPAddress"]
        _, root = supervisor._identity(config.installation_id, launch_intent["source_generation"])
        origin = supervisor._configuration(root, config.installation_id)[2]["LYNEWRIGHT_PUBLIC_URL"]
        ready = live["readiness"]["mcp"]
        target = {"installation": config.installation_id, "generation": launch_intent["target_generation"],
                  "api_id": live["members"]["api"], "mcp_id": live["members"]["mcp"],
                  "api_ip": ips["api"], "mcp_ip": ips["mcp"], "origin": origin,
                  "database_identity_sha256": ready["database_identity_sha256"], "stores_sha256": ready["stores_sha256"]}
        target["binding_sha256"] = _sha(canonical({**target, "launch_id": launch_intent["id"], "network": network,
                                                   "image_id": launch_intent["image_id"]}))
        protocol = launch_intent.get("storage_identity_protocol", "device-inode.v1")
        if protocol != "device-inode.v1":
            target["storage_identity_protocol"] = protocol
        return target

    def verify_admission(self, config, admission, signature):
        from deployer import managed_ingress_activation_contract as contract
        from deployer import managed_ingress_image as image
        binding, _ = self._ingress_row(config)
        contract.verify(admission, signature, image.read_registration(config.installation_id)["activation_key"],
                        config.installation_id, binding["startup"])

    def _ingress_exec(self, container_id, request):
        from deployer import managed_generation_supervisor as supervisor
        result = supervisor._bounded_probe(['exec', '--interactive', container_id, 'python', '-I',
                                            '/opt/lynewright/managed_ingress_control_client.py'],
                                           canonical(request), timeout=40)
        if result.returncode or len(result.stdout) > 8192:
            raise ValueError('Ingress controller unavailable')
        try:
            response = json.loads(result.stdout)
        except ValueError:
            raise ValueError('Ingress controller unavailable') from None
        if not isinstance(response, dict) or 'error' in response:
            raise ValueError('Ingress controller unavailable')
        return response

    def admit(self, config, admission, signature):
        """Preflight and activate back to back: the ingress honours a preflight receipt for only five seconds.

        One host observation brackets both container calls (a full observation can take several seconds),
        and the exact registered ingress must be unchanged afterwards.
        """
        from deployer import managed_ingress_launcher as launcher
        from deployer.management_target_verify import source_credential
        credential = source_credential(config, {"source_generation": config.generation.id})
        installation, generation = config.installation_id, config.generation.id
        before = launcher.observe(installation, generation)
        if before['status'] != 'running' or before['container_id'] != self._ingress_row(config)[1]:
            raise ValueError('Ingress unavailable')
        preflight = self._ingress_exec(before['container_id'], {
            "action": "activation_preflight", "boot_id": admission["boot_id"], "intent": admission,
            "signature": signature, "key": credential["key"], "token": credential["token"]})
        if (preflight.get("status") != "preflight" or preflight.get("boot_id") != admission["boot_id"]
                or preflight.get("target_sha256") != admission["target"]["binding_sha256"]):
            raise ValueError("Durable admission preflight unavailable")
        result = self._ingress_exec(before['container_id'], {
            "action": "activate", "boot_id": admission["boot_id"], "intent": admission,
            "signature": signature, "receipt": preflight["receipt"]})
        if launcher.observe(installation, generation) != before:
            raise ValueError("Ingress identity changed during admission")
        active = result.get("last_activation") or {}
        if (result.get("status") != "open" or active.get("id") != admission["operation_id"]
                or active.get("mode") != "durable" or active.get("phase") != "active"
                or (result.get("active_target") or {}).get("binding_sha256") != admission["target"]["binding_sha256"]):
            raise ValueError("Durable admission outcome unverified")
        return {"status": "open", "boot_id": result["boot_id"], "revision": result["revision"],
                "target_sha256": admission["target"]["binding_sha256"], "mode": "durable"}

    def source_running(self, config):
        roles = {m.container_id: m.role for m in config.generation.members}
        members = self.generation_host.observe(config)["members"]
        return any(item.get("running") for cid, item in members.items() if roles.get(cid) in {"api", "mcp", "writer"})

    def close_admission(self, config, live, operation_id):
        from deployer import managed_ingress_launcher as launcher
        return launcher.close(config.installation_id, config.generation.id, live["boot_id"], operation_id, live["revision"])

    def _stop(self, container_id):
        from deployer import managed_generation_supervisor as supervisor
        supervisor._run(["stop", "--time=30", container_id], timeout=40)
        state = supervisor._json(["container", "inspect", "--format=json", container_id])[0]["State"]
        if state.get("Running") is not False or state.get("Pid") != 0:
            raise ValueError("Container stop unverified")
        return True

    def stop_ingress(self, config, container_id):
        if self._ingress_row(config)[1] != container_id:
            raise ValueError("Ingress identity changed")
        return self._stop(container_id)

    def stop_target(self, config, members):
        return all(self._stop(members[role]) for role in ("api", "mcp"))
