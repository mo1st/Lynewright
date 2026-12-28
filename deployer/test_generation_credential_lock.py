"""Independent cross-operation admission tests for one private generation."""
import subprocess
import sys

import pytest

from deployer.management_readiness_refresh import ReadinessRefreshManager
from deployer.test_readiness_refresh_flow import refresh_flow
from deployer.test_managed_readiness_provision import provisioning
from deployer.test_managed_generation_supervisor import host


def test_generation_lock_excludes_another_process(tmp_path):
    script = """
import sys
from pathlib import Path
from deployer.management_readiness_refresh import ReadinessRefreshManager
try:
    with ReadinessRefreshManager.generation_lock(Path(sys.argv[1]), 'test', 'g1'):
        raise SystemExit(2)
except ValueError as exc:
    assert 'active' in str(exc)
"""
    with ReadinessRefreshManager.generation_lock(tmp_path, "test", "g1"):
        result = subprocess.run([sys.executable, "-c", script, str(tmp_path)],
                                capture_output=True, timeout=15)
        assert result.returncode == 0, result.stderr.decode()
        with ReadinessRefreshManager.generation_lock(tmp_path, "test", "g2"):
            pass
    with ReadinessRefreshManager.generation_lock(tmp_path, "test", "g1"):
        pass


def test_generation_admission_blocks_refresh_before_issuance(refresh_flow):
    manager, record, effects, state, new = refresh_flow
    with ReadinessRefreshManager.generation_lock(state[0], "test", "g1"):
        with pytest.raises(ValueError, match="active"):
            manager.apply("management-token", record["id"])
        with pytest.raises(ValueError, match="active"):
            manager.reconcile("management-token", record["id"])
    assert effects == []
    assert manager.get("management-token", record["id"])["status"] == "approved"


@pytest.mark.parametrize("installation,generation", [("../test", "g1"), ("test", "../g1"), ("test", None)])
def test_generation_lock_rejects_invalid_identity(tmp_path, installation, generation):
    with pytest.raises(ValueError, match="identity"):
        ReadinessRefreshManager.generation_lock(tmp_path, installation, generation)
    assert not list(tmp_path.iterdir())
