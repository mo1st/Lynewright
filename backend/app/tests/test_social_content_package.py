from __future__ import annotations

import hashlib
import json
import sys
from types import ModuleType

import pytest

try:
    from app.services.social.errors import SocialError
except ModuleNotFoundError as exc:
    if exc.name != "app.services.social.errors":
        raise

    class SocialError(Exception):
        def __init__(self, code: str, message: str) -> None:
            super().__init__(message)
            self.code = code

    errors_module = ModuleType("app.services.social.errors")
    errors_module.SocialError = SocialError
    sys.modules["app.services.social.errors"] = errors_module

from app.services.social.content_package import (
    ContentPackage,
    VideoRef,
    from_seo_document,
    metadata_hash,
    parse_content_package,
)


def _doc() -> dict:
    return {
        "brand_id": "main",
        "locale": "es",
        "content_id": "content-42",
        "variant_id": "video-42",
        "video": {
            "media_id": "med_42",
            "sha256": "a" * 64,
            "bytes": 120_000,
            "mime": "video/mp4",
            "duration_s": 60,
            "width": 720,
            "height": 1280,
        },
        "metadata": {
            "youtube": {"title": "Le titre #Shorts", "description": "Une description", "tags": ["rapports"]},
            "instagram": {"caption": "Un commentaire #rapport"},
            "facebook": {"title": "Le titre", "description": "Première ligne\nDeuxième ligne"},
        },
        "approved": True,
    }


def test_parse_content_package_validates_and_keeps_unapproved_flag() -> None:
    doc = _doc()
    doc["approved"] = False

    package = parse_content_package(doc)

    assert isinstance(package, ContentPackage)
    assert package.approved is False
    assert package.video.duration_s == 60.0
    assert package.video.media_id == "med_42"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda doc: doc.pop("variant_id"),
        lambda doc: doc["video"].update(sha256="A" * 64),
        lambda doc: doc["metadata"]["youtube"].update(title="x" * 101),
        lambda doc: doc["metadata"]["instagram"].update(caption="x" * 2_201),
        lambda doc: doc["metadata"]["instagram"].update(caption=" ".join("#tag" for _ in range(31))),
        lambda doc: doc["metadata"]["youtube"].update(description="é" * 2_501),
        lambda doc: doc["metadata"]["youtube"].update(title="bad < title"),
    ],
)
def test_parse_content_package_rejects_invalid_input(mutate) -> None:
    doc = _doc()
    mutate(doc)

    with pytest.raises(SocialError) as raised:
        parse_content_package(doc)

    assert raised.value.code == "invalid_request"


def test_metadata_hash_uses_canonical_unicode_json() -> None:
    value = {"z": "été", "a": [1, True]}
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    assert metadata_hash(value) == hashlib.sha256(canonical).hexdigest()


def test_from_seo_document_maps_def24_schema_without_rewriting_copy() -> None:
    seo = {
        "item_id": "video-42",
        "display_title": "Titre du rapport",
        "short_text": "Le rapport est-il prêt ?",
        "keywords_local": ["rapports"],
        "keywords_en": ["office"],
        "hashtags": ["office"],
        "youtube": {
            "title": "Le titre  original #Shorts #shorts",
            "description": "Description YouTube",
            "tags": ["rapports", "résumés"],
        },
        "instagram": {"caption": "Commentaire Instagram #rapport"},
        "facebook": {"caption": "Première ligne\nDeuxième ligne #rapport"},
        "tiktok": {"caption": "non utilisé"},
        "notes": [],
    }
    video = VideoRef("med_42", "a" * 64, 120_000, "video/mp4", 60.0, 720, 1280)

    package = from_seo_document(
        seo,
        video=video,
        content_id="content-42",
        locale="fr-FR",
    )

    assert package.approved is True
    assert package.variant_id == "video-42"
    assert package.metadata.youtube == {
        "title": "Le titre  original #Shorts",
        "description": "Description YouTube",
        "tags": ["rapports", "résumés"],
        "default_language": "fr-FR",
        "default_audio_language": "fr-FR",
        "category_id": "27",
        "privacy_status": "public",
    }
    assert package.metadata.instagram == {"caption": "Commentaire Instagram #rapport"}
    assert package.metadata.facebook == {
        "title": "Titre du rapport",
        "description": "Première ligne\nDeuxième ligne #rapport",
    }


def test_the_published_tool_schema_accepts_every_field_the_parser_accepts() -> None:
    from app.services.social.tools import _package_schema
    from app.services.tool_arguments import check_arguments

    doc = _doc()
    doc["metadata"]["youtube"].update({
        "default_language": "es", "default_audio_language": "fr-FR", "category_id": 27, "privacy_status": "public", "playlist": "One"})
    parse_content_package(doc)
    schema = {"type": "object", "additionalProperties": False, "properties": {"package": _package_schema()}}
    assert check_arguments("social.publish.prepare", schema, {"package": doc}) == {"package": doc}
