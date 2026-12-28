from pathlib import Path

import pytest

from deployer.supervisor import Supervisor


def test_supervisor_uses_only_fixed_first_party_agent_units(tmp_path):
    supervisor = object.__new__(Supervisor)
    supervisor.release = Path("/opt/lynewright-release")
    supervisor.python = supervisor.release / "deployer-venv/bin/python"
    supervisor.env_file = tmp_path / "worker.env"
    for module in ("deployer.worker", "deployer.source_worker", "deployer.source_runtime_worker"):
        unit = supervisor.unit_text(module)
        assert "EnvironmentFile=" + str(supervisor.env_file) in unit
        assert "Environment=PYTHONPATH=" + str(supervisor.release / "packages" / "execution-contracts") in unit
        assert "ExecStart=" + str(supervisor.python) + " -m " + module in unit
        assert "UMask=0077" in unit and "NoNewPrivileges" not in unit


def test_supervisor_requires_locally_allowlisted_digest_images(tmp_path, monkeypatch):
    image = "registry.example.test/runner@sha256:" + "a" * 64
    builder = "registry.example.test/builder@sha256:" + "b" * 64
    runtime = "registry.example.test/runtime@sha256:" + "c" * 64
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES", image)
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_BUILDER_IMAGE", builder)
    monkeypatch.setenv("LYNEWRIGHT_SOURCE_RUNTIME_IMAGE", runtime)
    supervisor = object.__new__(Supervisor)
    supervisor.api = "https://lynewright.example"
    supervisor.tenant = "ten_" + "1" * 16
    supervisor.project = "prj_" + "2" * 16
    supervisor.agent_root = tmp_path / "cw-123456789abc"
    claim = {"base_image":image,"token":"dwt_" + "x" * 40,"worker_id":"dw_" + "1" * 32}
    values = supervisor.env_values(claim)
    assert values["LYNEWRIGHT_DEPLOYER_TOKEN"] == claim["token"]
    assert values["LYNEWRIGHT_SOURCE_WORKER_ID"] == claim["worker_id"]
    assert values["LYNEWRIGHT_SOURCE_RUNTIME_DATA_DIR"] == str(supervisor.agent_root / "sr")
    with pytest.raises(RuntimeError, match="allowlist"):
        supervisor.env_values(claim | {"base_image":builder})


def test_existing_bootstrap_only_migrates_agent_data_paths(tmp_path, monkeypatch):
    supervisor = object.__new__(Supervisor)
    supervisor.tenant = "ten_" + "1" * 16
    supervisor.project = "prj_" + "2" * 16
    supervisor.worker_root = tmp_path
    supervisor.env_file = tmp_path / "worker.env"
    worker_id = "dw_" + "3" * 32
    values = {
        "LYNEWRIGHT_DEPLOYER_API_URL": "https://lynewright.example",
        "LYNEWRIGHT_DEPLOYER_TOKEN": "dwt_" + "x" * 40,
        "LYNEWRIGHT_DEPLOYER_DATA_DIR": str(tmp_path / "short" / "d"),
        "LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES": "runner@sha256:" + "a" * 64,
        "LYNEWRIGHT_SOURCE_WORKER_ID": worker_id,
        "LYNEWRIGHT_SOURCE_WORKER_DATA_DIR": str(tmp_path / "short" / "sb"),
        "LYNEWRIGHT_SOURCE_RUNTIME_DATA_DIR": str(tmp_path / "short" / "sr"),
        "LYNEWRIGHT_CLEAN_WORKER_ID": worker_id,
        "LYNEWRIGHT_CLEAN_TARGET_TENANT_ID": supervisor.tenant,
        "LYNEWRIGHT_CLEAN_TARGET_PROJECT_ID": supervisor.project,
    }
    old = values | {
        "LYNEWRIGHT_DEPLOYER_DATA_DIR": str(tmp_path / "much-longer-path" / "d"),
        "LYNEWRIGHT_SOURCE_WORKER_DATA_DIR": str(tmp_path / "much-longer-path" / "sb"),
        "LYNEWRIGHT_SOURCE_RUNTIME_DATA_DIR": str(tmp_path / "much-longer-path" / "sr"),
    }
    supervisor.env_file.write_text("".join(f"{key}={value}\n" for key, value in sorted(old.items())))
    supervisor.env_file.chmod(0o600)
    monkeypatch.setattr(supervisor, "read_existing_env", lambda _worker_id: values["LYNEWRIGHT_DEPLOYER_TOKEN"])

    supervisor.write_env(values)

    saved = dict(line.split("=", 1) for line in supervisor.env_file.read_text().splitlines())
    assert saved == values
    with pytest.raises(RuntimeError, match="does not match"):
        supervisor.write_env(values | {"LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES": "other@sha256:" + "b" * 64})
