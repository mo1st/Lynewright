"""Independent, fail-closed journal; authentication and host actions live elsewhere."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from urllib.parse import urlsplit
from contextlib import contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from deployer.management_full_profile import FULL_POLICY


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def validate_intent(intent: dict, allowed_services: frozenset[str], installation_id: str, audience: str) -> None:
    fields = {"id", "actor", "action", "services", "release_digest", "expected_version", "rollback_digest", "expires_at", "installation_id", "audience", "nonce"}
    candidate_fields = {"candidate_id", "image_id", "snapshot_sha256", "launch_sha256", "launcher_sha256", "trust_sha256", "bundle_id"}
    generation_fields = {"generation_id", "generation_sha256"}
    snapshot_fields = generation_fields | {"fence_id", "fence_digest", "snapshot_contract_sha256", "snapshot_contract"}
    full_state_fields = {"snapshot_id", "snapshot_digest", "fence_id", "fence_digest", "snapshot_contract_sha256",
                         "snapshot_manifest_sha256", "payload_sha256", "payload_bytes", "layout_sha256", "baseline_image_id",
                         "bundle_id", "image_id", "run_id", "launcher_sha256", "payload_builder_sha256", "probe_sha256",
                         "policy_sha256", "trust_sha256", "full_state_policy"}
    materialization_fields = {"target_generation", "source_generation", "target_plan_sha256", "release_identity_sha256",
        "image_id", "snapshot_id", "snapshot_digest", "snapshot_manifest_sha256", "snapshot_contract_sha256",
        "snapshot_total_bytes", "snapshot_file_count", "schema_user_version",
        "source_generation_sha256", "fence_id", "fence_digest", "source_store_identity_sha256",
        "materialization_policy", "policy_sha256", "layout", "layout_sha256", "config_sha256", "trust_sha256",
        "materializer_sha256", "approver_public_key"}
    launch_fields = {"materialization_id", "materialization_digest", "manifest_sha256", "target_plan_sha256",
        "release_identity_sha256", "target_generation", "source_generation", "image_id", "fence_id", "fence_digest",
        "source_generation_sha256", "launch_policy", "policy_sha256", "launcher_sha256", "config_sha256", "trust_sha256",
        "approver_public_key"}
    recovery_fields = {"parent_launch_id", "parent_launch_digest", "parent_resources_sha256",
        "target_generation", "target_members", "source_generation", "source_generation_sha256",
        "source_members", "fence_id", "fence_digest", "policy", "policy_sha256",
        "recovery_sha256", "config_sha256", "trust_sha256", "approver_public_key"}
    resume_fields = recovery_fields | {"target_retire_id", "target_retire_digest"}
    ingress_restart_fields = {"generation_id", "generation_sha256", "container_id", "launcher_sha256",
        "image_registration_sha256", "ingress_binding_sha256", "runtime_sha256", "source_resume_id",
        "source_resume_digest", "refresh_id", "refresh_digest", "service_config_sha256", "trust_sha256",
        "readiness_evidence_sha256", "management_actor", "grant_sha256", "management_config_sha256", "ingress_restart_sha256",
        "approver_public_key", "policy", "policy_sha256"}
    ingress_restart_storage_fields = ingress_restart_fields | {"storage_identity_protocol"}
    operation_fields = set(intent)
    target_verify_fields = frozenset()
    if intent.get("action") == "generation_target_verify":
        from deployer.management_target_verify import EXTRA_FIELDS as target_verify_fields
    elif intent.get("action") in {"generation_cutover", "generation_rollback"}:
        from deployer.management_generation_cutover import fields_for
        target_verify_fields = fields_for(intent["action"])
    if intent.get("action") == "generation_materialize" and "target_bundle_id" in intent:
        if (intent.get("storage_identity_protocol") != "lynewright.ext4-storage-object.v2"
                or not isinstance(intent["target_bundle_id"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", intent["target_bundle_id"])):
            raise ValueError("Invalid cross-protocol target release binding")
        operation_fields.remove("target_bundle_id")
    if ("storage_identity_protocol" in intent and intent.get("action") in {
            "generation_materialize", "generation_launch", "generation_target_retire", "generation_source_resume"}):
        if intent["storage_identity_protocol"] != "lynewright.ext4-storage-object.v2":
            raise ValueError("Invalid generation storage protocol")
        operation_fields.remove("storage_identity_protocol")
    storage_fields = frozenset()
    if intent.get('action') == 'storage_identity_adopt':
        from deployer.management_storage_adoption import EXTRA_FIELDS as storage_fields
    elif intent.get("action") == "storage_migration_fence":
        from deployer.management_storage_migration import FENCE_FIELDS as storage_fields
    elif intent.get("action") == "storage_migration_fence_release":
        from deployer.management_storage_fence_release import RELEASE_FIELDS as storage_fields
    elif intent.get("action") == "storage_migration_stage":
        from deployer.management_storage_stage import FIELDS as storage_fields
    if operation_fields not in (fields, fields | {"service_config_sha256"}, fields | {"service_config_sha256", "parent_id", "parent_digest"}, fields | {"service_config_sha256"} | candidate_fields, fields | generation_fields, fields | snapshot_fields, fields | {"service_config_sha256"} | full_state_fields, fields | materialization_fields, fields | launch_fields, fields | recovery_fields, fields | resume_fields, fields | ingress_restart_fields, fields | ingress_restart_storage_fields, fields | storage_fields, fields | target_verify_fields):
        raise ValueError("Invalid operation fields")
    if "service_config_sha256" in intent and (not isinstance(intent["service_config_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["service_config_sha256"])):
        raise ValueError("Invalid service configuration digest")
    if intent["installation_id"] != installation_id or intent["audience"] != audience:
        raise ValueError("Operation installation or audience does not match")
    if not isinstance(intent["nonce"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["nonce"]):
        raise ValueError("Invalid operation nonce")
    if not all(isinstance(intent[k], str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", intent[k]) for k in ("id", "actor", "expected_version")):
        raise ValueError("Invalid operation identity or version")
    if intent["action"] not in {"restart", "promote", "rollback", "resolve_no_effect", "candidate_run", "full_state_candidate", "generation_fence", "generation_snapshot", "generation_materialize", "generation_launch", "generation_target_verify", "generation_cutover", "generation_rollback", "generation_target_retire", "generation_source_resume", "generation_ingress_restart", "storage_identity_adopt", "storage_migration_fence", "storage_migration_fence_release", "storage_migration_stage"}:
        raise ValueError("Invalid action")
    if intent["action"] in {"generation_cutover", "generation_rollback"}:
        from deployer.management_generation_cutover import validate_operation
        if set(intent) != fields | target_verify_fields:
            raise ValueError("Invalid generation cutover fields")
        validate_operation(intent)
    elif intent['action'] == 'generation_target_verify':
        from deployer.management_target_verify import validate_verification
        if set(intent) != fields | target_verify_fields:
            raise ValueError('Invalid target verification fields')
        validate_verification(intent)
    elif intent['action'] == 'storage_identity_adopt':
        from deployer.management_storage_adoption import validate_adoption
        if set(intent) != fields | storage_fields:
            raise ValueError('Invalid storage attestation fields')
        validate_adoption(intent)
    elif intent["action"] == "storage_migration_fence":
        from deployer.management_storage_migration import validate_fence
        if set(intent) != fields | storage_fields:
            raise ValueError("Invalid migration fence fields")
        validate_fence(intent)
    elif intent["action"] == "storage_migration_fence_release":
        from deployer.management_storage_fence_release import validate_release
        if set(intent) != fields | storage_fields:
            raise ValueError("Invalid migration fence release fields")
        validate_release(intent)
    elif intent["action"] == "storage_migration_stage":
        from deployer.management_storage_stage import validate_stage
        if set(intent) != fields | storage_fields:
            raise ValueError("Invalid private storage staging fields")
        validate_stage(intent)
    elif intent["action"] == "generation_ingress_restart":
        digests = ("generation_sha256", "launcher_sha256", "image_registration_sha256", "ingress_binding_sha256",
            "runtime_sha256", "source_resume_digest", "refresh_digest", "service_config_sha256", "trust_sha256",
            "readiness_evidence_sha256", "grant_sha256", "management_config_sha256", "ingress_restart_sha256", "policy_sha256")
        if (set(intent) not in (fields | ingress_restart_fields, fields | ingress_restart_storage_fields)
                or intent["services"] != sorted(set(intent["services"]))
                or len(intent["services"]) != 1
                or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[k]) for k in digests)
                or not isinstance(intent["generation_id"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["generation_id"])
                or not isinstance(intent["container_id"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["container_id"])
                or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{32}", intent[k])
                    for k in ("source_resume_id", "refresh_id"))
                or intent["actor"] != intent["management_actor"]
                or not isinstance(intent["approver_public_key"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["approver_public_key"])
                or not isinstance(intent["policy"], dict)
                or hashlib.sha256(canonical(intent["policy"])).hexdigest() != intent["policy_sha256"]):
            raise ValueError("Invalid closed-ingress restart binding")
        if set(intent) == fields | ingress_restart_storage_fields and intent['storage_identity_protocol'] != 'lynewright.ext4-storage-object.v2':
            raise ValueError('Invalid ingress restart storage protocol')
        from deployer.management_ingress_restart import POLICY
        if intent["policy"] != POLICY:
            raise ValueError("Unsupported closed-ingress restart policy")
    elif intent["action"] == "generation_fence":
        if (set(intent) != fields | generation_fields
                or not isinstance(intent["generation_id"], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", intent["generation_id"])
                or not isinstance(intent["generation_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["generation_sha256"])):
            raise ValueError("Invalid generation binding")
    elif intent["action"] == "generation_snapshot":
        if (set(intent) != fields | snapshot_fields
                or not isinstance(intent["generation_id"], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", intent["generation_id"])
                or not isinstance(intent["fence_id"], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", intent["fence_id"])
                or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[k]) for k in ("generation_sha256", "fence_digest", "snapshot_contract_sha256"))
                or not isinstance(intent["snapshot_contract"], dict)
                or hashlib.sha256(canonical(intent["snapshot_contract"])).hexdigest() != intent["snapshot_contract_sha256"]):
            raise ValueError("Invalid snapshot binding")
    elif intent["action"] == "generation_materialize":
        digests = ("target_plan_sha256", "release_identity_sha256", "snapshot_digest", "snapshot_manifest_sha256",
                   "snapshot_contract_sha256", "source_generation_sha256", "fence_digest",
                   "source_store_identity_sha256", "policy_sha256", "layout_sha256", "config_sha256",
                   "trust_sha256", "materializer_sha256")
        if (operation_fields != fields | materialization_fields
                or any(not isinstance(intent[key], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[key]) for key in digests)
                or not isinstance(intent["target_generation"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["target_generation"])
                or not isinstance(intent["source_generation"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["source_generation"])
                or intent["source_generation"] == intent["target_generation"]
                or not isinstance(intent["image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent["image_id"])
                or not isinstance(intent["snapshot_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["snapshot_id"])
                    or type(intent["snapshot_total_bytes"]) is not int or not 1 <= intent["snapshot_total_bytes"] <= 67108864
                    or type(intent["snapshot_file_count"]) is not int or not 0 <= intent["snapshot_file_count"] < 2048
                    or type(intent["schema_user_version"]) is not int or not 0 <= intent["schema_user_version"] <= 2147483647
                or not isinstance(intent["fence_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["fence_id"])
                or not isinstance(intent["approver_public_key"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["approver_public_key"])
                or not isinstance(intent["approver_public_key"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["approver_public_key"])
                or not isinstance(intent["materialization_policy"], dict)
                or hashlib.sha256(canonical(intent["materialization_policy"])).hexdigest() != intent["policy_sha256"]
                or not isinstance(intent["layout"], list)
                or hashlib.sha256(canonical({"layout": intent["layout"]})).hexdigest() != intent["layout_sha256"]):
            raise ValueError("Invalid target-state materialization binding")
        from deployer.management_generation_materialize import POLICY, LAYOUT
        if intent["materialization_policy"] != POLICY or intent["layout"] != LAYOUT:
            raise ValueError("Unsupported target-state materialization policy")
    elif intent["action"] == "generation_launch":
        if (operation_fields != fields | launch_fields
                or any(not isinstance(intent[key], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[key]) for key in
                       ("materialization_digest", "manifest_sha256", "target_plan_sha256", "release_identity_sha256",
                        "fence_digest", "source_generation_sha256", "policy_sha256", "launcher_sha256", "config_sha256", "trust_sha256"))
                or not isinstance(intent["materialization_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["materialization_id"])
                or not isinstance(intent["target_generation"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["target_generation"])
                or not isinstance(intent["source_generation"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["source_generation"])
                or intent["source_generation"] == intent["target_generation"]
                or not isinstance(intent["image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent["image_id"])
                or not isinstance(intent["fence_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["fence_id"])
                or not isinstance(intent["launch_policy"], dict)
                or hashlib.sha256(canonical(intent["launch_policy"])).hexdigest() != intent["policy_sha256"]):
            raise ValueError("Invalid target launch binding")
        from deployer.management_generation_launch import POLICIES
        if intent["launch_policy"] not in POLICIES:
            raise ValueError("Unsupported target launch policy")
    elif intent["action"] in {"generation_target_retire", "generation_source_resume"}:
        extra = resume_fields if intent["action"] == "generation_source_resume" else recovery_fields
        if (operation_fields != fields | extra
                or any(not isinstance(intent[key], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[key])
                       for key in ("parent_launch_digest", "parent_resources_sha256", "source_generation_sha256",
                                   "fence_digest", "policy_sha256", "recovery_sha256", "config_sha256", "trust_sha256"))
                or not isinstance(intent["parent_launch_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["parent_launch_id"])
                or not isinstance(intent["target_generation"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["target_generation"])
                or not isinstance(intent["source_generation"], str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", intent["source_generation"])
                or not isinstance(intent["fence_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["fence_id"])
                or not isinstance(intent["source_members"], dict) or set(intent["source_members"]) != {"ingress", "api", "mcp"}
                or not isinstance(intent["target_members"], dict) or not set(intent["target_members"]) <= {"api", "mcp"}
                or not intent["target_members"]
                or any(not isinstance(cid, str) or not re.fullmatch(r"[a-f0-9]{64}", cid) for cid in intent["target_members"].values())
                or not isinstance(intent["policy"], dict)
                or hashlib.sha256(canonical(intent["policy"])).hexdigest() != intent["policy_sha256"]
                or not isinstance(intent["approver_public_key"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["approver_public_key"])
                or (intent["action"] == "generation_source_resume" and
                    (not isinstance(intent["target_retire_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["target_retire_id"])
                     or not isinstance(intent["target_retire_digest"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["target_retire_digest"])))
                or (intent["action"] == "generation_target_retire" and set(intent["target_members"]) - {"api", "mcp"})):
            raise ValueError("Invalid generation recovery binding")
        member_fields = {"service_id", "container_id", "image_id", "runtime_sha256"}
        members = intent["source_members"].values()
        if (any(not isinstance(member, dict) or set(member) != member_fields
                or member.get("service_id") not in intent["services"]
                or any(not isinstance(member.get(key), str) or not re.fullmatch(pattern, member[key])
                       for key, pattern in (("container_id", r"[a-f0-9]{64}"),
                                            ("image_id", r"sha256:[a-f0-9]{64}"),
                                            ("runtime_sha256", r"[a-f0-9]{64}"))) for member in members)
                or len({member["container_id"] for member in members}) != 3
                or {member["service_id"] for member in members} != set(intent["services"])
                or len(set(intent["target_members"].values())) != len(intent["target_members"])
                or set(intent["target_members"].values()) & {member["container_id"] for member in members}):
            raise ValueError("Invalid recovery member identity")
        from deployer.management_generation_recovery import POLICIES
        if intent["policy"] != POLICIES[intent["action"]]:
            raise ValueError("Unsupported generation recovery policy")
    elif "generation_id" in intent:
        raise ValueError("Unexpected generation binding")
    if intent["action"] == "resolve_no_effect":
        if (set(intent) != fields | {"service_config_sha256", "parent_id", "parent_digest"}
                or not isinstance(intent["parent_id"], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", intent["parent_id"])
                or not isinstance(intent["parent_digest"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["parent_digest"])):
            raise ValueError("Invalid resolution parent")
    elif "parent_id" in intent:
        raise ValueError("Unexpected resolution parent")
    if intent["action"] == "candidate_run":
        if (set(intent) != fields | {"service_config_sha256"} | candidate_fields
                or not isinstance(intent["candidate_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["candidate_id"])
                or not isinstance(intent["image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent["image_id"])
                or any(not isinstance(intent[k], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[k]) for k in ("snapshot_sha256", "launch_sha256", "launcher_sha256", "trust_sha256", "bundle_id"))):
            raise ValueError("Invalid candidate binding")
    elif "candidate_id" in intent:
        raise ValueError("Unexpected candidate binding")
    if intent["action"] == "full_state_candidate":
        if (set(intent) != fields | {"service_config_sha256"} | full_state_fields
                or not isinstance(intent["snapshot_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["snapshot_id"])
                or not isinstance(intent["fence_id"], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", intent["fence_id"])
                or any(not isinstance(intent[key], str) or not re.fullmatch(r"[a-f0-9]{64}", intent[key]) for key in
                       ("snapshot_digest", "fence_digest", "snapshot_contract_sha256", "snapshot_manifest_sha256",
                        "payload_sha256", "layout_sha256", "launcher_sha256", "payload_builder_sha256", "probe_sha256", "policy_sha256", "trust_sha256"))
                or not isinstance(intent["run_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", intent["run_id"])
                or not isinstance(intent["baseline_image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent["baseline_image_id"])
                or not isinstance(intent["bundle_id"], str) or not re.fullmatch(r"[a-f0-9]{64}", intent["bundle_id"])
                or not isinstance(intent["image_id"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent["image_id"])
                or type(intent["payload_bytes"]) is not int or not 1 <= intent["payload_bytes"] <= 32 * 1024 * 1024
                or not isinstance(intent["full_state_policy"], dict)
                or hashlib.sha256(canonical(intent["full_state_policy"])).hexdigest() != intent["policy_sha256"]
                or intent["release_digest"] != intent["full_state_policy"].get("artifact_digest")
                or intent["expected_version"] != intent["full_state_policy"].get("target_version")
                or intent["image_id"] != intent["full_state_policy"].get("image_id")
                or intent["bundle_id"] != intent["full_state_policy"].get("bundle_id")
                or intent["full_state_policy"].get("cutover_authorized") is not False
                or type(intent["full_state_policy"].get("max_payload_data_bytes")) is not int
                or intent["payload_bytes"] > intent["full_state_policy"].get("max_payload_json_bytes", 0)):
            raise ValueError("Invalid full-state candidate binding")
        if intent["full_state_policy"] != {**FULL_POLICY, "artifact_digest": intent["release_digest"],
                "target_version": intent["expected_version"], "image_id": intent["image_id"], "bundle_id": intent["bundle_id"]}:
            raise ValueError("Unsupported full-state validation policy")
    elif "snapshot_id" in intent and intent["action"] != "generation_materialize":
        raise ValueError("Unexpected full-state candidate binding")
    services = intent["services"]
    if not isinstance(services, list) or not services or any(not isinstance(s, str) or s not in allowed_services for s in services) or services != sorted(set(services)):
        raise ValueError("Services must be unique, sorted and locally allowlisted")
    if any(not isinstance(intent[k], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", intent[k]) for k in ("release_digest", "rollback_digest")):
        raise ValueError("Invalid release digest")
    if type(intent["expires_at"]) is not int:
        raise ValueError("Invalid expiry")


def expected_decision(intent: dict, digest: str, choice: str) -> dict:
    return {"protocol": "lynewright.management.decision.v1", "installation_id": intent["installation_id"],
            "audience": intent["audience"], "nonce": intent["nonce"], "expires_at": intent["expires_at"],
            "operation_id": intent["id"], "intent_sha256": digest, "decision": choice}


class ManagementJournal:
    """Persist exact signed decisions and fence execution without the main database."""

    def __init__(self, path: Path, *, allowed_services: frozenset[str], approver_key: bytes,
                 installation_id: str, audience: str):
        parsed = urlsplit(audience)
        if (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", installation_id)
                or parsed.scheme != "https" or not parsed.hostname or parsed.path != "/mcp"
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("Invalid management installation or audience")
        self.path = path
        self.allowed_services = allowed_services
        self.installation_id, self.audience = installation_id, audience
        self.approver = Ed25519PublicKey.from_public_bytes(approver_key)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, intent BLOB NOT NULL,
                    digest TEXT NOT NULL, status TEXT NOT NULL, decision BLOB,
                    signature BLOB, evidence TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS service_claims (
                    service TEXT PRIMARY KEY, operation_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS operation_nonces (
                    nonce TEXT PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS restart_effects (
                    operation_id TEXT PRIMARY KEY, started INTEGER NOT NULL CHECK(started IN (0,1))
                );
                CREATE TABLE IF NOT EXISTS generation_snapshots (
                    operation_id TEXT PRIMARY KEY, fence_id TEXT NOT NULL, status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS full_state_claims (
                    fence_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS full_state_runs (
                    run_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS generation_materializations (
                    operation_id TEXT PRIMARY KEY, fence_id TEXT NOT NULL UNIQUE, target_generation TEXT NOT NULL UNIQUE,
                    phase TEXT NOT NULL, reserved_bytes INTEGER NOT NULL, reserved_files INTEGER NOT NULL,
                    manifest_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS generation_launches (
                    operation_id TEXT PRIMARY KEY, materialization_id TEXT NOT NULL UNIQUE,
                    target_generation TEXT NOT NULL UNIQUE, phase TEXT NOT NULL, resources BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS target_verification_claims (
                    launch_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS generation_recoveries (
                    target_generation TEXT PRIMARY KEY, fence_id TEXT NOT NULL UNIQUE,
                    launch_id TEXT NOT NULL UNIQUE, retire_id TEXT NOT NULL UNIQUE,
                    resume_id TEXT UNIQUE, phase TEXT NOT NULL, resources BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS storage_anchor_attestations (
                    installation TEXT NOT NULL, generation TEXT NOT NULL,
                    operation_id TEXT NOT NULL UNIQUE, payload BLOB NOT NULL,
                    PRIMARY KEY (installation,generation)
                );
            """)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    def create(self, actor: str, intent: dict) -> dict:
        validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
        if actor != intent["actor"] or intent["expires_at"] <= time.time():
            raise ValueError("Actor or expiry does not match")
        raw = canonical(intent)
        digest = hashlib.sha256(raw).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO operations(id,actor,intent,digest,status) VALUES(?,?,?,?,?)", (intent["id"], actor, raw, digest, "pending"))
                db.execute("INSERT INTO operation_nonces(nonce,operation_id) VALUES(?,?)", (intent["nonce"], intent["id"]))
            except sqlite3.IntegrityError:
                row = db.execute("SELECT actor,digest FROM operations WHERE id=?", (intent["id"],)).fetchone()
                if not row or row["actor"] != actor or row["digest"] != digest:
                    raise ValueError("Operation identity already used") from None
                nonce = db.execute("SELECT operation_id FROM operation_nonces WHERE nonce=?", (intent["nonce"],)).fetchone()
                if not nonce or nonce["operation_id"] != intent["id"]:
                    raise ValueError("Operation nonce already used") from None
            db.commit()
        return self.get(actor, intent["id"])

    def get(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT id,actor,intent,digest,status,decision,evidence FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
        if row is None:
            raise ValueError("Operation unavailable")
        result = dict(row)
        result["intent"] = json.loads(result["intent"])
        if (result["intent"].get("installation_id") != self.installation_id
                or result["intent"].get("audience") != self.audience):
            raise ValueError("Operation unavailable")
        result["decision"] = json.loads(result["decision"]) if result["decision"] else None
        return result

    @staticmethod
    def _storage_attestation(intent, digest):
        return {'operation_id': intent['id'], 'intent_sha256': digest, 'generation_id': intent['generation_id'],
                'preview_sha256': intent['preview_sha256'], 'generation_sha256': intent['generation_sha256'],
                'activation_authorized': False, 'live_records_modified': False}

    def has_storage_attestation(self, generation_id):
        with self._db() as db:
            return db.execute('SELECT 1 FROM storage_anchor_attestations WHERE installation=? AND generation=?',
                              (self.installation_id, generation_id)).fetchone() is not None

    def append_storage_attestation(self, actor, operation_id, before_commit):
        """One SQLite commit is the entire effect; original generation/credential journals are never written."""
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM operations WHERE id=? AND actor=?', (operation_id, actor)).fetchone()
            if row is not None and row['status'] == 'adopted_not_active':
                db.rollback()
                self.verify_storage_attestation(actor, operation_id)
                return self.get(actor, operation_id)
            intent = self._verify_signed_record(row, 'storage_identity_adopt', 'approved', allow_expired=False)
            if intent['actor'] != actor:
                raise ValueError('Storage attestation actor changed')
            if db.execute('SELECT 1 FROM service_claims WHERE service IN (' + ','.join('?' for _ in intent['services']) + ')', intent['services']).fetchone():
                raise ValueError('Storage attestation conflicts with an active service claim')
            payload = canonical(self._storage_attestation(intent, row['digest']))
            try:
                db.execute('INSERT INTO storage_anchor_attestations VALUES(?,?,?,?)',
                           (self.installation_id, intent['generation_id'], operation_id, payload))
            except sqlite3.IntegrityError:
                raise ValueError('Storage generation already attested') from None
            before_commit()
            self._verify_signed_record(row, 'storage_identity_adopt', 'approved', allow_expired=False)
            if db.execute("UPDATE operations SET status='adopted_not_active',evidence=? WHERE id=? AND actor=? AND status='approved'",
                          (payload.decode(), operation_id, actor)).rowcount != 1:
                raise ValueError('Storage attestation changed')
            db.commit()
        return self.get(actor, operation_id)

    def verify_storage_attestation(self, actor, operation_id):
        with self._db() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT * FROM operations WHERE id=? AND actor=?', (operation_id, actor)).fetchone()
            intent = self._verify_signed_record(row, 'storage_identity_adopt', 'adopted_not_active')
            anchor = db.execute('SELECT operation_id,payload FROM storage_anchor_attestations WHERE installation=? AND generation=?',
                                (self.installation_id, intent['generation_id'])).fetchone()
            expected = self._storage_attestation(intent, row['digest'])
            if (intent['actor'] != actor or anchor is None or anchor['operation_id'] != operation_id
                    or json.loads(anchor['payload']) != expected or json.loads(row['evidence']) != expected):
                raise ValueError('Retained storage attestation changed')
        return expected

    def _verify_signed_record(self, row, action: str, status: str, *, allow_expired=True) -> dict:
        if row is None or row["status"] != status:
            raise ValueError("Signed parent operation unavailable")
        intent = json.loads(row["intent"])
        validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        decision = expected_decision(intent, digest, "approve")
        if (intent["action"] != action or digest != row["digest"]
                or (not allow_expired and intent["expires_at"] <= time.time())
                or json.loads(row["decision"]) != decision):
            raise ValueError("Signed parent operation changed")
        if (action in {'storage_identity_adopt', 'storage_migration_fence', 'storage_migration_fence_release', 'storage_migration_stage'} and intent['approver_public_key'] !=
                self.approver.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()):
            raise ValueError('Storage attestation key changed')
        try:
            self.approver.verify(row["signature"], canonical(decision))
        except (InvalidSignature, TypeError):
            raise ValueError("Invalid parent approval") from None
        return intent

    def decide(self, actor: str, operation_id: str, decision: dict, signature: bytes) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "pending":
                raise ValueError("Operation is not pending")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            if hashlib.sha256(canonical(intent)).hexdigest() != row["digest"]:
                raise ValueError("Intent changed")
            choice = decision.get("decision")
            if choice not in {"approve", "refuse", "cancel"} or decision != expected_decision(intent, row["digest"], choice):
                raise ValueError("Decision does not bind the operation")
            raw = canonical(decision)
            try:
                self.approver.verify(signature, raw)
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            status = "expired" if intent["expires_at"] <= time.time() else {"approve": "approved", "refuse": "refused", "cancel": "cancelled"}[decision["decision"]]
            db.execute("UPDATE operations SET status=?,decision=?,signature=? WHERE id=?", (status, raw, signature, operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def verify_approval(self, actor: str, operation_id: str, *, status: str, allow_expired: bool = False) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
        if row is None or row["status"] != status:
            raise ValueError("Operation authorization unavailable")
        intent = json.loads(row["intent"])
        validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        decision = expected_decision(intent, digest, "approve")
        if digest != row["digest"] or (not allow_expired and intent["expires_at"] <= time.time()) or json.loads(row["decision"]) != decision:
            raise ValueError("Operation authorization changed")
        try:
            self.approver.verify(row["signature"], canonical(decision))
        except (InvalidSignature, TypeError):
            raise ValueError("Invalid human signature") from None
        return self.get(actor, operation_id)

    def claim(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "approved":
                raise ValueError("Operation is not approved")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            if intent['action'] == 'storage_identity_adopt':
                raise ValueError('Storage attestation requires its atomic append path')
            if intent['action'] == 'generation_target_verify':
                raise ValueError('Target verification requires its dedicated claim path')
            if intent['action'] in {'storage_migration_fence', 'storage_migration_fence_release', 'storage_migration_stage'}:
                raise ValueError('Migration fence operation requires its dedicated atomic path')
            if hashlib.sha256(canonical(intent)).hexdigest() != row["digest"]:
                raise ValueError("Intent changed")
            decision = json.loads(row["decision"])
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            if decision != expected_decision(intent, row["digest"], "approve"):
                raise ValueError("Approval changed")
            if intent["expires_at"] <= time.time():
                db.execute("UPDATE operations SET status='expired' WHERE id=?", (operation_id,))
                db.commit()
                return self.get(actor, operation_id)
            if intent["action"] == "full_state_candidate":
                fence = db.execute("SELECT actor,intent,digest,status FROM operations WHERE id=?", (intent["fence_id"],)).fetchone()
                claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
                if (fence is None or fence["actor"] != actor or fence["status"] != "fenced"
                        or fence["digest"] != intent["fence_digest"]
                        or sorted(item["service"] for item in claims) != intent["services"]):
                    raise ValueError("Generation fence unavailable")
                fence_intent = json.loads(fence["intent"])
                validate_intent(fence_intent, self.allowed_services, self.installation_id, self.audience)
                if fence_intent.get("action") != "generation_fence" or hashlib.sha256(canonical(fence_intent)).hexdigest() != fence["digest"]:
                    raise ValueError("Generation fence unavailable")
                snapshot = db.execute("SELECT actor,intent,digest,status FROM operations WHERE id=?", (intent["snapshot_id"],)).fetchone()
                if snapshot is None or snapshot["actor"] != actor or snapshot["status"] != "captured" or snapshot["digest"] != intent["snapshot_digest"]:
                    raise ValueError("Full-state snapshot unavailable")
                snapshot_intent = json.loads(snapshot["intent"])
                validate_intent(snapshot_intent, self.allowed_services, self.installation_id, self.audience)
                if (snapshot_intent.get("action") != "generation_snapshot" or snapshot_intent.get("fence_id") != intent["fence_id"]
                        or snapshot_intent.get("fence_digest") != intent["fence_digest"]
                        or snapshot_intent.get("snapshot_contract_sha256") != intent["snapshot_contract_sha256"]
                        or snapshot_intent.get("services") != intent["services"]):
                    raise ValueError("Full-state snapshot unavailable")
                try:
                    db.execute("INSERT INTO full_state_claims VALUES(?,?)", (intent["fence_id"], operation_id))
                except sqlite3.IntegrityError:
                    raise ValueError("Full-state validation already claimed for this fence") from None
                try:
                    db.execute("INSERT INTO full_state_runs VALUES(?,?)", (intent["run_id"], operation_id))
                except sqlite3.IntegrityError:
                    db.execute("DELETE FROM full_state_claims WHERE fence_id=? AND operation_id=?", (intent["fence_id"], operation_id))
                    db.execute("UPDATE operations SET status='duplicate',evidence='full-state run already reserved' WHERE id=? AND status='approved'", (operation_id,))
                    db.commit()
                    return self.get(actor, operation_id)
            else:
                try:
                    db.executemany("INSERT INTO service_claims VALUES(?,?)", ((s, operation_id) for s in intent["services"]))
                except sqlite3.IntegrityError:
                    raise ValueError("Service already claimed") from None
            if intent["action"] == "restart" and "service_config_sha256" in intent:
                db.execute("INSERT INTO restart_effects VALUES(?,0)", (operation_id,))
            db.execute("UPDATE operations SET status='executing' WHERE id=?", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def begin_restart_effect(self, actor: str, operation_id: str) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "executing":
                raise ValueError("Operation is not executing")
            validate_intent(json.loads(row["intent"]), self.allowed_services, self.installation_id, self.audience)
            updated = db.execute("UPDATE restart_effects SET started=1 WHERE operation_id=? AND started=0", (operation_id,))
            if updated.rowcount != 1:
                raise ValueError("Restart effect unavailable")
            db.commit()

    def no_effect_proven(self, actor: str, operation_id: str) -> bool:
        record = self.get(actor, operation_id)
        with self._db() as db:
            effect = db.execute("SELECT started FROM restart_effects WHERE operation_id=?", (operation_id,)).fetchone()
        return record["status"] == "uncertain" and effect is not None and effect["started"] == 0

    def resolve_no_effect(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "approved":
                raise ValueError("Resolution is not approved")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            if intent["action"] != "resolve_no_effect" or digest != row["digest"] or intent["expires_at"] <= time.time():
                raise ValueError("Resolution invalid or expired")
            decision = json.loads(row["decision"])
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            if decision != expected_decision(intent, digest, "approve"):
                raise ValueError("Approval changed")
            parent = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["parent_id"], actor)).fetchone()
            effect = db.execute("SELECT started FROM restart_effects WHERE operation_id=?", (intent["parent_id"],)).fetchone()
            if parent is None or parent["status"] != "uncertain" or effect is None or effect["started"] != 0:
                raise ValueError("No-effect proof unavailable")
            parent_intent = json.loads(parent["intent"])
            validate_intent(parent_intent, self.allowed_services, self.installation_id, self.audience)
            if (parent_intent["action"] != "restart" or parent["digest"] != intent["parent_digest"]
                    or hashlib.sha256(canonical(parent_intent)).hexdigest() != parent["digest"]
                    or parent_intent["services"] != intent["services"]
                    or parent_intent.get("service_config_sha256") != intent["service_config_sha256"]):
                raise ValueError("Resolution parent changed")
            claims = db.execute("DELETE FROM service_claims WHERE operation_id=? AND service=?", (parent["id"], intent["services"][0]))
            if len(intent["services"]) != 1 or claims.rowcount != 1:
                raise ValueError("Claim unavailable")
            db.execute("UPDATE operations SET status='resolved_no_effect',evidence='restart effect did not begin' WHERE id=?", (parent["id"],))
            db.execute("UPDATE operations SET status='verified',evidence='claim released without restart' WHERE id=?", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def mark_uncertain(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None:
                raise ValueError("Operation unavailable")
            intent = json.loads(row["intent"])
            if intent.get("installation_id") != self.installation_id or intent.get("audience") != self.audience:
                raise ValueError("Operation unavailable")
            detail = {"candidate_run": "candidate run unverified", "full_state_candidate": "full-state validation unverified", "generation_fence": "generation fence unverified", "generation_snapshot": "generation snapshot unverified", "generation_launch": "target launch or health unverified"}.get(intent.get("action"), "restart or health unverified")
            if intent.get("action") == "generation_launch":
                changed = db.execute("UPDATE operations SET status='uncertain' WHERE id=? AND actor=? AND status='executing'", (operation_id, actor))
            else:
                changed = db.execute("UPDATE operations SET status='uncertain',evidence=? WHERE id=? AND actor=? AND status='executing'", (detail, operation_id, actor))
            if changed.rowcount and intent.get("action") == "generation_materialize":
                db.execute("UPDATE generation_materializations SET phase='uncertain' WHERE operation_id=? AND phase='executing'", (operation_id,))
            if changed.rowcount and intent.get("action") == "generation_launch":
                self._interrupt_launch(db, operation_id)
            db.commit()
        return self.get(actor, operation_id)

    @staticmethod
    def _interrupt_launch(db, operation_id):
        launch = db.execute("SELECT phase,resources FROM generation_launches WHERE operation_id=?", (operation_id,)).fetchone()
        if launch is not None and launch["phase"] not in {"uncertain", "retired"}:
            resources = json.loads(launch["resources"])
            resources["uncertain_from_phase"] = launch["phase"]
            db.execute("UPDATE generation_launches SET phase='uncertain',resources=? WHERE operation_id=?",
                       (canonical(resources), operation_id))

    def finish_verified(self, actor: str, operation_id: str, *, health_checked: bool = False) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "executing":
                raise ValueError("Operation is not executing")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            evidence = 'systemd active and running; health endpoint ok' if health_checked else 'systemd active and running'
            db.execute("UPDATE operations SET status='verified',evidence=? WHERE id=?", (evidence, operation_id))
            db.execute("DELETE FROM service_claims WHERE operation_id=?", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def finish_ingress_restart(self, actor: str, operation_id: str, evidence: dict, *, reconcile: bool = False, before_commit=None) -> dict:
        allowed = {"container_id", "runtime_sha256", "boot_id", "boot_revision", "ingress_status", "active_target", "inflight",
            "drain_verified", "source_readiness", "target_probe", "token_sha256", "cutover_authorized",
            "traffic_activation", "replay_forbidden", "token_file_identity", "token_expires_at"}
        if (not isinstance(evidence, dict) or set(evidence) != allowed
                or evidence.get("ingress_status") != "closed" or evidence.get("active_target") is not False
                or evidence.get("inflight") != 0 or evidence.get("drain_verified") is not True
                or evidence.get("source_readiness") != "authenticated" or evidence.get("target_probe") != "verified"
                or evidence.get("cutover_authorized") is not False or evidence.get("traffic_activation") is not False
                or evidence.get("replay_forbidden") is not True
                or any(not isinstance(evidence.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", evidence[key])
                    for key in ("container_id", "runtime_sha256", "token_sha256", "token_file_identity"))
                or not isinstance(evidence.get("boot_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", evidence["boot_id"])):
            raise ValueError("Invalid ingress restart evidence")
        if type(evidence.get("boot_revision")) is not int or evidence["boot_revision"] != 1:
            raise ValueError("Invalid ingress boot evidence")
        if type(evidence.get("token_expires_at")) is not int or evidence["token_expires_at"] <= time.time():
            raise ValueError("Invalid readiness credential evidence")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            expected_status = "uncertain" if reconcile else "executing"
            if row is None or row["status"] != expected_status:
                raise ValueError("Ingress restart claim unavailable")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            if (intent.get("action") != "generation_ingress_restart" or hashlib.sha256(canonical(intent)).hexdigest() != row["digest"]
                    or intent.get("id") != operation_id or intent.get("actor") != actor or row["actor"] != actor
                    or intent.get("container_id") != evidence["container_id"]
                    or intent.get("runtime_sha256") != evidence["runtime_sha256"]
                    or hashlib.sha256(canonical({"token_file_identity": evidence["token_file_identity"],
                        "token_sha256": evidence["token_sha256"], "expires_at": evidence["token_expires_at"]})).hexdigest()
                        != intent.get("readiness_evidence_sha256")
                    or len(canonical(evidence)) > 4096):
                raise ValueError("Ingress restart binding changed")
            decision = expected_decision(intent, row["digest"], "approve")
            if json.loads(row["decision"]) != decision:
                raise ValueError("Ingress restart approval changed")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid ingress restart approval") from None
            claims = [item[0] for item in db.execute("SELECT service FROM service_claims WHERE operation_id=? ORDER BY service",
                (operation_id,)).fetchall()]
            if claims != intent["services"]:
                raise ValueError("Ingress restart service claim changed")
            if before_commit is not None:
                before_commit()
            changed = db.execute("UPDATE operations SET status='verified',evidence=? WHERE id=? AND actor=? AND status=?",
                (canonical(evidence).decode("ascii"), operation_id, actor, expected_status))
            if changed.rowcount != 1 or db.execute("DELETE FROM service_claims WHERE operation_id=?", (operation_id,)).rowcount != len(intent["services"]):
                raise ValueError("Ingress restart claim unavailable")
            db.commit()
        return self.get(actor, operation_id)

    def finish_candidate(self, actor: str, operation_id: str, outcome: str) -> dict:
        if outcome not in {"verified_health", "failed"}:
            raise ValueError("Invalid candidate outcome")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "executing":
                raise ValueError("Operation is not executing")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            if intent["action"] != "candidate_run":
                raise ValueError("Operation unavailable")
            db.execute("UPDATE operations SET status=?,evidence=? WHERE id=?", (outcome, "private candidate probe completed", operation_id))
            db.execute("DELETE FROM service_claims WHERE operation_id=?", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def finish_full_state_candidate(self, actor: str, operation_id: str, outcome: str, evidence: dict) -> dict:
        if outcome not in {"private_validated", "failed"} or evidence.get("cutover_authorized") is not False:
            raise ValueError("Invalid full-state validation outcome")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "executing":
                raise ValueError("Operation is not executing")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            claim = db.execute("SELECT operation_id FROM full_state_claims WHERE fence_id=?", (intent["fence_id"],)).fetchone()
            if intent["action"] != "full_state_candidate" or claim is None or claim["operation_id"] != operation_id:
                raise ValueError("Full-state claim unavailable")
            db.execute("UPDATE operations SET status=?,evidence=? WHERE id=?", (outcome, canonical(evidence).decode(), operation_id))
            db.execute("DELETE FROM full_state_claims WHERE fence_id=? AND operation_id=?", (intent["fence_id"], operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def interrupt_executions(self) -> None:
        # Called only after acquiring the exclusive process lock at startup.
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT id,intent FROM operations WHERE status='executing'").fetchall():
                intent = json.loads(row["intent"])
                if intent.get("installation_id") == self.installation_id and intent.get("audience") == self.audience:
                    db.execute("UPDATE operations SET status='uncertain',evidence='execution interrupted' WHERE id=?", (row["id"],))
                    if intent.get("action") == "generation_materialize":
                        db.execute("UPDATE generation_materializations SET phase='uncertain' WHERE operation_id=? AND phase='executing'", (row["id"],))
                    if intent.get("action") == "generation_launch":
                        self._interrupt_launch(db, row["id"])
            db.commit()

    def finish_fence(self, actor: str, operation_id: str, observation: dict) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] not in {"executing", "uncertain"}:
                raise ValueError("Generation fence not executing")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            if (intent["action"] != "generation_fence" or hashlib.sha256(canonical(intent)).hexdigest() != row["digest"]
                    or observation.get("generation_id") != intent["generation_id"]
                    or observation.get("contract_sha256") != intent["generation_sha256"]
                    or observation.get("scope") != "registered-rootless-container-consumers"
                    or observation.get("cutover_authorized") is not False):
                raise ValueError("Generation receipt does not match")
            decision = expected_decision(intent, row["digest"], "approve")
            if json.loads(row["decision"]) != decision:
                raise ValueError("Generation decision does not match")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            members = observation.get("members")
            if (not isinstance(members, dict) or len(members) != len(intent["services"])
                    or sorted(member.get("service_id", "") for member in members.values()) != intent["services"]
                    or any(member.get("running") is not False for member in members.values())):
                raise ValueError("Generation is not stopped")
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (operation_id,)).fetchall()
            if sorted(item["service"] for item in claims) != intent["services"]:
                raise ValueError("Generation claims unavailable")
            db.execute("UPDATE operations SET status='fenced',evidence=? WHERE id=?", (canonical(observation).decode(), operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def claim_snapshot(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "approved":
                raise ValueError("Snapshot is not approved")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, "approve")
            if (intent["action"] != "generation_snapshot" or digest != row["digest"]
                    or intent["expires_at"] <= time.time() or json.loads(row["decision"]) != decision):
                raise ValueError("Snapshot authorization changed")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            fence = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            if fence is None or fence["status"] != "fenced" or fence["digest"] != intent["fence_digest"]:
                raise ValueError("Fence unavailable")
            original = json.loads(fence["intent"])
            validate_intent(original, self.allowed_services, self.installation_id, self.audience)
            if (original["action"] != "generation_fence" or hashlib.sha256(canonical(original)).hexdigest() != fence["digest"]
                    or original["generation_sha256"] != intent["generation_sha256"] or original["services"] != intent["services"]):
                raise ValueError("Fence changed")
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (fence["id"],)).fetchall()
            if sorted(value["service"] for value in claims) != intent["services"]:
                raise ValueError("Fence claims unavailable")
            if db.execute("SELECT count(*) FROM generation_snapshots").fetchone()[0] >= 8:
                raise ValueError("Snapshot reservation quota reached")
            if db.execute("SELECT 1 FROM generation_snapshots WHERE fence_id=? AND status='reserved'", (fence["id"],)).fetchone():
                raise ValueError("Fence snapshot already reserved")
            db.execute("INSERT INTO generation_snapshots VALUES(?,?,'reserved')", (operation_id, fence["id"]))
            db.execute("UPDATE operations SET status='executing' WHERE id=?", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def _verify_migration_materialization(self, db, actor, intent):
        fence_row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
        stage_row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["snapshot_id"], actor)).fetchone()
        fence = self._verify_signed_record(fence_row, "storage_migration_fence", "fenced")
        stage = self._verify_signed_record(stage_row, "storage_migration_stage", "captured")
        evidence = json.loads(stage_row["evidence"])
        if (fence_row["digest"] != intent["fence_digest"] or stage_row["digest"] != intent["snapshot_digest"]
                or fence["generation_id"] != intent["source_generation"]
                or fence["generation_sha256"] != intent["source_generation_sha256"]
                or fence["services"] != intent["services"] or stage["services"] != intent["services"]
                or stage["fence_id"] != intent["fence_id"] or stage["fence_sha256"] != intent["fence_digest"]
                or evidence.get("operation_id") != intent["snapshot_id"]
                or evidence.get("manifest_sha256") != intent["snapshot_manifest_sha256"]
                or hashlib.sha256(canonical(stage["snapshot_contract"])).hexdigest() != intent["snapshot_contract_sha256"]
                or evidence.get("snapshot_contract_sha256") != intent["snapshot_contract_sha256"]
                or any(stage[key] != fence[key] for key in ("attestation_id", "attestation_sha256", "anchor_sha256"))
                or json.loads(fence_row["evidence"]) != self._migration_fence_evidence(fence)):
            raise ValueError("Cross-protocol source binding changed")

    def claim_materialization(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "approved":
                raise ValueError("Target-state operation is not approved")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, "approve")
            if (intent["action"] != "generation_materialize" or digest != row["digest"]
                    or intent["expires_at"] <= time.time() or json.loads(row["decision"]) != decision):
                raise ValueError("Target-state authorization changed")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            fence = db.execute("SELECT actor,intent,digest,status FROM operations WHERE id=?", (intent["fence_id"],)).fetchone()
            snapshot = db.execute("SELECT actor,intent,digest,status,evidence FROM operations WHERE id=?", (intent["snapshot_id"],)).fetchone()
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            if (fence is None or fence["actor"] != actor or fence["status"] != "fenced" or fence["digest"] != intent["fence_digest"]
                    or snapshot is None or snapshot["actor"] != actor or snapshot["status"] != "captured"
                    or snapshot["digest"] != intent["snapshot_digest"]
                    or sorted(item["service"] for item in claims) != intent["services"]):
                raise ValueError("Verified stopped source is unavailable")
            fence_intent, snapshot_intent = json.loads(fence["intent"]), json.loads(snapshot["intent"])
            validate_intent(fence_intent, self.allowed_services, self.installation_id, self.audience)
            validate_intent(snapshot_intent, self.allowed_services, self.installation_id, self.audience)
            if "target_bundle_id" in intent:
                self._verify_migration_materialization(db, actor, intent)
            elif (fence_intent["action"] != "generation_fence" or hashlib.sha256(canonical(fence_intent)).hexdigest() != fence["digest"]
                    or fence_intent["generation_id"] != intent["source_generation"]
                    or fence_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or fence_intent["services"] != intent["services"]
                    or snapshot_intent["action"] != "generation_snapshot"
                    or snapshot_intent["fence_id"] != intent["fence_id"]
                    or snapshot_intent["fence_digest"] != intent["fence_digest"]
                    or snapshot_intent["snapshot_contract_sha256"] != intent["snapshot_contract_sha256"]
                    or (snapshot_intent["snapshot_contract"].get("generation_contract", {}).get("generation", {}).get("storage_identity_protocol")
                        or "device-inode.v1") != intent.get("storage_identity_protocol", "device-inode.v1")
                    or snapshot_intent["services"] != intent["services"]):
                raise ValueError("Target-state source binding changed")
            snapshot_evidence = json.loads(snapshot["evidence"])
            byte_count, file_count = snapshot_evidence.get("total_bytes"), snapshot_evidence.get("file_count")
            if (type(byte_count) is not int or type(file_count) is not int or byte_count != intent["snapshot_total_bytes"]
                    or file_count != intent["snapshot_file_count"] or byte_count > intent["materialization_policy"]["max_bytes"]
                    or file_count + 1 > intent["materialization_policy"]["max_files"]):
                raise ValueError("Target-state reservation exceeds policy")
            totals = db.execute("SELECT count(*),coalesce(sum(reserved_bytes),0) FROM generation_materializations").fetchone()
            if totals[0] >= intent["materialization_policy"]["max_retained_targets"] or totals[1] + byte_count > intent["materialization_policy"]["max_retained_bytes"]:
                raise ValueError("Target-state quota reached")
            try:
                db.execute("INSERT INTO generation_materializations VALUES(?,?,?,'executing',?,?,NULL)",
                           (operation_id, intent["fence_id"], intent["target_generation"], byte_count, file_count))
            except sqlite3.IntegrityError:
                raise ValueError("Target-state claim already reserved") from None
            db.execute("UPDATE operations SET status='executing' WHERE id=? AND status='approved'", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def claim_generation_launch(self, actor: str, operation_id: str, resources: dict) -> dict:
        """Atomically bind one signed launch to one already materialized target."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "approved":
                raise ValueError("Target launch is not approved")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, "approve")
            if (intent["action"] != "generation_launch" or digest != row["digest"]
                    or intent["expires_at"] <= time.time() or json.loads(row["decision"]) != decision):
                raise ValueError("Target launch authorization changed")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            materialization = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["materialization_id"], actor)).fetchone()
            claim = db.execute("SELECT phase,manifest_sha256 FROM generation_materializations WHERE operation_id=?", (intent["materialization_id"],)).fetchone()
            if (materialization is None or materialization["status"] != "materialized"
                    or materialization["digest"] != intent["materialization_digest"] or claim is None
                    or claim["phase"] != "materialized" or claim["manifest_sha256"] != intent["manifest_sha256"]):
                raise ValueError("Verified materialized target unavailable")
            parent = self._verify_signed_record(materialization, "generation_materialize", "materialized")
            parent_evidence = json.loads(materialization["evidence"] or "{}")
            if (parent["target_generation"] != intent["target_generation"]
                    or parent.get("storage_identity_protocol") != intent.get("storage_identity_protocol")
                    or parent["source_generation"] != intent["source_generation"] or parent["fence_id"] != intent["fence_id"]
                    or parent["fence_digest"] != intent["fence_digest"] or parent["image_id"] != intent["image_id"]
                    or parent_evidence.get("manifest_sha256") != intent["manifest_sha256"]):
                raise ValueError("Materialization binding changed")
            protocol = intent.get("storage_identity_protocol")
            if protocol:
                volumes = resources.get("volumes")
                if (not isinstance(volumes, dict) or set(volumes) != {"data", "packages"}
                        or any(not isinstance(volume, dict) or volume.get("identity_protocol") != protocol
                               for volume in volumes.values())):
                    raise ValueError("Target volume storage protocol changed")
            fence = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            services = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            try:
                if "target_bundle_id" in parent:
                    self._verify_migration_materialization(db, actor, parent)
                fence_intent = self._verify_signed_record(fence,
                    "storage_migration_fence" if "target_bundle_id" in parent else "generation_fence", "fenced")
            except ValueError:
                raise ValueError("Source fence unavailable") from None
            if (fence["digest"] != intent["fence_digest"] or fence_intent["generation_id"] != intent["source_generation"]
                    or fence_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or sorted(x["service"] for x in services) != intent["services"]):
                raise ValueError("Source fence unavailable")
            try:
                db.execute("INSERT INTO generation_launches VALUES(?,?,?,'claimed',?)",
                           (operation_id, intent["materialization_id"], intent["target_generation"], canonical(resources)))
            except sqlite3.IntegrityError:
                raise ValueError("Target launch already claimed") from None
            db.execute("UPDATE operations SET status='executing' WHERE id=? AND status='approved'", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def update_generation_launch(self, operation_id: str, phase: str, resources: dict) -> None:
        order = {"claimed": 0, "creating_api": 1, "created_api": 2, "starting_api": 3,
                 "healthy_api": 4, "creating_mcp": 5, "created_mcp": 6, "starting_mcp": 7, "healthy_mcp": 8}
        if phase not in order:
            raise ValueError("Invalid target launch phase")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT phase FROM generation_launches WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None or row["phase"] not in order or order[phase] != order[row["phase"]] + 1:
                raise ValueError("Target launch claim is unavailable")
            db.execute("UPDATE generation_launches SET phase=?,resources=? WHERE operation_id=?",
                       (phase, canonical(resources), operation_id))
            db.execute("UPDATE operations SET evidence=? WHERE id=? AND status='executing'",
                       (canonical({"resources": resources}).decode(), operation_id))
            db.commit()

    def get_generation_launch(self, operation_id: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT phase,materialization_id,target_generation,resources FROM generation_launches WHERE operation_id=?",
                             (operation_id,)).fetchone()
        if row is None:
            raise ValueError("Target launch claim unavailable")
        return {"phase": row["phase"], "materialization_id": row["materialization_id"],
                "target_generation": row["target_generation"], "resources": json.loads(row["resources"])}

    def verify_generation_launch(self, actor: str, operation_id: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=? AND status='verified'",
                             (operation_id, actor)).fetchone()
        if row is None:
            raise ValueError("Verified target launch unavailable")
        intent = json.loads(row["intent"])
        validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        decision = expected_decision(intent, digest, "approve")
        if (intent["action"] != "generation_launch" or digest != row["digest"]
                or json.loads(row["decision"]) != decision):
            raise ValueError("Verified target launch authorization changed")
        try:
            self.approver.verify(row["signature"], canonical(decision))
        except (InvalidSignature, TypeError):
            raise ValueError("Invalid human signature") from None
        result = dict(row)
        result["intent"] = intent
        result["decision"] = decision
        return result

    def _target_verification_parents(self, db, actor, intent):
        if intent["actor"] != actor:
            raise ValueError("Target verification actor changed")
        launch = db.execute("SELECT * FROM operations WHERE id=? AND actor=?",
                            (intent["parent_launch_id"], actor)).fetchone()
        parent = self._verify_signed_record(launch, "generation_launch", "verified")
        if (parent["actor"] != actor or parent["id"] != intent["parent_launch_id"]
                or launch["digest"] != intent["parent_launch_digest"]
                or parent["fence_id"] != intent["fence_id"]
                or parent["fence_digest"] != intent["fence_digest"]
                or parent["services"] != intent["services"]
                or parent["materialization_id"] != intent["materialization_id"]
                or parent["materialization_digest"] != intent["materialization_digest"]
                or parent["manifest_sha256"] != intent["manifest_sha256"]
                or parent["target_generation"] != intent["target_generation"]
                or parent["image_id"] != intent["image_id"]):
            raise ValueError("Target verification parent changed")
        fence = db.execute("SELECT * FROM operations WHERE id=? AND actor=?",
                           (intent["fence_id"], actor)).fetchone()
        if fence is None or fence["digest"] != intent["fence_digest"]:
            raise ValueError("Target verification fence unavailable")
        action = json.loads(fence["intent"])["action"]
        if action not in {"generation_fence", "storage_migration_fence"}:
            raise ValueError("Target verification fence unavailable")
        self._verify_signed_record(fence, action, "fenced")
        claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?",
                            (intent["fence_id"],)).fetchall()
        if sorted(row["service"] for row in claims) != intent["services"]:
            raise ValueError("Target verification fence claim changed")

    def claim_target_verification(self, actor, operation_id):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            intent = self._verify_signed_record(row, "generation_target_verify", "approved", allow_expired=False)
            self._target_verification_parents(db, actor, intent)
            try:
                db.execute("INSERT INTO target_verification_claims VALUES(?,?)",
                           (intent["parent_launch_id"], operation_id))
            except sqlite3.IntegrityError:
                raise ValueError("Target verification already claimed") from None
            if db.execute("UPDATE operations SET status='executing' WHERE id=? AND actor=? AND status='approved'",
                          (operation_id, actor)).rowcount != 1:
                raise ValueError("Target verification claim changed")
            db.commit()
        return self.get(actor, operation_id)

    def finish_target_verification(self, actor, operation_id, evidence, *, before_commit=None):
        from deployer.management_target_verify import validate_evidence
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            intent = self._verify_signed_record(row, "generation_target_verify", "executing", allow_expired=False)
            self._target_verification_parents(db, actor, intent)
            claim = db.execute("SELECT operation_id FROM target_verification_claims WHERE launch_id=?",
                               (intent["parent_launch_id"],)).fetchone()
            if claim is None or claim["operation_id"] != operation_id:
                raise ValueError("Target verification claim changed")
            validate_evidence(evidence, intent)
            raw = canonical(evidence)
            if len(raw) > 8192:
                raise ValueError("Target verification evidence too large")
            if before_commit is not None:
                before_commit()
            self._verify_signed_record(row, "generation_target_verify", "executing", allow_expired=False)
            db.execute("UPDATE operations SET status='verified',evidence=? WHERE id=? AND actor=? AND status='executing'",
                       (raw.decode(), operation_id, actor))
            db.execute("DELETE FROM target_verification_claims WHERE launch_id=? AND operation_id=?",
                       (intent["parent_launch_id"], operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def verify_history(self, actor: str, operation_id: str, action: str, statuses: set[str]) -> dict:
        """Verify retained signed history without asserting that its former claim remains active."""
        with self._db() as db:
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
        if row is None or row["status"] not in statuses:
            raise ValueError("Signed operation history unavailable")
        intent = self._verify_signed_record(row, action, row["status"])
        result = dict(row)
        result.pop("signature", None)
        result["intent"] = intent
        result["decision"] = json.loads(row["decision"])
        return result

    @staticmethod
    def _migration_fence_evidence(intent):
        return {"attestation_id": intent["attestation_id"], "anchor_sha256": intent["anchor_sha256"],
                "observation_sha256": intent["observation_sha256"], "host_actions_performed": False,
                "activation_authorized": False}

    def commit_migration_fence(self, actor, operation_id, before_commit):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is not None and row["status"] == "fenced":
                db.rollback()
            else:
                intent = self._verify_signed_record(row, "storage_migration_fence", "approved", allow_expired=False)
                if intent["actor"] != actor:
                    raise ValueError("Migration fence actor changed")
                parent = self.verify_storage_attestation(actor, intent["attestation_id"])
                if (parent["intent_sha256"] != intent["attestation_sha256"]
                        or parent["generation_id"] != intent["generation_id"]):
                    raise ValueError("Migration fence attestation changed")
                try:
                    db.executemany("INSERT INTO service_claims VALUES(?,?)",
                                   ((service, operation_id) for service in intent["services"]))
                except sqlite3.IntegrityError:
                    raise ValueError("Migration fence services are already claimed") from None
                before_commit(intent)
                self._verify_signed_record(row, "storage_migration_fence", "approved", allow_expired=False)
                db.execute("UPDATE operations SET status='fenced',evidence=? WHERE id=? AND status='approved'",
                           (canonical(self._migration_fence_evidence(intent)).decode(), operation_id))
                db.commit()
        self.verify_fence_claim(actor, operation_id, migration_only=True)
        return self.get(actor, operation_id)

    @staticmethod
    def _migration_release_evidence(intent):
        return {"fence_id": intent["fence_id"], "fence_sha256": intent["fence_sha256"],
                "host_actions_performed": False, "activation_authorized": False}

    def _migration_fence_parent(self, db, actor, intent, status):
        row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
        parent = self._verify_signed_record(row, "storage_migration_fence", status)
        if (row["digest"] != intent["fence_sha256"]
                or any(parent[key] != intent[key] for key in (
                    "actor", "services", "generation_id", "generation_sha256", "attestation_id",
                    "attestation_sha256", "anchor_sha256", "observation_sha256", "approver_public_key"))
                or json.loads(row["evidence"]) != self._migration_fence_evidence(parent)):
            raise ValueError("Migration fence parent changed")

    def commit_migration_fence_release(self, actor, operation_id, before_commit):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is not None and row["status"] == "released":
                db.rollback()
            else:
                intent = self._verify_signed_record(row, "storage_migration_fence_release", "approved", allow_expired=False)
                self._migration_fence_parent(db, actor, intent, "fenced")
                claims = db.execute("SELECT service FROM service_claims WHERE operation_id=? ORDER BY service",
                                    (intent["fence_id"],)).fetchall()
                if [claim["service"] for claim in claims] != intent["services"]:
                    raise ValueError("Migration fence service claims changed")
                if db.execute("SELECT 1 FROM generation_materializations WHERE fence_id=? AND phase IN ('executing','uncertain')",
                              (intent["fence_id"],)).fetchone():
                    raise ValueError("Migration target materialization is in progress or unresolved")
                if db.execute("SELECT 1 FROM generation_launches l JOIN generation_materializations m "
                              "ON l.materialization_id=m.operation_id WHERE m.fence_id=? AND l.phase!='retired'",
                              (intent["fence_id"],)).fetchone():
                    raise ValueError("Migration target launch must be retired before releasing the source fence")
                before_commit(intent)
                self._verify_signed_record(row, "storage_migration_fence_release", "approved", allow_expired=False)
                db.execute("DELETE FROM service_claims WHERE operation_id=?", (intent["fence_id"],))
                db.execute("UPDATE operations SET status='released' WHERE id=? AND status='fenced'", (intent["fence_id"],))
                db.execute("UPDATE operations SET status='released',evidence=? WHERE id=? AND status='approved'",
                           (canonical(self._migration_release_evidence(intent)).decode(), operation_id))
                db.commit()
        return self.verify_migration_fence_release(actor, operation_id)

    def verify_migration_fence_release(self, actor, operation_id):
        with self._db() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            intent = self._verify_signed_record(row, "storage_migration_fence_release", "released")
            self._migration_fence_parent(db, actor, intent, "released")
            if (json.loads(row["evidence"]) != self._migration_release_evidence(intent)
                    or db.execute("SELECT 1 FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchone()):
                raise ValueError("Migration fence release evidence changed")
        return self.get(actor, operation_id)

    def _migration_stage_parent(self, db, actor, intent, status):
        self._migration_fence_parent(db, actor, intent, status)
        claims = db.execute("SELECT service FROM service_claims WHERE operation_id=? ORDER BY service",
                            (intent["fence_id"],)).fetchall()
        if [claim["service"] for claim in claims] != intent["services"]:
            raise ValueError("Private storage staging claim changed")

    def claim_migration_stage(self, actor, operation_id):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            intent = self._verify_signed_record(row, "storage_migration_stage", "approved", allow_expired=False)
            self._migration_stage_parent(db, actor, intent, "fenced")
            retained = db.execute("SELECT count(*) FROM operations WHERE status IN ('executing','captured','failed') "
                                  "AND json_extract(intent,'$.action')='storage_migration_stage'").fetchone()[0]
            if retained >= intent["snapshot_contract"]["policy"]["max_snapshots"]:
                raise ValueError("Private storage staging quota reached")
            db.execute("UPDATE operations SET status='staging' WHERE id=? AND status='fenced'", (intent["fence_id"],))
            db.execute("UPDATE operations SET status='executing' WHERE id=? AND status='approved'", (operation_id,))
            db.commit()

    def finish_migration_stage(self, actor, operation_id, evidence):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is not None and row["status"] == "captured":
                self._verify_signed_record(row, "storage_migration_stage", "captured")
                if json.loads(row["evidence"]) != evidence:
                    raise ValueError("Private storage staging evidence changed")
            else:
                intent = self._verify_signed_record(row, "storage_migration_stage", "executing")
                self._migration_stage_parent(db, actor, intent, "staging")
                if (evidence.get("operation_id") != operation_id or evidence.get("fence_id") != intent["fence_id"]
                        or evidence.get("snapshot_contract_sha256") != hashlib.sha256(canonical(intent["snapshot_contract"])).hexdigest()
                        or evidence.get("cutover_authorized") is not False):
                    raise ValueError("Private storage staging evidence changed")
                db.execute("UPDATE operations SET status='fenced' WHERE id=? AND status='staging'", (intent["fence_id"],))
                db.execute("UPDATE operations SET status='captured',evidence=? WHERE id=? AND status='executing'",
                           (canonical(evidence).decode(), operation_id))
                db.commit()
        return self.get(actor, operation_id)

    def fail_migration_stage(self, actor, operation_id):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            intent = self._verify_signed_record(row, "storage_migration_stage", "executing")
            self._migration_stage_parent(db, actor, intent, "staging")
            db.execute("UPDATE operations SET status='fenced' WHERE id=? AND status='staging'", (intent["fence_id"],))
            db.execute("UPDATE operations SET status='failed',evidence=? WHERE id=? AND status='executing'",
                       (canonical({"receipt_published": False, "replay_forbidden": True}).decode(), operation_id))
            db.commit()

    def verify_fence_claim(self, actor: str, operation_id: str, *, migration_only=False) -> dict:
        with self._db() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            action = json.loads(row["intent"]).get("action") if row is not None else None
            if action != "storage_migration_fence" and (migration_only or action != "generation_fence"):
                raise ValueError("Signed source fence unavailable")
            intent = self._verify_signed_record(row, action, "fenced")
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=? ORDER BY service",
                                (operation_id,)).fetchall()
            if [claim["service"] for claim in claims] != intent["services"]:
                raise ValueError("Source fence claim changed")
            if action == "storage_migration_fence":
                parent = self.verify_storage_attestation(actor, intent["attestation_id"])
                if (parent["intent_sha256"] != intent["attestation_sha256"]
                        or parent["generation_id"] != intent["generation_id"]
                        or json.loads(row["evidence"]) != self._migration_fence_evidence(intent)):
                    raise ValueError("Migration fence evidence changed")
            return {"intent": intent, "digest": row["digest"]}

    def get_generation_recovery(self, target_generation: str) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM generation_recoveries WHERE target_generation=?", (target_generation,)).fetchone()
        if row is None:
            raise ValueError("Generation recovery unavailable")
        value = dict(row)
        value["resources"] = json.loads(value["resources"])
        return value

    def _approved_recovery(self, db, actor: str, operation_id: str, action: str):
        row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
        if row is None or row["status"] != "approved":
            raise ValueError("Recovery is not approved")
        intent = json.loads(row["intent"])
        validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
        digest = hashlib.sha256(canonical(intent)).hexdigest()
        if (intent["action"] != action or digest != row["digest"] or intent["expires_at"] <= time.time()
                or json.loads(row["decision"]) != expected_decision(intent, digest, "approve")):
            raise ValueError("Recovery authorization changed")
        try:
            self.approver.verify(row["signature"], canonical(expected_decision(intent, digest, "approve")))
        except (InvalidSignature, TypeError):
            raise ValueError("Recovery signature invalid") from None
        return row, intent

    def _verify_retirement_fence(self, db, actor, launch, fence):
        if fence is not None and json.loads(fence["intent"]).get("action") == "storage_migration_fence":
            materialized = db.execute("SELECT * FROM operations WHERE id=? AND actor=?",
                                      (launch["materialization_id"], actor)).fetchone()
            parent = self._verify_signed_record(materialized, "generation_materialize", "materialized")
            if "target_bundle_id" not in parent or materialized["digest"] != launch["materialization_digest"]:
                raise ValueError("Cross-protocol target history changed")
            self._verify_migration_materialization(db, actor, parent)
            return self._verify_signed_record(fence, "storage_migration_fence", "fenced")
        return self._verify_signed_record(fence, "generation_fence", "fenced")

    def claim_generation_retire(self, actor: str, operation_id: str, resources: dict) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row, intent = self._approved_recovery(db, actor, operation_id, "generation_target_retire")
            if (len(canonical(resources)) > 8192 or hashlib.sha256(canonical(resources)).hexdigest() != intent["parent_resources_sha256"]
                    or resources.get("members") != intent["target_members"]):
                raise ValueError("Target resources changed")
            launch = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["parent_launch_id"], actor)).fetchone()
            try:
                launch_intent = self._verify_signed_record(launch, "generation_launch", launch["status"])
            except ValueError:
                raise ValueError("Target launch history unavailable") from None
            claim = db.execute("SELECT phase,materialization_id,target_generation,resources FROM generation_launches WHERE operation_id=?",
                               (intent["parent_launch_id"],)).fetchone()
            source = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            try:
                source_intent = self._verify_retirement_fence(db, actor, launch_intent, source)
            except ValueError:
                raise ValueError("Source fence unavailable") from None
            services = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            if (launch["status"] not in {"verified", "uncertain"} or claim is None
                    or launch_intent.get("storage_identity_protocol") != intent.get("storage_identity_protocol")
                    or launch["digest"] != intent["parent_launch_digest"]
                    or launch_intent["fence_id"] != intent["fence_id"] or launch_intent["fence_digest"] != intent["fence_digest"]
                    or launch_intent["source_generation"] != intent["source_generation"]
                    or claim["target_generation"] != intent["target_generation"]
                    or claim["phase"] == "retired"
                    or (claim["phase"] == "uncertain" and json.loads(claim["resources"]).get("uncertain_from_phase", "").startswith("creating_"))
                    or json.loads(claim["resources"]).get("members") != intent["target_members"]
                    or source_intent["generation_id"] != intent["source_generation"]
                    or source_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or sorted(item["service"] for item in services) != intent["services"]):
                raise ValueError("Target retirement binding changed")
            db.execute("INSERT INTO generation_recoveries VALUES(?,?,?,?,NULL,'target_stopping',?)",
                       (intent["target_generation"], intent["fence_id"], intent["parent_launch_id"], operation_id, canonical(resources)))
            db.execute("UPDATE operations SET status='retiring' WHERE id=?", (intent["parent_launch_id"],))
            db.execute("UPDATE operations SET status='executing' WHERE id=? AND status='approved'", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def claim_generation_resume(self, actor: str, operation_id: str, resources: dict) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row, intent = self._approved_recovery(db, actor, operation_id, "generation_source_resume")
            if (len(canonical(resources)) > 8192 or hashlib.sha256(canonical(resources)).hexdigest() != intent["parent_resources_sha256"]
                    or resources.get("members") != intent["target_members"]):
                raise ValueError("Target resources changed")
            recovery = db.execute("SELECT * FROM generation_recoveries WHERE target_generation=?", (intent["target_generation"],)).fetchone()
            retire = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["target_retire_id"], actor)).fetchone()
            source = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            launch = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["parent_launch_id"], actor)).fetchone()
            if recovery is None or retire is None or retire["status"] != "verified" or recovery["phase"] != "target_stopped":
                raise ValueError("Verified target stop unavailable")
            launch_claim = db.execute("SELECT phase,resources FROM generation_launches WHERE operation_id=?",
                                      (intent["parent_launch_id"],)).fetchone()
            try:
                retire_intent = self._verify_signed_record(retire, "generation_target_retire", "verified")
                source_intent = self._verify_signed_record(source, "generation_fence", "fenced")
                launch_intent = self._verify_signed_record(launch, "generation_launch", "retired")
            except ValueError:
                raise ValueError("Signed recovery chain unavailable") from None
            launches = db.execute("SELECT o.id,o.status,o.intent FROM operations o "
                                  "JOIN generation_launches l ON l.operation_id=o.id WHERE o.actor=?", (actor,)).fetchall()
            related_launches = [item for item in launches if json.loads(item["intent"]).get("action") == "generation_launch"
                                and json.loads(item["intent"]).get("fence_id") == intent["fence_id"]]
            services = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            retire_evidence = json.loads(retire["evidence"])
            if (intent["target_retire_id"] != recovery["retire_id"] or retire["digest"] != intent["target_retire_digest"]
                    or not launch_intent.get("storage_identity_protocol") == retire_intent.get("storage_identity_protocol") == intent.get("storage_identity_protocol")
                    or retire_intent["parent_launch_id"] != intent["parent_launch_id"]
                    or retire_intent["target_members"] != intent["target_members"]
                    or recovery["launch_id"] != intent["parent_launch_id"] or recovery["fence_id"] != intent["fence_id"]
                    or launch["digest"] != intent["parent_launch_digest"] or launch_intent["fence_digest"] != intent["fence_digest"]
                    or launch_claim is None or launch_claim["phase"] != "retired"
                    or hashlib.sha256(canonical(json.loads(launch_claim["resources"]))).hexdigest() != intent["parent_resources_sha256"]
                    or retire_evidence.get("target_stopped_verified") is not True
                    or retire_evidence.get("resources") != json.loads(launch_claim["resources"])
                    or retire_evidence.get("members") != {role: {"container_id": cid, "running": False}
                                                           for role, cid in intent["target_members"].items()}
                    or source is None or source["status"] != "fenced"
                    or source_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or sorted(item["service"] for item in services) != intent["services"]
                    or len(related_launches) != 1 or any(item["status"] != "retired" for item in related_launches)
                    or recovery["resume_id"] is not None):
                raise ValueError("Source resume authorization changed")
            db.execute("UPDATE generation_recoveries SET phase='source_resuming',resume_id=? WHERE target_generation=? AND phase='target_stopped'",
                       (operation_id, intent["target_generation"]))
            db.execute("UPDATE operations SET status='resuming' WHERE id=?", (intent["fence_id"],))
            db.execute("UPDATE operations SET status='executing' WHERE id=? AND status='approved'", (operation_id,))
            db.commit()
        return self.get(actor, operation_id)

    def update_generation_recovery(self, actor: str, operation_id: str, phase: str, resources: dict) -> None:
        allowed = {"stopping_api", "stopping_mcp", "stopped_api", "stopped_mcp",
                   "starting_api", "starting_mcp", "started_api", "started_mcp", "health_check"}
        if phase not in allowed or len(canonical(resources)) > 8192:
            raise ValueError("Invalid recovery phase")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT actor,intent,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "executing":
                raise ValueError("Recovery claim unavailable")
            intent = json.loads(row["intent"])
            recovery = db.execute("SELECT phase,retire_id,resume_id FROM generation_recoveries WHERE target_generation=?",
                                  (intent["target_generation"],)).fetchone()
            if recovery is None or operation_id not in {recovery["retire_id"], recovery["resume_id"]}:
                raise ValueError("Recovery claim unavailable")
            db.execute("UPDATE generation_recoveries SET phase=?,resources=? WHERE target_generation=?",
                       (phase, canonical(resources), intent["target_generation"]))
            db.execute("UPDATE operations SET evidence=? WHERE id=? AND status='executing'",
                       (canonical({"phase": phase, "resources": resources}).decode(), operation_id))
            db.commit()

    def finish_generation_retire(self, actor: str, operation_id: str, evidence: dict, *, reconcile=False) -> dict:
        expected = "uncertain" if reconcile else "executing"
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != expected:
                raise ValueError("Target retirement unavailable")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            self._verify_signed_record(row, "generation_target_retire", expected, allow_expired=reconcile)
            recovery = db.execute("SELECT * FROM generation_recoveries WHERE target_generation=?", (intent["target_generation"],)).fetchone()
            launch = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["parent_launch_id"], actor)).fetchone()
            claim = db.execute("SELECT phase,resources FROM generation_launches WHERE operation_id=?", (intent["parent_launch_id"],)).fetchone()
            fence = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            services = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            if (intent["action"] != "generation_target_retire" or hashlib.sha256(canonical(intent)).hexdigest() != row["digest"]
                    or (not reconcile and intent["expires_at"] <= time.time())
                    or recovery is None or recovery["retire_id"] != operation_id
                    or canonical(json.loads(recovery["resources"])) != canonical(evidence.get("resources"))
                    or evidence.get("target_generation") != intent["target_generation"]
                    or evidence.get("members") != {role: {"container_id": cid, "running": False} for role, cid in intent["target_members"].items()}
                    or evidence.get("target_stopped_verified") is not True
                    or len(canonical(evidence)) > 8192 or claim is None or launch["status"] != "retiring"
                    or hashlib.sha256(canonical(json.loads(claim["resources"]))).hexdigest() != intent["parent_resources_sha256"]
                    or json.loads(claim["resources"]).get("members") != intent["target_members"]
                    or (reconcile and recovery["phase"] not in {"target_stopping", "stopping_api", "stopping_mcp", "stopped_api", "stopped_mcp"})):
                raise ValueError("Target stop evidence changed")
            parent = self._verify_signed_record(launch, "generation_launch", launch["status"])
            fence_intent = self._verify_retirement_fence(db, actor, parent, fence)
            if (parent["fence_id"] != intent["fence_id"] or launch["digest"] != intent["parent_launch_digest"]
                    or parent.get("storage_identity_protocol") != intent.get("storage_identity_protocol")
                    or fence["digest"] != intent["fence_digest"]
                    or fence_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or sorted(item["service"] for item in services) != intent["services"]):
                raise ValueError("Target launch parent changed")
            db.execute("UPDATE generation_recoveries SET phase='target_stopped',resources=? WHERE target_generation=?",
                       (canonical(evidence["resources"]), intent["target_generation"]))
            db.execute("UPDATE generation_launches SET phase='retired' WHERE operation_id=?", (intent["parent_launch_id"],))
            db.execute("UPDATE operations SET status='retired' WHERE id=?", (intent["parent_launch_id"],))
            db.execute("UPDATE operations SET status='verified',evidence=? WHERE id=?", (canonical(evidence).decode(), operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def finish_generation_resume(self, actor: str, operation_id: str, evidence: dict, *, reconcile=False) -> dict:
        expected = "uncertain" if reconcile else "executing"
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != expected:
                raise ValueError("Source resume unavailable")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            self._verify_signed_record(row, "generation_source_resume", expected, allow_expired=reconcile)
            recovery = db.execute("SELECT * FROM generation_recoveries WHERE target_generation=?", (intent["target_generation"],)).fetchone()
            fence = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            source_claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            launch = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["parent_launch_id"], actor)).fetchone()
            retire = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["target_retire_id"], actor)).fetchone()
            launch_claim = db.execute("SELECT phase,resources FROM generation_launches WHERE operation_id=?",
                                      (intent["parent_launch_id"],)).fetchone()
            if (intent["action"] != "generation_source_resume" or hashlib.sha256(canonical(intent)).hexdigest() != row["digest"]
                    or recovery is None or recovery["resume_id"] != operation_id
                    or recovery["phase"] not in {"source_resuming", "starting_api", "started_api", "starting_mcp", "started_mcp", "health_check"}
                    or fence is None or fence["status"] != "resuming"
                    or evidence.get("source_generation") != intent["source_generation"]
                    or evidence.get("members") != {role: {"container_id": value["container_id"], "running": role != "ingress"}
                                                       for role, value in intent["source_members"].items()}
                    or evidence.get("health") != "identity_verified" or evidence.get("mcp_authenticated") is not False
                    or evidence.get("ingress_running") is not False
                    or any(not isinstance(evidence.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", evidence[key])
                           for key in ("database_identity_sha256", "stores_sha256"))
                    or evidence.get("public_traffic_restored") is not False or len(canonical(evidence)) > 8192
                    or sorted(item["service"] for item in source_claims) != intent["services"]
                    or (reconcile and expected != "uncertain")):
                raise ValueError("Source resume evidence changed")
            fence_intent = self._verify_signed_record(fence, "generation_fence", "resuming")
            launch_intent = self._verify_signed_record(launch, "generation_launch", "retired")
            retire_intent = self._verify_signed_record(retire, "generation_target_retire", "verified")
            retire_evidence = json.loads(retire["evidence"])
            if (fence_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or not launch_intent.get("storage_identity_protocol") == retire_intent.get("storage_identity_protocol") == intent.get("storage_identity_protocol")
                    or fence["digest"] != intent["fence_digest"]
                    or launch["digest"] != intent["parent_launch_digest"] or launch_intent["fence_id"] != intent["fence_id"]
                    or launch_claim is None or launch_claim["phase"] != "retired"
                    or hashlib.sha256(canonical(json.loads(launch_claim["resources"]))).hexdigest() != intent["parent_resources_sha256"]
                    or retire["digest"] != intent["target_retire_digest"]
                    or retire_intent["parent_launch_id"] != intent["parent_launch_id"]
                    or retire_intent["target_members"] != intent["target_members"]
                    or retire_evidence.get("target_stopped_verified") is not True
                    or retire_evidence.get("resources") != json.loads(launch_claim["resources"])
                    or retire_evidence.get("members") != {role: {"container_id": cid, "running": False}
                                                           for role, cid in intent["target_members"].items()}):
                raise ValueError("Source fence changed")
            db.execute("UPDATE operations SET status='resumed' WHERE id=?", (intent["fence_id"],))
            db.execute("DELETE FROM service_claims WHERE operation_id=?", (intent["fence_id"],))
            db.execute("UPDATE generation_recoveries SET phase='source_resumed',resources=? WHERE target_generation=?",
                       (canonical(evidence), intent["target_generation"]))
            db.execute("UPDATE operations SET status='verified',evidence=? WHERE id=?",
                       (canonical(evidence).decode(), operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def finish_generation_launch(self, actor: str, operation_id: str, evidence: dict, *, reconcile=False) -> dict:
        expected = "uncertain" if reconcile else "executing"
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,digest,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            claim = db.execute("SELECT phase,materialization_id,target_generation,resources FROM generation_launches WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None or row["status"] != expected or claim is None or claim["phase"] != ("uncertain" if reconcile else "healthy_mcp"):
                raise ValueError("Target launch claim unavailable")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, "approve")
            if (digest != row["digest"] or intent["action"] != "generation_launch"
                    or (not reconcile and intent["expires_at"] <= time.time())
                    or len(canonical(evidence)) > 16384
                    or not isinstance(evidence.get("resources"), dict)
                    or not isinstance(evidence["resources"].get("members"), dict)
                    or set(evidence["resources"]["members"]) != {"api", "mcp"}
                    or any(not isinstance(cid, str) or not re.fullmatch(r"[a-f0-9]{64}", cid)
                           for cid in evidence["resources"]["members"].values())
                    or not isinstance(evidence.get("readiness"), dict) or set(evidence["readiness"]) != {"api", "mcp"}
                    or canonical(evidence["resources"]) != claim["resources"]
                    or evidence.get("operation_id") != operation_id or evidence.get("target_generation") != claim["target_generation"]
                    or evidence.get("materialization_id") != claim["materialization_id"]
                    or evidence.get("cutover_authorized") is not False or evidence.get("source_resume_authorized") is not False
                    or evidence.get("mcp_authenticated") is not False or evidence.get("semantic_compatibility") is not False):
                raise ValueError("Target launch evidence changed")
            signed = db.execute("SELECT decision,signature FROM operations WHERE id=?", (operation_id,)).fetchone()
            try:
                self.approver.verify(signed["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            if json.loads(signed["decision"]) != decision:
                raise ValueError("Target launch decision changed")
            parent = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["materialization_id"], actor)).fetchone()
            fence = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            materialization_claim = db.execute("SELECT phase,manifest_sha256 FROM generation_materializations WHERE operation_id=?",
                                               (intent["materialization_id"],)).fetchone()
            services = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            try:
                parent_intent = self._verify_signed_record(parent, "generation_materialize", "materialized")
                if "target_bundle_id" in parent_intent:
                    self._verify_migration_materialization(db, actor, parent_intent)
                fence_intent = self._verify_signed_record(fence,
                    "storage_migration_fence" if "target_bundle_id" in parent_intent else "generation_fence", "fenced")
            except ValueError:
                raise ValueError("Target launch parent approval changed") from None
            if (parent["digest"] != intent["materialization_digest"]
                    or parent_intent.get("storage_identity_protocol") != intent.get("storage_identity_protocol")
                    or parent_intent["target_generation"] != intent["target_generation"]
                    or parent_intent["fence_id"] != intent["fence_id"] or parent_intent["fence_digest"] != intent["fence_digest"]
                    or materialization_claim is None or materialization_claim["phase"] != "materialized"
                    or materialization_claim["manifest_sha256"] != intent["manifest_sha256"]
                    or fence["digest"] != intent["fence_digest"]
                    or fence_intent["generation_id"] != intent["source_generation"]
                    or fence_intent["generation_sha256"] != intent["source_generation_sha256"]
                    or sorted(item["service"] for item in services) != intent["services"]
                    or (reconcile and claim["phase"] != "uncertain")):
                raise ValueError("Target launch parent authorization changed")
            db.execute("UPDATE generation_launches SET phase='healthy_mcp',resources=? WHERE operation_id=?",
                       (canonical(evidence["resources"]), operation_id))
            db.execute("UPDATE operations SET status='verified',evidence=? WHERE id=? AND status=?",
                       (canonical(evidence).decode(), operation_id, expected))
            db.commit()
        return self.get(actor, operation_id)

    def finish_materialization(self, actor: str, operation_id: str, evidence: dict) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            claim = db.execute("SELECT phase,target_generation FROM generation_materializations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None or row["status"] != "executing" or claim is None or claim["phase"] != "executing":
                raise ValueError("Target-state claim unavailable")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, "approve")
            if (intent["action"] != "generation_materialize" or digest != row["digest"]
                    or intent["expires_at"] <= time.time() or json.loads(row["decision"]) != decision
                    or evidence.get("operation_id") != operation_id
                    or evidence.get("target_generation") != claim["target_generation"]
                    or not isinstance(evidence.get("manifest_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", evidence["manifest_sha256"])
                    or type(evidence.get("total_bytes")) is not int
                    or not 1 <= evidence["total_bytes"] <= intent["materialization_policy"]["max_bytes"]
                    or type(evidence.get("file_count")) is not int
                    or not 1 <= evidence["file_count"] <= intent["materialization_policy"]["max_files"]
                    or evidence.get("cutover_authorized") is not False or evidence.get("launch_authorized") is not False):
                raise ValueError("Target-state evidence changed")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            fence = db.execute("SELECT actor,digest,status FROM operations WHERE id=?", (intent["fence_id"],)).fetchone()
            snapshot = db.execute("SELECT actor,digest,status FROM operations WHERE id=?", (intent["snapshot_id"],)).fetchone()
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            if (fence is None or fence["actor"] != actor or fence["status"] != "fenced" or fence["digest"] != intent["fence_digest"]
                    or snapshot is None or snapshot["actor"] != actor or snapshot["status"] != "captured"
                    or snapshot["digest"] != intent["snapshot_digest"]
                    or sorted(item["service"] for item in claims) != intent["services"]):
                raise ValueError("Source claims changed before publication")
            if "target_bundle_id" in intent:
                self._verify_migration_materialization(db, actor, intent)
            db.execute("UPDATE generation_materializations SET phase='materialized',manifest_sha256=? WHERE operation_id=? AND phase='executing'",
                       (evidence["manifest_sha256"], operation_id))
            db.execute("UPDATE operations SET status='materialized',evidence=? WHERE id=? AND status='executing'",
                       (canonical(evidence).decode(), operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def reconcile_materialization(self, actor: str, operation_id: str, evidence: dict) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            claim = db.execute("SELECT phase,target_generation FROM generation_materializations WHERE operation_id=?", (operation_id,)).fetchone()
            if (row is None or row["status"] != "uncertain" or claim is None
                    or claim["phase"] not in {"executing", "uncertain"}):
                raise ValueError("Target-state claim unavailable")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            digest = hashlib.sha256(canonical(intent)).hexdigest()
            decision = expected_decision(intent, digest, "approve")
            if (intent["action"] != "generation_materialize" or digest != row["digest"]
                    or json.loads(row["decision"]) != decision
                    or evidence.get("operation_id") != operation_id
                    or evidence.get("target_generation") != claim["target_generation"]
                    or not isinstance(evidence.get("manifest_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", evidence["manifest_sha256"])
                    or evidence.get("launch_authorized") is not False or evidence.get("cutover_authorized") is not False):
                raise ValueError("Target-state reconciliation evidence changed")
            try:
                self.approver.verify(row["signature"], canonical(decision))
            except (InvalidSignature, TypeError):
                raise ValueError("Invalid human signature") from None
            fence = db.execute("SELECT actor,digest,status FROM operations WHERE id=?", (intent["fence_id"],)).fetchone()
            snapshot = db.execute("SELECT actor,digest,status FROM operations WHERE id=?", (intent["snapshot_id"],)).fetchone()
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            if (fence is None or fence["actor"] != actor or fence["status"] != "fenced" or fence["digest"] != intent["fence_digest"]
                    or snapshot is None or snapshot["actor"] != actor or snapshot["status"] != "captured"
                    or snapshot["digest"] != intent["snapshot_digest"]
                    or sorted(item["service"] for item in claims) != intent["services"]):
                raise ValueError("Parent source fence is no longer held")
            if "target_bundle_id" in intent:
                self._verify_migration_materialization(db, actor, intent)
            db.execute("UPDATE generation_materializations SET phase='materialized',manifest_sha256=? WHERE operation_id=?",
                       (evidence["manifest_sha256"], operation_id))
            db.execute("UPDATE operations SET status='materialized',evidence=? WHERE id=? AND status='uncertain'",
                       (canonical(evidence).decode(), operation_id))
            db.commit()
        return self.get(actor, operation_id)

    def finish_snapshot(self, actor: str, operation_id: str, evidence: dict) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT intent,status FROM operations WHERE id=? AND actor=?", (operation_id, actor)).fetchone()
            if row is None or row["status"] != "executing":
                raise ValueError("Snapshot is not executing")
            intent = json.loads(row["intent"])
            validate_intent(intent, self.allowed_services, self.installation_id, self.audience)
            if (intent["action"] != "generation_snapshot" or evidence.get("operation_id") != operation_id
                    or evidence.get("snapshot_contract_sha256") != intent["snapshot_contract_sha256"]
                    or evidence.get("fence_id") != intent["fence_id"] or evidence.get("cutover_authorized") is not False):
                raise ValueError("Snapshot evidence changed")
            fence = db.execute("SELECT status,digest FROM operations WHERE id=? AND actor=?", (intent["fence_id"], actor)).fetchone()
            claims = db.execute("SELECT service FROM service_claims WHERE operation_id=?", (intent["fence_id"],)).fetchall()
            if (fence is None or fence["status"] != "fenced" or fence["digest"] != intent["fence_digest"]
                    or sorted(item["service"] for item in claims) != intent["services"]):
                raise ValueError("Fence claims unavailable")
            updated = db.execute("UPDATE generation_snapshots SET status='captured' WHERE operation_id=? AND status='reserved'", (operation_id,))
            if updated.rowcount != 1:
                raise ValueError("Snapshot reservation unavailable")
            db.execute("UPDATE operations SET status='captured',evidence=? WHERE id=?", (canonical(evidence).decode(), operation_id))
            db.commit()
        return self.get(actor, operation_id)
