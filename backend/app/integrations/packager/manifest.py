"""Built-in packaging; enabling it still needs an operator approval."""
from __future__ import annotations


PACKAGER_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.packager",
    "name": "Production packager",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": ["media:read", "media:create"],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.media.package",
        "implementation": "app.integrations.packager.provider:Packager",
        "version": "1.0.0",
        "capabilities": ["package_artifacts"],
        "invocation": "sdk_scoped",
    }],
}
