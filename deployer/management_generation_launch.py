"""Approved, networkless start of a materialized private target generation."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import stat
import subprocess
import time
from pathlib import Path

from deployer.management_candidate_launcher import _command, _bounded_probe
from deployer.management_config import owned_file
from deployer.management_journal import canonical, expected_decision
from deployer import managed_generation_supervisor as supervisor
from deployer.managed_container_policy import all_capabilities_dropped, entrypoint_matches, environment_matches

POLICY = {"protocol": "lynewright.private-target-launch.v1", "network": "none", "ingress": "none",
          "roles": ["api", "mcp"], "source": "remains-stopped-and-fenced", "startup_may_mutate": "target-clone-only",
          "readiness": "signed-container-identity-only", "mcp_authenticated": False,
          "readiness_attempts": 15, "readiness_probe_timeout_seconds": 5,
          "semantic_compatibility": False, "rollback": "not-authorized", "replay": False,
          "memory_bytes": 1073741824, "cpu_count": 2, "pids": 256,
          "cutover_authorized": False, "source_resume_authorized": False}
# Same sandbox, but joined to the fenced source generation's internal network so its closed ingress
# can later reach the target. Selected only for clients granted generation_cutover; traffic stays closed.
REACHABLE_POLICY = {**POLICY, "protocol": "lynewright.private-target-launch.v2",
                    "network": "source-generation-internal", "ingress": "source-ingress-reachable-closed"}
POLICIES = (POLICY, REACHABLE_POLICY)
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_SAFE_IMAGE_ENV = {"PATH", "LANG", "PYTHON_VERSION", "PYTHON_SHA256", "PYTHONUNBUFFERED",
                   "PYTHONDONTWRITEBYTECODE", "GPG_KEY"}
_COMMANDS = {"api": ["/usr/local/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"],
             "mcp": ["/usr/local/bin/uvicorn", "app.mcp_server:app", "--host", "0.0.0.0", "--port", "8001"]}
_BIND_OPTIONS = {"rprivate", "nosuid", "nodev", "rbind", "rw", "nocreate"}
_DEVICE_IDENTITY = "device-inode.v1"
_EXT4_IDENTITY = "lynewright.ext4-storage-object.v2"
_STORAGE_PROTOCOLS = {_DEVICE_IDENTITY, _EXT4_IDENTITY}


def policy_of(intent: dict) -> dict:
    policy = intent.get("launch_policy")
    if policy not in POLICIES or intent.get("policy_sha256") != _sha(canonical(policy)):
        raise ValueError("Target launch authorization changed")
    return policy


def source_network(installation: str, source_generation: str) -> dict:
    """Exact internal network recorded by the supervisor for the source generation."""
    registration, root = supervisor._identity(installation, source_generation)
    from contextlib import closing
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute("SELECT binding,resources FROM generations WHERE installation=? AND generation=?",
                         (installation, source_generation)).fetchone()
    if row is None:
        raise ValueError("Source generation network unavailable")
    binding, resources = json.loads(row[0]), json.loads(row[1])
    if binding.get("registration") != registration:
        raise ValueError("Source generation network unavailable")
    network = {"name": resources["network"], "id": resources["network_id"]}
    supervisor._observe_network(network["name"], network["id"],
                                supervisor._labels(installation, source_generation, binding["nonce"]))
    return network


def _named_volume_binds_match(actual, volumes: dict) -> bool:
    if actual is None or actual == []:
        return True
    expected = {(volumes["data"]["name"], "/data"), (volumes["packages"]["name"], "/packages")}
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    observed = set()
    for bind in actual:
        if not isinstance(bind, str):
            return False
        fields = bind.split(":", 2)
        if len(fields) not in (2, 3):
            return False
        source, destination = fields[:2]
        options = fields[2].split(",") if len(fields) == 3 else []
        target = (source, destination)
        if (target not in expected or target in observed or "" in options
                or len(options) != len(set(options)) or not set(options) <= _BIND_OPTIONS):
            return False
        observed.add(target)
    return observed == expected


def _private_address(value) -> bool:
    import ipaddress
    try:
        address = ipaddress.IPv4Address(value)
    except (ValueError, TypeError):
        return False
    return any(address in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _materialization_manifest_sha(record: dict) -> str:
    if isinstance(record.get("manifest_sha256"), str):
        return record["manifest_sha256"]
    evidence = json.loads(record.get("evidence") or "{}")
    value = evidence.get("manifest_sha256")
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Target materialization evidence unavailable")
    return value


def _store_identities(volumes: dict, protocol: str = _DEVICE_IDENTITY) -> dict:
    data, packages = Path(volumes["data"]["path"]), Path(volumes["packages"]["path"])
    database = data / "lynewright.sqlite3"
    media, package_store = data / "media", packages / "packages"
    for path, kind in ((database, stat.S_ISREG), (media, stat.S_ISDIR), (package_store, stat.S_ISDIR)):
        info = path.lstat()
        if not kind(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError("Target store identity unavailable")
    def identity(path):
        if protocol == _EXT4_IDENTITY:
            from backend.app.storage_identity import identity_digest
            return identity_digest(path)
        info = path.stat()
        return _sha(canonical({"device": info.st_dev, "inode": info.st_ino}))
    db_identity = identity(database)
    media_identity, packages_identity = identity(media), identity(package_store)
    return {"database_identity_sha256": db_identity,
            "stores_sha256": _sha(canonical({"media_identity_sha256": media_identity,
                                             "packages_identity_sha256": packages_identity}))}


def _verify_readiness(volumes: dict, readiness: dict, protocol: str = _DEVICE_IDENTITY) -> None:
    expected = _store_identities(volumes, protocol)
    if set(readiness) != {"api", "mcp"} or any(
            any(readiness[role].get(key) != expected[key] for key in expected) for role in ("api", "mcp")):
        raise ValueError("Target readiness identity differs from approved stores")


def _verify_volume_identity(host, volumes: dict, manifest: dict, protocol: str = _DEVICE_IDENTITY) -> None:
    for item in manifest["volumes"]:
        observed = host.inspect(volumes[item["role"]])
        keys = (("name", "created_at", "device", "inode", "identity_sha256", "mountpoint_sha256", "driver")
                if protocol == _DEVICE_IDENTITY else
                ("name", "created_at", "identity_sha256", "mountpoint_sha256", "driver", "identity_protocol"))
        if any(observed.get(key) != item.get(key) for key in keys):
            raise ValueError("Target volume identity changed")


def _resolve_target_volume(host, item: dict, labels: dict, protocol: str):
    args = (item["name"], labels, item["identity_sha256"])
    return host.resolve(*args) if protocol == _DEVICE_IDENTITY else host.resolve(*args, protocol)


def _launch_environment(image_id: str, version: str, private: dict | None, protocol: str) -> dict:
    return (_environment(image_id, version, private) if protocol == _DEVICE_IDENTITY
            else _environment(image_id, version, private, protocol))


def _runtime_readiness(runtime, container_id: str, role: str, key: str, nonce: str, protocol: str) -> dict:
    args = (container_id, role, key, nonce)
    return runtime.readiness(*args) if protocol == _DEVICE_IDENTITY else runtime.readiness(*args, protocol)


def _net(network) -> dict:
    # Networkless launches keep the original adapter call shape.
    return {"network": network} if network else {}


def launch_network(installation: str, intent: dict, resources: dict | None = None):
    """The network a launch must be on: none for v1, the recorded source network for v2."""
    if policy_of(intent) != REACHABLE_POLICY:
        if resources is not None and "network" in resources:
            raise ValueError("Target launch network changed")
        return None
    current = source_network(installation, intent["source_generation"])
    if resources is not None and resources.get("network") != current:
        raise ValueError("Target launch network changed")
    return current


def _runtime_create(runtime, *, protocol: str, **kwargs) -> str:
    return (runtime.create(**kwargs) if protocol == _DEVICE_IDENTITY else
            runtime.create(**kwargs, storage_identity_protocol=protocol))


def _environment(image_id: str, version: str, private: dict | None = None,
                 storage_identity_protocol: str = _DEVICE_IDENTITY) -> dict:
    if storage_identity_protocol not in _STORAGE_PROTOCOLS:
        raise ValueError("Unsupported target storage identity protocol")
    values = supervisor._json(["image", "inspect", "--format=json", image_id])
    try:
        image = values[0]
        env = image["Config"].get("Env") or []
        parsed = dict(item.split("=", 1) for item in env)
        if (len(values) != 1 or image["Id"].removeprefix("sha256:") != image_id[7:]
                or (image["Config"].get("Labels") or {}).get("org.opencontainers.image.version") != version
                or (storage_identity_protocol == _EXT4_IDENTITY and
                    (image["Config"].get("Labels") or {}).get("org.lynewright.storage-identity-protocol") != _EXT4_IDENTITY)
                or len(parsed) != len(env) or not set(parsed) <= _SAFE_IMAGE_ENV
                or any(key.upper().endswith("_PROXY") or key.upper().startswith("LYNEW") for key in parsed)
                or parsed.get("PATH", "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
                   != "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
                or parsed.get("LANG", "C.UTF-8") != "C.UTF-8"
                or parsed.get("PYTHONUNBUFFERED", "1") != "1"
                or parsed.get("PYTHONDONTWRITEBYTECODE", "1") != "1"
                or ("PYTHON_VERSION" in parsed and not re.fullmatch(r"3\.12\.\d+", parsed["PYTHON_VERSION"]))
                or ("PYTHON_SHA256" in parsed and not re.fullmatch(r"[a-f0-9]{64}", parsed["PYTHON_SHA256"]))
                or ("GPG_KEY" in parsed and not re.fullmatch(r"[A-Fa-f0-9,]{16,256}", parsed["GPG_KEY"]))):
            raise ValueError
    except (KeyError, TypeError, IndexError, ValueError):
        raise ValueError("Target image environment is outside the fixed runtime allowlist") from None
    fixed = dict(supervisor._FIXED_ENV)
    if storage_identity_protocol == _EXT4_IDENTITY:
        fixed["LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL"] = _EXT4_IDENTITY
    return {**parsed, **(private or {}), **fixed,
            "PATH": "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}


class PodmanTargetRuntime:
    """Fixed Podman adapter. Every mutating argument is derived from the signed intent."""

    def create(self, *, installation: str, generation: str, operation_id: str, role: str,
               image_id: str, volumes: dict, env_path: Path,
               storage_identity_protocol: str = _DEVICE_IDENTITY, network: dict | None = None) -> str:
        if role not in _COMMANDS:
            raise ValueError("Unsupported target role")
        if storage_identity_protocol not in _STORAGE_PROTOCOLS:
            raise ValueError("Unsupported target storage identity protocol")
        supervisor.require_named_volume_nocreate(supervisor._json(["info", "--format=json"]))
        nonce = operation_id
        args = ["create", "--pull=never", "--name=lynewright-target-" + nonce + "-" + role,
            "--network=" + (network["name"] if network else "none"), "--read-only", "--image-volume=ignore", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--init=false", "--memory=1073741824", "--cpus=2",
            "--pids-limit=256", "--restart=no", "--log-driver=none", "--user=0:0",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16777216,mode=1777",
            "--volume=" + volumes["data"]["name"] + ":/data:nocreate",
            "--volume=" + volumes["packages"]["name"] + ":/packages:nocreate",
            "--env-file=" + str(env_path),
            *["--env=" + key + "=" + value for key, value in supervisor._FIXED_ENV.items()],
            *(["--env=LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL=" + _EXT4_IDENTITY]
              if storage_identity_protocol == _EXT4_IDENTITY else []),
            "--env=PATH=/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "--env=PYTHONDONTWRITEBYTECODE=1", "--env=PYTHONUNBUFFERED=1",
            "--label=lynewright.installation=" + installation, "--label=lynewright.generation=" + generation,
            "--label=lynewright.operation=" + operation_id, "--label=lynewright.role=" + role,
            "--entrypoint=/usr/local/bin/python", image_id, *_COMMANDS[role]]
        result = supervisor._run(args).decode("ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{64}", result):
            raise ValueError("Target container identity unavailable")
        return result

    def inspect(self, container_id: str, *, installation: str, generation: str, operation_id: str,
                role: str, image_id: str, volumes: dict, expected_env: dict, running: bool | None = None,
                network: dict | None = None) -> dict:
        values = supervisor._json(["container", "inspect", "--format=json", container_id])
        try:
            item = values[0]
            cfg, host = item["Config"], item["HostConfig"]
            labels = {"lynewright.installation": installation, "lynewright.generation": generation,
                      "lynewright.operation": operation_id, "lynewright.role": role}
            volume_mounts = {(m.get("Name"), m.get("Destination"), m.get("Source"), m.get("RW"), m.get("Type"))
                             for m in item["Mounts"] if m.get("Type") == "volume"}
            expected_mounts = {(volumes["data"]["name"], "/data", volumes["data"]["path"], True, "volume"),
                               (volumes["packages"]["name"], "/packages", volumes["packages"]["path"], True, "volume")}
            non_volume_mounts = [m for m in item["Mounts"] if m.get("Type") != "volume"]
            image_digest = str(item["Image"]).removeprefix("sha256:")
            state = item["State"]["Running"]
            env_items = cfg.get("Env") or []
            actual_env = dict(value.split("=", 1) for value in env_items)
            networks = item.get("NetworkSettings", {}).get("Networks") or {}
            network_ports = item.get("NetworkSettings", {}).get("Ports")
            ports_unpublished = (network_ports is None or isinstance(network_ports, dict)
                                 and all(value is None or value == [] for value in network_ports.values()))
            none_network = all(isinstance(net, dict) and net.get("NetworkID") in (None, "", "none")
                               and all(not net.get(key) for key in ("EndpointID", "Gateway", "IPAddress",
                                           "IPv6Gateway", "GlobalIPv6Address", "MacAddress"))
                               and all(net.get(key, 0) == 0 for key in ("IPPrefixLen", "GlobalIPv6PrefixLen"))
                               for net in networks.values())
            # Podman assigns the endpoint address only at start: a created container has none yet.
            attached = network is not None and set(networks) == {network["name"]} and all(
                net.get("NetworkID") == network["id"] and not net.get("GlobalIPv6Address")
                and (_private_address(net.get("IPAddress"))
                     or (not state and net.get("IPAddress") in (None, "")))
                for net in networks.values())
            if (len(values) != 1 or item["Id"] != container_id or image_digest != image_id[7:]
                    or str(cfg["Image"]).removeprefix("sha256:") != image_id[7:] or not entrypoint_matches(cfg.get("Entrypoint"), ["/usr/local/bin/python"])
                    or cfg.get("Cmd") != _COMMANDS[role] or not labels.items() <= (cfg.get("Labels") or {}).items()
                    or any(key.startswith("lynewright.") and key not in labels for key in (cfg.get("Labels") or {}))
                    or cfg.get("User") != "0:0" or cfg.get("WorkingDir") != "/lynewright/backend"
                    or len(actual_env) != len(env_items) or not environment_matches(env_items, expected_env, item)
                    or host.get("NetworkMode") not in ({"none"} if network is None else {network["name"], "bridge"})
                    or host.get("PortBindings") not in (None, {})
                    or host.get("PublishAllPorts") is not False or host.get("Privileged") is not False
                    or host.get("PidMode") not in ("", "private") or host.get("ReadonlyRootfs") is not True
                    or host.get("AutoRemove") is not False or host.get("Init") not in (None, False)
                    or not _named_volume_binds_match(host.get("Binds"), volumes)
                    or not all_capabilities_dropped(item, lambda: supervisor._json(["info", "--format=json"]))
                    or host.get("Devices") not in (None, [])
                    or host.get("Memory") != 1073741824
                    or not (host.get("NanoCpus") == 2000000000 or (host.get("CpuPeriod") == 100000 and host.get("CpuQuota") == 200000))
                    or host.get("PidsLimit") != 256 or host.get("RestartPolicy", {}).get("Name") != "no"
                    or set(host.get("SecurityOpt") or []) not in ({"no-new-privileges:true"}, {"no-new-privileges"})
                    or not supervisor.tmpfs_matches(host.get("Tmpfs"), {"/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777"})
                    or host.get("LogConfig", {}).get("Type") != "none"
                    or volume_mounts != expected_mounts or len(item["Mounts"]) != 2 or non_volume_mounts
                    or (network is None and (not none_network or len(networks) > 1
                                             or (networks and set(networks) != {"none"})))
                    or (network is not None and not attached)
                    or not ports_unpublished
                    or item["State"].get("Paused") is not False or item["State"].get("Restarting") is not False
                    or type(item["State"].get("Pid")) is not int or state != (item["State"]["Pid"] > 0)
                    or (running is not None and state is not running)):
                raise ValueError
        except (KeyError, TypeError, IndexError, ValueError):
            raise ValueError("Target container ownership or sandbox changed") from None
        return {"container_id": container_id, "role": role, "running": state}

    def start(self, container_id: str) -> None:
        supervisor._run(["start", container_id])

    def readiness(self, container_id: str, role: str, key: str, nonce: str,
                  storage_identity_protocol: str = _DEVICE_IDENTITY) -> dict:
        if storage_identity_protocol not in _STORAGE_PROTOCOLS:
            raise ValueError("Unsupported target storage identity protocol")
        payload = json.dumps({"role": role, "key": key, "nonce": nonce, "identity_only": True,
                              **({"storage_identity_protocol": storage_identity_protocol}
                                 if storage_identity_protocol != _DEVICE_IDENTITY else {})},
                             sort_keys=True, separators=(",", ":")).encode()
        args = ["exec", "-i", container_id, "python", "-I", "-c", supervisor._READINESS_PROBE]
        for attempt in range(POLICY["readiness_attempts"]):
            try:
                result = _bounded_probe(args, payload, timeout=POLICY["readiness_probe_timeout_seconds"])
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result is not None and result.returncode == 0:
                if len(result.stdout) > 4096:
                    raise ValueError("Target readiness evidence exceeds its limit")
                try:
                    value = json.loads(result.stdout)
                    if (not isinstance(value, dict)
                            or set(value) != {"role", "nonce", "database_identity_sha256", "stores_sha256", "mcp_authenticated"}
                            or value.get("role") != role or value.get("nonce") != nonce
                            or not re.fullmatch(r"[a-f0-9]{64}", value.get("database_identity_sha256", ""))
                            or not re.fullmatch(r"[a-f0-9]{64}", value.get("stores_sha256", ""))
                            or value.get("mcp_authenticated") is not False):
                        raise ValueError
                    return {"role": role, "database_identity_sha256": value["database_identity_sha256"],
                            "stores_sha256": value["stores_sha256"], "identity_probe": True}
                except (ValueError, TypeError, AttributeError):
                    raise ValueError("Target readiness evidence is invalid") from None
            if attempt + 1 < POLICY["readiness_attempts"]:
                time.sleep(1)
        raise ValueError("Target readiness is uncertain")

    def assert_no_consumers(self, volumes: dict, allowed_ids=frozenset()) -> None:
        listed = _command(["ps", "--all", "--quiet", "--no-trunc"])
        if listed.returncode or len(listed.stdout) > 16384:
            raise ValueError("Target store consumers unavailable")
        ids = listed.stdout.decode("ascii").split()
        if not ids:
            return
        if (len(ids) > 128 or len(set(ids)) != len(ids)
                or any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in ids)):
            raise ValueError("Target container inventory unavailable")
        containers = supervisor._json(["container", "inspect", "--format=json", *sorted(ids)])
        if not isinstance(containers, list) or len(containers) != len(ids) or {item.get("Id") for item in containers} != set(ids):
            raise ValueError("Target container inventory changed")
        paths = {role: Path(volume["path"]) for role, volume in volumes.items()}
        names = {volume["name"] for volume in volumes.values()}
        def overlaps(source: Path, target: Path) -> bool:
            return source == target or source in target.parents or target in source.parents
        for container in containers:
            mounts = container.get("Mounts")
            host = container.get("HostConfig") or {}
            networks = (container.get("NetworkSettings") or {}).get("Networks")
            mode = host.get("NetworkMode")
            if (not isinstance(mounts, list) or not isinstance(networks, dict) or not isinstance(mode, str)
                    or mode in {"host", "container", "pod", "ns"}
                    or mode.startswith(("container:", "pod:", "ns:", "service:"))):
                raise ValueError("Target container ownership unavailable")
            mounted = []
            for mount in mounts:
                if not isinstance(mount, dict) or mount.get("Type") not in {"bind", "volume", "tmpfs"}:
                    raise ValueError("Target container mounts unavailable")
                if mount["Type"] == "tmpfs":
                    continue
                source_value = mount.get("Source")
                if not isinstance(source_value, str) or not Path(source_value).is_absolute():
                    raise ValueError("Target container mount path unavailable")
                source = Path(source_value)
                if source.resolve() != source:
                    raise ValueError("Target container mount path unavailable")
                overlap = any(overlaps(source, target) for target in paths.values())
                if overlap or mount.get("Name") in names:
                    mounted.append(mount)
            if not mounted:
                continue
            expected = {("data", paths["data"]), ("packages", paths["packages"])}
            actual = {("data" if m.get("Name") == volumes["data"]["name"] else
                       "packages" if m.get("Name") == volumes["packages"]["name"] else "foreign",
                       Path(m["Source"])) for m in mounted}
            if (container.get("Id") not in allowed_ids or actual != expected or len(mounted) != 2
                    or any(m.get("Type") != "volume" for m in mounted)):
                raise ValueError("Target stores have an unregistered container consumer")


class TargetGenerationLauncher:
    def __init__(self, identity, materializer, journal_factory, runtime=None):
        self.identity, self.materializer = identity, materializer
        self.journal_factory = journal_factory
        self.runtime = runtime or PodmanTargetRuntime()

    def _authorized(self, config, client):
        services = sorted(m.service_id for m in config.generation.members) if config.generation else []
        if (not client.generation_launch or not client.generation_materialize or not client.generation_fence
                or config.generation is None or config.generation.profile != "managed-private-v1"
                or not config.approver_public_key or not set(services) <= set(client.services)):
            raise ValueError("Private target launch unavailable")
        return services

    def _binding(self, config, client, materialization_id, *, verify_content=True, closed_ingress_may_run=False):
        services = self._authorized(config, client)
        materialization = (self.materializer.verify(config, client, materialization_id) if verify_content
                           else self.materializer.get(config, client, materialization_id))
        intent = materialization["intent"]
        if materialization["status"] != "materialized" or intent["services"] != services:
            raise ValueError("Verified target materialization unavailable")
        protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
        generation_protocol = getattr(config.generation, "storage_identity_protocol", None) or _DEVICE_IDENTITY
        migration = "target_bundle_id" in intent
        if protocol not in _STORAGE_PROTOCOLS or protocol != (_EXT4_IDENTITY if migration else generation_protocol):
            raise ValueError("Target storage identity protocol changed")
        if migration:
            target = self.materializer._bound(config, client, intent)
            if (target["binding"]["target_spec_sha256"] != intent["target_plan_sha256"]
                    or target["target_identity"]["image_id"] != intent["image_id"]):
                raise ValueError("Cross-protocol target release plan changed")
            manifest = self.materializer._verify_manifest(config, intent, json.loads(materialization["evidence"])) if verify_content else None
            return {"services": services, "materialization": materialization, "parent": intent, "manifest": manifest,
                    "config_sha256": target["config_sha256"], "trust_sha256": target["trust_sha256"],
                    "plan_sha256": target["binding"]["target_spec_sha256"], "fence_id": intent["fence_id"],
                    "fence_digest": intent["fence_digest"], "storage_identity_protocol": protocol}
        # Writers stay fenced; only verification readback during cutover/rollback may see the closed ingress running.
        self.materializer._bindings(config, client, intent["fence_id"], intent["snapshot_id"], intent["target_generation"],
                                    closed_ingress_may_run=closed_ingress_may_run)
        manifest = self.materializer._verify_manifest(config, intent, json.loads(materialization["evidence"])) if verify_content else None
        if manifest is not None and manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol:
            raise ValueError("Target materialization protocol changed")
        from deployer.managed_generation_supervisor import observe_target_release, _identity, _journal
        plan = observe_target_release(config.installation_id, intent["target_generation"], self.identity.path.parent)
        registration, root = _identity(config.installation_id, intent["target_generation"])
        from deployer.management_generation_materialize import prepared_release_plan
        target_binding, spec = prepared_release_plan(root, config.installation_id, intent["target_generation"])
        if plan["status"] != "prepared":
            raise ValueError("Prepared target release unavailable")
        if (spec["installation_id"] != config.installation_id or spec["source_generation"] != config.generation.id
                or spec["target_generation"] != intent["target_generation"]
                or spec["release_identity"]["image_id"] != intent["image_id"]
                or target_binding["target_spec_sha256"] != intent["target_plan_sha256"]):
            raise ValueError("Target release plan changed")
        _launch_environment(intent["image_id"], intent["expected_version"], None, protocol)
        raw_config = owned_file(self.identity.path, private=True, limit=65536)
        trust = {"approver_public_key": config.approver_public_key,
                 "release_public_key": config.release_public_key, "builder_public_key": config.builder_public_key}
        parent_fence = intent["fence_id"]
        return {"services": services, "materialization": materialization, "parent": intent, "manifest": manifest,
                "registration": registration, "target_binding": target_binding,
                "config_sha256": _sha(raw_config), "trust_sha256": _sha(canonical(trust)),
                "plan_sha256": target_binding["target_spec_sha256"], "fence_id": parent_fence,
                "fence_digest": intent["fence_digest"], "storage_identity_protocol": protocol}

    def prepare(self, config, client, materialization_id: str) -> dict:
        bound = self._binding(config, client, materialization_id)
        parent = bound["parent"]
        policy = REACHABLE_POLICY if getattr(client, "generation_cutover", False) else POLICY
        if policy is REACHABLE_POLICY:
            source_network(config.installation_id, parent["source_generation"])
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "generation_launch",
            "services": bound["services"], "release_digest": parent["release_digest"],
            "rollback_digest": parent["rollback_digest"], "expected_version": parent["expected_version"],
            "installation_id": config.installation_id, "audience": config.audience,
            "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 600,
            "materialization_id": materialization_id, "materialization_digest": bound["materialization"]["digest"],
            "manifest_sha256": _materialization_manifest_sha(bound["materialization"]),
            "target_plan_sha256": bound["plan_sha256"], "release_identity_sha256": parent["release_identity_sha256"],
            "target_generation": parent["target_generation"], "source_generation": parent["source_generation"],
            "image_id": parent["image_id"], "fence_id": bound["fence_id"], "fence_digest": bound["fence_digest"],
            "source_generation_sha256": parent["source_generation_sha256"], "launch_policy": policy,
            "policy_sha256": _sha(canonical(policy)), "launcher_sha256": _SOURCE,
            "config_sha256": bound["config_sha256"], "trust_sha256": bound["trust_sha256"],
            "approver_public_key": config.approver_public_key}
        if bound.get("storage_identity_protocol", _DEVICE_IDENTITY) == _EXT4_IDENTITY:
            intent["storage_identity_protocol"] = _EXT4_IDENTITY
        record = self.journal_factory(config).create(client.id, intent)
        return record | {"launch_policy": policy, "launch_authorized": False,
                         "cutover_authorized": False, "source_resume_authorized": False}

    def get(self, config, client, operation_id: str) -> dict:
        record = self.journal_factory(config).get(client.id, operation_id)
        if record["intent"].get("action") != "generation_launch":
            raise ValueError("Target launch unavailable")
        self._authorized(config, client)
        if (record["intent"]["config_sha256"] != _sha(owned_file(self.identity.path, private=True, limit=65536))
                or record["intent"]["approver_public_key"] != config.approver_public_key):
            raise ValueError("Target launch authorization changed")
        return record | {"launch_policy": policy_of(record["intent"]), "cutover_authorized": False,
                         "source_resume_authorized": False,
                         "replay_forbidden": record["status"] in {"executing", "uncertain", "verified"}}

    def verify(self, config, client, operation_id: str) -> dict:
        record = self.journal_factory(config).verify_generation_launch(client.id, operation_id)
        intent = record["intent"]
        self._authorized(config, client)
        if (intent["approver_public_key"] != config.approver_public_key
                or intent["launcher_sha256"] != _SOURCE or _sha(Path(__file__).read_bytes()) != _SOURCE
                or intent["launch_policy"] not in POLICIES or intent["policy_sha256"] != _sha(canonical(intent["launch_policy"]))):
            raise ValueError("Target launch authorization changed")
        bound = self._binding(config, client, intent["materialization_id"], verify_content=False,
                              closed_ingress_may_run=True)
        if (bound["materialization"]["digest"] != intent["materialization_digest"]
                or bound.get("storage_identity_protocol", _DEVICE_IDENTITY) != intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
                or _materialization_manifest_sha(bound["materialization"]) != intent["manifest_sha256"]
                or bound["plan_sha256"] != intent["target_plan_sha256"]
                or bound["config_sha256"] != intent["config_sha256"]
                or bound["trust_sha256"] != intent["trust_sha256"]
                or bound["fence_digest"] != intent["fence_digest"]):
            raise ValueError("Verified target binding changed")
        claim = self.journal_factory(config).get_generation_launch(operation_id)
        resources = claim["resources"]
        if (claim["phase"] != "healthy_mcp" or claim["target_generation"] != intent["target_generation"]
                or set(resources.get("members", {})) != {"api", "mcp"}):
            raise ValueError("Verified target resources unavailable")
        raw = owned_file(self.identity.path.parent / "target-state-materializations" /
                         intent["materialization_id"] / "manifest.json", private=True, limit=2097152)
        if _sha(raw) != intent["manifest_sha256"]:
            raise ValueError("Target volume binding changed")
        manifest = json.loads(raw)
        protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
        if manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol:
            raise ValueError("Target storage identity protocol changed")
        if protocol == _EXT4_IDENTITY:
            expected_volume_refs = {item["role"]: {"name": item["name"],
                "identity_sha256": item["identity_sha256"], "identity_protocol": protocol}
                for item in manifest["volumes"]}
            if resources.get("volumes") != expected_volume_refs:
                raise ValueError("Saved target storage identity changed")
        labels = supervisor._labels(config.installation_id, intent["target_generation"], bound["parent"]["nonce"][:32])
        volumes = {item["role"]: _resolve_target_volume(self.materializer.host, item, labels, protocol)
                   for item in manifest["volumes"]}
        if set(volumes) != {"data", "packages"}:
            raise ValueError("Target stores unavailable")
        self.runtime.assert_no_consumers(volumes, set(resources["members"].values()))
        private = supervisor._configuration(supervisor._identity(config.installation_id,
            intent["source_generation"])[1], config.installation_id)[2]
        expected_env = _launch_environment(intent["image_id"], intent["expected_version"], private, protocol)
        network = launch_network(config.installation_id, intent, resources)
        readiness = {}
        for role, cid in resources["members"].items():
            self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes,
                expected_env=expected_env, running=True, **_net(network))
            readiness[role] = _runtime_readiness(self.runtime, cid, role,
                private["LYNEWRIGHT_MANAGED_READINESS_KEY"], secrets.token_hex(32), protocol)
            self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes,
                expected_env=expected_env, running=True, **_net(network))
        _verify_volume_identity(self.materializer.host, volumes, manifest, protocol)
        _verify_readiness(volumes, readiness, protocol)
        return {"operation_id": operation_id, "status": "verified", "target_generation": intent["target_generation"],
            "members": resources["members"], "readiness": readiness, "volume_identity_verified": True,
            "target_content_unchanged": False, "mcp_authenticated": False, "semantic_compatibility": False,
            "cutover_authorized": False, "source_resume_authorized": False}

    def _check(self, token: str, operation_id: str):
        config, client = self.identity.authenticate(token)
        record = self.journal_factory(config).verify_approval(client.id, operation_id, status="executing")
        intent = record["intent"]
        if intent.get("action") != "generation_launch":
            raise ValueError("Target launch unavailable")
        if (client.id != intent["actor"] or intent["expires_at"] <= time.time()
                or intent["approver_public_key"] != config.approver_public_key
                or intent["launcher_sha256"] != _SOURCE or _sha(Path(__file__).read_bytes()) != _SOURCE
                or intent["launch_policy"] not in POLICIES or intent["policy_sha256"] != _sha(canonical(intent["launch_policy"]))):
            raise ValueError("Target launch authorization expired or changed")
        bound = self._binding(config, client, intent["materialization_id"], verify_content=False)
        parent = bound["parent"]
        if (bound["materialization"]["digest"] != intent["materialization_digest"]
                or bound.get("storage_identity_protocol", _DEVICE_IDENTITY) != intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
                or _materialization_manifest_sha(bound["materialization"]) != intent["manifest_sha256"]
                or bound["plan_sha256"] != intent["target_plan_sha256"]
                or parent["release_identity_sha256"] != intent["release_identity_sha256"]
                or bound["config_sha256"] != intent["config_sha256"] or bound["trust_sha256"] != intent["trust_sha256"]
                or bound["fence_digest"] != intent["fence_digest"]
                or parent["source_generation_sha256"] != intent["source_generation_sha256"]):
            raise ValueError("Target launch binding changed")
        return config, client, record, bound

    def apply(self, token: str, operation_id: str) -> dict:
        config, client = self.identity.authenticate(token)
        record = self.journal_factory(config).get(client.id, operation_id)
        intent = record["intent"]
        bound = self._binding(config, client, intent.get("materialization_id", ""))
        materialized = bound["materialization"]
        manifest = bound["manifest"]
        protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
        if protocol not in _STORAGE_PROTOCOLS or manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol:
            raise ValueError("Target materialization protocol changed")
        volumes = {}
        for item in manifest["volumes"]:
            if item.get("identity_protocol", _DEVICE_IDENTITY) != protocol:
                raise ValueError("Target volume identity protocol changed")
            role = item["role"]
            labels = supervisor._labels(config.installation_id, intent["target_generation"],
                                        bound["parent"]["nonce"][:32])
            volume = _resolve_target_volume(self.materializer.host, item, labels, protocol)
            inspected = self.materializer.host.inspect(volume)
            if inspected["identity_sha256"] != item["identity_sha256"]:
                raise ValueError("Target volume identity changed")
            volumes[role] = volume
        if set(volumes) != {"data", "packages"}:
            raise ValueError("Target materialized stores unavailable")
        self.runtime.assert_no_consumers(volumes)
        network = launch_network(config.installation_id, intent)
        private_config = supervisor._configuration(supervisor._identity(config.installation_id,
            intent["source_generation"])[1], config.installation_id)[2]
        expected_env = _launch_environment(intent["image_id"], intent["expected_version"], private_config, protocol)
        resources = {"volumes": {key: {"name": value["name"], "identity_sha256": value["identity"],
                                  **({"identity_protocol": protocol} if protocol != _DEVICE_IDENTITY else {})}
                                  for key, value in volumes.items()}}
        if network:
            resources["network"] = network
        journal = self.journal_factory(config)
        claim = journal.claim_generation_launch(client.id, operation_id, resources)
        if claim["status"] != "executing":
            return claim
        try:
            config, client, record, bound = self._check(token, operation_id)
            intent = record["intent"]
            env_path, _, private = supervisor._configuration(supervisor._identity(config.installation_id,
                intent["source_generation"])[1], config.installation_id)
            expected_env = _launch_environment(intent["image_id"], intent["expected_version"], private, protocol)
            resources["members"] = {}
            for role in ("api", "mcp"):
                self._check(token, operation_id)
                self.runtime.assert_no_consumers(volumes, set(resources["members"].values()))
                journal.update_generation_launch(operation_id, "creating_" + role, resources)
                cid = _runtime_create(self.runtime, protocol=protocol, installation=config.installation_id,
                    generation=intent["target_generation"], operation_id=operation_id, role=role,
                    image_id=intent["image_id"], volumes=volumes, env_path=env_path, **_net(network))
                resources["members"][role] = cid
                journal.update_generation_launch(operation_id, "created_" + role, resources)
                if network:
                    supervisor.register_network_peer(config.installation_id, intent["source_generation"], cid, {
                        "network": network["name"], "network_id": network["id"], "image_id": intent["image_id"],
                        "role": role, "launch_id": operation_id,
                        "labels": {"lynewright.installation": config.installation_id,
                                   "lynewright.generation": intent["target_generation"],
                                   "lynewright.operation": operation_id, "lynewright.role": role}})
                self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                    operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes, expected_env=expected_env, running=False, **_net(network))
                self._check(token, operation_id)
                self.runtime.assert_no_consumers(volumes, set(resources["members"].values()))
                journal.update_generation_launch(operation_id, "starting_" + role, resources)
                self.runtime.start(cid)
                self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                    operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes, expected_env=expected_env, running=True, **_net(network))
                ready = _runtime_readiness(self.runtime, cid, role,
                    private["LYNEWRIGHT_MANAGED_READINESS_KEY"], secrets.token_hex(32), protocol)
                resources.setdefault("readiness", {})[role] = ready
                self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                    operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes, expected_env=expected_env, running=True, **_net(network))
                journal.update_generation_launch(operation_id, "healthy_" + role, resources)
            _verify_volume_identity(self.materializer.host, volumes, manifest, protocol)
            _verify_readiness(volumes, resources["readiness"], protocol)
            self._check(token, operation_id)
            evidence = {"operation_id": operation_id, "materialization_id": intent["materialization_id"],
                "target_generation": intent["target_generation"], "resources": resources,
                "readiness": resources["readiness"], "mcp_authenticated": False,
                "semantic_compatibility": False, "target_clone_may_be_modified": True,
                "cutover_authorized": False, "source_resume_authorized": False}
            return journal.finish_generation_launch(client.id, operation_id, evidence)
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    def reconcile(self, config, client, operation_id: str) -> dict:
        record = self.journal_factory(config).get(client.id, operation_id)
        intent = record["intent"]
        if record["status"] != "uncertain" or intent.get("action") != "generation_launch":
            raise ValueError("Target launch is not reconcilable")
        # Observe-only recovery: partial or missing container identities remain fenced.
        try:
            if (intent["launcher_sha256"] != _SOURCE or _sha(Path(__file__).read_bytes()) != _SOURCE
                    or intent["launch_policy"] not in POLICIES or intent["policy_sha256"] != _sha(canonical(intent["launch_policy"]))
                    or intent["approver_public_key"] != config.approver_public_key):
                raise ValueError("Target launch implementation or trust changed")
            bound = self._binding(config, client, intent["materialization_id"], verify_content=False)
            if (bound["config_sha256"] != intent["config_sha256"] or bound["trust_sha256"] != intent["trust_sha256"]
                    or bound["plan_sha256"] != intent["target_plan_sha256"] or bound["fence_digest"] != intent["fence_digest"]):
                raise ValueError("Target launch binding changed")
            claim = self.journal_factory(config).get_generation_launch(operation_id)
            if claim["phase"] != "uncertain" or claim["materialization_id"] != intent["materialization_id"]:
                raise ValueError("Target launch claim changed")
            resources = claim["resources"]
            if not isinstance(resources, dict) or not isinstance(resources.get("members"), dict) or set(resources["members"]) != {"api", "mcp"}:
                return record | {"claim_held": True, "replay_forbidden": True}
            manifest = bound["manifest"]
            protocol = intent.get("storage_identity_protocol", _DEVICE_IDENTITY)
            if manifest is None:
                path = self.identity.path.parent / "target-state-materializations" / intent["materialization_id"] / "manifest.json"
                raw = owned_file(path, private=True, limit=2097152)
                if _sha(raw) != intent["manifest_sha256"]:
                    raise ValueError("Target store manifest changed")
                manifest = json.loads(raw)
                if (manifest.get("operation_id") != intent["materialization_id"]
                        or manifest.get("target_generation") != intent["target_generation"]
                        or manifest.get("target_plan_sha256") != intent["target_plan_sha256"]
                        or manifest.get("source_fence_id") != intent["fence_id"]
                        or manifest.get("source_fence_digest") != intent["fence_digest"]
                        or manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol):
                    raise ValueError("Target store manifest binding changed")
            if manifest.get("storage_identity_protocol", _DEVICE_IDENTITY) != protocol:
                raise ValueError("Target store identity protocol changed")
            volumes = {}
            for item in manifest["volumes"]:
                if item.get("identity_protocol", _DEVICE_IDENTITY) != protocol:
                    raise ValueError("Target volume identity protocol changed")
                labels = supervisor._labels(config.installation_id, intent["target_generation"], bound["parent"]["nonce"][:32])
                volumes[item["role"]] = _resolve_target_volume(self.materializer.host, item, labels, protocol)
            if protocol == _EXT4_IDENTITY:
                expected_volume_refs = {item["role"]: {"name": item["name"],
                    "identity_sha256": item["identity_sha256"], "identity_protocol": protocol}
                    for item in manifest["volumes"]}
                if resources.get("volumes") != expected_volume_refs:
                    raise ValueError("Saved target storage identity changed")
            network = launch_network(config.installation_id, intent, resources)
            readiness = {}
            private = supervisor._configuration(supervisor._identity(config.installation_id, intent["source_generation"])[1], config.installation_id)[2]
            expected_env = _launch_environment(intent["image_id"], intent["expected_version"], private, protocol)
            for role, cid in resources["members"].items():
                self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                    operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes,
                    expected_env=expected_env, running=True, **_net(network))
                readiness[role] = _runtime_readiness(self.runtime, cid, role,
                    private["LYNEWRIGHT_MANAGED_READINESS_KEY"], secrets.token_hex(32), protocol)
                self.runtime.inspect(cid, installation=config.installation_id, generation=intent["target_generation"],
                    operation_id=operation_id, role=role, image_id=intent["image_id"], volumes=volumes,
                    expected_env=expected_env, running=True, **_net(network))
            _verify_volume_identity(self.materializer.host, volumes, manifest, protocol)
            _verify_readiness(volumes, readiness, protocol)
            evidence = {"operation_id": operation_id, "materialization_id": intent["materialization_id"],
                "target_generation": intent["target_generation"], "resources": resources,
                "readiness": readiness, "mcp_authenticated": False, "semantic_compatibility": False,
                "target_clone_may_be_modified": True, "cutover_authorized": False,
                "source_resume_authorized": False}
            return self.journal_factory(config).finish_generation_launch(client.id, operation_id, evidence, reconcile=True)
        except (KeyError, OSError, TypeError, ValueError):
            return record | {"claim_held": True, "replay_forbidden": True}

