import pytest
import sys

if sys.platform == "win32":
    pytest.skip("The worker imports Unix-domain socket transport.", allow_module_level=True)

from deployer.source_control import SourceCommandError
from deployer.source_runtime_worker import SourceRuntimeWorker


@pytest.mark.parametrize("error,code", [
    (ValueError("OCI expanded layer set exceeds its budget."), "companion_image_expanded_budget_exceeded"),
    (ValueError("OCI compressed layer set exceeds its budget."), "companion_image_compressed_budget_exceeded"),
    (SourceCommandError("command failed", 1), "runtime_command_failed"),
    (RuntimeError("credential=private-value"), "runtime_requires_attention"),
])
def test_runtime_diagnostics_use_codes_without_forwarding_exception_content(error, code):
    assert SourceRuntimeWorker.failure_code(error) == code
