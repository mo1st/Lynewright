from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import TYPE_CHECKING, Any, Callable

from .meta_common import (
    GRAPH_HOST,
    INSTAGRAM_GRAPH_HOST,
    credential_payload,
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


class InstagramReelsAdapter:
    provider = "instagram"

    def __init__(
        self,
        http: HttpClient,
        credentials: CredentialStore,
        *,
        app_secret_ref: str,
        media_url_ttl: int = 7200,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.http = http
        self.credentials = credentials
        self.app_secret_ref = app_secret_ref
        self.media_url_ttl = media_url_ttl
        self.now = now
        # shortcut: retry markers are process-local, replace with a ledger bit before adapters run across restarts.
        self._publish_unknown: set[str] = set()
        self._reconcile_retried: set[str] = set()

    def _login_flow(self, account: SocialAccount) -> str:
        return str(credential_payload(self.credentials, account, provider=self.provider).get("login_flow", "facebook_login")).lower()

    def _host(self, account: SocialAccount) -> str:
        return INSTAGRAM_GRAPH_HOST if self._login_flow(account) in {"instagram", "instagram_login"} else GRAPH_HOST

    def _request(
        self,
        account: SocialAccount,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        on_disconnect: str = "transient",
    ) -> HttpResponse:
        return meta_request(
            self.http,
            self.credentials,
            account,
            self.app_secret_ref,
            method,
            graph_url(path, host=self._host(account)),
            provider=self.provider,
            now=self.now,
            params=params,
            json_body=json_body,
            on_disconnect=on_disconnect,
        )

    def _content_limit(self, account: SocialAccount) -> tuple[dict[str, Any], HttpResponse]:
        resp = self._request(
            account,
            "GET",
            f"{path_segment(account.remote_account_id)}/content_publishing_limit",
            params={"fields": "quota_usage,config"},
        )
        body = resp.json()
        data = body.get("data", [])
        if not data or not isinstance(data[0], dict):
            from app.services.social.errors import SocialError

            raise SocialError("invalid_request", "Instagram publishing quota was unavailable.", provider=self.provider)
        return data[0], resp

    def quotas(self, account: SocialAccount) -> dict[str, Any]:
        item, resp = self._content_limit(account)
        config = item.get("config") or {}
        return {
            "quota_usage": item.get("quota_usage"),
            "quota_total": config.get("quota_total"),
            "quota_duration": config.get("quota_duration"),
            "usage": usage_headers(resp),
        }

    def start(
        self, entry: LedgerEntry, pkg: ContentPackage, account: SocialAccount, media: MediaDelivery
    ) -> StepResult:
        quota, _ = self._content_limit(account)
        config = quota.get("config") or {}
        try:
            if int(quota.get("quota_usage", 0)) >= int(config["quota_total"]):
                from app.services.social.errors import SocialError

                raise SocialError("quota_exhausted", "Instagram publishing limit reached.", provider=self.provider)
        except (TypeError, ValueError, KeyError):
            from app.services.social.errors import SocialError

            raise SocialError("invalid_request", "Instagram publishing quota was unavailable.", provider=self.provider) from None

        try:
            signed = media.signed_url(
                pkg.video.media_id,
                purpose="social_publish:instagram",
                ttl_seconds=self.media_url_ttl,
                run_id=entry.entry_id,
            )
        except Exception:
            from app.services.social.errors import SocialError

            raise SocialError("transient", "Instagram media link could not be created.", provider=self.provider) from None
        params = {
            "media_type": "REELS",
            "video_url": signed.url,
            "caption": pkg.metadata.instagram.get("caption", ""),
            "share_to_feed": "true",
            "thumb_offset": str(int(getattr(pkg, "thumbnail_offset_ms", 2000))),
        }
        cover = self._cover_link(entry, pkg, media)
        if cover is not None:
            # Instagram uses cover_url and ignores thumb_offset when both are sent.
            params["cover_url"] = cover.url
        try:
            created = self._request(
                account,
                "POST",
                f"{path_segment(account.remote_account_id)}/media",
                params=params,
                on_disconnect="outcome_unknown",
            ).json()
        except Exception as exc:
            from app.services.social.errors import SocialError

            if getattr(exc, "code", None):
                raise
            raise SocialError(
                "outcome_unknown",
                "Instagram container request ended without a response.",
                provider=self.provider,
            ) from None
        creation_id = created.get("id")
        if not creation_id:
            from app.services.social.errors import SocialError

            raise SocialError("outcome_unknown", "Instagram container response did not include an ID.", provider=self.provider)
        entry.remote_upload_id = str(creation_id)
        detail = {"link_id": signed.link_id}
        if cover is not None:
            detail["cover_link_id"] = cover.link_id
        return step_result(
            state="processing",
            remote_upload_id=str(creation_id),
            detail=detail,
        )

    def _cover_link(self, entry: LedgerEntry, pkg: ContentPackage, media: MediaDelivery) -> Any:
        """Best-effort public JPEG link for the package cover; None keeps the frame cover."""
        thumbnail = getattr(pkg, "thumbnail", None)
        if thumbnail is None or not hasattr(media, "jpeg_cover"):
            return None
        try:
            cover_id = media.jpeg_cover(thumbnail)
            return media.signed_url(
                cover_id,
                purpose="instagram_cover",
                ttl_seconds=self.media_url_ttl,
                run_id=entry.entry_id,
            )
        except Exception:
            return None

    def set_thumbnail(
        self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage, media: MediaDelivery,
    ) -> dict[str, str]:
        """Report the cover after confirmation; Instagram takes it only at container creation."""
        if getattr(pkg, "thumbnail", None) is None:
            return {"state": "set", "code": "frame_offset"}
        try:
            sent = bool(media.cover_link_issued(entry.entry_id))
        except Exception:
            return {"state": "failed", "code": "thumbnail_result_unknown"}
        if sent:
            return {"state": "set", "code": "cover_url_sent"}
        return {"state": "skipped", "code": "cover_unavailable"}

    def _status(self, creation_id: str, account: SocialAccount) -> dict[str, Any]:
        return self._request(
            account,
            "GET",
            path_segment(creation_id),
            params={"fields": "status_code,status"},
        ).json()

    def _verify(
        self, media_id: str, entry: LedgerEntry, account: SocialAccount, creation_id: str | None = None
    ) -> StepResult:
        data = self._request(
            account,
            "GET",
            path_segment(media_id),
            params={"fields": "id,permalink,media_type"},
        ).json()
        confirmed_id = data.get("id")
        if str(confirmed_id or "") != str(media_id):
            from app.services.social.errors import SocialError

            raise SocialError("transient", "Instagram published media could not be verified.", provider=self.provider)
        entry.remote_post_id = str(confirmed_id)
        detail = {"permalink": data["permalink"]} if data.get("permalink") else {}
        return step_result(
            state="confirmed",
            remote_upload_id=creation_id or entry.remote_upload_id,
            remote_post_id=str(confirmed_id),
            verified=True,
            detail=detail,
        )

    def permalink_for(self, entry: LedgerEntry, account: SocialAccount) -> str:
        """Read a confirmed media item's public permalink for line output."""
        if not entry.remote_post_id:
            return ""
        try:
            data = self._request(
                account, "GET", path_segment(entry.remote_post_id),
                params={"fields": "id,permalink"},
            ).json()
        except Exception:
            return ""
        if str(data.get("id") or "") != str(entry.remote_post_id):
            return ""
        return str(data.get("permalink") or "")

    def _publish(
        self, entry: LedgerEntry, account: SocialAccount, *, reconcile_retry: bool = False
    ) -> StepResult:
        creation_id = str(entry.remote_upload_id)
        try:
            response = self._request(
                account,
                "POST",
                f"{path_segment(account.remote_account_id)}/media_publish",
                json_body={"creation_id": creation_id},
                on_disconnect="outcome_unknown",
            )
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code == "outcome_unknown" or code is None:
                self._publish_unknown.add(entry.entry_id)
                if reconcile_retry:
                    self._reconcile_retried.add(entry.entry_id)
            if code is None:
                from app.services.social.errors import SocialError

                raise SocialError(
                    "outcome_unknown",
                    "Instagram publish response could not be read.",
                    provider=self.provider,
                ) from None
            raise
        try:
            published = response.json()
        except Exception:
            self._publish_unknown.add(entry.entry_id)
            if reconcile_retry:
                self._reconcile_retried.add(entry.entry_id)
            from app.services.social.errors import SocialError

            raise SocialError("outcome_unknown", "Instagram publish response could not be read.", provider=self.provider) from None
        if not isinstance(published, dict):
            self._publish_unknown.add(entry.entry_id)
            if reconcile_retry:
                self._reconcile_retried.add(entry.entry_id)
            from app.services.social.errors import SocialError

            raise SocialError("outcome_unknown", "Instagram publish response could not be read.", provider=self.provider)
        if published.get("success") is False:
            from app.services.social.errors import SocialError

            raise SocialError(
                "media_rejected",
                safe_text(published.get("message") or "Instagram rejected the publish request."),
                provider=self.provider,
            )
        media_id = published.get("id")
        if not media_id:
            self._publish_unknown.add(entry.entry_id)
            from app.services.social.errors import SocialError

            raise SocialError("outcome_unknown", "Instagram publish response did not include a media ID.", provider=self.provider)
        entry.remote_post_id = str(media_id)
        return self._verify(str(media_id), entry, account, creation_id)

    def advance(
        self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage | None = None,
        taken: frozenset[str] = frozenset(),
    ) -> StepResult:
        if entry.remote_post_id:
            return self._verify(str(entry.remote_post_id), entry, account)
        if not entry.remote_upload_id:
            return step_result(state="needs_review")
        status = self._status(str(entry.remote_upload_id), account)
        status_code = str(status.get("status_code") or status.get("status") or "").upper()
        if status_code == "PUBLISHED":
            # The container was published (a publish reply was lost or late) but
            # its media id was never recorded. Find the post by caption and time, and confirm
            # it only through _verify; otherwise leave it for an operator to review.
            recent_id = self._find_recent_media(entry, pkg, account, taken) if pkg is not None else None
            if recent_id:
                self._publish_unknown.discard(entry.entry_id)
                entry.remote_post_id = recent_id
                return self._verify(recent_id, entry, account)
            return step_result(state="needs_review", remote_upload_id=str(entry.remote_upload_id))
        if entry.entry_id in self._publish_unknown:
            return step_result(state="needs_review", remote_upload_id=entry.remote_upload_id)
        if status_code == "IN_PROGRESS":
            return step_result(state="processing", remote_upload_id=str(entry.remote_upload_id))
        if status_code in {"ERROR", "EXPIRED"}:
            from app.services.social.errors import SocialError

            message = "Instagram Reel container expired before publishing." if status_code == "EXPIRED" else "Instagram rejected the Reel container."
            raise SocialError("media_rejected", message, provider=self.provider)
        if status_code == "FINISHED":
            return self._publish(entry, account)
        return step_result(state="processing", remote_upload_id=str(entry.remote_upload_id))

    @staticmethod
    def _timestamp(value: Any) -> float | None:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError):
            return None

    def _find_recent_media(self, entry: LedgerEntry, pkg: ContentPackage, account: SocialAccount,
                           taken: frozenset[str]) -> str | None:
        body = self._request(
            account,
            "GET",
            f"{path_segment(account.remote_account_id)}/media",
            params={"fields": "id,caption,timestamp", "limit": 10},
        ).json()
        caption = pkg.metadata.instagram.get("caption", "")
        publish_time = float(getattr(entry, "updated_at", 0) or entry.created_at)
        for item in body.get("data", []):
            timestamp = self._timestamp(item.get("timestamp"))
            if str(item.get("id")) in taken:
                continue
            if item.get("caption") == caption and timestamp is not None and abs(timestamp - publish_time) <= 3600:
                return str(item.get("id")) if item.get("id") else None
        return None

    def reconcile(self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage,
                  taken: frozenset[str] = frozenset()) -> StepResult:
        if entry.remote_post_id:
            return self._verify(str(entry.remote_post_id), entry, account)
        if not entry.remote_upload_id:
            recent_id = self._find_recent_media(entry, pkg, account, taken)
            if recent_id:
                entry.remote_post_id = recent_id
                return self._verify(recent_id, entry, account)
            return step_result(state="needs_review")

        status = self._status(str(entry.remote_upload_id), account)
        status_code = str(status.get("status_code") or status.get("status") or "").upper()
        if status_code == "IN_PROGRESS":
            return step_result(state="processing", remote_upload_id=str(entry.remote_upload_id))
        if status_code in {"ERROR", "EXPIRED"}:
            from app.services.social.errors import SocialError

            message = "Instagram Reel container expired before publishing." if status_code == "EXPIRED" else "Instagram rejected the Reel container."
            raise SocialError("media_rejected", message, provider=self.provider)
        if status_code in {"FINISHED", "PUBLISHED"}:
            recent_id = self._find_recent_media(entry, pkg, account, taken)
            if recent_id:
                entry.remote_post_id = recent_id
                return self._verify(recent_id, entry, account)
        if status_code == "PUBLISHED":
            return step_result(state="needs_review", remote_upload_id=str(entry.remote_upload_id))
        if status_code != "FINISHED" or self.now() - float(entry.created_at) >= 86400:
            return step_result(state="needs_review", remote_upload_id=str(entry.remote_upload_id))
        if entry.entry_id in self._reconcile_retried:
            return step_result(state="needs_review", remote_upload_id=str(entry.remote_upload_id))
        self._reconcile_retried.add(entry.entry_id)
        return self._publish(entry, account, reconcile_retry=True)

    def health(self, account: SocialAccount) -> dict[str, Any]:
        scopes = tuple(getattr(account, "scopes", ()) or ())
        try:
            payload = credential_payload(self.credentials, account, provider=self.provider)
            flow = str(payload.get("login_flow", "facebook_login")).lower()
            _, _, expiry = credential_token(
                self.credentials,
                account,
                provider=self.provider,
                now=self.now,
                allow_expired=True,
            )
            data = self._request(
                account,
                "GET",
                path_segment(account.remote_account_id),
                params={"fields": "id,account_type"},
            ).json()
            required = (
                ("instagram_business_basic", "instagram_business_content_publish")
                if flow in {"instagram", "instagram_login"}
                else ("instagram_basic", "instagram_content_publish", "pages_read_engagement")
            )
            missing = sorted(set(required) - set(scopes))
            account_type = str(data.get("account_type", "")).lower()
            professional = account_type in {"business", "media_creator", "creator"}
            if str(data.get("id")) != str(account.remote_account_id) or not professional or missing:
                return {
                    "state": "needs_reconnect",
                    "scopes": list(scopes),
                    "missing_scopes": missing,
                    "account_type": data.get("account_type"),
                    "login_flow": flow,
                    "token_expiry": expiry,
                }
            return {
                "state": "ok",
                "scopes": list(scopes),
                "account_type": data.get("account_type"),
                "login_flow": flow,
                "token_expiry": expiry,
            }
        except Exception as exc:
            return {
                "state": "needs_reconnect",
                "scopes": list(scopes),
                "error": getattr(exc, "code", "invalid_request"),
                "token_expiry": getattr(account, "token_expiry", None),
            }
