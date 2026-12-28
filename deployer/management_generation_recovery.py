"""Signed stop-only retirement and exact private source resume for one generation."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import Path

from deployer import managed_generation_supervisor as supervisor
from deployer.management_config import owned_file
from deployer.management_generation import contract_digest
from deployer.management_generation_launch import _environment, _net, _sha, _verify_volume_identity, launch_network
from deployer.management_journal import canonical, expected_decision

POLICIES = {
    "generation_target_retire": {"protocol": "lynewright.target-retire.v1", "effect": "stop-known-owned-api-mcp-only",
        "delete_containers": False, "delete_volumes": False, "delete_images": False,
        "replay": False, "source_resume": False},
    "generation_source_resume": {"protocol": "lynewright.source-resume.v1", "effect": "start-original-api-mcp-only",
        "database_restore": False, "ingress": "stays-stopped", "public_traffic_restored": False,
        "writers": "refuse", "readiness": "fresh-hmac-process-and-store-identity-only",
        "mcp_protocol_authenticated": False, "replay": False},
}
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_HEX = re.compile(r"[a-f0-9]{64}")
_GENERATION_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
_DEVICE_IDENTITY = "device-inode.v1"
_EXT4_IDENTITY = "lynewright.ext4-storage-object.v2"
# This predecessor rejected Podman's inert "none" marker after recording a created target.
_RETIRE_ONLY_LAUNCHERS = frozenset({"9c8dd9cd63ce6a55cb7b7fc5467c258fe2bd88764b59ae7909e0e7ecea8e79c0",
    # This predecessor required an address on a created, not-yet-started reachable target.
    "8516dc67634c43e956b8c53ffe41dae6e9f5c881f51479c9179390067f80ceaa"})
# Completed receipts from this predecessor remain readable, without authorizing another effect.
_RETIRE_HISTORY_RECOVERY = "586750ec3d0212aedc08103cfecc4639431c6f38c6a0dd44e72078edd2e01810"


def _trust_digest(config) -> str:
    return _sha(canonical({"approver_public_key": config.approver_public_key,
        "release_public_key": config.release_public_key, "builder_public_key": config.builder_public_key}))


def _source_members(config) -> dict:
    generation = config.generation
    members = {member.role: {"service_id": member.service_id, "container_id": member.container_id,
        "image_id": member.image_id, "runtime_sha256": member.runtime_sha256} for member in generation.members}
    if set(members) != {"ingress", "api", "mcp"}:
        raise ValueError("Source generation roles unavailable")
    release = generation.release_identity
    if (generation.profile != "managed-private-v1" or release is None
            or any(members[role]["image_id"] != release.image_id for role in ("api", "mcp"))):
        raise ValueError("Source release identity unavailable")
    return members


def _writer_permits(journal, installation, action, intent):
    """Retire and resume never act against the exclusive writer recorded by a signed cutover."""
    from deployer import management_data_compatibility as compat
    with journal._db() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='traffic_writers'").fetchone()
        writer = compat.current_writer(db, installation) if exists else None
    if writer is None:
        return
    if action == "generation_target_retire" and writer["generation"] == intent["target_generation"]:
        raise ValueError("Target is the current exclusive writer; use signed rollback first")
    if action == "generation_source_resume" and writer["generation"] != intent["source_generation"]:
        raise ValueError("Source is not the current exclusive writer")


class GenerationRecoveryManager:
    def __init__(self, identity, host, launches, journal_factory, *, source_health=None):
        self.identity, self.host, self.launches = identity, host, launches
        self.journal_factory, self.source_health = journal_factory, source_health or self._source_readiness

    def _journal(self, config):
        return self.journal_factory(config)

    def _authorize(self, config, client, action):
        grant = "generation_target_retire" if action == "generation_target_retire" else "generation_source_resume"
        members = _source_members(config)
        services = sorted(value["service_id"] for value in members.values())
        if (not getattr(client, grant, False) or not config.approver_public_key
                or not set(services) <= set(client.services)):
            raise ValueError("Generation recovery unavailable")
        return services, members

    def _bindings(self, config, client, launch_id, *, action, require_source_fenced=False,
                  readonly_retirement=False):
        source_members = _source_members(config)
        if (not config.approver_public_key
                or not set(value["service_id"] for value in source_members.values()) <= set(client.services)):
            raise ValueError("Generation recovery unavailable")
        journal = self._journal(config)
        launch = journal.verify_history(client.id, launch_id, "generation_launch",
            {"verified", "uncertain", "retiring", "retired"})
        intent = launch["intent"]
        claim = journal.get_generation_launch(launch_id)
        identity_protocol = getattr(config.generation, "storage_identity_protocol", None) or _DEVICE_IDENTITY
        cross_protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY) != identity_protocol
        if cross_protocol:
            materialization = journal.verify_history(client.id, intent["materialization_id"], "generation_materialize", {"materialized"})
            if (not client.storage_identity_adopt or identity_protocol != _DEVICE_IDENTITY
                    or intent.get("storage_identity_protocol") != _EXT4_IDENTITY
                    or "target_bundle_id" not in materialization["intent"]
                    or materialization["digest"] != intent["materialization_digest"]):
                raise ValueError("Cross-protocol recovery unavailable")
        if (intent["installation_id"] != config.installation_id or intent["audience"] != config.audience
                or intent["source_generation"] != config.generation.id
                or intent["source_generation_sha256"] != contract_digest(config)
                or intent["services"] != sorted(value["service_id"] for value in source_members.values())
                or intent["trust_sha256"] != _trust_digest(config)
                or intent["approver_public_key"] != config.approver_public_key
                or (intent["launcher_sha256"] != self.launches_source_sha()
                    and not (action == "generation_target_retire"
                             and intent["launcher_sha256"] in _RETIRE_ONLY_LAUNCHERS))):
            raise ValueError("Target launch binding changed")
        members = claim["resources"].get("members")
        if (not isinstance(members, dict) or not members or not set(members) <= {"api", "mcp"}
                or any(not isinstance(cid, str) or not _HEX.fullmatch(cid) for cid in members.values())
                or (claim["phase"] == "uncertain" and claim["resources"].get("uncertain_from_phase", "").startswith("creating_"))):
            raise ValueError("Target container identity uncertain")
        if launch["status"] == "retired" and claim["phase"] != "retired":
            raise ValueError("Target retirement receipt changed")
        if readonly_retirement and (action != "generation_target_retire" or require_source_fenced
                or launch["status"] != "retired" or claim["phase"] != "retired"):
            raise ValueError("Target retirement receipt changed")
        source = journal.verify_history(client.id, intent["fence_id"],
            "storage_migration_fence" if cross_protocol else "generation_fence",
            ({"fenced", "released"} if readonly_retirement else {"fenced"}) if cross_protocol
                else {"fenced", "resuming", "resumed"})
        if (source["digest"] != intent["fence_digest"]
                or source["intent"]["generation_sha256"] != intent["source_generation_sha256"]):
            raise ValueError("Source fence history changed")
        if require_source_fenced and source["status"] != "fenced":
            raise ValueError("Source is not held by its fence")
        if claim["materialization_id"] != intent["materialization_id"] or claim["target_generation"] != intent["target_generation"]:
            raise ValueError("Target launch claim changed")
        parent_resources = claim["resources"]
        if not isinstance(parent_resources.get("volumes"), dict) or set(parent_resources["volumes"]) != {"data", "packages"}:
            raise ValueError("Target store claim unavailable")
        _writer_permits(journal, config.installation_id, action, intent)
        return journal, launch, intent, claim, source_members, parent_resources

    def launches_source_sha(self):
        from deployer import management_generation_launch
        return management_generation_launch._SOURCE

    def _observe_retirement_source(self, config, client, bound):
        journal, _, intent, _, _, _ = bound
        if intent.get("storage_identity_protocol", _DEVICE_IDENTITY) != (
                getattr(config.generation, "storage_identity_protocol", None) or _DEVICE_IDENTITY):
            parent = journal.verify_history(client.id, intent["materialization_id"], "generation_materialize", {"materialized"})
            self.launches.materializer._bound(config, client, parent["intent"])
        elif any(member["running"] for member in self.host.observe(config)["members"].values()):
            raise ValueError("Source fence is not currently held")

    def _observe_target(self, config, client, bound, *, require_stopped=False):
        journal, launch, intent, claim, _, resources = bound
        materialization = journal.verify_history(client.id, intent["materialization_id"], "generation_materialize", {"materialized"})
        if (materialization["digest"] != intent["materialization_digest"]
                or materialization["intent"]["target_generation"] != intent["target_generation"]
                or materialization["intent"]["fence_digest"] != intent["fence_digest"]
                or materialization["intent"].get("storage_identity_protocol", _DEVICE_IDENTITY)
                    != intent.get("storage_identity_protocol", _DEVICE_IDENTITY)):
            raise ValueError("Target materialization history changed")
        path = self.identity.path.parent / "target-state-materializations" / intent["materialization_id"] / "manifest.json"
        raw = owned_file(path, private=True, limit=2097152)
        if _sha(raw) != intent["manifest_sha256"]:
            raise ValueError("Target manifest changed")
        manifest = json.loads(raw)
        labels = supervisor._labels(config.installation_id, intent["target_generation"], materialization["intent"]["nonce"][:32])
        volumes = {}
        identity_protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
        if manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != identity_protocol:
            raise ValueError("Target manifest storage protocol changed")
        for role, resource in resources["volumes"].items():
            item = next((entry for entry in manifest["volumes"] if entry["role"] == role), None)
            if (item is None or item["name"] != resource.get("name")
                    or item["identity_sha256"] != resource.get("identity_sha256")
                    or item.get("identity_protocol", _DEVICE_IDENTITY) != identity_protocol
                    or resource.get("identity_protocol", _DEVICE_IDENTITY) != identity_protocol):
                raise ValueError("Target volume binding changed")
            if identity_protocol == 'device-inode.v1':
                volumes[role] = self.launches.materializer.host.resolve(item["name"], labels, item["identity_sha256"])
            else:
                volumes[role] = self.launches.materializer.host.resolve(
                    item["name"], labels, item["identity_sha256"], identity_protocol)
        private = supervisor._configuration(supervisor._identity(config.installation_id, intent["source_generation"])[1],
                                            config.installation_id)[2]
        expected_env = _environment(intent["image_id"], intent["expected_version"], private, identity_protocol)
        observed = {}
        for role, cid in claim["resources"]["members"].items():
            value = self.launches.runtime.inspect(cid, installation=config.installation_id,
                generation=intent["target_generation"], operation_id=intent["id"], role=role,
                image_id=intent["image_id"], volumes=volumes, expected_env=expected_env,
                **_net(launch_network(config.installation_id, intent, claim["resources"])))
            observed[role] = {"container_id": cid, "running": value["running"]}
        self.launches.runtime.assert_no_consumers(volumes, set(claim["resources"]["members"].values()))
        if identity_protocol == _EXT4_IDENTITY:
            _verify_volume_identity(self.launches.materializer.host, volumes, manifest, identity_protocol)
        if require_stopped and any(item["running"] for item in observed.values()):
            raise ValueError("Target is not stopped")
        return {"members": observed, "resources": resources, "volumes": volumes}

    def _current(self, token, action, launch_id, *, own_operation_id=None):
        config, client = self.identity.authenticate(token)
        bound = self._bindings(config, client, launch_id, action=action,
                               require_source_fenced=action == "generation_target_retire")
        if own_operation_id is not None:
            own = self._journal(config).verify_approval(client.id, own_operation_id, status="executing")
            self._verify_action(config, client, own, action)
        if action == "generation_source_resume" and own_operation_id is not None:
            recovery = self._journal(config).get_generation_recovery(bound[2]["target_generation"])
            if recovery["resume_id"] != own_operation_id or recovery["phase"] in {"target_stopped", "source_resumed"}:
                raise ValueError("Source resume claim unavailable")
        return config, client, bound

    def prepare_retire(self, config, client, launch_id):
        services, source_members = self._authorize(config, client, "generation_target_retire")
        bound = self._bindings(config, client, launch_id, action="generation_target_retire", require_source_fenced=True)
        journal, launch, parent, claim, _, resources = bound
        self._observe_retirement_source(config, client, bound)
        target = self._observe_target(config, client, bound)
        raw_config = owned_file(self.identity.path, private=True, limit=65536)
        intent = self._intent(config, client, "generation_target_retire", services, source_members, parent, claim, resources, raw_config)
        intent["id"] = secrets.token_hex(16)
        intent["nonce"] = secrets.token_hex(32)
        intent["expires_at"] = int(time.time()) + 300
        record = journal.create(client.id, intent)
        return record | {"policy": POLICIES[intent["action"]], "observation": target["members"], "evidence_limit": 8192}

    def prepare_resume(self, config, client, launch_id, retire_id):
        services, source_members = self._authorize(config, client, "generation_source_resume")
        bound = self._bindings(config, client, launch_id, action="generation_source_resume", require_source_fenced=True)
        journal, launch, parent, claim, _, resources = bound
        if parent.get("storage_identity_protocol", _DEVICE_IDENTITY) != (
                getattr(config.generation, "storage_identity_protocol", None) or _DEVICE_IDENTITY):
            raise ValueError("Cross-protocol recovery supports target retirement only")
        retire = journal.verify_history(client.id, retire_id, "generation_target_retire", {"verified"})
        if (retire["intent"]["parent_launch_id"] != launch_id or retire["intent"]["target_generation"] != parent["target_generation"]
                or retire["intent"]["target_members"] != claim["resources"]["members"]):
            raise ValueError("Verified target stop receipt unavailable")
        target = self._observe_target(config, client, bound, require_stopped=True)
        source = self.host.observe(config)
        if (any(member["running"] for member in source["members"].values())
                or any(member.get("role") == "writer" for member in source["members"].values())):
            raise ValueError("Source generation is not safely fenced")
        raw_config = owned_file(self.identity.path, private=True, limit=65536)
        intent = self._intent(config, client, "generation_source_resume", services, source_members, parent, claim, resources, raw_config)
        intent.update({"target_retire_id": retire_id, "target_retire_digest": retire["digest"],
            "id": secrets.token_hex(16), "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300})
        record = journal.create(client.id, intent)
        return record | {"policy": POLICIES[intent["action"]], "target_stop": target["members"],
                         "source_members": source_members, "public_traffic_restored": False}

    def _intent(self, config, client, action, services, source_members, parent, claim, resources, raw_config):
        recovery = {"policy": POLICIES[action],
                    "parent_launch_id": parent["id"], "parent_launch_digest": _sha(canonical(parent)),
                    "parent_resources_sha256": _sha(canonical(resources)),
                    "target_generation": parent["target_generation"],
                    "target_members": claim["resources"]["members"],
                    "source_generation": parent["source_generation"],
                    "source_generation_sha256": parent["source_generation_sha256"],
                    "source_members": source_members, "fence_id": parent["fence_id"],
                    "fence_digest": parent["fence_digest"],
                    "policy_sha256": _sha(canonical(POLICIES[action])), "recovery_sha256": _SOURCE,
                    "config_sha256": _sha(raw_config), "trust_sha256": _trust_digest(config),
                    "approver_public_key": config.approver_public_key}
        identity_protocol = parent.get("storage_identity_protocol", _DEVICE_IDENTITY)
        if identity_protocol == _EXT4_IDENTITY:
            recovery["storage_identity_protocol"] = _EXT4_IDENTITY
        return {"id": "", "actor": client.id, "action": action, "services": services,
            "release_digest": parent["release_digest"], "rollback_digest": parent["rollback_digest"],
            "expected_version": parent["expected_version"], "installation_id": config.installation_id,
            "audience": config.audience, "nonce": "0" * 64, "expires_at": int(time.time()) + 300, **recovery}

    def _verify_action(self, config, client, record, action, *, require_fresh=True, readonly=False):
        intent = record["intent"]
        if hashlib.sha256(canonical(intent)).hexdigest() != record["digest"]:
            raise ValueError("Recovery intent changed")
        if record["status"] != "pending":
            if record["status"] not in {"approved", "executing", "uncertain", "verified"}:
                raise ValueError("Recovery operation unavailable")
            self._journal(config).verify_history(client.id, intent["id"], action, {record["status"]})
        self._authorize(config, client, action)
        readonly_retirement = readonly and action == "generation_target_retire" and record["status"] == "verified"
        if (intent["action"] != action or intent["actor"] != client.id
                or (require_fresh and intent["expires_at"] <= time.time())
                or intent["approver_public_key"] != config.approver_public_key
                or (intent["recovery_sha256"] != _SOURCE
                    and not (readonly_retirement and intent["recovery_sha256"] == _RETIRE_HISTORY_RECOVERY))
                or _sha(Path(__file__).read_bytes()) != _SOURCE
                or intent["policy"] != POLICIES[action] or intent["policy_sha256"] != _sha(canonical(POLICIES[action]))
                or intent["config_sha256"] != _sha(owned_file(self.identity.path, private=True, limit=65536))
                or intent["trust_sha256"] != _trust_digest(config)
                or (action == "generation_source_resume" and intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
                    != (getattr(config.generation, "storage_identity_protocol", None) or _DEVICE_IDENTITY))
                or intent["source_generation_sha256"] != contract_digest(config)):
            raise ValueError("Recovery authorization changed")
        bound = self._bindings(config, client, intent["parent_launch_id"], action=action,
                               require_source_fenced=False, readonly_retirement=readonly_retirement)
        _, parent_record, parent, claim, source_members, resources = bound
        if (parent_record["digest"] != intent["parent_launch_digest"]
                or _sha(canonical(resources)) != intent["parent_resources_sha256"]
                or parent["target_generation"] != intent["target_generation"]
                or parent["source_generation"] != intent["source_generation"]
                or parent["fence_id"] != intent["fence_id"] or parent["fence_digest"] != intent["fence_digest"]
                or parent.get("storage_identity_protocol") != intent.get("storage_identity_protocol")
                or source_members != intent["source_members"] or claim["resources"]["members"] != intent["target_members"]):
            raise ValueError("Recovery resource binding changed")
        if action == "generation_source_resume":
            retire = self._journal(config).verify_history(client.id, intent["target_retire_id"], "generation_target_retire", {"verified"})
            retire_evidence = json.loads(retire["evidence"])
            if (retire["digest"] != intent["target_retire_digest"]
                    or retire["intent"]["parent_launch_id"] != intent["parent_launch_id"]
                    or retire["intent"]["target_members"] != intent["target_members"]
                    or retire_evidence.get("target_stopped_verified") is not True
                    or retire_evidence.get("resources") != resources
                    or retire_evidence.get("members") != {role: {"container_id": cid, "running": False}
                        for role, cid in intent["target_members"].items()}):
                raise ValueError("Target stop approval changed")
        return bound

    def decide(self, token, action, operation_id, choice, signature_hex):
        config, client = self.identity.authenticate(token)
        if action not in POLICIES or not re.fullmatch(r"[a-f0-9]{128}", signature_hex):
            raise ValueError("Recovery decision unavailable")
        self._authorize(config, client, action)
        record = self._journal(config).get(client.id, operation_id)
        if record["status"] != "pending" or record["intent"].get("action") != action:
            raise ValueError("Recovery decision unavailable")
        self._verify_action(config, client, record, action)
        decision = expected_decision(record["intent"], record["digest"], choice)
        if choice not in {"approve", "refuse", "cancel"}:
            raise ValueError("Recovery decision unavailable")
        return self._journal(config).decide(client.id, operation_id, decision, bytes.fromhex(signature_hex))

    def get(self, config, client, operation_id, action):
        record = self._journal(config).get(client.id, operation_id)
        bound = self._verify_action(config, client, record, action, require_fresh=False, readonly=True)
        target = self._observe_target(config, client, bound,
            require_stopped=action == "generation_target_retire" and record["status"] == "verified")
        return record | {"policy": POLICIES[action], "target_members": target["members"],
                         "replay_forbidden": record["status"] in {"executing", "uncertain", "verified"}}

    def _current_target_stop(self, config, client, bound):
        target = self._observe_target(config, client, bound, require_stopped=True)
        recovery = self._journal(config).get_generation_recovery(bound[2]["target_generation"])
        if recovery["phase"] not in {"source_resuming", "starting_api", "started_api", "starting_mcp", "started_mcp", "health_check", "source_resumed"}:
            raise ValueError("Target stop claim changed")
        return target

    def apply(self, token, operation_id, expected_action=None):
        config, client = self.identity.authenticate(token)
        record = self._journal(config).get(client.id, operation_id)
        intent = record["intent"]
        action = intent.get("action")
        if action not in POLICIES or (expected_action is not None and expected_action != action):
            raise ValueError("Recovery operation unavailable")
        bound = self._verify_action(config, client, record, action)
        journal = self._journal(config)
        target = self._observe_target(config, client, bound, require_stopped=action == "generation_source_resume")
        resources = bound[5]
        claim = (journal.claim_generation_retire(client.id, operation_id, resources) if action == "generation_target_retire"
                 else journal.claim_generation_resume(client.id, operation_id, resources))
        if claim["status"] != "executing":
            return claim
        try:
            if action == "generation_target_retire":
                return self._retire(token, operation_id, intent, bound, target)
            return self._resume(token, operation_id, intent, bound)
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    def _retire(self, token, operation_id, intent, bound, before):
        config, _ = self.identity.authenticate(token)
        journal = self._journal(config)
        members = intent["target_members"]
        observed = before["members"]
        for role in ("api", "mcp"):
            if role not in members:
                continue
            config, client, bound = self._current(token, "generation_target_retire", intent["parent_launch_id"], own_operation_id=operation_id)
            fresh = self._observe_target(config, client, bound)
            self._observe_retirement_source(config, client, bound)
            self._current(token, "generation_target_retire", intent["parent_launch_id"], own_operation_id=operation_id)
            if fresh["members"].get(role, {}).get("container_id") != members[role]:
                raise ValueError("Target identity changed")
            if fresh["members"][role]["running"]:
                journal.update_generation_recovery(client.id, operation_id, "stopping_" + role, bound[5])
                supervisor._run(["stop", "--time=30", members[role]], timeout=40)
            fresh = self._observe_target(config, client, bound)
            if fresh["members"][role]["running"]:
                raise ValueError("Target stop unverified")
            self._current(token, "generation_target_retire", intent["parent_launch_id"], own_operation_id=operation_id)
            journal.update_generation_recovery(client.id, operation_id, "stopped_" + role, bound[5])
            observed = fresh["members"]
        evidence = {"target_generation": intent["target_generation"], "members": observed,
                    "resources": bound[5], "target_stopped_verified": True,
                    "stores_retained": True, "images_retained": True, "data_restored": False}
        return journal.finish_generation_retire(intent["actor"], operation_id, evidence)

    def _resume(self, token, operation_id, intent, bound):
        config, _ = self.identity.authenticate(token)
        journal = self._journal(config)
        started = []
        for role in ("api", "mcp"):
            config, client, bound = self._current(token, "generation_source_resume", intent["parent_launch_id"], own_operation_id=operation_id)
            self._current_target_stop(config, client, bound)
            observation = self.host.observe(config)
            if observation["members"].get(intent["source_members"][role]["container_id"], {}).get("running"):
                raise ValueError("Source process was running before authorized resume")
            journal.update_generation_recovery(client.id, operation_id, "starting_" + role,
                {"target_members": intent["target_members"], "started": started})
            self._current(token, "generation_source_resume", intent["parent_launch_id"], own_operation_id=operation_id)
            self._current_target_stop(config, client, bound)
            observation = self.host.observe(config)
            if (observation["members"].get(intent["source_members"][role]["container_id"], {}).get("running")
                    or observation["members"][intent["source_members"]["ingress"]["container_id"]]["running"]):
                raise ValueError("Source state changed before start")
            self._current(token, "generation_source_resume", intent["parent_launch_id"], own_operation_id=operation_id)
            supervisor._run(["start", intent["source_members"][role]["container_id"]], timeout=40)
            observation = self.host.observe(config)
            ingress_id = intent["source_members"]["ingress"]["container_id"]
            if (observation["members"].get(intent["source_members"][role]["container_id"], {}).get("running") is not True
                    or observation["members"][ingress_id]["running"]):
                raise ValueError("Private source start unverified")
            started.append(role)
            journal.update_generation_recovery(client.id, operation_id, "started_" + role,
                {"target_members": intent["target_members"], "started": started})
        config, client, bound = self._current(token, "generation_source_resume", intent["parent_launch_id"], own_operation_id=operation_id)
        self._current_target_stop(config, client, bound)
        journal.update_generation_recovery(client.id, operation_id, "health_check",
            {"target_members": intent["target_members"], "started": started})
        health = self.source_health(config.installation_id, config.generation.id)
        observation = self.host.observe(config)
        config, client, bound = self._current(token, "generation_source_resume", intent["parent_launch_id"], own_operation_id=operation_id)
        self._current_target_stop(config, client, bound)
        ingress_id = intent["source_members"]["ingress"]["container_id"]
        if (health.get("status") != "identity_verified" or health.get("mcp_authenticated") is not False
                or observation["members"][ingress_id]["running"]
                or not all(observation["members"][intent["source_members"][role]["container_id"]]["running"]
                           for role in ("api", "mcp"))):
            raise ValueError("Private source health is not verified")
        evidence = self._resume_evidence(intent, health)
        return journal.finish_generation_resume(client.id, operation_id, evidence)

    @staticmethod
    def _resume_evidence(intent, health):
        return {"source_generation": intent["source_generation"],
            "members": {role: {"container_id": value["container_id"], "running": role != "ingress"}
                        for role, value in intent["source_members"].items()},
            "health": "identity_verified", "mcp_authenticated": False,
            "database_identity_sha256": health["database_identity_sha256"],
            "stores_sha256": health["stores_sha256"], "ingress_running": False,
            "public_traffic_restored": False, "database_restored": False}

    def reconcile(self, token, operation_id, action):
        config, client = self.identity.authenticate(token)
        record = self._journal(config).get(client.id, operation_id)
        if record["status"] != "uncertain" or record["intent"].get("action") != action:
            raise ValueError("Recovery is not uncertain")
        intent = record["intent"]
        bound = self._verify_action(config, client, record, action, require_fresh=False)
        journal = self._journal(config)
        target = self._observe_target(config, client, bound)
        if any(member["running"] for member in target["members"].values()):
            return record | {"claim_held": True, "replay_forbidden": True, "target_members": target["members"]}
        if action == "generation_target_retire":
            evidence = {"target_generation": intent["target_generation"], "members": target["members"],
                "resources": bound[5], "target_stopped_verified": True,
                "stores_retained": True, "images_retained": True, "data_restored": False}
            return journal.finish_generation_retire(client.id, operation_id, evidence, reconcile=True)
        recovery = journal.get_generation_recovery(intent["target_generation"])
        if recovery["resume_id"] != operation_id:
            raise ValueError("Source resume claim unavailable")
        observation = self.host.observe(config)
        ingress_id = intent["source_members"]["ingress"]["container_id"]
        if (observation["members"][ingress_id]["running"]
                or not all(observation["members"].get(intent["source_members"][role]["container_id"], {}).get("running")
                           for role in ("api", "mcp"))):
            return record | {"claim_held": True, "replay_forbidden": True, "target_stopped": True}
        health = self.source_health(config.installation_id, config.generation.id)
        if health.get("status") != "identity_verified" or health.get("mcp_authenticated") is not False:
            return record | {"claim_held": True, "replay_forbidden": True, "target_stopped": True}
        config, client = self.identity.authenticate(token)
        self._verify_action(config, client, record, action, require_fresh=False)
        bound = self._bindings(config, client, intent["parent_launch_id"], action=action, require_source_fenced=False)
        self._observe_target(config, client, bound, require_stopped=True)
        evidence = self._resume_evidence(intent, health)
        return journal.finish_generation_resume(client.id, operation_id, evidence, reconcile=True)

    def verify(self, config, client, operation_id, action):
        record = self._journal(config).verify_history(client.id, operation_id, action, {"verified"})
        bound = self._verify_action(config, client, record, action, require_fresh=False, readonly=True)
        target = self._observe_target(config, client, bound, require_stopped=True)
        evidence = {"target_stopped_verified": True, "target_members": target["members"]}
        if action == "generation_source_resume":
            observation = self.host.observe(config)
            health = self.source_health(config.installation_id, config.generation.id)
            intent = record["intent"]
            ingress_id = intent["source_members"]["ingress"]["container_id"]
            if (observation["members"][ingress_id]["running"]
                    or not all(observation["members"].get(intent["source_members"][role]["container_id"], {}).get("running")
                               for role in ("api", "mcp"))
                    or health.get("status") != "identity_verified" or health.get("mcp_authenticated") is not False):
                raise ValueError("Private source verification unavailable")
            evidence["source_health"] = {"status": "identity_verified", "mcp_authenticated": False,
                "database_identity_sha256": health["database_identity_sha256"],
                "stores_sha256": health["stores_sha256"]}
            evidence["public_traffic_restored"] = False
        return record | evidence | {"public_traffic_restored": False, "replay_forbidden": True}

    def _source_readiness(self, installation, generation):
        registration, root = supervisor._identity(installation, generation)
        with supervisor._journal(root, create=False) as db:
            row = db.execute("SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?",
                             (installation, generation)).fetchone()
        if row is None or row[0] != "running":
            raise ValueError("Source readiness unavailable")
        binding, resources = json.loads(row[1]), json.loads(row[2])
        config = self.identity.configuration()
        if config.installation_id != installation or config.generation.id != generation:
            raise ValueError("Source generation changed")
        if binding["registration"] != registration or binding["supervisor_sha256"] != supervisor._SOURCE:
            raise ValueError("Source binding changed")
        _, digest, private = supervisor._configuration(root, installation)
        if binding["config_sha256"] != digest:
            raise ValueError("Source config changed")
        identity_protocol = supervisor._storage_protocol(registration)
        if (binding.get('storage_identity_protocol', 'device-inode.v1') != identity_protocol
                or (getattr(config.generation, 'storage_identity_protocol', None) or 'device-inode.v1') != identity_protocol):
            raise ValueError("Source storage identity protocol changed")
        expected = supervisor._guard(installation, generation, registration, root, digest)
        before = supervisor._observe(registration, resources,
            supervisor._labels(installation, generation, binding["nonce"]), expected, identity_protocol)
        source_before = self.host.observe(config)
        ingress_id = _source_members(config)["ingress"]["container_id"]
        if (source_before["members"][ingress_id]["running"] is not False
                or not all(before.get(role, {}).get("running") is True for role in ("api", "mcp"))):
            raise ValueError("Private source processes unavailable")
        from deployer.management_generation_launch import _store_identities
        labels = supervisor._labels(installation, generation, binding["nonce"])
        if identity_protocol == 'device-inode.v1':
            data_path = Path(supervisor._observe_volume(resources["data"], labels, resources["data_identity"])[0])
            packages_path = Path(supervisor._observe_volume(resources["packages"], labels, resources["packages_identity"])[0])
        else:
            data_path = Path(supervisor._observe_volume(resources["data"], labels, resources["data_identity"],
                                                        identity_protocol=identity_protocol)[0])
            packages_path = Path(supervisor._observe_volume(resources["packages"], labels, resources["packages_identity"],
                                                            identity_protocol=identity_protocol)[0])
        stores = {"data": {"path": data_path}, "packages": {"path": packages_path}}
        expected_state = (_store_identities(stores) if identity_protocol == _DEVICE_IDENTITY
                          else _store_identities(stores, identity_protocol))
        evidence = []
        for role in ("api", "mcp"):
            nonce = secrets.token_hex(32)
            value = self.launches.runtime.readiness(resources[role], role,
                private["LYNEWRIGHT_MANAGED_READINESS_KEY"], nonce,
                *((identity_protocol,) if identity_protocol == _EXT4_IDENTITY else ()))
            if (not isinstance(value, dict) or value.get("role") != role or value.get("identity_probe") is not True
                    or any(not isinstance(value.get(key), str) or not _HEX.fullmatch(value[key])
                           for key in ("database_identity_sha256", "stores_sha256"))
                    or any(value[key] != expected_state[key] for key in expected_state)):
                raise ValueError("Source readiness unverified")
            evidence.append((value["database_identity_sha256"], value["stores_sha256"]))
            if (supervisor._guard(installation, generation, registration, root, digest) != expected
                    or supervisor._observe(registration, resources,
                        supervisor._labels(installation, generation, binding["nonce"]), expected, identity_protocol) != before
                    or self.host.observe(config) != source_before
                    or (_store_identities(stores) if identity_protocol == _DEVICE_IDENTITY
                        else _store_identities(stores, identity_protocol)) != expected_state):
                raise ValueError("Source changed during readiness")
        if (evidence[0] != evidence[1]
                or expected_state != {"database_identity_sha256": evidence[0][0], "stores_sha256": evidence[0][1]}):
            raise ValueError("Source stores differ")
        return {"status": "identity_verified", "mcp_authenticated": False,
                "database_identity_sha256": evidence[0][0], "stores_sha256": evidence[0][1]}
