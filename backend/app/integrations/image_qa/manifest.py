"""Bundled, approval-gated source-image QA operations."""

IMAGE_QA_MANIFEST = {
    "schema_version": "1.2",
    "id": "lynewright.integration.image-qa",
    "name": "Pre-render image QA",
    "version": "1.0.0",
    "type": "native",
    "lynewright_version": "0.1.0",
    "sdk_version": "1.0.0",
    "requested_capabilities": ["media:read", "media:create"],
    "credential_refs": [],
    "contributions": ["services"],
    "provides": [{
        "contract": "lynewright.media.image_qa",
        "implementation": "app.integrations.image_qa.provider:ImageQAIntegration",
        "version": "1.0.0",
        "capabilities": ["evaluate_asset", "evaluate_thumbnail", "calibration_status", "record_human_review"],
        "invocation": "sdk_scoped",
    }],
}
