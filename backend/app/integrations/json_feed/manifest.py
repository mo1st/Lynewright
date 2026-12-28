"""Built-in JSON feed reader; enabling it still needs an operator approval."""
from __future__ import annotations


JSON_FEED_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.json-feed",
    "name": "JSON feed reader",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": ["network:use", "media:create"],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.tools.json_feed",
        "implementation": "app.integrations.json_feed.provider:JsonFeed",
        "version": "1.0.0",
        "capabilities": ["fetch_json"],
        "invocation": "sdk_scoped",
    }],
}
