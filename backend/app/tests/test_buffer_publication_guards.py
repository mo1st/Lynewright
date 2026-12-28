"""Publication link lifetime and the human review gate before publishing."""
from __future__ import annotations

import pytest

from app.services.line_engine import validate_definition
from app.services.media_links import MAX_TTL_SECONDS, PUBLICATION_MAX_TTL_SECONDS, MediaLinksService
from app.services.platform_services import PlatformValidationError
from app.tests.test_media_links import media_store  # noqa: F401  (fixture)


def test_only_publication_links_may_live_past_one_day(media_store):  # noqa: F811
    store, _root, media, _body = media_store
    service = MediaLinksService(store, tenant_id="tenant-a")
    token = service.issue(str(media["id"]), PUBLICATION_MAX_TTL_SECONDS,
                          purpose="publication:lynewright.integration.buffer", project_id="project-a")
    assert service.lookup(token)["media_id"] == str(media["id"])
    with pytest.raises(PlatformValidationError, match="72 hours"):
        service.issue(str(media["id"]), PUBLICATION_MAX_TTL_SECONDS + 1, purpose="publication", project_id="project-a")
    with pytest.raises(PlatformValidationError, match="24 hours"):
        service.issue(str(media["id"]), MAX_TTL_SECONDS + 1, purpose="publications-ish", project_id="project-a")
    assert service.revoke(token=token, reason="publication_finished") is True


class _Directory:
    def resolve_operation(self, *_args, operation="", **_kwargs):
        descriptor = {
            "operation_id": f"op.{operation}", "contract": "lynewright.social.buffer", "operation": operation,
            "kind": "service", "input_schema": {"type": "object", "properties": {"video": {"type": ["string", "object"]}}},
        }
        if operation == "publish_video":
            descriptor["requires_review_gate"] = True
        return {"descriptor": descriptor}


def _stage(stage_id, operation):
    return {"id": stage_id, "kind": "operation", "contract": "lynewright.social.buffer",
            "operation": operation, "args_template": {"video": "med_x"}}


def test_publish_stage_without_prior_review_gate_is_refused():
    with pytest.raises(PlatformValidationError, match="gate:review"):
        validate_definition({"stages": [_stage("publish", "publish_video")]},
                            operation_directory=_Directory(), actor=object(), project_id="p")


def test_publish_stage_after_review_gate_is_accepted():
    definition = {"stages": [
        _stage("channels", "list_channels"),
        {"id": "approve_publish", "kind": "gate:review", "items_template": ["publish"]},
        _stage("publish", "publish_video"),
    ]}
    normalized = validate_definition(definition, operation_directory=_Directory(), actor=object(), project_id="p")
    assert [s["id"] for s in normalized["stages"]] == ["channels", "approve_publish", "publish"]


def _facade(store, allowed):
    from types import SimpleNamespace
    from app.services.integration_sdk import IntegrationMedia
    from app.services.platform_services import MediaService

    sdk = SimpleNamespace(
        tenant_id="tenant-a", project_id="project-a", integration_id="lynewright.integration.buffer",
        _media=MediaService(store, tenant_id="tenant-a"),
        _allow=lambda capability, project_id=None: allowed.append(capability),
    )
    return IntegrationMedia(sdk)


def test_sdk_publication_link_is_https_single_media_and_revocable(media_store):  # noqa: F811
    store, _root, media, _body = media_store
    allowed: list[str] = []
    facade = _facade(store, allowed)
    link = facade.issue_publication_link(str(media["id"]))
    assert link["url"].startswith("https://lynewright.test/api/media/l/")
    assert link["expires_in_seconds"] == PUBLICATION_MAX_TTL_SECONDS
    assert "media:read" in allowed
    token = link["url"].split("/api/media/l/", 1)[1].split("?", 1)[0]
    service = MediaLinksService(store, tenant_id="tenant-a")
    assert service.lookup(token)["media_id"] == str(media["id"])
    assert facade.revoke_publication_link(link["url"]) is True
    with pytest.raises(Exception, match="Media link not found"):
        service.lookup(token)


def test_sdk_publication_link_refuses_plain_http(media_store, monkeypatch):  # noqa: F811
    store, _root, media, _body = media_store
    monkeypatch.setenv("LYNEWRIGHT_PUBLIC_URL", "http://lynewright.test")
    with pytest.raises(PlatformValidationError, match="HTTPS"):
        _facade(store, []).issue_publication_link(str(media["id"]))


def test_catalogue_descriptor_carries_review_gate_requirement():
    from app.integrations.buffer.provider import BufferPublisher
    from app.services.integration_operations import IntegrationOperationCatalog as Catalogue

    metadata = {"operation_schemas": BufferPublisher.operation_schemas}
    publish = Catalogue._schema_definition_service(metadata, {"name": "publish_video"})
    channels = Catalogue._schema_definition_service(metadata, {"name": "list_channels"})
    assert (publish["risk_class"], publish["requires_review_gate"]) == ("PUBLICATION", True)
    assert "requires_review_gate" not in channels and channels["risk_class"] == "READ_ONLY"
