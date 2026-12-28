"""YouTube Data API v3 uploads; YouTube decides Shorts classification (square or vertical, up to 3 min), with no separate Shorts endpoint."""
from __future__ import annotations

import hashlib
import io
import random
import re
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlencode, urlsplit

from app.services.social.adapters.base import HttpClient, StepResult

if TYPE_CHECKING:
    from app.services.social.accounts import CredentialStore, SocialAccount
    from app.services.social.content_package import ContentPackage
    from app.services.social.ledger import LedgerEntry
    from app.services.social.media_delivery import MediaDelivery


# videos.list status and processingDetails fields: https://developers.google.com/youtube/v3/docs/videos/list
_API = "https://www.googleapis.com/youtube/v3"
# videos.insert: https://developers.google.com/youtube/data/reference/rest/v3/videos/insert
# Resumable upload protocol: https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol
_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
_THUMBNAILS = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
# OAuth token refresh endpoint: https://developers.google.com/youtube/v3/guides/auth/server-side-web-apps
_TOKEN = "https://oauth2.googleapis.com/token"
_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
_READ_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
_CHUNK_ALIGNMENT = 256 * 1024
# playlists.insert and playlistItems.insert need one of these: https://developers.google.com/youtube/v3/docs/playlistItems/insert
_PLAYLIST_SCOPES = {"https://www.googleapis.com/auth/youtube", "https://www.googleapis.com/auth/youtube.force-ssl"}
_PLAYLIST_PAGES = 4  # up to 200 channel playlists are searched by title
_ID = re.compile(r"[A-Za-z0-9_-]{2,64}")


class _TransportError(Exception):
    pass


class YouTubeAdapter:
    provider = "youtube"

    def __init__(self, http: HttpClient, credentials: CredentialStore, *, client_id_ref: str,
                 now=time.time, chunk_size: int = 8 * 1024 * 1024) -> None:
        if chunk_size <= 0 or chunk_size % _CHUNK_ALIGNMENT:
            raise ValueError("chunk_size must be a positive multiple of 256 KiB")
        self.http = http
        self.credentials = credentials
        self.client_id_ref = client_id_ref
        self.now = now
        self.chunk_size = chunk_size
        # Retain privacy for in-process uploads; async retries also pass the saved package to advance().
        self._privacy_by_video: dict[str, str] = {}

    def health(self, account: SocialAccount) -> dict:
        token = self._token_data(account)
        scopes = list(account.scopes)
        expiry = token.get("expires_at")
        if not {_UPLOAD_SCOPE, _READ_SCOPE}.issubset(scopes):
            return {"state": "needs_reconnect", "scopes": scopes, "token_expiry": expiry}
        try:
            response = self._request(account, "GET", f"{_API}/channels", params={"part": "id", "mine": "true"})
        except _TransportError:
            raise _error("transient", "YouTube channel health could not be checked.") from None
        self._check_response(response)
        items = _json(response).get("items", [])
        channel_id = next((item.get("id") for item in items if item.get("id") == account.remote_account_id), None)
        return {
            "state": "ok" if channel_id == account.remote_account_id else "needs_reconnect",
            "scopes": scopes,
            "token_expiry": self._token_data(account).get("expires_at"),
        }

    def start(self, entry: LedgerEntry, pkg: ContentPackage, account: SocialAccount,
              media: MediaDelivery, *, progress: Callable[[str], None] | None = None) -> StepResult:
        metadata = _youtube_metadata(pkg)
        try:
            source = media.source(pkg.video.media_id)
        except Exception:
            raise _error("invalid_request", "Approved YouTube media is unavailable.") from None
        size = int(source.size)
        if size <= 0 or size != int(pkg.video.bytes) or source.sha256 != pkg.video.sha256:
            raise _error("invalid_request", "YouTube media does not match the approved package.")
        mime = str(source.mime or "application/octet-stream")
        if not (mime.startswith("video/") or mime == "application/octet-stream"):
            raise _error("invalid_request", "YouTube requires a video media type.")

        payload, privacy = _video_payload(metadata)
        try:
            response = self._request(
                account, "POST", f"{_UPLOAD}?uploadType=resumable&part=snippet,status",
                headers={
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(size),
                    "X-Upload-Content-Type": mime,
                }, json=payload,
            )
        except _TransportError:
            raise _error("transient", "YouTube could not start the upload session.") from None
        self._check_response(response)
        session_uri = _header(response.headers, "Location")
        self._validate_session_uri(session_uri)
        completed = self._upload(account, source, session_uri, size, mime, progress)
        video_id = str(_json(completed).get("id") or "")
        if not video_id:
            raise _error("outcome_unknown", "YouTube completed an upload without returning its video id.")
        self._privacy_by_video[video_id] = privacy
        return StepResult("processing", remote_upload_id=session_uri, remote_post_id=video_id)

    def advance(
        self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage | None = None,
    ) -> StepResult:
        video_id = entry.remote_post_id
        if not video_id:
            return StepResult("unknown", remote_upload_id=entry.remote_upload_id)
        privacy = (
            str(_youtube_metadata(pkg).get("privacy_status", "public"))
            if pkg is not None else self._privacy_by_video.get(video_id, "public")
        )
        return self._video_step(video_id, account, privacy, entry.remote_upload_id)

    def set_thumbnail(
        self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage, media: MediaDelivery,
    ) -> dict[str, str]:
        """Set a custom thumbnail best-effort after video processing succeeds."""
        from app.services.social.errors import SocialError

        thumbnail = pkg.thumbnail
        if thumbnail is None or not entry.remote_post_id:
            return {"state": "skipped", "code": "not_provided"}
        try:
            source = media.source(thumbnail.media_id)
            if (
                source.size != thumbnail.bytes or source.sha256 != thumbnail.sha256
                or source.mime not in {"image/jpeg", "image/png"}
            ):
                return {"state": "skipped", "code": "image_unavailable"}
            image, mime = _thumbnail_body(source)
            if image is None:
                return {"state": "skipped", "code": mime}
            response = self._request(
                account, "POST", _THUMBNAILS,
                params={"uploadType": "media", "videoId": entry.remote_post_id},
                headers={"Content-Type": mime}, data=image, timeout=90.0,
            )
            if response.status == 403:
                return {"state": "failed", "code": "thumbnail_forbidden"}
            self._check_response(response)
        except SocialError as exc:
            code = "thumbnail_forbidden" if exc.code == "permission_missing" else "thumbnail_failed"
            return {"state": "failed", "code": code}
        except Exception:
            return {"state": "failed", "code": "thumbnail_failed"}
        return {"state": "set", "code": "custom_image"}

    def add_to_playlist(self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage) -> dict[str, str]:
        """Add the published video to the playlist named in its metadata, best-effort.

        The channel playlist with exactly that title is used; when there is none it is created with the
        video's privacy. A video already in the playlist is not added twice. Never raises.
        """
        from app.services.social.errors import SocialError

        title = (getattr(pkg.metadata, "youtube", None) or {}).get("playlist")
        if not isinstance(title, str) or not title.strip() or not entry.remote_post_id:
            return {"state": "skipped", "code": "not_requested"}
        if not _PLAYLIST_SCOPES & set(account.scopes or ()):
            return {"state": "skipped", "code": "playlist_scope_missing"}
        try:
            privacy = str(_youtube_metadata(pkg).get("privacy_status", "public"))
            playlist_id = self._find_playlist(account, title)
            created = False
            if playlist_id is None:
                playlist_id = self._create_playlist(account, title, privacy, pkg)
                created = True
            elif self._playlist_has_video(account, playlist_id, entry.remote_post_id):
                return {"state": "added", "code": "already_in_playlist", "playlist_id": playlist_id}
            response = self._request(account, "POST", f"{_API}/playlistItems", params={"part": "snippet"}, json={
                "snippet": {"playlistId": playlist_id,
                            "resourceId": {"kind": "youtube#video", "videoId": entry.remote_post_id}},
            })
            self._check_response(response)
        except SocialError as exc:
            code = "playlist_forbidden" if exc.code == "permission_missing" else (
                "playlist_quota_exhausted" if exc.code == "quota_exhausted" else "playlist_failed")
            return {"state": "failed", "code": code}
        except Exception:
            return {"state": "failed", "code": "playlist_failed"}
        return {"state": "added", "code": "created_playlist" if created else "existing_playlist",
                "playlist_id": playlist_id}

    def _find_playlist(self, account: Any, title: str) -> str | None:
        page_token = ""
        for _ in range(_PLAYLIST_PAGES):
            params = {"part": "snippet", "mine": "true", "maxResults": 50}
            if page_token:
                params["pageToken"] = page_token
            try:
                response = self._request(account, "GET", f"{_API}/playlists", params=params)
            except _TransportError:
                raise _error("transient", "YouTube playlists could not be listed.") from None
            self._check_response(response)
            body = _json(response)
            for item in body.get("items") or []:
                if isinstance(item, dict) and ((item.get("snippet") or {}).get("title") or "").strip() == title.strip():
                    if _ID.fullmatch(str(item.get("id") or "")):
                        return str(item["id"])
            page_token = str(body.get("nextPageToken") or "")
            if not page_token:
                return None
        return None

    def _create_playlist(self, account: Any, title: str, privacy: str, pkg: Any) -> str:
        snippet: dict[str, Any] = {"title": title.strip()}
        language = (getattr(pkg.metadata, "youtube", None) or {}).get("default_language")
        if isinstance(language, str) and language:
            snippet["defaultLanguage"] = language
        try:
            response = self._request(account, "POST", f"{_API}/playlists", params={"part": "snippet,status"},
                                     json={"snippet": snippet, "status": {"privacyStatus": privacy}})
        except _TransportError:
            raise _error("transient", "YouTube playlist could not be created.") from None
        self._check_response(response)
        playlist_id = str(_json(response).get("id") or "")
        if not _ID.fullmatch(playlist_id):
            raise _error("outcome_unknown", "YouTube created a playlist without returning its id.")
        return playlist_id

    def _playlist_has_video(self, account: Any, playlist_id: str, video_id: str) -> bool:
        try:
            response = self._request(account, "GET", f"{_API}/playlistItems",
                                     params={"part": "id", "playlistId": playlist_id, "videoId": video_id})
        except _TransportError:
            raise _error("transient", "YouTube playlist items could not be checked.") from None
        self._check_response(response)
        return bool(_json(response).get("items"))

    def reconcile(self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage,
                  taken: frozenset[str] = frozenset()) -> StepResult:
        privacy = _youtube_metadata(pkg).get("privacy_status", "public")
        if entry.remote_post_id:
            return self._video_step(entry.remote_post_id, account, privacy, entry.remote_upload_id)
        if entry.remote_upload_id:
            self._validate_session_uri(entry.remote_upload_id)
            try:
                response = self._upload_status(account, entry.remote_upload_id, int(pkg.video.bytes))
            except _TransportError:
                raise _error("transient", "YouTube upload status could not be checked.") from None
            if response.status in (200, 201):
                video_id = str(_json(response).get("id") or "")
                if video_id:
                    self._privacy_by_video[video_id] = privacy
                    return self._video_step(video_id, account, privacy, entry.remote_upload_id)
                return StepResult("unknown", remote_upload_id=entry.remote_upload_id)
            if response.status not in (308, 404, 410):
                self._check_response(response)
        video_id = self._find_recent_upload(entry, pkg, account, taken)
        if video_id:
            self._privacy_by_video[video_id] = privacy
            return StepResult("processing", remote_upload_id=entry.remote_upload_id, remote_post_id=video_id)
        # The session is unfinished or gone and the channel has no such video: nothing became of the upload.
        return StepResult("needs_review", remote_upload_id="")

    def quotas(self, account: SocialAccount) -> dict:
        # Current method costs and the separate videos.insert bucket: https://developers.google.com/youtube/v3/determine_quota_cost
        return {
            "costs": {"videos.insert": 1, "videos.list": 1, "channels.list": 1, "playlistItems.list": 1},
            "note": "Each call costs 1 quota unit; videos.insert has a separate default limit of 100 calls per day. Live quota usage is available in the Google Cloud console.",
        }

    def _upload(self, account: Any, source: Any, session_uri: str, size: int, mime: str,
                progress: Callable[[str], None] | None = None) -> Any:
        try:
            stream = source.open_stream()
        except Exception:
            raise _error("invalid_request", "Approved YouTube media could not be opened.") from None
        position = 0
        offset = 0
        resumes = 0
        stalled = 0
        try:
            while offset < size:
                if progress is not None:
                    progress(session_uri)  # before every chunk: the last one makes the video public
                if position != offset:
                    try:
                        stream.close()
                        stream = source.open_stream()
                        _skip(stream, offset)
                    except Exception:
                        raise _error("invalid_request", "Approved YouTube media could not be read.") from None
                    position = offset
                try:
                    chunk = _read_exact(stream, min(self.chunk_size, size - offset))
                except Exception:
                    raise _error("invalid_request", "Approved YouTube media could not be read.") from None
                if len(chunk) != min(self.chunk_size, size - offset):
                    raise _error("invalid_request", "YouTube media ended before its declared size.")
                start, end = offset, offset + len(chunk) - 1
                try:
                    response = self._request(
                        account, "PUT", session_uri,
                        headers={"Content-Type": mime, "Content-Length": str(len(chunk)),
                                 "Content-Range": f"bytes {start}-{end}/{size}"}, data=chunk,
                    )
                except _TransportError:
                    if end + 1 == size:
                        raise _error("outcome_unknown", "YouTube upload outcome is unknown after the final chunk.") from None
                    if resumes >= 5:
                        raise _error("transient", "YouTube upload could not resume after a network interruption.") from None
                    resumes += 1
                    recovered = self._recover_upload(account, session_uri, size)
                    if recovered.status in (200, 201):
                        return recovered
                    offset = _range_offset(recovered, size)
                    position = end + 1
                    _backoff(resumes, recovered.headers)
                    continue
                if response.status in (200, 201):
                    return response
                if response.status == 308:
                    next_offset = _range_offset(response, size)
                    if next_offset == offset:
                        stalled += 1
                        if stalled > 5:
                            raise _error("transient", "YouTube upload made no progress.")
                        _backoff(stalled, response.headers)
                    else:
                        stalled = 0
                    offset = next_offset
                    position = end + 1
                    if offset == size:
                        if resumes >= 5:
                            raise _error("outcome_unknown", "YouTube has not confirmed the final upload chunk.")
                        resumes += 1
                        recovered = self._recover_upload(account, session_uri, size)
                        if recovered.status in (200, 201):
                            return recovered
                        offset = _range_offset(recovered, size)
                        _backoff(resumes, recovered.headers)
                    continue
                if 500 <= response.status <= 599:
                    if resumes >= 5:
                        if end + 1 == size:
                            raise _error("outcome_unknown", "YouTube upload outcome is unknown after a server error.")
                        raise _error("transient", "YouTube upload could not resume after a server error.")
                    resumes += 1
                    recovered = self._recover_upload(account, session_uri, size)
                    if recovered.status in (200, 201):
                        return recovered
                    next_offset = _range_offset(recovered, size)
                    if next_offset == offset:
                        stalled += 1
                        if stalled > 5:
                            raise _error("transient", "YouTube upload made no progress.")
                    else:
                        stalled = 0
                    offset = next_offset
                    position = end + 1
                    _backoff(resumes, recovered.headers)
                    continue
                self._check_response(response)
            raise _error("outcome_unknown", "YouTube did not confirm the final upload chunk.")
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _recover_upload(self, account: Any, session_uri: str, size: int) -> Any:
        try:
            response = self._upload_status(account, session_uri, size)
        except _TransportError:
            raise _error("outcome_unknown", "YouTube upload status is unknown after an interruption.") from None
        if response.status in (200, 201, 308):
            return response
        if response.status in (404, 410):
            raise _error("outcome_unknown", "YouTube upload session is no longer available.")
        if 500 <= response.status <= 599:
            raise _error("outcome_unknown", "YouTube upload status is unknown after a server error.")
        self._check_response(response)
        return response

    def _upload_status(self, account: Any, session_uri: str, size: int) -> Any:
        return self._request(account, "PUT", session_uri,
                             headers={"Content-Length": "0", "Content-Range": f"bytes */{size}"}, data=b"")

    def _video_step(self, video_id: str, account: Any, privacy: str,
                    upload_id: str | None = None) -> StepResult:
        try:
            response = self._request(account, "GET", f"{_API}/videos",
                                     params={"part": "status,processingDetails", "id": video_id})
        except _TransportError:
            raise _error("transient", "YouTube video status could not be checked.") from None
        self._check_response(response)
        items = _json(response).get("items", [])
        if not items:
            return StepResult("unknown", remote_upload_id=upload_id, remote_post_id=video_id)
        video = items[0]
        status = video.get("status") or {}
        processing = video.get("processingDetails") or {}
        upload_status = status.get("uploadStatus")
        if upload_status in {"rejected", "failed"} or processing.get("processingStatus") == "failed":
            reason = status.get("rejectionReason") or status.get("failureReason") or processing.get("processingFailureReason") or "unknown"
            safe_reason = reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", reason) else "unknown"
            raise _error("media_rejected", f"YouTube rejected the video: {safe_reason}.")
        if upload_status == "processed" and processing.get("processingStatus") == "succeeded":
            actual = status.get("privacyStatus")
            if actual == privacy:
                return StepResult("confirmed", upload_id, video_id, verified=True)
            return StepResult("needs_review", upload_id, video_id,
                              detail={"reason": "privacy_mismatch", "privacy_status": actual})
        return StepResult("processing", upload_id, video_id)

    def _find_recent_upload(self, entry: Any, pkg: Any, account: Any, taken: frozenset[str]) -> str | None:
        try:
            response = self._request(account, "GET", f"{_API}/channels",
                                     params={"part": "id,contentDetails", "mine": "true"})
        except _TransportError:
            raise _error("transient", "YouTube channel uploads could not be checked.") from None
        self._check_response(response)
        channels = _json(response).get("items", [])
        channel = next((item for item in channels if item.get("id") == account.remote_account_id), None)
        playlist_id = ((channel or {}).get("contentDetails") or {}).get("relatedPlaylists", {}).get("uploads")
        if not playlist_id:
            return None
        try:
            response = self._request(account, "GET", f"{_API}/playlistItems",
                                     params={"part": "snippet,contentDetails", "playlistId": playlist_id, "maxResults": 50})
        except _TransportError:
            raise _error("transient", "YouTube recent uploads could not be checked.") from None
        self._check_response(response)
        title = _youtube_metadata(pkg).get("title")
        matches = []
        for item in _json(response).get("items", []):
            snippet = item.get("snippet") or {}
            if snippet.get("title") != title:
                continue
            published = (item.get("contentDetails") or {}).get("videoPublishedAt") or snippet.get("publishedAt")
            timestamp = _timestamp(published)
            video_id = ((item.get("contentDetails") or {}).get("videoId")
                        or ((snippet.get("resourceId") or {}).get("videoId")))
            # No upper limit: an entry may be started again hours after it was made.
            if (timestamp is not None and timestamp >= float(entry.created_at) - 3600
                    and video_id and video_id not in taken):
                matches.append(video_id)
        if len(matches) > 1:
            raise _error("outcome_unknown", "More than one recent YouTube video has this title.")
        return matches[0] if matches else None

    def _token_data(self, account: Any) -> dict:
        try:
            value = self.credentials.get(account.credential_ref)
        except Exception:
            raise _error("auth_expired", "YouTube credentials are unavailable.") from None
        if not isinstance(value, dict):
            raise _error("auth_expired", "YouTube credentials are unavailable.")
        expiry = value.get("expires_at")
        if not value.get("access_token") or not value.get("refresh_token"):
            raise _error("auth_expired", "YouTube credentials are incomplete.")
        if not isinstance(expiry, (int, float)) or expiry <= self.now() + 60:
            return self._refresh(account, value)
        return value

    def _refresh(self, account: Any, old: dict) -> dict:
        try:
            client = self.credentials.get(self.client_id_ref)
            if not isinstance(client, dict) or not client.get("client_id") or not client.get("client_secret"):
                raise ValueError
            body = urlencode({
                "grant_type": "refresh_token", "refresh_token": old["refresh_token"],
                "client_id": client["client_id"], "client_secret": client["client_secret"],
            }).encode()
            try:
                response = self.http.request("POST", _TOKEN,
                                             headers={"Content-Type": "application/x-www-form-urlencoded"},
                                             data=body)
            except Exception:
                raise _TransportError() from None
            if response.status == 429 or response.status >= 500:
                raise _TransportError()
            result = _json(response)
            if response.status >= 400 or not result.get("access_token"):
                raise ValueError
            updated = {**old, "access_token": result["access_token"],
                       "refresh_token": result.get("refresh_token") or old["refresh_token"],
                       "expires_at": self.now() + float(result.get("expires_in", 3600))}
            self.credentials.replace(account.credential_ref, updated)
            return updated
        except _TransportError:
            # Google could not be asked, so this says nothing about the login.
            raise _error("transient", "YouTube could not be reached to renew the login.") from None
        except Exception:
            raise _error("auth_expired", "YouTube authorization has expired; reconnect the account.") from None

    def _request(self, account: Any, method: str, url: str, *, headers: dict | None = None,
                 params: dict | None = None, json: dict | None = None, data: Any = None,
                 timeout: float = 60.0) -> Any:
        token = self._token_data(account)["access_token"]
        for attempt in range(2):
            request_headers = {**(headers or {}), "Authorization": f"Bearer {token}"}
            try:
                response = self.http.request(
                    method, url, headers=request_headers, params=params, json=json, data=data,
                    timeout=timeout,
                )
            except Exception:
                raise _TransportError() from None
            if response.status != 401:
                return response
            if attempt:
                raise _error("auth_expired", "YouTube authorization was rejected; reconnect the account.")
            token = self._refresh(account, self._token_data_without_refresh(account))["access_token"]
        raise _error("auth_expired", "YouTube authorization was rejected; reconnect the account.")

    def _token_data_without_refresh(self, account: Any) -> dict:
        try:
            value = self.credentials.get(account.credential_ref)
        except Exception:
            raise _error("auth_expired", "YouTube credentials are unavailable.") from None
        if not isinstance(value, dict) or not value.get("refresh_token"):
            raise _error("auth_expired", "YouTube credentials are incomplete.")
        return value

    def _check_response(self, response: Any) -> None:
        if 200 <= response.status < 300:
            return
        code, message = "invalid_request", "YouTube rejected the request."
        reason = _error_reason(response)
        if response.status == 401:
            code, message = "auth_expired", "YouTube authorization was rejected; reconnect the account."
        elif response.status == 403:
            if reason in {"quotaExceeded", "uploadLimitExceeded"}:
                code, message = "quota_exhausted", "YouTube quota is exhausted."
            elif reason == "rateLimitExceeded":
                code, message = "rate_limited", "YouTube temporarily rate limited the request."
            else:
                code, message = "permission_missing", "YouTube permission or scope is missing."
        elif response.status == 429:
            code, message = "rate_limited", "YouTube temporarily rate limited the request."
        elif 500 <= response.status <= 599:
            code, message = "transient", "YouTube returned a temporary server error."
        elif response.status == 400:
            code, message = "invalid_request", "YouTube rejected the upload metadata."
        retry_after = _retry_after(response.headers) if code == "rate_limited" else None
        raise _error(code, message, retry_after=retry_after)

    @staticmethod
    def _validate_session_uri(uri: str) -> None:
        try:
            parsed = urlsplit(uri or "")
            valid = (parsed.scheme == "https" and parsed.hostname == "www.googleapis.com"
                     and parsed.path == "/upload/youtube/v3/videos" and not parsed.username and not parsed.password)
        except ValueError:
            valid = False
        if not valid:
            raise _error("invalid_request", "YouTube returned an invalid upload session.")


def _youtube_metadata(pkg: Any) -> dict:
    metadata = getattr(pkg.metadata, "youtube", None)
    if not isinstance(metadata, dict):
        raise _error("invalid_request", "YouTube metadata is missing.")
    title = metadata.get("title")
    description = metadata.get("description", "")
    tags = metadata.get("tags", [])
    privacy = metadata.get("privacy_status", "public")
    if not isinstance(title, str) or not title.strip() or not isinstance(description, str):
        raise _error("invalid_request", "YouTube title or description is invalid.")
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise _error("invalid_request", "YouTube tags are invalid.")
    if not isinstance(privacy, str) or privacy not in {"public", "private", "unlisted"}:
        raise _error("invalid_request", "YouTube privacy status is invalid.")
    if any(key in metadata and metadata[key] is not None and not isinstance(metadata[key], str)
           for key in ("default_language", "default_audio_language")):
        raise _error("invalid_request", "YouTube language metadata is invalid.")
    category = metadata.get("category_id", metadata.get("categoryId", "27"))
    if isinstance(category, bool) or not isinstance(category, (str, int)) or not str(category):
        raise _error("invalid_request", "YouTube category metadata is invalid.")
    return {**metadata, "title": title, "description": description, "tags": tags,
            "privacy_status": privacy}


def _video_payload(metadata: dict) -> tuple[dict, str]:
    snippet = {
        "title": metadata["title"], "description": metadata["description"],
        "tags": metadata["tags"], "categoryId": str(metadata.get("category_id", metadata.get("categoryId", "27"))),
    }
    if metadata.get("default_language"):
        snippet["defaultLanguage"] = metadata["default_language"]
    if metadata.get("default_audio_language"):
        snippet["defaultAudioLanguage"] = metadata["default_audio_language"]
    return ({"snippet": snippet, "status": {
        "privacyStatus": metadata["privacy_status"], "selfDeclaredMadeForKids": False,
        # Declared as not realistic altered or synthetic media: https://support.google.com/youtube/answer/14328491
        "containsSyntheticMedia": False,
    }}, metadata["privacy_status"])


def _thumbnail_body(source: Any) -> tuple[bytes | None, str]:
    max_bytes = 2 * 1024 * 1024
    if source.size <= max_bytes:
        with source.open_stream() as stream:
            body = stream.read(max_bytes + 1)
        if len(body) != source.size or hashlib.sha256(body).hexdigest() != source.sha256:
            return None, "image_unavailable"
        return body, source.mime
    try:
        import PIL  # noqa: F401
    except ImportError:
        return None, "over_2mb_pillow_unavailable"
    from app.services.safe_image import COVER_FORMATS, open_image
    try:
        with source.open_stream() as stream:
            image = open_image(stream, formats=COVER_FORMATS)
            image.load()
            stream.seek(0)
            digest = hashlib.sha256()
            size = 0
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
            if size != source.size or digest.hexdigest() != source.sha256:
                return None, "image_unavailable"
        image = image.convert("RGB")
        image.thumbnail((1920, 1920))
        for quality in (88, 80, 72, 64):
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=quality, optimize=True)
            body = output.getvalue()
            if len(body) <= max_bytes:
                return body, "image/jpeg"
    except Exception:
        return None, "reencode_failed"
    return None, "reencoded_over_2mb"


def _json(response: Any) -> dict:
    try:
        value = response.json()
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}


def _header(headers: dict, name: str) -> str:
    return next((str(value) for key, value in headers.items() if key.lower() == name.lower()), "")


def _range_offset(response: Any, size: int) -> int:
    value = _header(response.headers, "Range")
    if not value:
        return 0
    match = re.fullmatch(r"bytes=\d+-(\d+)", value.strip(), re.IGNORECASE)
    if not match:
        raise _error("invalid_request", "YouTube returned an invalid upload offset.")
    offset = int(match.group(1)) + 1
    if offset > size:
        raise _error("invalid_request", "YouTube returned an invalid upload offset.")
    return offset


def _read_exact(stream: Any, size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        block = stream.read(size - len(result))
        if not block:
            break
        result.extend(block)
    return bytes(result)


def _skip(stream: Any, size: int) -> None:
    remaining = size
    while remaining:
        block = stream.read(min(1024 * 1024, remaining))
        if not block:
            raise _error("invalid_request", "YouTube media ended before its declared size.")
        remaining -= len(block)


def _backoff(attempt: int, headers: dict | None = None) -> None:
    retry = _retry_after(headers or {})
    delay = retry if retry is not None else min(2 ** (attempt - 1) + random.uniform(0, 0.5), 30)
    time.sleep(max(0, delay))


def _retry_after(headers: dict) -> float | None:
    value = _header(headers, "Retry-After")
    if not value:
        return None
    try:
        seconds = float(value)
        return max(0, seconds) if seconds < float("inf") else None
    except ValueError:
        try:
            return max(0, datetime.strptime(value, "%a, %d %b %Y %H:%M:%S GMT")
                       .replace(tzinfo=timezone.utc).timestamp() - time.time())
        except ValueError:
            return None


def _error_reason(response: Any) -> str:
    error = _json(response).get("error") or {}
    if not isinstance(error, dict):
        return ""
    errors = error.get("errors") or []
    return str((errors[0].get("reason") if isinstance(errors, list) and errors and isinstance(errors[0], dict) else "")
               or error.get("status") or "")


def _timestamp(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _error(code: str, message: str, *, retry_after: float | None = None) -> Exception:
    from app.services.social.errors import SocialError

    return SocialError(code, message, provider="youtube", retry_after=retry_after)
