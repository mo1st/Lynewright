"""Fence one registered rootless container generation; never resume or cut over.

The receipt covers this rootless account's observed container consumers only.
It does not prove absence of host processes or authorize state restoration.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import secrets
import time
import stat

from deployer.management_candidate_launcher import _command
from deployer.management_config import ManagementConfig
from deployer.management_journal import canonical


POLICY = {"protocol": "lynewright.generation-fence.v1", "stop_order": "ingress-then-writers",
          "grace_seconds": 30, "command_timeout_seconds": 40,
          "inflight": "graceful termination followed by forced stop after grace",
          "resume": "never", "scope": "registered-rootless-container-consumers",
          "cutover_authorized": False}
_ADAPTER_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def contract_value(config: ManagementConfig) -> dict:
    if config.generation is None or config.approver_public_key is None:
        raise ValueError("Generation fence unavailable")
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _ADAPTER_SHA256:
        raise ValueError("Generation adapter changed; restart required")
    return {"installation": config.installation_id, "audience": config.audience,
        "generation": config.generation.model_dump(), "approver": config.approver_public_key,
        "services": [s.model_dump() for s in config.services if s.id in {m.service_id for m in config.generation.members}],
        "policy": POLICY, "adapter_sha256": _ADAPTER_SHA256}


def contract_digest(config: ManagementConfig) -> str:
    return hashlib.sha256(canonical(contract_value(config))).hexdigest()


def runtime_digest(container: dict) -> str:
    return hashlib.sha256(canonical({"Config": container["Config"], "HostConfig": container["HostConfig"],
                                    "Mounts": container["Mounts"],
                                    "networks": sorted(container["NetworkSettings"]["Networks"])})).hexdigest()


def _json(args: list[str]):
    result = _command(args)
    if result.returncode or not isinstance(result.stdout, bytes) or len(result.stdout) > 4 * 1024 * 1024:
        raise ValueError("Generation observation unavailable")
    try:
        return json.loads(result.stdout)
    except (ValueError, TypeError):
        raise ValueError("Generation observation unavailable") from None


def _require_operator() -> None:
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("Generation observation requires non-root Linux")


def _known_network_peer(container, config, mountpoints) -> bool:
    if config.generation.profile != "managed-private-v1":
        return False
    from contextlib import closing
    from deployer import managed_generation_supervisor as supervisor
    registration, root = supervisor._identity(config.installation_id, config.generation.id)
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute("SELECT resources FROM generations WHERE installation=? AND generation=?",
                         (config.installation_id, config.generation.id)).fetchone()
    if row is None:
        return False
    return supervisor.known_network_peer(container, config.installation_id, config.generation.id,
                                         json.loads(row[0]), mountpoints.values())


class GenerationHost:
    def _verify_managed(self, config: ManagementConfig) -> None:
        from deployer import managed_generation_supervisor
        managed_generation_supervisor.verify_management_generation(config)

    def observe(self, config: ManagementConfig, *, include_paths: bool = False) -> dict:
        _require_operator()
        if config.generation is None:
            raise ValueError("Generation unavailable")
        generation = config.generation
        if generation.profile == "managed-private-v1":
            self._verify_managed(config)
        try:
            facts = _json(["info", "--format=json"])
            if facts["host"]["security"]["rootless"] is not True:
                raise ValueError("Rootless runtime required")
            listed = _command(["ps", "--all", "--quiet", "--no-trunc"])
            if listed.returncode or len(listed.stdout) > 16384:
                raise ValueError("Container inventory unavailable")
            ids = listed.stdout.decode("ascii").split()
            if (not ids or len(ids) > 128 or len(set(ids)) != len(ids)
                    or any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in ids)):
                raise ValueError("Container inventory unavailable")
            containers = _json(["container", "inspect", "--format=json", *sorted(ids)])
            if not isinstance(containers, list) or {c["Id"] for c in containers} != set(ids) or len(containers) != len(ids):
                raise ValueError("Container inventory changed")
            volumes = _json(["volume", "inspect", "--format=json", *sorted(generation.volumes)])
            if not isinstance(volumes, list) or {v["Name"] for v in volumes} != set(generation.volumes) or len(volumes) != len(generation.volumes):
                raise ValueError("Volume inventory unavailable")
            mountpoints = {}
            for volume in volumes:
                labels = volume.get("Labels") or {}
                if (volume["Driver"] != "local" or volume.get("Options") not in (None, {})
                        or labels.get("lynewright.installation") != config.installation_id
                        or labels.get("lynewright.generation") != generation.id):
                    raise ValueError("Volume ownership unverified")
                path = Path(volume["Mountpoint"])
                if not path.is_absolute() or path.resolve() != path:
                    raise ValueError("Volume ownership unverified")
                if not path.is_dir():
                    raise ValueError("Volume ownership unverified")
                if os.name == "posix":
                    for directory in (path, *path.parents):
                        info = directory.stat()
                        if (info.st_uid not in {0, os.getuid()}
                                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                            raise ValueError("Volume ownership unverified")
                    info = path.stat()
                    if info.st_uid != os.getuid() or info.st_mode & 0o077:
                        raise ValueError("Volume ownership unverified")
                mountpoints[volume["Name"]] = str(path)
            expected = {m.container_id: m for m in generation.members}
            found = {}
            for container in containers:
                cid = container["Id"]
                mounts = container["Mounts"]
                networks = container["NetworkSettings"]["Networks"]
                labels = container["Config"].get("Labels") or {}
                host = container["HostConfig"]
                mode = host.get("NetworkMode")
                if (not isinstance(mounts, list) or not isinstance(networks, dict)
                        or not isinstance(mode, str) or not mode
                        or mode in {"host", "container", "pod", "ns"}
                        or mode.startswith(("container:", "pod:", "ns:", "service:"))):
                    raise ValueError("Container network relationship unobservable")
                for mount in mounts:
                    if not isinstance(mount, dict) or mount.get("Type") not in {"bind", "volume", "tmpfs"}:
                        raise ValueError("Container store relationship unobservable")
                    if mount["Type"] in {"bind", "volume"}:
                        source = mount.get("Source")
                        if (not isinstance(source, str) or not source or not Path(source).is_absolute()
                                or Path(source).resolve() != Path(source)):
                            raise ValueError("Container store relationship unobservable")
                def overlaps_store(mount):
                    if mount.get("Name") in mountpoints:
                        return True
                    source = mount.get("Source")
                    if not isinstance(source, str) or not source:
                        return False
                    source_path = Path(source)
                    return any(source_path == Path(target) or source_path in Path(target).parents
                               or Path(target) in source_path.parents for target in mountpoints.values())
                touches = (labels.get("lynewright.generation") == generation.id
                    or bool(set(networks) & set(generation.networks))
                    or any(overlaps_store(mount) for mount in mounts))
                if cid not in expected:
                    if touches and not (set(networks) <= set(generation.networks)
                                        and not any(overlaps_store(mount) for mount in mounts)
                                        and labels.get("lynewright.generation") != generation.id
                                        and _known_network_peer(container, config, mountpoints)):
                        raise ValueError("Unregistered generation consumer")
                    continue
                member = expected[cid]
                if (labels.get("lynewright.installation") != config.installation_id
                        or labels.get("lynewright.generation") != generation.id
                        or labels.get("lynewright.role") != member.role
                        or labels.get("lynewright.service") != member.service_id
                        or str(container["Image"]).removeprefix("sha256:") != member.image_id.removeprefix("sha256:")
                        or runtime_digest(container) != member.runtime_sha256
                        or set(networks) != set(generation.networks)
                        or host.get("NetworkMode") not in {"bridge", *generation.networks}
                        or host.get("Privileged") is not False or host.get("AutoRemove") is not False
                        or host.get("PublishAllPorts") is not False
                        or (host.get("RestartPolicy") or {}).get("Name") not in {"no", ""}
                        or (member.role != "ingress" and host.get("PortBindings") not in (None, {}))):
                    raise ValueError("Generation runtime changed")
                ingress_state = None
                if member.role == "ingress" and generation.profile == "managed-private-v1":
                    from deployer import managed_ingress_launcher
                    ingress_state = managed_ingress_launcher.verify_generation_member(
                        config.installation_id, generation.id, container)
                names = []
                for mount in mounts:
                    name = mount.get("Name")
                    if (mount.get("Type") != "volume" or name not in mountpoints
                            or mount.get("Source") != mountpoints[name] or mount.get("RW") is not True
                            or mount.get("Destination") not in {"/data", "/packages"}):
                        raise ValueError("Unaccounted generation store")
                    names.append(name)
                if ((member.role == "ingress" and mounts)
                        or (member.role != "ingress" and set(names) != set(generation.volumes))):
                    raise ValueError("Generation store inventory changed")
                state = container["State"]
                if state.get("Paused") is not False or state.get("Restarting") is not False:
                    raise ValueError("Generation state ambiguous")
                running = state.get("Running")
                if (type(running) is not bool or type(state.get("Pid")) is not int
                        or (not running and state["Pid"] != 0) or (running and state["Pid"] <= 0)):
                    raise ValueError("Generation state ambiguous")
                found[cid] = {"service_id": member.service_id, "role": member.role, "running": running}
                if ingress_state is not None:
                    found[cid].update(ingress_state)
            if set(found) != set(expected):
                raise ValueError("Generation member unavailable")
            relisted = _command(["ps", "--all", "--quiet", "--no-trunc"])
            if relisted.returncode or len(relisted.stdout) > 16384 or set(relisted.stdout.decode("ascii").split()) != set(ids):
                raise ValueError("Container inventory changed")
            result = {"generation_id": generation.id, "members": found,
                      "contract_sha256": contract_digest(config), "scope": POLICY["scope"], "cutover_authorized": False}
            if include_paths:
                result["_volume_paths"] = mountpoints
            return result
        except (KeyError, TypeError, UnicodeError, OSError):
            raise ValueError("Generation observation unverified") from None

    def stop(self, container_id: str) -> None:
        _require_operator()
        if not re.fullmatch(r"[a-f0-9]{64}", container_id):
            raise ValueError("Invalid generation member")
        if _command(["stop", "--time=30", container_id], timeout=40).returncode:
            raise ValueError("Generation stop unverified")


class GenerationManager:
    def __init__(self, identity, host: GenerationHost, journal_factory):
        self.identity, self.host, self.journal_factory = identity, host, journal_factory

    def authorize(self, config, client, intent=None):
        generation = config.generation
        if (generation is None or not client.generation_fence or config.approver_public_key is None
                or not {m.service_id for m in generation.members} <= set(client.services)):
            raise ValueError("Generation fence unavailable")
        if intent is not None and (intent.get("action") != "generation_fence" or intent["actor"] != client.id
                or intent["generation_id"] != generation.id or intent["generation_sha256"] != contract_digest(config)
                or intent["services"] != sorted(m.service_id for m in generation.members)):
            raise ValueError("Generation fence binding changed")
        return generation

    def prepare(self, config, client):
        generation = self.authorize(config, client)
        observation = self.host.observe(config)
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "generation_fence",
                  "services": sorted(m.service_id for m in generation.members),
                  "release_digest": "sha256:" + "0" * 64, "rollback_digest": "sha256:" + "0" * 64,
                  "expected_version": generation.id, "installation_id": config.installation_id, "audience": config.audience,
                  "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300,
                  "generation_id": generation.id, "generation_sha256": contract_digest(config)}
        return self.journal_factory(config).create(client.id, intent) | {
            "generation_contract": contract_value(config), "observation": observation}

    def get(self, config, client, operation_id):
        journal = self.journal_factory(config)
        record = journal.get(client.id, operation_id)
        self.authorize(config, client, record["intent"])
        return record | {"generation_contract": contract_value(config),
                         "claim_held": record["status"] in {"executing", "uncertain", "fenced"},
                         "cutover_authorized": False}

    def _current(self, token, intent):
        config, client = self.identity.authenticate(token)
        generation = self.authorize(config, client, intent)
        if intent["expires_at"] <= time.time():
            raise ValueError("Generation fence expired")
        return config, client, generation

    def apply(self, token, operation_id):
        config, client = self.identity.authenticate(token)
        record = self.get(config, client, operation_id)
        intent = record["intent"]
        self._current(token, intent)
        self.host.observe(config)
        journal = self.journal_factory(config)
        claim = journal.claim(client.id, operation_id)
        if claim["status"] != "executing":
            return claim
        try:
            generation = config.generation
            ordered = sorted(generation.members, key=lambda m: (m.role != "ingress", m.service_id))
            for member in ordered:
                current, _, _ = self._current(token, intent)
                observed = self.host.observe(current)
                ingress = next(m for m in generation.members if m.role == "ingress")
                if member.role != "ingress" and observed["members"][ingress.container_id]["running"]:
                    raise ValueError("Ingress is not fenced")
                if observed["members"][member.container_id]["running"]:
                    self._current(token, intent)
                    self.host.stop(member.container_id)
                after = self.host.observe(current)
                if after["members"][member.container_id]["running"]:
                    raise ValueError("Generation stop unverified")
            current, _, _ = self._current(token, intent)
            return self._finish(journal, client.id, operation_id, self.host.observe(current))
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    @staticmethod
    def _finish(journal, actor, operation_id, observation):
        if any(member["running"] for member in observation["members"].values()):
            raise ValueError("Generation is not fenced")
        return journal.finish_fence(actor, operation_id, observation)

    def reconcile(self, config, client, operation_id):
        record = self.get(config, client, operation_id)
        if record["status"] not in {"uncertain", "executing", "fenced"}:
            raise ValueError("Generation fence not reconcilable")
        observation = self.host.observe(config)
        if record["status"] == "fenced":
            if any(member["running"] for member in observation["members"].values()):
                raise ValueError("Recorded generation fence no longer holds")
            return record | {"observation": observation}
        if any(member["running"] for member in observation["members"].values()):
            return record | {"observation": observation, "claim_held": True}
        result = self._finish(self.journal_factory(config), client.id, operation_id, observation)
        return result | {"observation": observation}
