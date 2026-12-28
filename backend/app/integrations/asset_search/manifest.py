"""Openly licensed picture search; enabling it still needs an operator approval."""
from __future__ import annotations


ASSET_SEARCH_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.asset-search",
    "name": "Asset search",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": ["network:use", "credentials:use", "media:create", "media:read"],
    # Optional. When a credential is missing the provider is skipped and the
    # output says so. Openverse needs no key.
    "credential_refs": ["pexels_api_key", "pixabay_api_key"],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.media.asset_search",
        "implementation": "app.integrations.asset_search.provider:AssetSearch",
        "version": "1.0.0",
        "capabilities": ["asset_search"],
        "invocation": "sdk_scoped",
    }],
}
