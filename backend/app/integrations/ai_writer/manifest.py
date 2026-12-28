"""Built-in AI writer; enabling it still needs an operator approval."""
from __future__ import annotations


AI_WRITER_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.ai-writer",
    "name": "AI writer",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": ["ai:use", "media:create"],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.ai.writer",
        "implementation": "app.integrations.ai_writer.provider:AiWriter",
        "version": "1.0.0",
        "capabilities": ["generate_json"],
        "invocation": "sdk_scoped",
    }],
}
