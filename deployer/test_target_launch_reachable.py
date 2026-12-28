"""The reachable (v2) target launch joins only the fenced source's recorded internal network."""
import copy
import hashlib

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import management_generation_launch as launch
from deployer.management_journal import canonical
from deployer.test_target_launch_adapter import target_runtime
from deployer.test_managed_generation_supervisor import host

NETWORK = {"name": "lynewright-" + "c" * 32 + "-network", "id": "d" * 64}


def _attached(item, address="10.89.0.7"):
    item = copy.deepcopy(item)
    item["HostConfig"]["NetworkMode"] = "bridge"
    item["NetworkSettings"]["Networks"] = {NETWORK["name"]: {"NetworkID": NETWORK["id"], "IPAddress": address,
                                                             "IPPrefixLen": 24, "Gateway": "10.89.0.1"}}
    return item


def _inspect(runtime, item, expected_env, volumes, monkeypatch, **kwargs):
    monkeypatch.setattr(supervisor, "_json", lambda args: {"version": {"Version": "6.1.4"}} if args[0] == "info" else [item])
    return runtime.inspect(item["Id"], installation="test", generation="target-v3", operation_id="b" * 32, role="api",
                           image_id="sha256:" + "f" * 64, volumes=volumes, expected_env=expected_env, **kwargs)


def test_reachable_policy_differs_only_in_network_and_keeps_traffic_closed():
    changed = {k for k in launch.REACHABLE_POLICY if launch.REACHABLE_POLICY[k] != launch.POLICY.get(k)}
    assert changed == {"protocol", "network", "ingress"}
    assert launch.REACHABLE_POLICY["cutover_authorized"] is False and launch.REACHABLE_POLICY["ingress"].endswith("closed")


def test_create_joins_named_network_without_publishing(target_runtime, monkeypatch, tmp_path):
    runtime, _, volumes, _, _ = target_runtime
    captured = []
    monkeypatch.setattr(supervisor, "_run", lambda args: captured.append(args) or ("a" * 64).encode())
    runtime.create(installation="test", generation="target-v3", operation_id="b" * 32, role="api",
                   image_id="sha256:" + "f" * 64, volumes=volumes, env_path=tmp_path / "private.env", network=NETWORK)
    args = captured[0]
    assert "--network=" + NETWORK["name"] in args and "--network=none" not in args
    assert not any(arg.startswith(("--publish", "-p", "--network-alias", "--dns")) for arg in args)


def test_inspect_admits_exact_attached_network_only(target_runtime, monkeypatch):
    runtime, item, volumes, _, expected_env = target_runtime
    assert _inspect(runtime, _attached(item), expected_env, volumes, monkeypatch, network=NETWORK)["running"] is False
    with pytest.raises(ValueError, match="sandbox"):
        _inspect(runtime, _attached(item), expected_env, volumes, monkeypatch)  # v1 must stay networkless
    with pytest.raises(ValueError, match="sandbox"):
        _inspect(runtime, item, expected_env, volumes, monkeypatch, network=NETWORK)  # v2 must be attached


@pytest.mark.parametrize("defect", ["wrong-id", "public-ip", "two-networks", "ipv6", "published", "host-mode"])
def test_inspect_refuses_network_substitution_or_exposure(target_runtime, monkeypatch, defect):
    runtime, item, volumes, _, expected_env = target_runtime
    value = _attached(item)
    networks = value["NetworkSettings"]["Networks"]
    if defect == "wrong-id":
        networks[NETWORK["name"]]["NetworkID"] = "e" * 64
    elif defect == "public-ip":
        networks[NETWORK["name"]]["IPAddress"] = "8.8.8.8"
    elif defect == "two-networks":
        networks["podman"] = {"NetworkID": "f" * 64, "IPAddress": "10.88.0.2"}
    elif defect == "ipv6":
        networks[NETWORK["name"]]["GlobalIPv6Address"] = "fd00::2"
    elif defect == "published":
        value["HostConfig"]["PortBindings"] = {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8000"}]}
    else:
        value["HostConfig"]["NetworkMode"] = "host"
    with pytest.raises(ValueError, match="sandbox"):
        _inspect(runtime, value, expected_env, volumes, monkeypatch, network=NETWORK)


def _intent(policy):
    return {"launch_policy": policy, "policy_sha256": hashlib.sha256(canonical(policy)).hexdigest(),
            "source_generation": "baseline-01"}


def test_policy_of_requires_known_policy_and_digest():
    assert launch.policy_of(_intent(launch.POLICY)) == launch.POLICY
    assert launch.policy_of(_intent(launch.REACHABLE_POLICY)) == launch.REACHABLE_POLICY
    for intent in (_intent(dict(launch.POLICY, network="bridge")),
                   {**_intent(launch.REACHABLE_POLICY), "policy_sha256": "0" * 64}):
        with pytest.raises(ValueError):
            launch.policy_of(intent)


def test_launch_network_binds_recorded_source_network(monkeypatch):
    monkeypatch.setattr(launch, "source_network", lambda installation, generation: dict(NETWORK))
    assert launch.launch_network("test", _intent(launch.POLICY)) is None
    assert launch.launch_network("test", _intent(launch.REACHABLE_POLICY)) == NETWORK
    assert launch.launch_network("test", _intent(launch.REACHABLE_POLICY), {"network": NETWORK}) == NETWORK
    for resources, intent in (({"network": {**NETWORK, "id": "0" * 64}}, launch.REACHABLE_POLICY),
                              ({}, launch.REACHABLE_POLICY), ({"network": NETWORK}, launch.POLICY)):
        with pytest.raises(ValueError, match="network changed"):
            launch.launch_network("test", _intent(intent), resources)
    assert launch._net(None) == {} and launch._net(NETWORK) == {"network": NETWORK}


def test_created_container_has_no_address_until_started(target_runtime, monkeypatch):
    """Native Podman 6: a created, not-started container on a named network reports an empty IPAddress."""
    runtime, item, volumes, _, expected_env = target_runtime
    created = _attached(item, address="")
    assert _inspect(runtime, created, expected_env, volumes, monkeypatch, network=NETWORK, running=False)["running"] is False
    started = _attached(item)
    started["State"].update(Running=True, Pid=42)
    assert _inspect(runtime, started, expected_env, volumes, monkeypatch, network=NETWORK, running=True)["running"] is True
    unaddressed = _attached(item, address="")
    unaddressed["State"].update(Running=True, Pid=42)
    with pytest.raises(ValueError, match="sandbox"):
        _inspect(runtime, unaddressed, expected_env, volumes, monkeypatch, network=NETWORK, running=True)
    stale = _attached(item, address="8.8.8.8")
    with pytest.raises(ValueError, match="sandbox"):
        _inspect(runtime, stale, expected_env, volumes, monkeypatch, network=NETWORK, running=False)
