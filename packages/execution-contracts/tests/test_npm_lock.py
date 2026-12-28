from __future__ import annotations

import base64
import hashlib
import json

import pytest

from execution_contracts import NpmLockAdmissionError, parse_npm_lockfile
from execution_contracts.npm_lock import select_npm_lockfile


_INTEGRITY = "sha512-" + base64.b64encode(hashlib.sha512(b"locked tarball").digest()).decode("ascii")


def package(name: str, version: str = "1.0.0", **extra):
    return {
        "name": name,
        "version": version,
        "resolved": f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz",
        "integrity": _INTEGRITY,
        **extra,
    }


def lockfile(packages: dict) -> bytes:
    return json.dumps({"name": "sample", "lockfileVersion": 3, "packages": packages}).encode()


@pytest.mark.parametrize("target,cpu,other", [("linux/amd64", "x64", "arm64"), ("linux/arm64", "arm64", "x64")])
def test_target_selection_omits_only_incompatible_optional_variants(target, cpu, other):
    packages = {
        "": {"dependencies": {"common": "1.0.0"}},
        "node_modules/common": package("common"),
        "node_modules/native": package("native", optional=True, os=["linux"], cpu=[cpu]),
        "node_modules/other": package("other", optional=True, os=["linux"], cpu=[other]),
        "node_modules/mac": package("mac", optional=True, os=["!linux"]),
        "node_modules/mac/node_modules/helper": package("helper"),
        "node_modules/musl": package("musl", optional=True, os=["linux"], libc=["musl"]),
    }
    report = select_npm_lockfile(lockfile(packages), target)
    assert {item["name"] for item in report["dependencies"]} == {"common", "native", "musl"}
    assert len(report["excluded_install_paths"]) == 3
    assert select_npm_lockfile(lockfile(packages))["package_count"] == 6


def test_target_selection_cannot_drop_a_required_edge():
    packages = {"": {"dependencies": {"mac": "1.0.0", "common": "1.0.0"}},
                "node_modules/common": package("common"),
                "node_modules/mac": package("mac", optional=True, os=["darwin"])}
    with pytest.raises(NpmLockAdmissionError) as error:
        select_npm_lockfile(lockfile(packages), "linux/amd64")
    assert error.value.code == "dependency_target_required_edge"


@pytest.mark.parametrize("condition,retained", [
    (["any"], True), (["!any"], True), (["any", "!darwin"], False),
    (["linux", "!linux"], False), (["!darwin"], True),
])
def test_target_selection_matches_npm_platform_list_rules(condition, retained):
    raw = lockfile({"": {"dependencies": {"common": "1.0.0"}},
                    "node_modules/common": package("common"),
                    "node_modules/native": package("native", optional=True, os=condition)})
    selected = select_npm_lockfile(raw, "linux/amd64")
    assert ("native" in {item["name"] for item in selected["dependencies"]}) is retained


def test_npm_lock_requires_a_complete_transitive_dependency_graph():
    valid = {
        "": {"name": "sample", "dependencies": {"foo": "^1"}},
        "node_modules/foo": package("foo", dependencies={"bar": "^2"}),
        "node_modules/foo/node_modules/bar": package("bar", "2.1.0"),
    }
    report = parse_npm_lockfile(lockfile(valid))
    assert report["dependency_graph_complete"] is True
    assert report["dependency_reference_count"] == 2
    assert report["package_count"] == 2


@pytest.mark.parametrize("packages,missing", [
    ({"": {"dependencies": {"missing": "^1"}}}, "missing"),
    ({
        "": {"dependencies": {"foo": "^1"}},
        "node_modules/foo": package("foo", dependencies={"missing": "^2"}),
    }, "missing"),
])
def test_npm_lock_rejects_missing_direct_and_transitive_requirements(packages, missing):
    with pytest.raises(NpmLockAdmissionError) as error:
        parse_npm_lockfile(lockfile(packages))
    assert error.value.code == "dependency_closure_incomplete"
    assert missing in str(error.value)


def test_npm_lock_allows_missing_optional_dependency_and_optional_peer():
    packages = {
        "": {
            "dependencies": {"foo": "^1"},
            "optionalDependencies": {"platform-extra": "^1"},
            "peerDependencies": {"host-api": "^2"},
            "peerDependenciesMeta": {"host-api": {"optional": True}},
        },
        "node_modules/foo": package("foo"),
    }
    report = parse_npm_lockfile(lockfile(packages))
    assert report["dependency_graph_complete"] is True
    assert report["dependency_reference_count"] == 3


def test_npm_lock_resolves_ancestor_dependency_from_nested_package():
    packages = {
        "": {"dependencies": {"foo": "^1", "shared": "^1"}},
        "node_modules/foo": package("foo", dependencies={"shared": "^1"}),
        "node_modules/shared": package("shared"),
    }
    assert parse_npm_lockfile(lockfile(packages))["dependency_graph_complete"] is True


def test_optional_platform_variants_are_retained_as_data_without_target_selection():
    packages = {"": {"optionalDependencies": {"linux-bin": "1.0.0", "mac-bin": "1.0.0"}},
                "node_modules/linux-bin": package("linux-bin", optional=True, os=["linux"], cpu=["x64"], libc=["glibc"]),
                "node_modules/mac-bin": package("mac-bin", optional=True, os=["darwin"], cpu=["arm64"])}
    report = parse_npm_lockfile(lockfile(packages))
    assert report["platform_optional_package_count"] == report["package_count"] == 2
    assert report["acquisition_platform_policy"] == "retain_all_locked_optional_variants"
    assert {tuple(item["platform_conditions"]["os"]) for item in report["dependencies"]} == {("linux",), ("darwin",)}


@pytest.mark.parametrize("conditions", [{"os": "linux"}, {"cpu": []}, {"os": ["linux", "linux"]},
                                        {"cpu": [True]}, {"libc": None}, {"os": ["linux\n"]}])
def test_optional_platform_conditions_must_be_bounded_valid_data(conditions):
    with pytest.raises(NpmLockAdmissionError) as error:
        parse_npm_lockfile(lockfile({"": {}, "node_modules/bin": package("bin", optional=True, **conditions)}))
    assert error.value.code == "dependency_platform_invalid"


def test_required_platform_package_remains_blocked_without_a_build_target():
    with pytest.raises(NpmLockAdmissionError) as error:
        parse_npm_lockfile(lockfile({"": {}, "node_modules/bin": package("bin", os=["linux"])}))
    assert error.value.code == "dependency_platform_required_unsupported"
