import hashlib
import json
import os
import shutil
import sqlite3
import time

import pytest
from execution_contracts import NodeMcpBuildIntent, SourceBuildWorkerCapabilities, canonical_json
from execution_contracts.node_recipe import RECIPE_SHA256

if os.name == "nt":
    pytest.skip("Source worker imports require Linux Unix sockets.", allow_module_level=True)

from deployer.source_worker import SourceWorker
from tools.verification.source_fixtures import inputs


def test_failure_resources_retains_only_cgroup_counters():
    worker = SourceWorker.__new__(SourceWorker)
    worker.name = lambda intent: "owned-build"
    commands = []
    def podman(args, **kwargs):
        commands.append(args)
        return json.dumps({"memory.events": "low 0\nmax 14\noom 2\noom_kill 1\n",
                           "memory.peak": "1073741824\n", "memory.max": "1073741824\n"})
    worker.podman = podman
    assert worker.failure_resources(None) == {
        "memory_events": {"max": 14, "oom": 2, "oom_kill": 1},
        "memory_peak_bytes": 1073741824, "memory_limit_bytes": 1073741824}
    assert commands[0][:5] == ["exec", "owned-build", "python", "-I", "-c"]


def test_failure_resources_unavailable_does_not_mask_original_failure():
    worker = SourceWorker.__new__(SourceWorker)
    worker.name = lambda intent: "owned-build"
    def podman(*args, **kwargs):
        raise RuntimeError("container already exited")
    worker.podman = podman
    assert worker.failure_resources(None) == {"status": "unavailable"}


def test_underfunded_build_is_rejected_before_podman_create(tmp_path):
    fixture_dir = tmp_path / "fixtures"
    build = inputs(fixture_dir)
    image = "localhost/fixture@sha256:" + "a" * 64
    worker_id = "dw_" + "f" * 32
    intent = NodeMcpBuildIntent.model_validate({
        **build,
        "build_id": "bld_" + "e" * 32,
        "tenant_id": "ten_fixture",
        "project_id": "fixture-project",
        "integration_id": "lynewright.fixture",
        "worker_id": worker_id,
        "lockfile_version": 3,
        "target_platform": "linux/amd64",
        "recipe_version": 1,
        "recipe_sha256": RECIPE_SHA256,
        "node_version": "24.0.0",
        "npm_version": "11.0.0",
        "entrypoint": "server.js",
        "runtime_argv": ["node", "server.js"],
        "builder_image": image,
        "runtime_image": image,
        "memory_bytes": 128 * 1024 * 1024,
    })
    digest = hashlib.sha256(canonical_json(intent).encode()).hexdigest()
    capabilities = SourceBuildWorkerCapabilities.model_validate({
        "worker_id": worker_id,
        "observed_at": int(time.time()),
        "source_build_enabled": True,
        "recipe_versions": [1],
        "recipe_sha256_digests": [RECIPE_SHA256],
        "platforms": ["linux/amd64"],
        "transports": ["mcp_http"],
        "builder_images": [image],
        "runtime_images": [image],
        "toolchains": [{"builder_image": image, "runtime_image": image, "target_platform": "linux/amd64",
                        "node_version": "24.0.0", "npm_version": "11.0.0"}],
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

    worker = SourceWorker.__new__(SourceWorker)
    worker.worker_id = worker_id
    worker.root = tmp_path / "worker"
    worker.root.mkdir()
    worker.db = sqlite3.connect(":memory:")
    worker.db.row_factory = sqlite3.Row
    worker.db.execute("CREATE TABLE builds(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,lease_id TEXT NOT NULL,phase TEXT NOT NULL,artifact_json TEXT NOT NULL DEFAULT '{}',result_json TEXT NOT NULL DEFAULT '{}')")
    worker.toolchain = capabilities.toolchains[0].model_dump(mode="json")
    worker.stopping = False
    worker.capabilities = lambda: capabilities
    commands = []
    completed = []

    def podman(args, **_kwargs):
        commands.append(args)
        raise AssertionError("underfunded builds must not reach Podman")

    def download(path, destination, **kwargs):
        kwargs["check"]()
        name = "source.tar.gz" if path.endswith("/source") else "dependencies.zip"
        shutil.copyfile(fixture_dir / name, destination)

    worker.podman = podman
    worker.download = download
    worker.remove_owned_container = lambda *_args: None
    worker.request = lambda path, payload=None: completed.append(payload) if path.endswith("/complete") else {"active": True}
    worker.build({"intent": intent.model_dump(mode="json"), "intent_hash": digest,
                  "lease_id": "e" * 48, "lease_until": time.time() + 120})

    assert commands == []
    assert completed[0]["result"]["status"] == "failed"
    assert "source_build_memory_budget_too_small" in completed[0]["result"]["diagnostic_excerpt"]
    failure = json.loads((worker.root / intent.build_id / "failure-log.txt").read_text())
    assert failure["error_type"] == "SourceInputError"
