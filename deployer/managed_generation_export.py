"""Export exact read-only pins for administrator-written management config."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sys

if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_ingress_launcher as ingress
from deployer import management_generation as management_generation
from deployer import management_generation_snapshot as snapshots
from deployer.management_config import ManagedGeneration, ManagedService, ManagementClient, ManagementConfig, SnapshotStore
from deployer.management_config import token_digest
from deployer.management_journal import canonical
from deployer.managed_profile_bootstrap import baseline_release_identity


def export(installation: str, generation_id: str) -> dict:
    registration, root = supervisor._identity(installation, generation_id)
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute("SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?",
                         (installation, generation_id)).fetchone()
    if row is None or row[0] != "running":
        raise ValueError("Managed generation unavailable")
    binding, resources = json.loads(row[1]), json.loads(row[2])
    identity_protocol = supervisor._storage_protocol(registration)
    if binding.get("storage_identity_protocol", "device-inode.v1") != identity_protocol:
        raise ValueError("Managed generation storage protocol changed")
    _, config_digest, _ = supervisor._configuration(root, installation)
    env = supervisor._guard(installation, generation_id, registration, root, config_digest)
    labels = supervisor._labels(installation, generation_id, binding["nonce"])
    observed = supervisor._observe(registration, resources, labels, env, identity_protocol)
    if not all(item["running"] for item in observed.values()):
        raise ValueError("Managed generation is not running")

    api_mcp = supervisor._json(["container", "inspect", "--format=json", resources["api"], resources["mcp"]])
    if not isinstance(api_mcp, list) or {item.get("Id") for item in api_mcp} != {resources["api"], resources["mcp"]}:
        raise ValueError("Managed generation identity unavailable")
    by_id = {item["Id"]: item for item in api_mcp}
    pins = []
    for role in ("api", "mcp"):
        item = by_id[resources[role]]
        pins.append({"service_id": role, "role": role, "container_id": item["Id"],
                     "image_id": "sha256:" + item["Image"].removeprefix("sha256:"),
                     "runtime_sha256": management_generation.runtime_digest(item)})

    ingress_observation = ingress.observe(installation, generation_id)
    if ingress_observation["status"] != "running":
        raise ValueError("Managed ingress unavailable")
    item = supervisor._json(["container", "inspect", "--format=json", ingress_observation["container_id"]])
    if len(item) != 1:
        raise ValueError("Managed ingress identity unavailable")
    pins.append({"service_id": "ingress", "role": "ingress", "container_id": item[0]["Id"],
                 "image_id": "sha256:" + item[0]["Image"].removeprefix("sha256:"),
                 "runtime_sha256": management_generation.runtime_digest(item[0])})

    registration_protocol = identity_protocol
    generation = ManagedGeneration(protocol="lynewright.container-generation.v1",
        storage_identity_protocol=(registration_protocol if registration_protocol != "device-inode.v1" else None),
        profile="managed-private-v1",
        release_identity=baseline_release_identity(installation), id=generation_id,
        members=pins, volumes=[resources["data"], resources["packages"]], networks=[resources["network"]])
    mountpoints = {name: supervisor._observe_volume(name, labels, resources[
        "data_identity" if name == resources["data"] else "packages_identity"],
        identity_protocol=registration_protocol)[0]
        for name in generation.volumes}
    database_path = str(Path(mountpoints[resources["data"]]) / "lynewright.sqlite3")
    stores = [SnapshotStore(volume=resources["data"], name="lynewright.sqlite3", kind="sqlite"),
              SnapshotStore(volume=resources["data"], name="media", kind="files"),
              SnapshotStore(volume=resources["packages"], name="packages", kind="files")]
    services = [ManagedService(id=role, unit=f"lynewright-{role}.service", unit_sha256="0" * 64)
                for role in ("api", "mcp", "ingress")]
    client = ManagementClient(id="export-only", token_sha256=token_digest("lwm_" + "a" * 43),
                              expires_at=1, enabled=False, services=["api", "mcp", "ingress"])
    config = ManagementConfig(version=1, installation_id=installation, audience="https://export.invalid/mcp",
        clients=[client], services=services, approver_public_key="a" * 64, generation=generation,
        snapshot_stores=stores, database_path=database_path)
    from deployer.management_generation import GenerationHost
    current = GenerationHost().observe(config, include_paths=True)
    snapshots._validate_roots(config, current["_volume_paths"])
    stores_value = [store.model_dump() for store in stores]
    exported = {"generation": generation.model_dump(), "snapshot_stores": stores_value,
                "database_path": database_path, "network_id": resources["network_id"]}
    return {"protocol": "lynewright.managed-generation-export.v1", "installation_id": installation,
            "generation": generation.model_dump(), "service_ids": ["api", "mcp", "ingress"],
            "snapshot_stores": stores_value, "database_path": database_path,
            "network_id": resources["network_id"],
            "observed_pins_sha256": hashlib.sha256(canonical(exported)).hexdigest(),
            "scope": "registered-rootless-container-consumers",
            "cutover_authorized": False}


def main() -> None:
    if not sys.flags.isolated:
        raise SystemExit("Python isolated mode is required")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation")
    parser.add_argument("generation")
    args = parser.parse_args()
    try:
        result = export(args.installation, args.generation)
        raw = json.dumps(result, sort_keys=True, separators=(",", ":"))
        if len(raw.encode("utf-8")) > 16384:
            raise ValueError("Export limit")
    except Exception:
        raise SystemExit("Managed generation export unavailable or unverified") from None
    print(raw)


if __name__ == "__main__":
    main()
