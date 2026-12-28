import json
import sqlite3
import time

import pytest

from app.services import source_builds
from execution_contracts import SourceBuildWorkerCapabilities
from execution_contracts.node_recipe import RECIPE_SHA256, RECIPE_VERSION


@pytest.mark.parametrize(
    ("enabled", "expected_ready", "expected_status"),
    [(True, True, "available"), (False, False, "at_capacity")],
)
def test_source_worker_capacity_status_mapping_is_unchanged(
    monkeypatch, enabled, expected_ready, expected_status
):
    worker_id = "dw_" + "a" * 32
    image = "docker.io/fixture/source@sha256:" + "b" * 64
    caps = SourceBuildWorkerCapabilities.model_validate({
        "worker_id": worker_id,
        "observed_at": int(time.time()),
        "source_build_enabled": enabled,
        "source_derivation_supported": True,
        "recipe_versions": [RECIPE_VERSION],
        "recipe_sha256_digests": [RECIPE_SHA256],
        "platforms": ["linux/amd64"],
        "transports": ["mcp_http"],
        "builder_images": [image],
        "runtime_images": [image],
        "toolchains": [{
            "builder_image": image, "runtime_image": image, "target_platform": "linux/amd64",
            "node_version": "24.0.0", "npm_version": "11.0.0",
        }],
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
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE deployment_workers(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,enabled INTEGER NOT NULL);
        CREATE TABLE source_worker_capabilities(
            worker_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,report_json TEXT NOT NULL,received_at REAL NOT NULL
        );
    """)
    db.execute("INSERT INTO deployment_workers VALUES(?,?,1)", (worker_id, "ten_default"))
    db.execute(
        "INSERT INTO source_worker_capabilities VALUES(?,?,?,?)",
        (worker_id, "ten_default", json.dumps(caps.model_dump(mode="json")), time.time()),
    )
    db.commit()
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "1")
    monkeypatch.setattr(source_builds, "current_install_policy", lambda: "managed")
    monkeypatch.setattr(
        "app.services.source_resource_limits.effective_build_caps",
        lambda _db, _tenant, value: value,
    )

    result = source_builds.source_worker_summary(db, "ten_default", worker_id)

    assert result["source_build_ready"] is expected_ready
    assert result["source_build_status"] == expected_status
    db.close()
