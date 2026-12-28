from __future__ import annotations

import hashlib
import secrets
import time
from typing import TYPE_CHECKING, Any, Callable

from .meta_common import (
    GRAPH_VERSION,
    credential_token,
    graph_url,
    meta_request,
    path_segment,
    safe_text,
    step_result,
    usage_headers,
)

if TYPE_CHECKING:
    from app.services.social.accounts import CredentialStore, SocialAccount
    from app.services.social.content_package import ContentPackage
    from app.services.social.ledger import LedgerEntry
    from app.services.social.media_delivery import MediaDelivery
    from .base import HttpClient, HttpResponse, StepResult


class FacebookReelsAdapter:
    provider = "facebook"
    required_scopes = ("pages_manage_posts", "pages_read_engagement", "pages_show_list")

    def __init__(
        self,
        http: HttpClient,
        credentials: CredentialStore,
        *,
        app_secret_ref: str,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.http = http
        self.credentials = credentials
        self.app_secret_ref = app_secret_ref
        self.now = now

    def _token(self, account: SocialAccount) -> str:
        token, payload, expiry = credential_token(
            self.credentials,
            account,
            provider=self.provider,
            now=self.now,
            allow_expired=True,
        )
        if expiry is None or expiry > self.now() + 60:
            return token

        user_token = payload.get("user_access_token")
        user_expiry = payload.get("user_token_expires_at")
        try:
            user_expired = user_expiry is not None and float(user_expiry) <= self.now()
        except (TypeError, ValueError):
            user_expired = True
        if not user_token or user_expired:
            from app.services.social.errors import SocialError

            raise SocialError("auth_expired", "Facebook Page access token has expired.", provider=self.provider)

        try:
            app = self.credentials.get(self.app_secret_ref)
            app_id = app.get("app_id") or app.get("client_id")
            if not app_id:
                raise ValueError
            exchanged = meta_request(
                self.http,
                self.credentials,
                account,
                self.app_secret_ref,
                "GET",
                graph_url("oauth/access_token"),
                provider=self.provider,
                now=self.now,
                token_override=user_token,
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": app_id,
                    "client_secret": app.get("app_secret") or app.get("client_secret"),
                },
            ).json()
            renewed_user_token = exchanged.get("access_token")
            if not renewed_user_token:
                raise ValueError
            page_response = meta_request(
                self.http,
                self.credentials,
                account,
                self.app_secret_ref,
                "GET",
                graph_url("me/accounts"),
                provider=self.provider,
                now=self.now,
                token_override=renewed_user_token,
                params={"fields": "id,access_token"},
            )
            pages = page_response.json().get("data", [])
            page = next((item for item in pages if str(item.get("id")) == str(account.remote_account_id)), None)
            if not page or not page.get("access_token"):
                raise ValueError
            renewed_expiry = (
                self.now() + float(exchanged["expires_in"])
                if exchanged.get("expires_in") is not None
                else None
            )
            refreshed = {
                **payload,
                "access_token": page["access_token"],
                "page_access_token": page["access_token"],
                "expires_at": page.get("expires_at"),
                "user_access_token": renewed_user_token,
                "user_token_expires_at": renewed_expiry,
            }
            self.credentials.replace(account.credential_ref, refreshed)
            return page["access_token"]
        except Exception as exc:
            from app.services.social.errors import SocialError

            if isinstance(exc, SocialError) and exc.retryable:
                raise  # Meta could not be asked, so this says nothing about the login.
            raise SocialError(
                "auth_expired",
                "Facebook access token could not be refreshed.",
                provider=self.provider,
            ) from None

    def _request(
        self,
        account: Any,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        url: str | None = None,
        timeout: float = 60.0,
        on_disconnect: str = "transient",
        authorization_scheme: str | None = None,
    ) -> HttpResponse:
        return meta_request(
            self.http,
            self.credentials,
            account,
            self.app_secret_ref,
            method,
            url or graph_url(path),
            provider=self.provider,
            now=self.now,
            params=params,
            json_body=json_body,
            data=data,
            headers=headers,
            timeout=timeout,
            on_disconnect=on_disconnect,
            token_override=self._token(account),
            authorization_scheme=authorization_scheme,
        )

    def start(
        self, entry: LedgerEntry, pkg: ContentPackage, account: SocialAccount, media: MediaDelivery,
        *, progress: Callable[[str], None] | None = None,
    ) -> StepResult:
        page_id = path_segment(account.remote_account_id)
        started = self._request(
            account,
            "POST",
            f"{page_id}/video_reels",
            json_body={"upload_phase": "start"},
            on_disconnect="outcome_unknown",
        ).json()
        video_id = started.get("video_id")
        if not video_id:
            from app.services.social.errors import SocialError

            raise SocialError("invalid_request", "Facebook did not return a video ID.", provider=self.provider)
        video_id = str(video_id)
        entry.remote_upload_id = video_id

        try:
            source = media.source(pkg.video.media_id)
            with source.open_stream() as stream:
                uploaded = self._request(
                    account,
                    "POST",
                    "",
                    url=f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{path_segment(video_id)}",
                    headers={
                        "Content-Type": "application/octet-stream",
                        "offset": "0",
                        "file_size": str(source.size),
                        # rupload rejects chunked bodies: send both lengths explicitly.
                        "Content-Length": str(source.size),
                        "X-Entity-Length": str(source.size),
                    },
                    data=stream,
                    timeout=900.0,
                    on_disconnect="transient",
                    authorization_scheme="OAuth",
                ).json()
                if uploaded.get("success") is False:
                    from app.services.social.errors import SocialError

                    raise SocialError(
                        "media_rejected",
                        safe_text(uploaded.get("message") or "Facebook rejected the video upload."),
                        provider=self.provider,
                    )
        except Exception as exc:
            if getattr(exc, "code", None):
                raise
            from app.services.social.errors import SocialError

            raise SocialError("transient", "Facebook video upload could not be completed.", provider=self.provider) from None

        if progress is not None:
            progress(video_id)  # the next request makes the Reel public
        self._finish(account, pkg, video_id)
        return step_result(state="publish_requested", remote_upload_id=video_id)

    def _finish(self, account: SocialAccount, pkg: ContentPackage, video_id: str) -> None:
        """Publish an uploaded Reel. One video id is published once, however often this is asked."""
        from app.services.social.errors import SocialError

        facebook = pkg.metadata.facebook
        try:
            finished = self._request(
                account,
                "POST",
                f"{path_segment(account.remote_account_id)}/video_reels",
                json_body={
                    "upload_phase": "finish",
                    "video_id": video_id,
                    "video_state": "PUBLISHED",
                    "description": facebook.get("description", ""),
                    "title": facebook.get("title", ""),
                },
                on_disconnect="outcome_unknown",
            ).json()
        except SocialError as exc:
            if exc.code not in {"transient", "rate_limited"}:
                raise
            # The Reel may be public in spite of this answer: go on by its id, never upload it again.
            raise SocialError("outcome_unknown", str(exc), provider=self.provider) from None
        if finished.get("success") is False:
            raise SocialError(
                "media_rejected",
                safe_text(finished.get("message") or "Facebook rejected the Reel publish request."),
                provider=self.provider,
            )

    def advance(self, entry: LedgerEntry, account: SocialAccount) -> StepResult:
        video_id = entry.remote_upload_id
        if not video_id:
            return step_result(state="needs_review")
        return self._reel_step(video_id, self._reel(account, video_id))

    def _reel(self, account: SocialAccount, video_id: str) -> dict[str, Any]:
        return self._request(
            account,
            "GET",
            path_segment(video_id),
            params={"fields": "status,permalink_url,published"},
        ).json()

    def _reel_step(self, video_id: str, data: dict[str, Any]) -> StepResult:
        status = data.get("status") or {}
        phases = [status.get(name) or {} for name in ("uploading_phase", "processing_phase", "publishing_phase")]
        for phase in phases:
            if str(phase.get("status", "")).lower() == "error" or phase.get("error") or phase.get("errors"):
                from app.services.social.errors import SocialError

                error = phase.get("error") or phase.get("errors") or "Facebook rejected the Reel."
                if isinstance(error, list):
                    error = error[0] if error else "Facebook rejected the Reel."
                if isinstance(error, dict):
                    error = error.get("message") or "Facebook rejected the Reel."
                raise SocialError("media_rejected", safe_text(error), provider=self.provider)
        video_status = str(status.get("video_status", "")).lower()
        if video_status in {"error", "upload_failed", "expired"}:
            from app.services.social.errors import SocialError

            raise SocialError("media_rejected", "Facebook Reel processing failed.", provider=self.provider)
        published = data.get("published") is True or str(
            (status.get("publishing_phase") or {}).get("publish_status", "")
        ).lower() == "published"
        if video_status == "ready" and published:
            return step_result(
                state="confirmed",
                remote_upload_id=str(video_id),
                remote_post_id=str(data.get("post_id") or video_id),
                verified=True,
                detail={"permalink": data.get("permalink_url")} if data.get("permalink_url") else {},
            )
        return step_result(state="processing", remote_upload_id=str(video_id))

    def set_thumbnail(
        self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage, media: MediaDelivery,
    ) -> dict[str, str]:
        """Upload the package cover as the Reel's preferred thumbnail, best-effort after confirmation."""
        from app.services.social.errors import SocialError

        thumbnail = getattr(pkg, "thumbnail", None)
        video_id = entry.remote_upload_id
        if thumbnail is None or not video_id:
            return {"state": "skipped", "code": "not_provided"}
        try:
            source = media.source(thumbnail.media_id)
            if (
                source.size != thumbnail.bytes or source.sha256 != thumbnail.sha256
                or source.mime not in _THUMBNAIL_TYPES or source.size > _THUMBNAIL_MAX_BYTES
            ):
                return {"state": "skipped", "code": "image_unavailable"}
            with source.open_stream() as stream:
                image = stream.read(source.size + 1)
            if len(image) != source.size or hashlib.sha256(image).hexdigest() != source.sha256:
                return {"state": "skipped", "code": "image_unavailable"}
            body, content_type = _multipart_image(image, source.mime)
            result = self._request(
                account,
                "POST",
                f"{path_segment(video_id)}/thumbnails",
                params={"is_preferred": "true"},
                headers={"Content-Type": content_type},
                data=body,
                timeout=90.0,
            ).json()
        except SocialError as exc:
            code = "thumbnail_forbidden" if exc.code == "permission_missing" else "thumbnail_failed"
            return {"state": "failed", "code": code}
        except Exception:
            return {"state": "failed", "code": "thumbnail_failed"}
        if result.get("success") is False:
            return {"state": "failed", "code": "thumbnail_failed"}
        return {"state": "set", "code": "custom_image"}

    def _finish_again(self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage) -> StepResult:
        """Look up by its id a Reel whose publish answer was lost, and publish that same id if it is not public."""
        from app.services.social.errors import SocialError

        video_id = str(entry.remote_upload_id)
        data = self._reel(account, video_id)
        status = data.get("status") or {}
        uploading, publishing = (
            str((status.get(name) or {}).get("status", "")).lower() for name in ("uploading_phase", "publishing_phase")
        )
        if data.get("published") is not True and publishing in {"", "not_started"}:
            if uploading in {"not_started", "in_progress", "error"} or str(
                status.get("video_status", "")
            ).lower() in {"upload_failed", "expired"}:
                # The upload itself never ended, so this id cannot become public any more.
                return step_result(state="needs_review", remote_upload_id="")
            step = self._reel_step(video_id, data)
            if step.state == "processing":
                try:
                    self._finish(account, pkg, video_id)
                except SocialError as exc:
                    # Refused because the first request did arrive; the status will tell.
                    if exc.code not in {"invalid_request", "media_rejected"}:
                        raise
            return step
        return self._reel_step(video_id, data)

    def reconcile(self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage,
                  taken: frozenset[str] = frozenset()) -> StepResult:
        if entry.remote_upload_id:
            if getattr(entry, "state", "") in {"uploading", "unknown", "needs_review"}:
                return self._finish_again(entry, account, pkg)
            return self.advance(entry, account)
        facebook = pkg.metadata.facebook
        data = self._request(
            account,
            "GET",
            f"{path_segment(account.remote_account_id)}/video_reels",
            params={
                "since": max(0, int(float(entry.created_at) - 3600)),
                "fields": "id,title,description,created_time",
            },
        ).json()
        for reel in data.get("data", []):
            title = facebook.get("title", "")
            description = facebook.get("description", "")
            if (not title and not description) or str(reel.get("id")) in taken:
                continue
            title_matches = not title or reel.get("title") == title
            description_matches = (
                not description or reel.get("description") == description
            )
            if title_matches and description_matches:
                video_id = reel.get("id")
                if video_id:
                    entry.remote_upload_id = str(video_id)
                    return self.advance(entry, account)
        return step_result(state="needs_review")

    def health(self, account: SocialAccount) -> dict[str, Any]:
        scopes = tuple(getattr(account, "scopes", ()) or ())
        try:
            _, _, expiry = credential_token(
                self.credentials,
                account,
                provider=self.provider,
                now=self.now,
                allow_expired=True,
            )
            me = self._request(account, "GET", "me", params={"fields": "id"}).json()
            page_id = path_segment(account.remote_account_id)
            page = self._request(account, "GET", page_id, params={"fields": "tasks"}).json()
            _, _, expiry = credential_token(
                self.credentials,
                account,
                provider=self.provider,
                now=self.now,
                allow_expired=True,
            )
            missing = sorted(set(self.required_scopes) - set(scopes))
            tasks = set(page.get("tasks") or ())
            if str(me.get("id")) != str(account.remote_account_id) or missing or "CREATE_CONTENT" not in tasks:
                return {
                    "state": "needs_reconnect",
                    "scopes": list(scopes),
                    "missing_scopes": missing,
                    "token_expiry": expiry,
                }
            return {"state": "ok", "scopes": list(scopes), "token_expiry": expiry}
        except Exception as exc:
            return {
                "state": "needs_reconnect",
                "scopes": list(scopes),
                "error": getattr(exc, "code", "invalid_request"),
                "token_expiry": getattr(account, "token_expiry", None),
            }

    def quotas(self, account: SocialAccount) -> dict[str, Any]:
        resp = self._request(account, "GET", "me", params={"fields": "id"})
        return {"usage": usage_headers(resp)}


# Graph video thumbnails: one image file, at most 10 MB.
_THUMBNAIL_MAX_BYTES = 10 * 1024 * 1024
_THUMBNAIL_TYPES = {"image/jpeg": "cover.jpg", "image/png": "cover.png"}


def _multipart_image(image: bytes, mime: str) -> tuple[bytes, str]:
    boundary = f"lw{secrets.token_hex(16)}"
    crlf = "\r\n"
    head = (
        f"--{boundary}{crlf}"
        f'Content-Disposition: form-data; name="source"; filename="{_THUMBNAIL_TYPES[mime]}"{crlf}'
        f"Content-Type: {mime}{crlf}{crlf}"
    ).encode("ascii")
    tail = f"{crlf}--{boundary}--{crlf}".encode("ascii")
    return head + image + tail, f"multipart/form-data; boundary={boundary}"
