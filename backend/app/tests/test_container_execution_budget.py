from types import SimpleNamespace

import pytest

from app.services.integration_definition_compiler import IntegrationDefinitionCompiler
from app.services.platform_services import PlatformValidationError


@pytest.mark.parametrize("timeout", [None, 1, 150])
def test_container_compiler_preserves_declared_execution_budget(monkeypatch, timeout):
    monkeypatch.setattr("app.services.integration_definition_compiler._declare_capabilities", lambda *a: None)
    compiler = IntegrationDefinitionCompiler.__new__(IntegrationDefinitionCompiler)
    compiler.integrations = None
    provided = SimpleNamespace(
        contract="example.production", version="1.0.0", capabilities=["generate"],
        invocation="sdk_scoped", operation_schemas={}, async_operations={},
        model_slots=[], execution_timeout_seconds=timeout,
    )
    manifest = SimpleNamespace(id="example.package", name="Example", version="1.0.0", provides=[provided])
    contributions = []
    compiler._container_definition(manifest).activate(
        SimpleNamespace(contribute=lambda **kwargs: contributions.append(kwargs))
    )
    metadata = contributions[0]["metadata"]
    assert metadata["execution_plane"] == "container"
    if timeout is None:
        assert "execution_timeout_seconds" not in metadata
    else:
        assert metadata["execution_timeout_seconds"] == timeout
    with pytest.raises(PlatformValidationError, match="cannot execute in the API"):
        contributions[0]["handler"]()
