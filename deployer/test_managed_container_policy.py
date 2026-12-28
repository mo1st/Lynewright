"""Capability metadata must prove the requested complete drop, never guess it."""
import pytest

from deployer import managed_container_policy as policy


@pytest.mark.parametrize("version", ["6.0.0", "6.1.2", "7.0.0"])
def test_named_mount_preflight_admits_supported_stable_releases(version):
    policy.require_named_volume_nocreate({"version": {"Version": version}})


@pytest.mark.parametrize("facts", [{}, None, {"version": None}, {"version": []},
                                  {"version": {"Version": "4.9.3"}},
                                  {"version": {"Version": "5.4.2"}},
                                  {"version": {"Version": "6.0.0-rc1"}},
                                  {"version": {"Version": 6}}])
def test_named_mount_preflight_refuses_unsupported_or_unknown_versions(facts):
    with pytest.raises(ValueError, match="nocreate"):
        policy.require_named_volume_nocreate(facts)


def runtime():
    return {"host": {"security": {"rootless": True, "capabilities": "CAP_CHOWN,CAP_SETUID"}, "cgroupVersion": "v2"}}


def test_tmpfs_accepts_only_known_runtime_defaults_and_reordered_flags():
    expected = {'/tmp': 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'}
    actual = {'/tmp': 'mode=1777,noexec,nodev,nosuid,rw,size=16777216,rprivate,tmpcopyup'}
    assert policy.tmpfs_matches(actual, expected)
    assert policy.tmpfs_matches(expected, expected)


@pytest.mark.parametrize('extra', ['exec', 'suid', 'dev', 'size=33554432', 'mode=0777', 'rw', 'shared', 'uid=0', ''])
def test_tmpfs_conflicting_duplicate_or_unknown_flags_refuse(extra):
    expected = {'/tmp': 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'}
    assert not policy.tmpfs_matches({'/tmp': expected['/tmp'] + ',' + extra}, expected)


@pytest.mark.parametrize('actual', [None, [], {'/data': 'rw'}, {'/tmp': None},
                                   {'/tmp': 'rw,nosuid,nodev,size=16777216,mode=1777'},
                                   {'/tmp': 'rw,nosuid,nodev,noexec,size=16777216,mode=1777', '/extra': 'rw'}])
def test_tmpfs_unknown_mounts_types_or_missing_protections_refuse(actual):
    assert not policy.tmpfs_matches(actual, {'/tmp': 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'})


def container():
    return {"HostConfig": {"CapAdd": [], "CapDrop": ["CAP_CHOWN", "CAP_SETUID"]},
        "Config": {"CreateCommand": ["/usr/bin/podman", "create", "--cap-drop=ALL"]},
        "EffectiveCaps": None, "BoundingCaps": None}


def test_expanded_podman_drop_requires_complete_current_policy():
    assert policy.all_capabilities_dropped(container(), runtime)
    literal = {"HostConfig": {"CapAdd": [], "CapDrop": ["ALL"]}}
    assert policy.all_capabilities_dropped(literal, lambda: pytest.fail("literal form needs no policy lookup"))


@pytest.mark.parametrize("change", ["partial", "added", "effective", "bounding", "no_request", "no_policy", "not_rootless", "malformed", "duplicate"])
def test_ambiguous_or_unsafe_capabilities_refuse(change):
    item, facts = container(), runtime()
    if change == "partial": item["HostConfig"]["CapDrop"] = ["CAP_CHOWN"]
    elif change == "added": item["HostConfig"]["CapAdd"] = ["CAP_SYS_ADMIN"]
    elif change == "effective": item["EffectiveCaps"] = ["CAP_CHOWN"]
    elif change == "bounding": item["BoundingCaps"] = ["CAP_SETUID"]
    elif change == "no_request": item["Config"]["CreateCommand"] = ["podman", "create"]
    elif change == "no_policy": facts["host"]["security"].pop("capabilities")
    elif change == "not_rootless": facts["host"]["security"]["rootless"] = False
    elif change == "malformed": item["HostConfig"]["CapDrop"] = [None]
    else: item["HostConfig"]["CapDrop"] *= 2
    assert not policy.all_capabilities_dropped(item, lambda: facts)


def test_literal_all_does_not_override_observed_capabilities():
    item = container()
    item["HostConfig"]["CapDrop"] = ["ALL"]
    item["BoundingCaps"] = ["CAP_SYS_ADMIN"]
    assert not policy.all_capabilities_dropped(item, runtime)


def test_changed_policy_source_refuses(monkeypatch):
    monkeypatch.setattr(policy, "_SOURCE", "0" * 64)
    assert not policy.all_capabilities_dropped(container(), runtime)


def test_entrypoint_normalization_does_not_parse_shell_commands():
    assert policy.entrypoint_matches("python", ["python"])
    assert policy.entrypoint_matches(["python", "-I"], ["python", "-I"])
    assert not policy.entrypoint_matches("python -I", ["python", "-I"])
    assert not policy.entrypoint_matches("sh -c python", ["python"])


def test_environment_order_and_runtime_marker_only():
    assert policy.environment_matches(["B=2", "container=podman", "A=1"], ["A=1", "B=2"])
    assert policy.environment_matches(["A=1", "container=podman"], {"A": "1"})


@pytest.mark.parametrize("user,home", [("0:0", "/root"), ("10001:10001", "/"), ("10001:10001", "")])
def test_runtime_home_and_hostname_are_derived_from_exact_profile_and_container(user, home):
    item = {"Id": "a" * 64, "Config": {"User": user, "Hostname": "a" * 12}}
    values = ["A=1", "HOME=" + home, "HOSTNAME=" + "a" * 12, "container=podman"]
    assert policy.environment_matches(values, {"A": "1"}, item)
    assert not policy.environment_matches(values + ["HOME=" + home], {"A": "1"}, item)
    assert not policy.environment_matches(["A=1", "HOME=/unexpected"], {"A": "1"}, item)
    assert not policy.environment_matches(["A=1", "HOSTNAME=foreign"], {"A": "1"}, item)


def test_restart_empty_home_does_not_override_explicit_home_or_other_users():
    item = {"Config": {"User": "10001:10001"}}
    assert not policy.environment_matches(["HOME="], {"HOME": "/"}, item)
    for user in ("0:0", "123:123", "", None):
        assert not policy.environment_matches(["HOME="], {}, {"Config": {"User": user}})


@pytest.mark.parametrize("actual", [["A=1", "A=1"], ["A=2"], ["A=1", "HTTP_PROXY=unexpected"],
                                  ["A=1", "container=other"], ["A=1", "HOME=/root"]])
def test_environment_unknown_changes_and_duplicates_refuse(actual):
    assert not policy.environment_matches(actual, {"A": "1"})


def test_only_inherited_labels_from_the_exact_image_are_admitted():
    expected = {"lynewright.role": "ingress"}
    item = {"Image": "a" * 64, "Config": {"Labels": expected | {"io.buildah.version": "1.33"}}}
    image = {"Id": "sha256:" + "a" * 64, "Config": {"Labels": {"io.buildah.version": "1.33"}}}
    assert policy.labels_match(item, expected, lambda: image)
    assert not policy.labels_match(item, expected, lambda: image | {"Id": "b" * 64})
    item["Config"]["Labels"]["io.buildah.version"] = "forged"
    assert not policy.labels_match(item, expected, lambda: image)
    item["Config"]["Labels"] = expected | {"lynewright.unauthorized": "true"}
    assert not policy.labels_match(item, expected, lambda: image)
