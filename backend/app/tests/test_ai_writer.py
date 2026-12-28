"""Built-in AI writer: same contract as workspace-tools generate_json, longer budget."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from app.integrations.ai_writer.manifest import AI_WRITER_MANIFEST
from app.integrations.ai_writer.provider import AiWriter
from app.services.platform_services import PlatformValidationError


def make_sdk(document):
    calls, uploads = [], []
    sdk = SimpleNamespace(
        ai=SimpleNamespace(generate_json=lambda **kw: calls.append(kw) or document),
        media=SimpleNamespace(upload_artifact=lambda *, name, content_type, body: uploads.append((name, content_type, body)) or {"media_id": "med_doc"}),
    )
    return sdk, calls, uploads


def test_output_matches_workspace_tools_shape():
    document = {"item_id": "main-x", "display_title": "كوب الماء"}
    sdk, calls, uploads = make_sdk(document)
    result = AiWriter().invoke(sdk, "generate_json", {"instructions": "Write", "context": {"a": 1}, "schema": {"type": "object"}})
    assert calls == [{"instructions": "Write", "context": {"a": 1}, "schema": {"type": "object"}, "max_output": 6000}]
    name, content_type, body = uploads[0]
    assert (name, content_type) == ("generated-document.json", "application/json")
    assert json.loads(body) == document and "كوب" in body.decode("utf-8")
    assert result == {
        "document": document,
        "artifacts": [{"artifact_id": "med_doc", "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}],
        "items": [{"label": "Generated document", "media_id": "med_doc"}],
    }


@pytest.mark.parametrize("payload", [
    {"schema": {}}, {"instructions": " ", "schema": {}}, {"instructions": "x", "schema": "nope"},
    {"instructions": "x", "schema": {}, "context": []},
])
def test_invalid_input_is_refused(payload):
    sdk, calls, _ = make_sdk({})
    with pytest.raises(PlatformValidationError):
        AiWriter().invoke(sdk, "generate_json", payload)
    assert calls == []


def test_compiled_contribution_carries_the_300_second_budget():
    from app.services.integration_definition_compiler import IntegrationDefinitionCompiler
    from app.services.integration_lifecycle import IntegrationActivationContext

    result = IntegrationDefinitionCompiler().compile(
        {"id": AI_WRITER_MANIFEST["id"], "manifest": AI_WRITER_MANIFEST, "source": "bundled"})
    assert result.definition is not None, result.reason
    registered = []

    class Registry:
        def register(self, **kwargs):
            registered.append(kwargs)
            return SimpleNamespace(dispose=lambda: None)

    result.definition.activate(IntegrationActivationContext(
        integration_id=AI_WRITER_MANIFEST["id"], configuration={}, contributions=Registry()))
    services = [item for item in registered if (item.get("metadata") or {}).get("operation_schemas")]
    assert services[0]["metadata"]["execution_timeout_seconds"] == 300


def test_host_runner_accepts_a_300_second_budget():
    from app.services.integration_execution import IntegrationExecutionRunner

    assert IntegrationExecutionRunner(default_timeout_seconds=300).default_timeout_seconds == 300
