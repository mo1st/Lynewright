from __future__ import annotations

import json
from pathlib import Path

from execution_contracts import (
    NodeMcpBuildIntent, SourceBuildResult, SourceBuildWorkerCapabilities, SourceDependencyBundle,
    SourceRuntimeIntent, SourceRuntimeWorkerCapabilities,
)


SCHEMA_DIR = Path(__file__).parents[1] / "execution_contracts" / "schemas"


def test_source_build_json_schemas_match_the_contract_models():
    for filename, model in {
        "node-mcp-build-intent-v1.schema.json": NodeMcpBuildIntent,
        "source-build-result-v1.schema.json": SourceBuildResult,
        "source-build-worker-capabilities-v1.schema.json": SourceBuildWorkerCapabilities,
        "source-dependency-bundle-v1.schema.json": SourceDependencyBundle,
        "source-runtime-intent-v1.schema.json": SourceRuntimeIntent,
        "source-runtime-worker-capabilities-v1.schema.json": SourceRuntimeWorkerCapabilities,
    }.items():
        saved = json.loads((SCHEMA_DIR / filename).read_text(encoding="utf-8"))
        assert saved == model.model_json_schema()
