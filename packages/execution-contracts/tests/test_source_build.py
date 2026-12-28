from __future__ import annotations

import pytest
from pydantic import ValidationError

from execution_contracts import (
    NodeMcpBuildIntent, SourceArchive, SourceBuildResult, SourceBuildWorkerCapabilities,
    assert_source_build_worker_compatible,
)


IMAGE_A = "localhost/node-builder@sha256:" + "a" * 64
IMAGE_B = "localhost/node-runtime@sha256:" + "b" * 64
HASH = "c" * 64


def intent(**overrides):
    value = {
        "build_id": "bld_" + "1" * 32,
        "tenant_id": "tenant-a",
        "project_id": "project-a",
        "integration_id": "lynewright.search-service",
        "worker_id": "dw_" + "2" * 32,
        "source": {
            "repository_url": "https://github.com/acme/search-server",
            "commit": "3" * 40,
            "media_id": "med_" + "4" * 24,
            "archive_sha256": HASH,
            "archive_bytes": 1024,
        },
        "lockfile_sha256": "d" * 64,
        "lockfile_version": 3,
        "dependencies": {
            "media_id": "med_" + "5" * 24,
            "bundle_sha256": "6" * 64,
            "bundle_bytes": 4096,
            "lockfile_sha256": "d" * 64,
            "manifest_sha256": "7" * 64,
            "package_count": 12,
            "target_platform": "linux/amd64",
        },
        "target_platform": "linux/amd64",
        "recipe_version": 1,
        "recipe_sha256": "8" * 64,
        "node_version": "22.14.0",
        "npm_version": "10.9.2",
        "entrypoint": "dist/server.js",
        "runtime_argv": ["node", "dist/server.js"],
        "builder_image": IMAGE_A,
        "runtime_image": IMAGE_B,
    }
    value.update(overrides)
    return value


def test_node_mcp_build_intent_is_frozen_and_canonicalizes_source():
    parsed = NodeMcpBuildIntent.model_validate(intent(source={
        **intent()["source"], "repository_url": "https://github.com/acme/search-server.git/",
    }))
    assert parsed.source.repository_url == "https://github.com/acme/search-server"
    with pytest.raises(ValidationError):
        parsed.cpu_millis = 4000


@pytest.mark.parametrize("field,value", [
    ("source_root", "../outside"),
    ("lockfile_path", "../package-lock.json"),
    ("entrypoint", "dist/../../run.js"),
    ("entrypoint", "dist\\server.js"),
    ("service_port", 80),
    ("egress_profile", "public_internet"),
    ("builder_image", "node:22"),
    ("target_platform", "linux/386"),
    ("install_scripts_policy", "run_all"),
    ("runtime_argv", ["/bin/sh", "-c", "node dist/server.js"]),
])
def test_node_mcp_build_intent_rejects_unsafe_or_unsupported_values(field, value):
    with pytest.raises(ValidationError):
        NodeMcpBuildIntent.model_validate(intent(**{field: value}))


def test_source_archive_requires_immutable_github_identity_and_bounded_bytes():
    with pytest.raises(ValidationError):
        SourceArchive.model_validate({
            "repository_url": "https://github.com/acme/server/tree/main",
            "commit": "3" * 40,
            "media_id": "med_" + "4" * 24,
            "archive_sha256": HASH,
            "archive_bytes": 1024,
        })
    with pytest.raises(ValidationError):
        NodeMcpBuildIntent.model_validate(intent(source={
            **intent()["source"], "archive_bytes": 50_000_001,
        }))


def test_source_build_result_requires_consistent_failure_status():
    base = {
        "build_id": "bld_" + "1" * 32,
        "intent_sha256": HASH,
        "builder_image": IMAGE_A,
        "output_image_id": "sha256:" + "e" * 64,
        "source_archive_sha256": HASH,
        "lockfile_sha256": HASH,
        "dependency_bundle_sha256": "d" * 64,
        "recipe_sha256": "f" * 64,
        "target_platform": "linux/amd64",
        "provenance_sha256": "a" * 64,
        "completed_at": 1,
        "status": "failed",
    }
    with pytest.raises(ValidationError):
        SourceBuildResult.model_validate(base)
    parsed = SourceBuildResult.model_validate({**base, "error_code": "dependency_lock_invalid"})
    assert parsed.status == "failed"


def test_node_build_intent_binds_source_dependencies_and_execution_policy():
    value = intent()
    with pytest.raises(ValidationError, match="dependency bundle must match"):
        NodeMcpBuildIntent.model_validate({
            **value,
            "dependencies": {**value["dependencies"], "lockfile_sha256": "9" * 64},
        })
    with pytest.raises(ValidationError, match="network policy digest"):
        NodeMcpBuildIntent.model_validate({**value, "egress_profile": "public_http_brokered"})
    parsed = NodeMcpBuildIntent.model_validate({
        **value,
        "egress_profile": "public_http_brokered",
        "network_policy_sha256": "9" * 64,
        "credential_refs": ["credential:web-search"],
    })
    assert parsed.recipe_version == 1
    assert parsed.dependencies.target_platform == parsed.target_platform


def test_source_build_worker_capability_admission_checks_freshness_and_enforced_limits():
    build_intent = NodeMcpBuildIntent.model_validate(intent())
    caps = SourceBuildWorkerCapabilities.model_validate({
        "worker_id": build_intent.worker_id,
        "observed_at": 10_000,
        "source_build_enabled": True,
        "recipe_versions": [1],
        "recipe_sha256_digests": [build_intent.recipe_sha256],
        "platforms": ["linux/amd64"],
        "transports": ["mcp_http"],
        "builder_images": [build_intent.builder_image],
        "runtime_images": [build_intent.runtime_image],
        "toolchains": [{"builder_image": build_intent.builder_image, "runtime_image": build_intent.runtime_image,
                        "target_platform": build_intent.target_platform, "node_version": build_intent.node_version,
                        "npm_version": build_intent.npm_version}],
        "rootless_podman": True,
        "cgroup_v2": True,
        "offline_build_network": True,
        "enforceable_storage_quota": True,
        "max_concurrent_builds": 1,
        "active_builds": 0,
        "max_cpu_millis": 2000,
        "max_memory_bytes": 1_073_741_824,
        "max_pids": 256,
        "max_build_disk_bytes": 2_000_000_000,
        "max_build_timeout_seconds": 900,
    })
    assert_source_build_worker_compatible(build_intent, caps, now_epoch=10_030)
    with pytest.raises(ValueError, match="worker_capabilities_stale"):
        assert_source_build_worker_compatible(build_intent, caps, now_epoch=10_200)
    with pytest.raises(ValueError, match="source_build_not_supported"):
        assert_source_build_worker_compatible(
            build_intent, caps.model_copy(update={"source_build_enabled": False}), now_epoch=10_030,
        )
    with pytest.raises(ValueError, match="source_build_resource_limits_unsupported"):
        assert_source_build_worker_compatible(
            build_intent, caps.model_copy(update={"max_build_disk_bytes": 100_000_000}), now_epoch=10_030,
        )
    with pytest.raises(ValueError, match="source_build_image_unavailable"):
        assert_source_build_worker_compatible(
            build_intent, caps.model_copy(update={"runtime_images": []}), now_epoch=10_030,
        )
    with pytest.raises(ValueError, match="source_build_capacity_unavailable"):
        assert_source_build_worker_compatible(
            build_intent, caps.model_copy(update={"active_builds": 1}), now_epoch=10_030,
        )
