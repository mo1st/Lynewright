"""Reachable-target peers are admitted on a source network only by exact journaled identity."""
import copy

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import management_generation_materialize as materialize

RESOURCES = {"network": "lynewright-" + "c" * 32 + "-network", "network_id": "d" * 64,
             "data": "lynewright-source-data", "packages": "lynewright-source-packages"}
LABELS = {"lynewright.installation": "test", "lynewright.generation": "target-v2",
          "lynewright.operation": "b" * 32, "lynewright.role": "api"}
BINDING = {"network": RESOURCES["network"], "network_id": RESOURCES["network_id"], "image_id": "sha256:" + "f" * 64,
           "role": "api", "launch_id": "b" * 32, "labels": LABELS}


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_identity", lambda installation, generation: ({}, tmp_path))
    supervisor.register_network_peer("test", "source-v1", "a" * 64, BINDING)
    return tmp_path


def _item(**changes):
    item = {"Id": "a" * 64, "Image": "sha256:" + "f" * 64, "Config": {"Labels": dict(LABELS)},
            "HostConfig": {"PortBindings": {}, "Privileged": False},
            "NetworkSettings": {"Networks": {RESOURCES["network"]: {"NetworkID": RESOURCES["network_id"]}}},
            "Mounts": [{"Type": "volume", "Name": "lynewright-target-data", "Source": "/srv/target/data"}]}
    for path, value in changes.items():
        target = item
        keys = path.split(".")
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
    return item


def test_exact_journaled_peer_is_known(journal):
    assert supervisor.known_network_peer(_item(), "test", "source-v1", RESOURCES, ["/srv/source/data"]) is True


def test_unjournaled_container_is_not_a_peer(journal):
    assert supervisor.known_network_peer(_item(Id="e" * 64), "test", "source-v1", RESOURCES, []) is False


@pytest.mark.parametrize("changes", [
    {"Image": "sha256:" + "0" * 64},
    {"Config.Labels": {**LABELS, "lynewright.role": "mcp"}},
    {"Config.Labels": {**LABELS, "lynewright.generation": "source-v1"}},
    {"NetworkSettings.Networks": {RESOURCES["network"]: {"NetworkID": "e" * 64}}},
    {"NetworkSettings.Networks": {RESOURCES["network"]: {"NetworkID": RESOURCES["network_id"]}, "podman": {"NetworkID": "1" * 64}}},
    {"HostConfig.PortBindings": {"8000/tcp": [{"HostPort": "8000"}]}},
    {"Mounts": [{"Type": "volume", "Name": RESOURCES["data"], "Source": "/srv/other"}]},
    {"Mounts": [{"Type": "bind", "Source": "/srv/source/data/inner"}]},
])
def test_changed_peer_or_source_store_access_refuses(journal, changes):
    with pytest.raises(ValueError):
        supervisor.known_network_peer(_item(**changes), "test", "source-v1", RESOURCES, ["/srv/source/data"])


def test_registration_is_idempotent_and_immutable(journal):
    supervisor.register_network_peer("test", "source-v1", "a" * 64, BINDING)
    with pytest.raises(ValueError, match="changed"):
        supervisor.register_network_peer("test", "source-v1", "a" * 64, {**BINDING, "role": "mcp"})
    for bad in ({**BINDING, "role": "ingress"}, {k: v for k, v in BINDING.items() if k != "labels"}):
        with pytest.raises(ValueError):
            supervisor.register_network_peer("test", "source-v1", "c" * 64, bad)


def test_prepared_release_plan_reads_real_supervisor_journal_rows(tmp_path):
    import json as _json
    with supervisor._journal(tmp_path) as db:
        db.execute("INSERT INTO release_plans VALUES(?,?,?,?,?,?)", ("test", "target-01", "source-v1", "prepared",
                   _json.dumps({"b": 1}).encode(), _json.dumps({"s": 2}).encode()))
        db.commit()
    assert materialize.prepared_release_plan(tmp_path, "test", "target-01") == ({"b": 1}, {"s": 2})
    with supervisor._journal(tmp_path) as db:
        db.execute("UPDATE release_plans SET phase='uncertain'")
        db.commit()
    with pytest.raises(ValueError, match="Prepared target release"):
        materialize.prepared_release_plan(tmp_path, "test", "target-01")
    with pytest.raises(ValueError, match="Prepared target release"):
        materialize.prepared_release_plan(tmp_path, "test", "missing")
