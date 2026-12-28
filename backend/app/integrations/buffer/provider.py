"""SDK-scoped Buffer GraphQL adapter (https://developers.buffer.com).

The API key is read only inside ``credentials.use_declared`` callbacks and is
sent only as a bearer header to Buffer. Results carry channel/post ids and a
link hash, never the key or the public media URL.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformValidationError


CREDENTIAL_REF = "buffer_api_key"
ENDPOINT = "https://api.buffer.com"
SUPPORTED_SERVICES = ("youtube", "instagram", "facebook", "tiktok")
MAX_RATE_LIMIT_WAIT_SECONDS = 20
EXECUTION_BUDGET_SECONDS = 150
THUMBNAIL_OFFSET_MS = 2000
MAX_VIDEO_READ_BYTES = 20_000_000  # the SDK managed-read limit
TEXT_LIMITS = {"youtube": 5000, "instagram": 2200, "facebook": 5000, "tiktok": 2200}

ORGANIZATIONS_QUERY = "query Organizations { account { organizations { id name } } }"
CHANNELS_QUERY = (
    "query Channels($input: ChannelsInput!) { channels(input: $input) { id name service } }"
)
CREATE_POST_MUTATION = (
    "mutation CreatePost($input: CreatePostInput!) { createPost(input: $input) { "
    "__typename ... on PostActionSuccess { post { id status dueAt } } "
    "... on MutationError { message } } }"
)

_TEXT = {"type": "string", "maxLength": 10000}
_SEO_SCHEMA = {
    "type": "object",
    "description": "SEO metadata document from the approval stage.",
    "properties": {
        "youtube": {"type": "object", "properties": {
            "title": _TEXT, "description": _TEXT,
            "tags": {"type": "array", "maxItems": 100, "items": {"type": "string", "maxLength": 200}},
        }},
        "instagram": {"type": "object", "properties": {"caption": _TEXT}},
        "facebook": {"type": "object", "properties": {"caption": _TEXT}},
        "tiktok": {"type": "object", "properties": {"caption": _TEXT}},
        "hashtags": {"type": "array", "maxItems": 60, "items": {"type": "string", "maxLength": 100}},
    },
}

_AUTH_FAILURE = "Buffer rejected the API key; update the buffer_api_key credential."


class BufferPublisher:
    operation_schemas = {
        "list_channels": {
            "type": "object", "properties": {}, "additionalProperties": False,
            "caller_capability": "network:use", "read_only": True, "risk_class": "READ_ONLY",
            "description": "List social channels linked in the owner's Buffer account (id, name, service). Needs the buffer_api_key credential.",
        },
        "publish_video": {
            "type": "object",
            "properties": {
                "video": {
                    "type": ["string", "object"],
                    "description": "Managed video media id (med_...) or a stage artifact object carrying media_id.",
                },
                "metadata": _SEO_SCHEMA,
                "services": {
                    "type": "array", "uniqueItems": True, "maxItems": 4,
                    "items": {"type": "string", "enum": list(SUPPORTED_SERVICES)},
                    "description": "Optional filter; default is every linked supported channel.",
                },
                "mode": {"type": "string", "enum": ["shareNow", "addToQueue"], "default": "shareNow"},
                "fail_on_partial": {
                    "type": "boolean", "default": True,
                    "description": "When some channels fail, fail the stage after recording the successful ones, so a retry posts only the missing channels. false returns status partial instead.",
                },
                "thumbnail_offset_ms": {
                    "type": "integer", "minimum": 0, "maximum": 86_400_000,
                    "description": "Cover frame position from the start, in milliseconds. Clamped to the video length.",
                },
                "thumbnail_from_end_ms": {
                    "type": "integer", "minimum": 0, "maximum": 86_400_000,
                    "description": "Cover frame position measured back from the end of the video, in milliseconds. The duration is read from the MP4 itself. Use this or thumbnail_offset_ms, not both. Default without either: 2000 ms from the start.",
                },
            },
            "required": ["video", "metadata"],
            "additionalProperties": False,
            "caller_capability": "network:use",
            "read_only": False,
            "risk_class": "PUBLICATION",
            "requires_review_gate": True,
            "description": "Publish one approved video to each linked Buffer channel (YouTube, Instagram, Facebook, TikTok) through a 72-hour single-media public link. Must follow a human gate:review. Returns per-channel post ids; nothing linked is a clean no-op.",
        },
    }

    # Read by the host for providers that implement invoke_with_lifecycle. A
    # publish makes 2 channel-list calls plus one createPost per channel, each
    # bounded at 30 s, plus at most one 20 s rate-limit wait; the 30-second
    # default cut a three-channel publish off while it was still posting.
    execution_timeout_seconds = EXECUTION_BUDGET_SECONDS

    def __init__(self, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._sleep = sleep

    def invoke_with_lifecycle(self, callback: Callable[[], Any], *_args: Any, **_kwargs: Any) -> Any:
        return callback()

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        if operation == "list_channels":
            return sdk.credentials.use_declared(CREDENTIAL_REF, lambda key: {"channels": self._channels(sdk, key)})
        if operation == "publish_video":
            context = invocation_context or getattr(sdk, "invocation_context", None)
            key = str(getattr(context, "idempotency_key", "") or payload.get("idempotency_key") or "").strip()
            return sdk.credentials.use_declared(
                CREDENTIAL_REF, lambda token: self._publish(sdk, payload, token, key),
            )
        raise PlatformValidationError("Unsupported Buffer operation.")

    # -- GraphQL -------------------------------------------------------------

    def _graphql(self, sdk: Any, token: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(2):
            response = sdk.http.request(
                ENDPOINT, method="POST",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json_body={"query": query, "variables": variables or {}},
                max_bytes=1_000_000, timeout_seconds=30,
            )
            status = int(response.get("status_code", 0))
            if status == 429:
                wait = _retry_after(response.get("headers") or {})
                if attempt == 0 and wait <= MAX_RATE_LIMIT_WAIT_SECONDS:
                    self._sleep(wait)
                    continue
                raise PlatformOperationError(f"Buffer rate limit reached; retry after {wait} seconds.")
            if status in (401, 403):
                raise PlatformOperationError(_AUTH_FAILURE)
            if not 200 <= status < 300:
                raise PlatformOperationError(f"Buffer API returned HTTP {status}.")
            try:
                document = json.loads(bytes(response.get("body") or b"").decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise PlatformOperationError("Buffer API returned an invalid response.") from exc
            if not isinstance(document, dict):
                raise PlatformOperationError("Buffer API returned an invalid response.")
            errors = document.get("errors")
            if errors:
                first = errors[0] if isinstance(errors, list) and errors and isinstance(errors[0], dict) else {}
                code = str((first.get("extensions") or {}).get("code") or "")
                if code in {"UNAUTHORIZED", "UNAUTHENTICATED", "FORBIDDEN"}:
                    raise PlatformOperationError(_AUTH_FAILURE)
                message = _clip(str(first.get("message") or "unknown error"), 300)
                raise PlatformOperationError(f"Buffer API error: {message}")
            data = document.get("data")
            if not isinstance(data, dict):
                raise PlatformOperationError("Buffer API response has no data.")
            return data
        raise PlatformOperationError("Buffer rate limit reached.")

    def _channels(self, sdk: Any, token: str) -> list[dict[str, str]]:
        account = self._graphql(sdk, token, ORGANIZATIONS_QUERY).get("account") or {}
        channels: list[dict[str, str]] = []
        for organization in account.get("organizations") or []:
            organization_id = str((organization or {}).get("id") or "")
            if not organization_id:
                continue
            found = self._graphql(sdk, token, CHANNELS_QUERY, {"input": {"organizationId": organization_id}})
            for channel in found.get("channels") or []:
                if isinstance(channel, dict) and channel.get("id"):
                    channels.append({
                        "id": str(channel["id"]),
                        "name": str(channel.get("name") or ""),
                        "service": str(channel.get("service") or "").lower(),
                        "organization_id": organization_id,
                    })
        return channels

    # -- publishing ------------------------------------------------------------

    def _publish(self, sdk: Any, payload: dict[str, Any], token: str, idempotency_key: str) -> dict[str, Any]:
        if not 8 <= len(idempotency_key) <= 128:
            raise PlatformValidationError("Buffer publishing requires a host idempotency key.")
        media_id = _media_id(payload.get("video"))
        seo = payload.get("metadata")
        if not isinstance(seo, dict):
            raise PlatformValidationError("SEO metadata must be an object.")
        mode = str(payload.get("mode") or "shareNow")
        if mode not in {"shareNow", "addToQueue"}:
            raise PlatformValidationError("Mode must be shareNow or addToQueue.")
        wanted = set(payload.get("services") or SUPPORTED_SERVICES)
        if not wanted <= set(SUPPORTED_SERVICES):
            raise PlatformValidationError("Unsupported Buffer service filter.")
        record = sdk.media.get(media_id)
        if not str(record.get("content_type") or "").startswith("video/"):
            raise PlatformValidationError("Buffer publishing needs a video media item.")
        thumbnail = _thumbnail_offset(sdk, media_id, payload)

        targets = [c for c in self._channels(sdk, token) if c["service"] in wanted]
        if not targets:
            return {"status": "nothing_to_publish", "published": 0, "failed": 0, "posts": [],
                    "message": "No YouTube, Instagram, Facebook or TikTok channel is linked in Buffer."}
        if any(c["service"] == "youtube" for c in targets):
            _youtube_title(seo)  # refuse before any post goes out

        # A retried stage must not post twice to a channel that already got it.
        ledger_key = f"buffer.publish.{idempotency_key}"
        try:
            stored = sdk.storage.get(ledger_key)
        except PlatformNotFoundError:
            stored = None  # first publish for this key: nothing posted yet
        ledger = dict(stored) if isinstance(stored, dict) else {}

        link = sdk.media.issue_publication_link(media_id)
        posts: list[dict[str, Any]] = []
        try:
            for channel in targets:
                previous = ledger.get(channel["id"])
                if isinstance(previous, dict) and previous.get("post_id"):
                    posts.append({**_channel_view(channel), "ok": True, "reused": True, **previous})
                    continue
                result = self._create_post(sdk, token, channel, seo, link["url"], mode, thumbnail["offset_ms"])
                posts.append({**_channel_view(channel), **result})
                if result.get("ok"):
                    ledger[channel["id"]] = {"post_id": result["post_id"], "post_status": result.get("post_status", "")}
                    sdk.storage.set(ledger_key, ledger)
        except Exception:
            if not any(post.get("ok") for post in posts):
                sdk.media.revoke_publication_link(link["url"])
            raise
        succeeded = sum(1 for post in posts if post.get("ok"))
        revoked = bool(sdk.media.revoke_publication_link(link["url"])) if succeeded == 0 else False
        status = "published" if succeeded == len(posts) else "partial" if succeeded else "failed"
        if status == "partial" and payload.get("fail_on_partial", True) is not False:
            reasons = "; ".join(f"{p['service']}: {p.get('error', 'failed')}" for p in posts if not p.get("ok"))
            done = ", ".join(p["service"] for p in posts if p.get("ok"))
            raise PlatformOperationError(_clip(
                f"Buffer published to {done} but failed on: {reasons}. Retry posts only the failed channels.", 1000))
        if status == "failed":
            reasons = "; ".join(f"{p['service']}: {p.get('error', 'failed')}" for p in posts)
            raise PlatformOperationError(_clip(f"Buffer published nothing. {reasons}", 1000))
        return {
            "status": status,
            "mode": mode,
            "published": succeeded,
            "failed": len(posts) - succeeded,
            "posts": posts,
            "thumbnail": thumbnail,
            "media_link": {
                "link_hash_sha256": link["link_hash_sha256"],
                "expires_in_seconds": link["expires_in_seconds"],
                "revoked": revoked,
            },
        }

    def _create_post(self, sdk: Any, token: str, channel: dict[str, str], seo: dict[str, Any], url: str, mode: str,
                     thumbnail_offset_ms: int = THUMBNAIL_OFFSET_MS) -> dict[str, Any]:
        service = channel["service"]
        post_input: dict[str, Any] = {
            "text": _text_for(service, seo),
            "channelId": channel["id"],
            "schedulingType": "automatic",
            "mode": mode,
            "assets": [{"video": {"url": url, "metadata": {"thumbnailOffset": thumbnail_offset_ms}}}],
            "metadata": _metadata_for(service, seo),
        }
        try:
            data = self._graphql(sdk, token, CREATE_POST_MUTATION, {"input": post_input})
        except PlatformOperationError as exc:
            if str(exc) == _AUTH_FAILURE or "rate limit" in str(exc):
                raise
            return {"ok": False, "error": _clip(str(exc), 300)}
        outcome = data.get("createPost")
        outcome = outcome if isinstance(outcome, dict) else {}
        post = outcome.get("post")
        if outcome.get("__typename", "PostActionSuccess") == "PostActionSuccess" and isinstance(post, dict) and post.get("id"):
            return {"ok": True, "post_id": str(post["id"]), "post_status": str(post.get("status") or ""),
                    "due_at": post.get("dueAt")}
        return {"ok": False, "error": _clip(str(outcome.get("message") or "Buffer did not create the post."), 300)}


def _thumbnail_offset(sdk: Any, media_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve the cover frame position in milliseconds from the start."""
    offset = payload.get("thumbnail_offset_ms")
    from_end = payload.get("thumbnail_from_end_ms")
    for name, value in (("thumbnail_offset_ms", offset), ("thumbnail_from_end_ms", from_end)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise PlatformValidationError(f"{name} must be a whole number of milliseconds, 0 or more.")
    if offset is not None and from_end is not None:
        raise PlatformValidationError("Use thumbnail_offset_ms or thumbnail_from_end_ms, not both.")
    if offset is None and from_end is None:
        return {"offset_ms": THUMBNAIL_OFFSET_MS, "source": "default", "duration_ms": None}
    try:
        duration = mp4_duration_ms(sdk.media.read_managed(media_id, max_bytes=MAX_VIDEO_READ_BYTES))
    except PlatformValidationError:
        raise
    except Exception as exc:
        raise PlatformValidationError("The video could not be read to find its length for the cover frame.") from exc
    if duration is None or duration <= 0:
        raise PlatformValidationError("The video's length could not be read from the MP4, so the cover frame cannot be placed.")
    wanted = int(offset) if offset is not None else duration - int(from_end)
    clamped = max(0, min(wanted, duration - 1))
    return {"offset_ms": clamped, "source": "from_end" if from_end is not None else "offset",
            "duration_ms": duration, "clamped": clamped != wanted}


def mp4_duration_ms(data: bytes) -> int | None:
    """Duration from the MP4 movie header (moov/mvhd), in milliseconds."""
    def boxes(start: int, end: int):
        index = start
        while index + 8 <= end:
            size = int.from_bytes(data[index:index + 4], "big")
            kind = data[index + 4:index + 8]
            header = 8
            if size == 1:
                if index + 16 > end:
                    return
                size = int.from_bytes(data[index + 8:index + 16], "big")
                header = 16
            elif size == 0:
                size = end - index
            if size < header or index + size > end:
                return
            yield kind, index + header, index + size
            index += size

    for kind, body, box_end in boxes(0, len(data)):
        if kind != b"moov":
            continue
        for inner, start, inner_end in boxes(body, box_end):
            if inner != b"mvhd" or start + 4 > inner_end:
                continue
            version = data[start]
            if version == 1 and start + 32 <= inner_end:
                timescale = int.from_bytes(data[start + 20:start + 24], "big")
                duration = int.from_bytes(data[start + 24:start + 32], "big")
            elif version == 0 and start + 20 <= inner_end:
                timescale = int.from_bytes(data[start + 12:start + 16], "big")
                duration = int.from_bytes(data[start + 16:start + 20], "big")
            else:
                return None
            if timescale <= 0:
                return None
            return duration * 1000 // timescale
    return None


def _channel_view(channel: dict[str, str]) -> dict[str, str]:
    return {"channel_id": channel["id"], "channel_name": channel["name"], "service": channel["service"]}


def _media_id(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("media_id") or value.get("id")
    media_id = str(value or "").strip()
    if not re.fullmatch(r"med_[A-Za-z0-9_-]{1,120}", media_id):
        raise PlatformValidationError("Video must be a managed media id (med_...) or an artifact carrying media_id.")
    return media_id


def _section(seo: dict[str, Any], service: str) -> dict[str, Any]:
    value = seo.get(service)
    return value if isinstance(value, dict) else {}


def _hashtags(seo: dict[str, Any]) -> list[str]:
    tags = []
    for raw in seo.get("hashtags") or []:
        tag = re.sub(r"\s+", "", str(raw or ""))
        if tag:
            tags.append(tag if tag.startswith("#") else f"#{tag}")
    return tags


def _text_for(service: str, seo: dict[str, Any]) -> str:
    section = _section(seo, service)
    field = "description" if service == "youtube" else "caption"
    body = str(section.get(field) or section.get("caption") or "").strip()
    missing = [tag for tag in _hashtags(seo) if tag.lower() not in body.lower()]
    text = (body + ("\n\n" + " ".join(missing) if missing else "")).strip()
    return _clip(text, TEXT_LIMITS[service])


def _youtube_title(seo: dict[str, Any]) -> str:
    raw = str(_section(seo, "youtube").get("title") or "").replace("<", "").replace(">", "")
    title = re.sub(r"\s+", " ", raw).strip()
    if not title:
        raise PlatformValidationError("SEO metadata needs youtube.title to publish on YouTube.")
    return title[:100].rstrip()


def _metadata_for(service: str, seo: dict[str, Any]) -> dict[str, Any]:
    if service == "youtube":
        return {"youtube": {
            "title": _youtube_title(seo), "categoryId": "22", "privacy": "public",
            "madeForKids": False, "notifySubscribers": True, "isAiGenerated": False,
        }}
    if service == "instagram":
        return {"instagram": {"type": "reel", "shouldShareToFeed": True, "isAiGenerated": True}}
    if service == "facebook":
        return {"facebook": {"type": "reel"}}
    return {"tiktok": {"isAiGenerated": True}}


def _retry_after(headers: dict[str, Any]) -> int:
    for name, value in headers.items():
        if str(name).lower() == "retry-after":
            try:
                return max(1, int(float(str(value).strip())))
            except ValueError:
                return 60
    return 60


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 3].rstrip() + "..."


__all__ = ["BufferPublisher", "CREDENTIAL_REF", "ENDPOINT"]
