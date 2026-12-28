"""Buffer publishing is bundled; enabling it still needs an operator approval."""
from __future__ import annotations


BUFFER_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.buffer",
    "name": "Buffer",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": [
        "network:use", "credentials:use", "media:read", "storage:read", "storage:write",
    ],
    # The owner stores the personal API key once under this name in
    # Settings -> Credentials. Lines never carry the key, only this name.
    "credential_refs": ["buffer_api_key"],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.social.buffer",
        "implementation": "app.integrations.buffer.provider:BufferPublisher",
        "version": "1.0.0",
        "capabilities": ["list_channels", "publish_video"],
        "invocation": "sdk_scoped",
    }],
}
