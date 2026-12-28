"""Bundled, approval-gated asset library operations."""

ASSET_LIBRARY_MANIFEST = {
    "schema_version": "1.2", "id": "lynewright.integration.asset-library", "name": "Asset library",
    "version": "1.0.0", "type": "native", "lynewright_version": "0.1.0", "sdk_version": "1.0.0",
    "requested_capabilities": ["media:read", "media:create"], "credential_refs": [], "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.media.asset_library",
        "implementation": "app.integrations.asset_library.provider:AssetLibraryIntegration",
        "version": "1.0.0",
        "capabilities": ["search", "search_approved", "ingest", "get", "record_usage", "quarantine", "set_phash", "ingest_asset_search_result"],
        "invocation": "sdk_scoped",
    }],
}
