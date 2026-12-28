"""Bind a private v2 target to an independently staged legacy snapshot."""
import hashlib
import json
import re

from deployer import managed_generation_supervisor as supervisor
from deployer.management_config import owned_file
from deployer.management_generation_launch import _launch_environment
from deployer.management_generation_materialize import POLICY, _layout_sources, _load_manifest
from deployer.management_generation_snapshot import _DEVICE_IDENTITY, _EXT4_IDENTITY, _storage_protocol
from deployer.management_schema_observer import observe_schema
from deployer.management_storage_migration import _anchor, _observe_stopped, sha


def bind_target(manager, config, client, fence_id, snapshot_id, target_generation, bundle_id):
    services = manager._services(config, client)
    if (not client.storage_identity_adopt or _storage_protocol(config) != _DEVICE_IDENTITY
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", target_generation)
            or target_generation == config.generation.id):
        raise ValueError("Cross-protocol materialization unavailable")
    journal = manager.journal_factory(config)
    fence = journal.verify_fence_claim(client.id, fence_id, migration_only=True)
    snapshot = journal.verify_history(client.id, snapshot_id, "storage_migration_stage", {"captured"})
    intent, parent = snapshot["intent"], fence["intent"]
    contract = intent["snapshot_contract"]
    if (intent["fence_id"] != fence_id or intent["fence_sha256"] != fence["digest"]
            or intent["services"] != services or parent["services"] != services
            or intent["generation_id"] != config.generation.id
            or contract["stores"] != [store.model_dump() for store in config.snapshot_stores]
            or intent["attestation_id"] != parent["attestation_id"]
            or intent["attestation_sha256"] != parent["attestation_sha256"]
            or intent["anchor_sha256"] != parent["anchor_sha256"]):
        raise ValueError("Staged source binding changed")
    attestation = journal.get(client.id, parent["attestation_id"])
    anchor = _anchor(attestation["intent"]["preview"])
    if (attestation["digest"] != parent["attestation_sha256"] or sha(anchor) != parent["anchor_sha256"]
            or sha(_observe_stopped(config, anchor, remapped=True)) != parent["observation_sha256"]):
        raise ValueError("Fenced legacy source changed")
    evidence = json.loads(snapshot["evidence"])
    if (evidence["operation_id"] != snapshot_id or evidence["fence_id"] != fence_id
            or evidence["snapshot_contract_sha256"] != sha(contract)
            or evidence["cutover_authorized"] is not False
            or evidence["file_count"] + 1 > POLICY["max_files"]):
        raise ValueError("Staged snapshot receipt changed")
    manifest_root, manifest = _load_manifest(manager.identity.path, snapshot_id, evidence)
    if manifest.get("storage_identity_protocol") != _EXT4_IDENTITY:
        raise ValueError("Staged snapshot is not v2")
    schema = observe_schema(manifest_root / "state.sqlite3")
    release = supervisor._verify_target_release(config.installation_id, bundle_id, manager.identity.path.parent,
                                                schema_version=schema["user_version"])
    if (release.schema_effect != "none" or release.kind != "target" or release.bundle_id != bundle_id
            or release.installation_id != config.installation_id):
        raise ValueError("Cross-protocol target release changed")
    _launch_environment(release.image_id, release.target_version, None, _EXT4_IDENTITY)
    target = release.model_dump()
    plan = {"installation_id": config.installation_id, "source_generation": config.generation.id,
            "target_generation": target_generation, "release_identity": target,
            "source_snapshot_digest": snapshot["digest"], "source_fence_digest": fence["digest"],
            "storage_identity_protocol": _EXT4_IDENTITY, "cutover_authorized": False}
    trust = {"approver_public_key": config.approver_public_key,
             "release_public_key": config.release_public_key, "builder_public_key": config.builder_public_key}
    # The regular materializer consumes the same hashed contract fields for both lanes.
    snapshot["intent"] = intent | {"snapshot_contract_sha256": sha(contract)}
    return {"services": services, "fence": fence, "snapshot": snapshot, "manifest_root": manifest_root,
            "manifest": manifest, "sources": _layout_sources(config, manifest), "plan": plan,
            "binding": {"target_spec_sha256": sha(plan)}, "spec": plan, "target_identity": target,
            "version": schema["user_version"], "storage_identity_protocol": _EXT4_IDENTITY,
            "config_sha256": hashlib.sha256(owned_file(manager.identity.path, private=True, limit=65536)).hexdigest(),
            "baseline_identity": supervisor.baseline_release_identity(config.installation_id),
            "trust_sha256": sha(trust), "source_contract": contract,
            "source_store_identity_sha256": sha(contract["volume_identity"])}
