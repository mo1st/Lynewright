"""Normalized publishing metadata and video references."""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from typing import Any


# https://developers.google.com/youtube/data/reference/rest/v3/videos (snippet.title)
YOUTUBE_TITLE_MAX_CHARS = 100
# https://developers.google.com/youtube/data/reference/rest/v3/videos (snippet.description)
YOUTUBE_DESCRIPTION_MAX_BYTES = 5_000
# https://developers.google.com/youtube/data/reference/rest/v3/videos (snippet.tags)
YOUTUBE_TAGS_MAX_CHARS = 500
# https://developers.google.com/youtube/v3/docs/playlists (snippet.title)
YOUTUBE_PLAYLIST_TITLE_MAX_CHARS = 150
# https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media (caption)
INSTAGRAM_CAPTION_MAX_CHARS = 2_200
# Meta's Instagram API reference permits 30 hashtags per caption; the app limit differs.
# https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media
INSTAGRAM_HASHTAGS_MAX = 30
# Meta does not publish a Reels description ceiling; keep this conservative local cap.
# https://developers.facebook.com/documentation/video-api/guides/reels-publishing
FACEBOOK_DESCRIPTION_MAX_CHARS = 5_000

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_HASHTAG = re.compile(r"(?<!\w)#\w+", re.UNICODE)


@dataclass(frozen=True)
class VideoRef:
    media_id: str
    sha256: str
    bytes: int
    mime: str
    duration_s: float
    width: int
    height: int


@dataclass(frozen=True)
class ThumbnailRef:
    media_id: str
    sha256: str
    bytes: int
    mime: str


@dataclass(frozen=True)
class PlatformMetadata:
    youtube: dict[str, Any]
    instagram: dict[str, Any]
    facebook: dict[str, Any]


@dataclass(frozen=True)
class ContentPackage:
    brand_id: str
    locale: str
    content_id: str
    variant_id: str
    video: VideoRef
    metadata: PlatformMetadata
    approved: bool
    thumbnail: ThumbnailRef | None = None
    thumbnail_offset_ms: int = 2000


def _invalid_request(message: str) -> Exception:
    # Import the error module only when validation fails.
    from app.services.social.errors import SocialError

    return SocialError("invalid_request", message)


def _object(
    value: Any,
    name: str,
    required: set[str],
    optional: set[str] | None = None,
) -> dict[str, Any]:
    if type(value) is not dict:
        raise _invalid_request(f"{name} must be an object.")
    allowed = required | (optional or set())
    if not required.issubset(value) or not set(value).issubset(allowed):
        raise _invalid_request(f"{name} has missing or unsupported fields.")
    return value


def _text(value: Any, name: str, *, nonempty: bool = False) -> str:
    if type(value) is not str or (nonempty and not value.strip()):
        raise _invalid_request(f"{name} must be a string.")
    return value


def _positive_int(value: Any, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise _invalid_request(f"{name} must be a positive integer.")
    return value


def _validate_metadata(value: Any) -> PlatformMetadata:
    metadata = _object(value, "metadata", {"youtube", "instagram", "facebook"})

    youtube = _object(
        metadata["youtube"], "metadata.youtube",
        {"title", "description", "tags"},
        {"default_language", "default_audio_language", "privacy_status", "category_id", "categoryId", "playlist"},
    )
    title = _text(youtube["title"], "metadata.youtube.title")
    description = _text(youtube["description"], "metadata.youtube.description")
    tags = youtube["tags"]
    if type(tags) is not list or any(type(tag) is not str for tag in tags):
        raise _invalid_request("metadata.youtube.tags must be a list of strings.")
    if not title.strip():
        raise _invalid_request("YouTube title is required.")
    if len(title) > YOUTUBE_TITLE_MAX_CHARS:
        raise _invalid_request("YouTube title exceeds 100 characters.")
    if len(description.encode("utf-8")) > YOUTUBE_DESCRIPTION_MAX_BYTES:
        raise _invalid_request("YouTube description exceeds 5,000 UTF-8 bytes.")
    if "<" in title or ">" in title or "<" in description or ">" in description:
        raise _invalid_request("YouTube title and description cannot contain < or >.")
    if len(", ".join(tags)) > YOUTUBE_TAGS_MAX_CHARS:
        raise _invalid_request("YouTube tags exceed 500 characters in total.")

    normalized_youtube: dict[str, Any] = {
        "title": title,
        "description": description,
        "tags": list(tags),
    }
    if "default_language" in youtube:
        normalized_youtube["default_language"] = _text(
            youtube["default_language"], "metadata.youtube.default_language", nonempty=True,
        )
    if "default_audio_language" in youtube:
        normalized_youtube["default_audio_language"] = _text(
            youtube["default_audio_language"], "metadata.youtube.default_audio_language", nonempty=True,
        )
    if "privacy_status" in youtube:
        privacy_status = _text(youtube["privacy_status"], "metadata.youtube.privacy_status")
        if privacy_status not in {"public", "private", "unlisted"}:
            raise _invalid_request("metadata.youtube.privacy_status is invalid.")
        normalized_youtube["privacy_status"] = privacy_status
    if "category_id" in youtube or "categoryId" in youtube:
        category_id = youtube.get("category_id", youtube.get("categoryId"))
        if type(category_id) not in {str, int} or not str(category_id).strip():
            raise _invalid_request("YouTube category id is invalid.")
        normalized_youtube["category_id"] = str(category_id)
    if "playlist" in youtube:
        normalized_youtube["playlist"] = _playlist_title(youtube["playlist"], "metadata.youtube.playlist")

    instagram = _object(metadata["instagram"], "metadata.instagram", {"caption"})
    caption = _text(instagram["caption"], "metadata.instagram.caption")
    if len(caption) > INSTAGRAM_CAPTION_MAX_CHARS:
        raise _invalid_request("Instagram caption exceeds 2,200 characters.")
    if len(_HASHTAG.findall(caption)) > INSTAGRAM_HASHTAGS_MAX:
        raise _invalid_request("Instagram caption exceeds 30 hashtags.")

    facebook = _object(metadata["facebook"], "metadata.facebook", {"title", "description"})
    facebook_title = _text(facebook["title"], "metadata.facebook.title")
    facebook_description = _text(facebook["description"], "metadata.facebook.description")
    if len(facebook_description) > FACEBOOK_DESCRIPTION_MAX_CHARS:
        raise _invalid_request("Facebook description exceeds 5,000 characters.")

    return PlatformMetadata(
        youtube=normalized_youtube,
        instagram={"caption": caption},
        facebook={"title": facebook_title, "description": facebook_description},
    )


def _playlist_title(value: Any, name: str) -> str:
    """A playlist title the video is added to after it is published (created when the channel has none)."""
    title = _text(value, name, nonempty=True).strip()
    if not title or len(title) > YOUTUBE_PLAYLIST_TITLE_MAX_CHARS:
        raise _invalid_request(f"{name} must be 1 to {YOUTUBE_PLAYLIST_TITLE_MAX_CHARS} characters.")
    if "<" in title or ">" in title or any(ord(char) < 32 for char in title):
        raise _invalid_request(f"{name} cannot contain < or > or control characters.")
    return title


def parse_content_package(doc: dict[str, Any]) -> ContentPackage:
    """Parse and validate a normalized publishing document."""
    package = _object(
        doc,
        "content package",
        {"brand_id", "locale", "content_id", "variant_id", "video", "metadata", "approved"},
        {"thumbnail", "thumbnail_offset_ms"},
    )
    brand_id = _text(package["brand_id"], "brand_id", nonempty=True)
    locale = _text(package["locale"], "locale", nonempty=True)
    content_id = _text(package["content_id"], "content_id", nonempty=True)
    variant_id = _text(package["variant_id"], "variant_id", nonempty=True)

    video_doc = _object(
        package["video"],
        "video",
        {"media_id", "sha256", "bytes", "mime", "duration_s", "width", "height"},
    )
    media_id = _text(video_doc["media_id"], "video.media_id", nonempty=True)
    sha256 = _text(video_doc["sha256"], "video.sha256")
    if not _SHA256.fullmatch(sha256):
        raise _invalid_request("video.sha256 must be 64 lowercase hexadecimal characters.")
    byte_count = _positive_int(video_doc["bytes"], "video.bytes")
    mime = _text(video_doc["mime"], "video.mime", nonempty=True)
    duration_s = video_doc["duration_s"]
    if type(duration_s) not in {int, float} or not math.isfinite(duration_s) or duration_s <= 0:
        raise _invalid_request("video.duration_s must be a positive finite number.")
    width = _positive_int(video_doc["width"], "video.width")
    height = _positive_int(video_doc["height"], "video.height")
    if type(package["approved"]) is not bool:
        raise _invalid_request("approved must be a boolean.")
    thumbnail_doc = package.get("thumbnail")
    thumbnail = None
    if thumbnail_doc is not None:
        image = _object(thumbnail_doc, "thumbnail", {"media_id", "sha256", "bytes", "mime"})
        image_mime = _text(image["mime"], "thumbnail.mime", nonempty=True).split(";", 1)[0].lower()
        if image_mime not in {"image/jpeg", "image/png"}:
            raise _invalid_request("Thumbnail must be a PNG or JPEG image.")
        image_hash = _text(image["sha256"], "thumbnail.sha256")
        if not _SHA256.fullmatch(image_hash):
            raise _invalid_request("thumbnail.sha256 must be 64 lowercase hexadecimal characters.")
        thumbnail = ThumbnailRef(
            media_id=_text(image["media_id"], "thumbnail.media_id", nonempty=True),
            sha256=image_hash,
            bytes=_positive_int(image["bytes"], "thumbnail.bytes"),
            mime=image_mime,
        )
    thumbnail_offset_ms = package.get("thumbnail_offset_ms", 2000)
    if type(thumbnail_offset_ms) is not int or not 0 <= thumbnail_offset_ms <= 86_400_000:
        raise _invalid_request("thumbnail_offset_ms must be a whole number from 0 to 86400000.")

    return ContentPackage(
        brand_id=brand_id,
        locale=locale,
        content_id=content_id,
        variant_id=variant_id,
        video=VideoRef(
            media_id=media_id,
            sha256=sha256,
            bytes=byte_count,
            mime=mime,
            duration_s=float(duration_s),
            width=width,
            height=height,
        ),
        metadata=_validate_metadata(package["metadata"]),
        approved=package["approved"],
        thumbnail=thumbnail,
        thumbnail_offset_ms=thumbnail_offset_ms,
    )


def metadata_hash(meta: dict[str, Any]) -> str:
    """Hash metadata using the frozen canonical JSON representation."""
    canonical = json.dumps(
        meta, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _with_one_shorts_tag(title: str) -> str:
    cleaned = re.sub(r"(?i)\s*#shorts\b", "", title).strip()
    return f"{cleaned} #Shorts" if cleaned else "#Shorts"


def _trim_youtube_tags(tags: list[str]) -> list[str]:
    trimmed = list(tags)
    while trimmed and len(", ".join(trimmed)) > YOUTUBE_TAGS_MAX_CHARS:
        trimmed.pop()
    return trimmed


def _trim_instagram_caption(caption: str) -> str:
    trimmed = caption
    while (
        len(trimmed) > INSTAGRAM_CAPTION_MAX_CHARS
        or len(_HASHTAG.findall(trimmed)) > INSTAGRAM_HASHTAGS_MAX
    ):
        match = re.search(r"(?:^|\s)#[\w]+[ \t]*$", trimmed, re.UNICODE)
        if match is None:
            break
        token_start = match.start()
        while token_start < len(trimmed) and trimmed[token_start].isspace():
            token_start += 1
        trimmed = trimmed[:token_start].rstrip()
    return trimmed


def from_seo_document(
    seo_document: dict[str, Any],
    *,
    video: VideoRef,
    content_id: str,
    locale: str = "en",
    brand_id: str = "main",
    youtube_privacy: str = "public",
    thumbnail: ThumbnailRef | None = None,
    thumbnail_offset_ms: int = 2000,
    append_shorts_tag: bool = True,
) -> ContentPackage:
    """Map a publishing document without generating or rewriting its copy."""
    if type(seo_document) is not dict:
        raise _invalid_request("SEO document must be an object.")
    seo = seo_document
    item_id = seo.get("item_id", content_id)
    if item_id in (None, ""):
        item_id = content_id
    item_id = _text(item_id, "item_id", nonempty=True)
    youtube = seo.get("youtube", {})
    instagram = seo.get("instagram", {})
    facebook = seo.get("facebook", {})
    youtube = {} if youtube is None else youtube
    instagram = {} if instagram is None else instagram
    facebook = {} if facebook is None else facebook
    if any(type(value) is not dict for value in (youtube, instagram, facebook)):
        raise _invalid_request("SEO platform metadata must be an object.")
    if type(video) is not VideoRef:
        raise _invalid_request("video must be a VideoRef.")
    raw_title = youtube.get("title")
    if raw_title in (None, ""):
        raw_title = seo.get("display_title", "")
    title = _text(raw_title, "SEO youtube.title")
    raw_description = youtube.get("description")
    if raw_description is None:
        raw_description = seo.get("short_text", "")
    description = _text(raw_description, "SEO youtube.description")
    raw_tags = youtube.get("tags", [])
    if raw_tags is None:
        raw_tags = []
    if type(raw_tags) is not list or any(type(tag) is not str for tag in raw_tags):
        raise _invalid_request("SEO youtube.tags must be a list of strings.")
    raw_instagram_caption = instagram.get("caption")
    if raw_instagram_caption in (None, ""):
        raw_instagram_caption = seo.get("short_text", description)
    instagram_caption = _text(raw_instagram_caption, "SEO instagram.caption")
    raw_facebook_caption = facebook.get("caption")
    if raw_facebook_caption in (None, ""):
        raw_facebook_caption = instagram_caption
    facebook_caption = _text(raw_facebook_caption, "SEO facebook.caption")
    raw_display_title = seo.get("display_title")
    if raw_display_title in (None, ""):
        raw_display_title = title
    display_title = _text(raw_display_title, "SEO display_title")
    youtube_title = _with_one_shorts_tag(title) if append_shorts_tag else title
    # a document may name its YouTube category (for example "20" Gaming); default 27 Education
    category_id = youtube.get("category_id")
    if not (isinstance(category_id, str) and re.fullmatch(r"[0-9]{1,3}", category_id)):
        category_id = "27"
    youtube_extra: dict[str, Any] = {}
    # a document may name a playlist ("series") for the Short; empty or missing means none
    if youtube.get("playlist") not in (None, ""):
        youtube_extra["playlist"] = _playlist_title(youtube["playlist"], "SEO youtube.playlist")

    return parse_content_package({
        "brand_id": brand_id,
        "locale": locale,
        "content_id": content_id,
        "variant_id": item_id,
        "video": asdict(video),
        "metadata": {
            "youtube": {
                "title": youtube_title,
                "description": description,
                "tags": _trim_youtube_tags(raw_tags),
                "default_language": locale,
                "default_audio_language": locale,
                "category_id": category_id,
                "privacy_status": youtube_privacy,
                **youtube_extra,
            },
            "instagram": {"caption": _trim_instagram_caption(instagram_caption)},
            "facebook": {"title": display_title, "description": facebook_caption},
        },
        "approved": True,
        "thumbnail": asdict(thumbnail) if thumbnail is not None else None,
        "thumbnail_offset_ms": thumbnail_offset_ms,
    })


__all__ = [
    "ContentPackage",
    "FACEBOOK_DESCRIPTION_MAX_CHARS",
    "INSTAGRAM_CAPTION_MAX_CHARS",
    "INSTAGRAM_HASHTAGS_MAX",
    "PlatformMetadata",
    "ThumbnailRef",
    "VideoRef",
    "YOUTUBE_DESCRIPTION_MAX_BYTES",
    "YOUTUBE_PLAYLIST_TITLE_MAX_CHARS",
    "YOUTUBE_TAGS_MAX_CHARS",
    "YOUTUBE_TITLE_MAX_CHARS",
    "from_seo_document",
    "metadata_hash",
    "parse_content_package",
]
