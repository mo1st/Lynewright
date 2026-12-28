"""Line-stage publisher backed by the existing direct social ledger."""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import asdict
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote, urlsplit

from app.services.platform_services import (
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformValidationError,
)


_PLATFORMS = ("youtube", "instagram", "facebook")
_ACTIVE = {"prepared", "uploading", "processing", "publish_requested"}
_TERMINAL_OUTPUT = {"published", "skipped", "failed"}
_MEDIA_ID = re.compile(r"med_[A-Za-z0-9_-]{1,120}\Z")
_SAFE_CODE = re.compile(r"[a-z0-9_]{1,80}\Z")
_STORAGE_PREFIX = "publication."


@contextmanager
def _social_context(sdk: Any):
    from app.services.media_links import MediaLinksService
    from app.services.platform_services import MediaService, PlatformStore
    from app.services.social.accounts import AccountRegistry, CredentialStore
    from app.services.social.adapters.base import UrllibHttpClient
    from app.services.social.adapters.facebook_reels import FacebookReelsAdapter
    from app.services.social.adapters.instagram_reels import InstagramReelsAdapter
    from app.services.social.adapters.youtube import YouTubeAdapter
    from app.services.social.ledger import LedgerService
    from app.services.social.media_delivery import MediaDelivery
    from app.services.social.orchestrator import PublishOrchestrator
    from app.services.social.publisher_mode import PublisherMode

    store = PlatformStore()
    tenant_id = str(getattr(sdk, "tenant_id", "") or "ten_default")
    with store.connection() as db:
        AccountRegistry.ensure_schema(db)
        LedgerService.ensure_schema(db)
        PublisherMode.ensure_schema(db)
        accounts, ledger, modes = AccountRegistry(db), LedgerService(db), PublisherMode(db)
        credentials = CredentialStore(db)
        http = UrllibHttpClient()
        adapters: dict[str, Any] = {}
        from app.services.social.accounts import app_credential_ref
        youtube_ref = app_credential_ref(db, "youtube")
        meta_ref = app_credential_ref(db, "meta")
        if youtube_ref:
            adapters["youtube"] = YouTubeAdapter(http, credentials, client_id_ref=youtube_ref)
        if meta_ref:
            adapters["facebook"] = FacebookReelsAdapter(http, credentials, app_secret_ref=meta_ref)
            adapters["instagram"] = InstagramReelsAdapter(http, credentials, app_secret_ref=meta_ref)
        delivery = MediaDelivery(
            MediaLinksService(store, tenant_id=tenant_id),
            MediaService(store, tenant_id=tenant_id),
        )
        orchestrator = PublishOrchestrator(db, ledger, accounts, modes, adapters, delivery)
        yield ledger, accounts, modes, orchestrator, delivery, adapters


def _media_id(value: Any, name: str) -> str:
    if isinstance(value, dict):
        value = value.get("media_id") or value.get("id") or value.get("artifact_id")
    media_id = str(value or "").strip()
    if _MEDIA_ID.fullmatch(media_id) is None:
        raise PlatformValidationError(f"{name} must be a managed media id or an artifact carrying media_id.")
    return media_id


def _storage_key(publication_id: str) -> str:
    return f"{_STORAGE_PREFIX}{publication_id}"


def _load_state(sdk: Any, publication_id: str) -> dict[str, Any] | None:
    try:
        value = sdk.storage.get(_storage_key(publication_id))
    except PlatformNotFoundError:
        return None
    return dict(value) if isinstance(value, dict) else None


def _save_state(sdk: Any, publication_id: str, value: dict[str, Any]) -> None:
    sdk.storage.set(_storage_key(publication_id), value)


def _publication_id(sdk: Any, idempotency_key: str) -> str:
    if not 8 <= len(idempotency_key) <= 128:
        raise PlatformValidationError("Direct publishing requires a host idempotency key.")
    scope = "\0".join((
        str(getattr(sdk, "tenant_id", "") or "ten_default"),
        str(getattr(sdk, "project_id", "") or ""),
        idempotency_key,
    ))
    return "pub_" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]


def _request_fingerprint(pkg: Any, services: list[str], fail_on_partial: bool) -> str:
    from app.services.social.content_package import metadata_hash

    return metadata_hash({
        "brand_id": pkg.brand_id,
        "locale": pkg.locale,
        "variant_id": pkg.variant_id,
        "video": asdict(pkg.video),
        "metadata": asdict(pkg.metadata),
        "thumbnail": asdict(pkg.thumbnail) if pkg.thumbnail is not None else None,
        "thumbnail_offset_ms": pkg.thumbnail_offset_ms,
        "services": list(services),
        "fail_on_partial": fail_on_partial,
    })


def _cover_offset(payload: dict[str, Any], duration_ms: int) -> int:
    offset = payload.get("thumbnail_offset_ms")
    from_end = payload.get("thumbnail_from_end_ms")
    for name, value in (("thumbnail_offset_ms", offset), ("thumbnail_from_end_ms", from_end)):
        if value is not None and (type(value) is not int or not 0 <= value <= 86_400_000):
            raise PlatformValidationError(f"{name} must be a whole number from 0 to 86400000.")
    if offset is not None and from_end is not None:
        raise PlatformValidationError("Use thumbnail_offset_ms or thumbnail_from_end_ms, not both.")
    if offset is None and from_end is None:
        return 2000
    wanted = int(offset) if offset is not None else duration_ms - int(from_end)
    return max(0, min(wanted, duration_ms - 1))


def _mp4_duration_ms(source: Any) -> int:
    from app.integrations.buffer.provider import mp4_duration_ms

    limit = 20_000_000
    if int(source.size) > limit:
        raise PlatformValidationError("Video is too large to read for the requested cover position.")
    try:
        with source.open_stream() as stream:
            data = stream.read(limit + 1)
    except Exception:
        raise PlatformValidationError("Video could not be read for the requested cover position.") from None
    duration = mp4_duration_ms(data)
    if duration is None or duration <= 0:
        raise PlatformValidationError("Video duration could not be read for the requested cover position.")
    return duration


def _platform_thumbnail_states(platforms: list[str], has_image: bool) -> dict[str, dict[str, str]]:
    states: dict[str, dict[str, str]] = {}
    for platform in platforms:
        if has_image and platform in _COVER_PLATFORMS:
            states[platform] = {"state": "pending", "code": "awaiting_video_processing"}
        elif platform == "instagram":
            states[platform] = {"state": "set", "code": "frame_offset"}
        elif platform == "youtube":
            states[platform] = {"state": "skipped", "code": "not_provided"}
        else:
            states[platform] = {"state": "skipped", "code": "reels_api_unsupported"}
    return states


# Platforms whose adapter sets or reports a chosen cover after the post is confirmed.
_COVER_PLATFORMS = ("youtube", "facebook", "instagram")


def _platform_playlist_states(platforms: list[str], pkg: Any) -> dict[str, dict[str, str]]:
    """A pending playlist step for YouTube when the package names a playlist; nothing otherwise."""
    title = (getattr(pkg.metadata, "youtube", None) or {}).get("playlist")
    if "youtube" in platforms and isinstance(title, str) and title.strip():
        return {"youtube": {"state": "pending", "code": "awaiting_video_processing"}}
    return {}


def _playlist_view(value: Any, video_state: str) -> dict[str, str]:
    state = dict(value) if isinstance(value, dict) else {"state": "skipped", "code": "not_requested"}
    if video_state in {"failed", "skipped"} and state.get("state") in {"pending", "adding"}:
        state = {"state": "skipped", "code": "video_not_published"}
    return {key: str(state[key]) for key in ("state", "code", "playlist_id") if state.get(key)}


def _skipped_from_prepare(prepared: dict[str, Any], requested: list[str]) -> dict[str, dict[str, str]]:
    skipped: dict[str, dict[str, str]] = {}
    for account in prepared.get("buffer_accounts", []):
        platform = str(account.get("platform") or "")
        if platform in requested:
            skipped[platform] = {"state": "skipped", "error_code": "publisher_mode_buffer"}
    for account in prepared.get("disabled_accounts", []):
        platform = str(account.get("platform") or "")
        if platform in requested:
            skipped[platform] = {"state": "skipped", "error_code": "publisher_mode_disabled"}
    for platform in prepared.get("missing_platforms", []):
        if platform in requested:
            skipped[platform] = {"state": "skipped", "error_code": "account_not_connected"}
    for problem in prepared.get("problems", []):
        platform = str(problem.get("platform") or "")
        code = str(problem.get("error") or "publication_failed")
        if platform not in requested:
            continue
        if code == "duplicate_publication":
            skipped[platform] = {"state": "skipped", "error_code": "publication_already_handled"}
        else:
            skipped[platform] = {"state": "failed", "error_code": code if _SAFE_CODE.fullmatch(code) else "publication_failed"}
    return skipped


def _safe_permalink(platform: str, value: Any) -> str:
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https" or not host or parsed.username or parsed.password
        or parsed.query or parsed.fragment
    ):
        return ""
    allowed = {
        "instagram": {"instagram.com", "www.instagram.com"},
        "facebook": {"facebook.com", "www.facebook.com"},
    }.get(platform, set())
    return value if host in allowed else ""


def _entry_view(
    entry: Any,
    thumbnail_states: dict[str, dict[str, str]],
    public_urls: dict[str, str],
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if entry.state == "confirmed":
        state = "published"
    elif entry.state in _ACTIVE:
        state = "running"
    else:
        state = "failed"
    remote_id = str(entry.remote_post_id or "")
    url = ""
    if remote_id and state == "published":
        if entry.platform == "youtube":
            url = f"https://youtube.com/shorts/{quote(remote_id, safe='')}"
        elif entry.platform == "facebook":
            url = _safe_permalink("facebook", (detail or {}).get("permalink"))
            url = url or f"https://www.facebook.com/reel/{quote(remote_id, safe='')}"
        else:
            url = _safe_permalink("instagram", public_urls.get(entry.platform))
            url = url or _safe_permalink("instagram", (detail or {}).get("permalink"))
    thumb = dict(thumbnail_states.get(entry.platform) or {"state": "skipped", "code": "not_available"})
    if state == "failed" and thumb.get("state") in {"pending", "setting"}:
        thumb = {"state": "skipped", "code": "video_not_published"}
    error = entry.last_error.get("code") if isinstance(entry.last_error, dict) else ""
    error = str(error or "")
    return {
        "state": state,
        "remote_id": remote_id or None,
        "url": url or None,
        "error_code": (error if _SAFE_CODE.fullmatch(error) else "publication_failed") if state == "failed" else None,
        "thumbnail_state": thumb,
    }


def _aggregate(platforms: dict[str, dict[str, Any]]) -> str:
    states = [str(item.get("state") or "failed") for item in platforms.values()]
    if any(state == "running" for state in states):
        return "running"
    if any(state not in _TERMINAL_OUTPUT for state in states):
        return "running"
    failures = states.count("failed")
    successes = states.count("published")
    if failures:
        return "partial" if successes else "failed"
    return "succeeded"


def _missing(platforms: dict[str, dict[str, Any]]) -> str:
    return "Missing: " + ", ".join(f"{platform} ({item.get('error_code') or 'publication_failed'})"
                                   for platform, item in platforms.items() if item.get("state") == "failed") + "."


def _publication(publication_id: str, state: str, platforms: dict[str, dict[str, Any]]) -> dict[str, Any]:
    # "processing", never "running": that word makes the queue repeat the same request, which only gives
    # back its stored answer. After "processing" the line engine asks again with a new request.
    return {"publication_id": publication_id, "state": state, "platforms": platforms,
            "status": "processing" if state == "running" else state,
            **({"error": f"Direct publishing failed everywhere. {_missing(platforms)}"} if state == "failed" else {})}


def _platforms_view(
    sdk: Any,
    publication_id: str,
    state_record: dict[str, Any],
    entries: list[Any],
    details: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    requested = [str(item) for item in state_record.get("services", []) if item in _PLATFORMS]
    skipped = state_record.get("skipped") if isinstance(state_record.get("skipped"), dict) else {}
    thumb_states = state_record.get("thumbnail_states") if isinstance(state_record.get("thumbnail_states"), dict) else {}
    public_urls = state_record.get("public_urls") if isinstance(state_record.get("public_urls"), dict) else {}
    playlist_states = state_record.get("playlist_states") if isinstance(state_record.get("playlist_states"), dict) else {}
    by_platform = {entry.platform: entry for entry in entries}
    output: dict[str, dict[str, Any]] = {}
    for platform in requested:
        entry = by_platform.get(platform)
        if entry is not None:
            output[platform] = _entry_view(
                entry, thumb_states, public_urls, (details or {}).get(platform),
            )
        else:
            value = skipped.get(platform) if isinstance(skipped, dict) else None
            value = value if isinstance(value, dict) else {"state": "skipped", "error_code": "account_not_connected"}
            thumb = thumb_states.get(platform) if isinstance(thumb_states, dict) else None
            thumb = dict(thumb) if isinstance(thumb, dict) else {"state": "skipped", "code": "not_available"}
            output[platform] = {
                "state": str(value.get("state") or "skipped"),
                "remote_id": None,
                "url": None,
                "error_code": value.get("error_code"),
                "thumbnail_state": thumb,
            }
        if platform in playlist_states:
            output[platform]["playlist_state"] = _playlist_view(
                playlist_states.get(platform), str(output[platform]["state"]),
            )
    return output


def _load_media(sdk: Any, delivery: Any, value: Any, name: str, *, image: bool = False) -> Any:
    media_id = _media_id(value, name)
    try:
        record = sdk.media.get(media_id)
        source = delivery.source(media_id)
    except Exception:
        message = "Thumbnail media is unavailable." if image else "Video media is unavailable."
        raise PlatformValidationError(message) from None
    content_type = str(getattr(source, "mime", "") or record.get("content_type") or "").split(";", 1)[0].lower()
    if image and content_type not in {"image/jpeg", "image/png"}:
        raise PlatformValidationError("Thumbnail must be a PNG or JPEG image.")
    if not image and not content_type.startswith("video/"):
        raise PlatformValidationError("Direct publishing needs a video media item.")
    return source


_METADATA_MAX_BYTES = 262_144
_SEO_KEYS = {"youtube", "instagram", "facebook", "tiktok", "display_title", "short_text", "item_id"}


def _is_metadata_file(value: Any) -> bool:
    """True when metadata names a managed JSON file (a stage artifact) instead of carrying the document inline."""
    if isinstance(value, str):
        return True     # med_ id (the manifest schema admits objects only; kept for direct callers)
    return isinstance(value, dict) and bool(value.get("media_id") or value.get("artifact_id")) and not (
        _SEO_KEYS & set(value)
    )


def _load_metadata(sdk: Any, delivery: Any, value: Any) -> Any:
    """Read the SEO document from a managed JSON file, e.g. a render stage's publish.json (deterministic lines
    have no AI stage whose output is an inline document). The artifact's sha256, when given, must match."""
    if isinstance(value, dict) and not value.get("media_id") and value.get("artifact_id"):
        value = {**value, "media_id": value["artifact_id"]}
    media_id = _media_id(value, "Metadata")
    try:
        record = sdk.media.get(media_id)
        source = delivery.source(media_id)
    except Exception:
        raise PlatformValidationError("Metadata media is unavailable.") from None
    content_type = str(getattr(source, "mime", "") or record.get("content_type") or "").split(";", 1)[0].lower()
    if content_type not in {"application/json", "text/plain"}:
        raise PlatformValidationError("Metadata media must be a JSON file.")
    if not 0 < int(source.size) <= _METADATA_MAX_BYTES:
        raise PlatformValidationError("Metadata JSON must be 1 byte to 256 KB.")
    expected = value.get("sha256") if isinstance(value, dict) else None
    if expected and str(expected) != source.sha256:
        raise PlatformValidationError("Metadata media does not match the artifact digest.")
    import json
    try:
        with source.open_stream() as handle:
            document = json.loads(handle.read(_METADATA_MAX_BYTES + 1).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise PlatformValidationError("Metadata media is not valid UTF-8 JSON.") from None
    if type(document) is not dict:
        raise PlatformValidationError("Metadata JSON must be an object.")
    return document


class DirectSocialPublisher:
    """Async line integration for YouTube, Instagram, and Facebook Reels."""

    execution_timeout_seconds = 150
    # Seconds publish_video keeps advancing uploads before returning (inside the 150 s budget).
    inline_wait_seconds = 100.0
    inline_poll_interval = 6.0

    def invoke_with_lifecycle(self, callback: Any, *_args: Any, **_kwargs: Any) -> Any:
        return callback()

    def invoke(
        self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None,
    ) -> dict[str, Any]:
        if os.getenv("LYNEWRIGHT_SOCIAL_DIRECT") != "1":
            raise PlatformNotFoundError("Direct social publishing is unavailable.")
        if operation == "publish_video":
            context = invocation_context or getattr(sdk, "invocation_context", None)
            key = str(getattr(context, "idempotency_key", "") or payload.get("idempotency_key") or "").strip()
            return self._start(sdk, payload, key)
        if operation == "status":
            return self._status(sdk, payload)
        raise PlatformValidationError("Unsupported direct social publishing operation.")

    def _start(self, sdk: Any, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        from app.services.social.content_package import VideoRef, from_seo_document
        from app.services.social.errors import SocialError
        from app.services.social.media_preflight import preflight

        publication_id = _publication_id(sdk, idempotency_key)
        video_id = _media_id(payload.get("video"), "Video")
        requested = payload.get("services")
        if requested is None:
            requested = list(_PLATFORMS)
        if (
            type(requested) is not list or not requested
            or any(type(item) is not str or item not in _PLATFORMS for item in requested)
            or len(set(requested)) != len(requested)
        ):
            raise PlatformValidationError("services must be a unique subset of YouTube, Instagram, and Facebook.")
        requested = [platform for platform in _PLATFORMS if platform in requested]
        brand_id = str(payload.get("brand_id") or "main")
        locale = str(payload.get("locale") or "en")
        privacy = str(payload.get("youtube_privacy") or "public")
        fail_on_partial = payload.get("fail_on_partial", True) is not False
        thumbnail_id = _media_id(payload["thumbnail"], "Thumbnail") if payload.get("thumbnail") is not None else None

        with _social_context(sdk) as (ledger, accounts, modes, orchestrator, delivery, adapters):
            metadata = payload.get("metadata")
            if _is_metadata_file(metadata):
                metadata = _load_metadata(sdk, delivery, metadata)
            source = _load_media(sdk, delivery, video_id, "Video")
            image_source = _load_media(sdk, delivery, payload["thumbnail"], "Thumbnail", image=True) if thumbnail_id else None
            try:
                check = preflight(
                    source._path, expected_sha256=source.sha256, platforms=list(requested),
                )
            except Exception:
                raise PlatformValidationError("Video preflight could not inspect the managed video.") from None
            probe = check.probe if isinstance(check.probe, dict) else {}
            duration = probe.get("duration")
            width, height = probe.get("width"), probe.get("height")
            if (
                type(duration) not in {int, float} or duration <= 0
                or type(width) is not int or width <= 0
                or type(height) is not int or height <= 0
            ):
                raise PlatformValidationError("Video preflight did not return a valid duration and frame size.")
            probe_duration_ms = int(float(duration) * 1000)
            offset = _cover_offset(payload, probe_duration_ms)
            if payload.get("thumbnail_offset_ms") is not None or payload.get("thumbnail_from_end_ms") is not None:
                offset = _cover_offset(payload, _mp4_duration_ms(source))
            video = VideoRef(
                media_id=video_id, sha256=source.sha256, bytes=int(source.size), mime=source.mime,
                duration_s=float(duration), width=width, height=height,
            )
            thumbnail = None
            if image_source is not None:
                from app.services.social.content_package import ThumbnailRef
                thumbnail = ThumbnailRef(
                    media_id=thumbnail_id, sha256=image_source.sha256,
                    bytes=int(image_source.size), mime=image_source.mime,
                )
            try:
                pkg = from_seo_document(
                    metadata, video=video, content_id=publication_id,
                    locale=locale, brand_id=brand_id, youtube_privacy=privacy,
                    thumbnail=thumbnail, thumbnail_offset_ms=offset, append_shorts_tag=False,
                )
            except SocialError as exc:
                raise PlatformValidationError(exc.to_safe_dict()["message"]) from None
            request_fingerprint = _request_fingerprint(pkg, list(requested), fail_on_partial)
            prior = _load_state(sdk, publication_id)
            if prior is not None:
                if str(prior.get("request_fingerprint") or "") != request_fingerprint:
                    raise PlatformValidationError("This idempotency key is already bound to different publication input.")

            state_record = {
                "variant_id": pkg.variant_id,
                "request_fingerprint": request_fingerprint,
                "services": list(requested),
                "fail_on_partial": fail_on_partial,
                "skipped": dict((prior or {}).get("skipped") or {}),
                "public_urls": dict((prior or {}).get("public_urls") or {}),
                "thumbnail_states": {
                    **_platform_thumbnail_states(list(requested), thumbnail is not None),
                    **dict((prior or {}).get("thumbnail_states") or {}),
                },
                "playlist_states": {
                    **_platform_playlist_states(list(requested), pkg),
                    **dict((prior or {}).get("playlist_states") or {}),
                },
            }
            _save_state(sdk, publication_id, state_record)

            # A repeated stage call first looks what became of every existing entry, and starts again what never arrived.
            for entry in ledger.find(content_id=publication_id, variant_id=pkg.variant_id):
                if entry.platform in requested:
                    orchestrator.resume_entry(entry.entry_id, pkg, again=True)
            # Never upload the same video twice to one account, whatever the idempotency key
            # (otherwise a retry with a fresh key could upload a duplicate).
            duplicates: dict[str, dict[str, str]] = {}
            own_platforms = {entry.platform for entry in ledger.find(content_id=publication_id)}
            for platform in list(requested):
                if platform in own_platforms:
                    continue
                account_key = f"{brand_id}:{locale}:{platform}"
                since = None
                if getattr(ledger, "db", None) is not None:
                    from app.services.social.ledger import connection_started_at
                    since = connection_started_at(ledger.db, account_key)
                if ledger.find_same_media(
                    platform=platform, account_key=account_key, media_hash=source.sha256,
                    exclude_content_id=publication_id, since=since,
                ):
                    duplicates[platform] = {"state": "skipped", "error_code": "already_published"}
            to_prepare = [platform for platform in requested if platform not in duplicates]
            prepared = (
                orchestrator.prepare(pkg, services=to_prepare, preflight_check=check)
                if to_prepare else {"entries": []}
            )
            state_record["skipped"] = {**_skipped_from_prepare(prepared, to_prepare), **duplicates}
            for item in prepared.get("entries", []):
                if item.get("state") == "prepared":
                    orchestrator.start_entry(str(item["entry_id"]), pkg)

            entries = [
                entry for entry in ledger.find(content_id=publication_id, variant_id=pkg.variant_id)
                if entry.platform in requested
            ]
            self._set_ready_thumbnails(sdk, publication_id, state_record, entries, pkg, orchestrator, delivery, adapters)
            self._add_ready_playlist(sdk, publication_id, state_record, entries, pkg, orchestrator, adapters)
            _save_state(sdk, publication_id, state_record)
            platforms = _platforms_view(sdk, publication_id, state_record, entries)
            result_state = _aggregate(platforms)
        if result_state == "running" and self.inline_wait_seconds > 0:
            import time as _time
            deadline = _time.monotonic() + float(self.inline_wait_seconds)
            while _time.monotonic() < deadline:
                _time.sleep(float(self.inline_poll_interval))
                polled = self._status(sdk, {"publication_id": publication_id}, raise_partial=False)
                platforms, result_state = polled["platforms"], polled["state"]
                if result_state != "running":
                    break
            state_record = _load_state(sdk, publication_id) or state_record
        self._fail_partial(result_state, state_record, platforms)
        # The line engine keeps polling only while result["status"] is an active value.
        return _publication(publication_id, result_state, platforms)

    def _status(self, sdk: Any, payload: dict[str, Any], *, raise_partial: bool = True) -> dict[str, Any]:
        publication_id = str(payload.get("publication_id") or "")
        if re.fullmatch(r"pub_[a-f0-9]{32}", publication_id) is None:
            raise PlatformValidationError("publication_id is invalid.")
        state_record = _load_state(sdk, publication_id)
        if state_record is None:
            raise PlatformNotFoundError("Direct social publication was not found.")
        with _social_context(sdk) as (ledger, accounts, modes, orchestrator, delivery, adapters):
            variant_id = str(state_record.get("variant_id") or "")
            entries = [
                entry for entry in ledger.find(content_id=publication_id, variant_id=variant_id)
                if entry.platform in state_record.get("services", [])
            ]
            details: dict[str, dict[str, Any]] = {}
            pkg = orchestrator._package(publication_id, variant_id) if entries else None
            for entry in entries:
                if entry.state == "prepared" and pkg is not None:
                    orchestrator.start_entry(entry.entry_id, pkg)
                    continue
                was_uploading = entry.state == "uploading"
                if was_uploading:
                    orchestrator.resume_entry(entry.entry_id, pkg)
                    entry = ledger.get(entry.entry_id)
                if not was_uploading and entry.state in _ACTIVE:
                    result = orchestrator.advance_entry_once(entry.entry_id)
                    detail = result.get("detail") if isinstance(result.get("detail"), dict) else {}
                    link = _safe_permalink(entry.platform, detail.get("permalink"))
                    if link:
                        state_record.setdefault("public_urls", {})[entry.platform] = link
                        details[entry.platform] = {"permalink": link}
                current = ledger.get(entry.entry_id)
                if (
                    current.state == "confirmed" and current.platform == "instagram"
                    and not state_record.get("public_urls", {}).get("instagram")
                ):
                    adapter = adapters.get("instagram")
                    account = accounts.get(current.account_key)
                    permalink = adapter.permalink_for(current, account) if adapter and hasattr(adapter, "permalink_for") else ""
                    link = _safe_permalink("instagram", permalink)
                    if link:
                        state_record.setdefault("public_urls", {})["instagram"] = link
                        details["instagram"] = {"permalink": link}
            entries = [
                ledger.get(entry.entry_id) for entry in entries
            ]
            if pkg is not None:
                self._set_ready_thumbnails(sdk, publication_id, state_record, entries, pkg, orchestrator, delivery, adapters)
                self._add_ready_playlist(sdk, publication_id, state_record, entries, pkg, orchestrator, adapters)
            _save_state(sdk, publication_id, state_record)
            platforms = _platforms_view(sdk, publication_id, state_record, entries, details)
            result_state = _aggregate(platforms)
            if raise_partial:
                self._fail_partial(result_state, state_record, platforms)
            # The line engine keeps polling only while result["status"] is an active value.
            return _publication(publication_id, result_state, platforms)

    @staticmethod
    def _set_ready_thumbnails(
        sdk: Any, publication_id: str, state_record: dict[str, Any], entries: list[Any],
        pkg: Any, orchestrator: Any, delivery: Any, adapters: dict[str, Any],
    ) -> None:
        if pkg.thumbnail is None:
            return
        for platform in _COVER_PLATFORMS:
            DirectSocialPublisher._set_ready_thumbnail(
                sdk, publication_id, state_record, entries, pkg, orchestrator, delivery, adapters, platform,
            )

    @staticmethod
    def _set_ready_thumbnail(
        sdk: Any, publication_id: str, state_record: dict[str, Any], entries: list[Any],
        pkg: Any, orchestrator: Any, delivery: Any, adapters: dict[str, Any], platform: str,
    ) -> None:
        states = state_record.setdefault("thumbnail_states", {})
        entry = next((item for item in entries if item.platform == platform), None)
        if entry is None or entry.state != "confirmed":
            return
        current = states.get(platform) if isinstance(states.get(platform), dict) else {}
        if current.get("state") == "setting":
            states[platform] = {"state": "failed", "code": "thumbnail_result_unknown"}
            _save_state(sdk, publication_id, state_record)
            return
        if current.get("state") != "pending":
            return
        try:
            with orchestrator.ledger.lock(entry.account_key):
                entry = orchestrator.ledger.get(entry.entry_id)
                current = states.get(platform) if isinstance(states.get(platform), dict) else {}
                if entry.state != "confirmed" or current.get("state") != "pending":
                    return
                states[platform] = {"state": "setting", "code": "custom_image"}
                _save_state(sdk, publication_id, state_record)
                adapter = adapters.get(platform)
                if adapter is None or not hasattr(adapter, "set_thumbnail"):
                    outcome = {"state": "skipped", "code": "adapter_unavailable"}
                else:
                    account = orchestrator.accounts.get(entry.account_key)
                    outcome = adapter.set_thumbnail(entry, account, pkg, delivery)
                state = str(outcome.get("state") or "failed")
                code = str(outcome.get("code") or "thumbnail_failed")
                states[platform] = {
                    "state": state if state in {"set", "failed", "skipped"} else "failed",
                    "code": code if _SAFE_CODE.fullmatch(code) else "thumbnail_failed",
                }
                _save_state(sdk, publication_id, state_record)
        except Exception:
            states[platform] = {"state": "failed", "code": "thumbnail_failed"}
            _save_state(sdk, publication_id, state_record)

    @staticmethod
    def _add_ready_playlist(
        sdk: Any, publication_id: str, state_record: dict[str, Any], entries: list[Any],
        pkg: Any, orchestrator: Any, adapters: dict[str, Any],
    ) -> None:
        """Once the YouTube video is confirmed, add it to the package's playlist (best-effort, at most once)."""
        states = state_record.setdefault("playlist_states", {})
        entry = next((item for item in entries if item.platform == "youtube"), None)
        current = states.get("youtube") if isinstance(states.get("youtube"), dict) else {}
        if entry is None or entry.state != "confirmed" or not current:
            return
        if current.get("state") == "adding":
            # an earlier call stopped mid-way: never add twice, report the unknown result instead
            states["youtube"] = {"state": "failed", "code": "playlist_result_unknown"}
            _save_state(sdk, publication_id, state_record)
            return
        if current.get("state") != "pending":
            return
        try:
            with orchestrator.ledger.lock(entry.account_key):
                entry = orchestrator.ledger.get(entry.entry_id)
                current = states.get("youtube") if isinstance(states.get("youtube"), dict) else {}
                if entry.state != "confirmed" or current.get("state") != "pending":
                    return
                states["youtube"] = {"state": "adding", "code": "playlist"}
                _save_state(sdk, publication_id, state_record)
                adapter = adapters.get("youtube")
                if adapter is None or not hasattr(adapter, "add_to_playlist"):
                    outcome = {"state": "skipped", "code": "adapter_unavailable"}
                else:
                    outcome = adapter.add_to_playlist(entry, orchestrator.accounts.get(entry.account_key), pkg)
                state = str(outcome.get("state") or "failed")
                code = str(outcome.get("code") or "playlist_failed")
                result = {
                    "state": state if state in {"added", "failed", "skipped"} else "failed",
                    "code": code if _SAFE_CODE.fullmatch(code) else "playlist_failed",
                }
                playlist_id = str(outcome.get("playlist_id") or "")
                if re.fullmatch(r"[A-Za-z0-9_-]{2,64}", playlist_id):
                    result["playlist_id"] = playlist_id
                states["youtube"] = result
                _save_state(sdk, publication_id, state_record)
        except Exception:
            states["youtube"] = {"state": "failed", "code": "playlist_failed"}
            _save_state(sdk, publication_id, state_record)

    @staticmethod
    def _fail_partial(result_state: str, state_record: dict[str, Any], platforms: dict[str, dict[str, Any]]) -> None:
        if result_state == "partial" and state_record.get("fail_on_partial", True):
            raise PlatformOperationError(
                "Direct publishing was partial; successful platforms remain recorded in the social ledger. "
                f"{_missing(platforms)}",
            )


__all__ = ["DirectSocialPublisher"]
