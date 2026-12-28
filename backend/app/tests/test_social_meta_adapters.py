from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import sys
from io import BytesIO
from types import ModuleType, SimpleNamespace

import pytest

from app.services.social.adapters.facebook_reels import FacebookReelsAdapter
from app.services.social.adapters.instagram_reels import InstagramReelsAdapter
from app.services.social.adapters.meta_common import GRAPH_VERSION, map_meta_error


NOW = 1_800_000_000.0
TOKEN = "EAA12345678901234567890123456789"  # gitleaks:allow
SIGNED_URL = "https://media.example/signed.mp4?token=SIGNED-SECRET"


class LocalSocialError(Exception):
    def __init__(self, code, message, *, retryable=None, provider="", retry_after=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.provider = provider
        self.retry_after = retry_after


@dataclass
class LocalStepResult:
    state: str
    remote_upload_id: str | None = None
    remote_post_id: str | None = None
    verified: bool = False
    detail: dict = field(default_factory=dict)


@pytest.fixture(autouse=True)
def local_contract_types(monkeypatch):
    errors = ModuleType("app.services.social.errors")
    errors.SocialError = LocalSocialError
    base = ModuleType("app.services.social.adapters.base")
    base.StepResult = LocalStepResult
    monkeypatch.setitem(sys.modules, errors.__name__, errors)
    monkeypatch.setitem(sys.modules, base.__name__, base)


@dataclass
class Account:
    credential_ref: str = "account"
    remote_account_id: str = "page-1"
    scopes: tuple[str, ...] = (
        "pages_manage_posts",
        "pages_read_engagement",
        "pages_show_list",
    )
    token_expiry: float | None = None


@dataclass
class Entry:
    entry_id: str = "entry-1"
    remote_upload_id: str | None = None
    remote_post_id: str | None = None
    created_at: float = NOW
    updated_at: float = NOW
    attempts: int = 1
    state: str = "processing"


@dataclass
class Video:
    media_id: str = "media-1"
    bytes: int = 4


@dataclass
class Metadata:
    facebook: dict = field(default_factory=lambda: {"title": "Title", "description": "Description"})
    instagram: dict = field(default_factory=lambda: {"caption": "Caption"})


@dataclass
class Package:
    video: Video = field(default_factory=Video)
    metadata: Metadata = field(default_factory=Metadata)
    thumbnail_offset_ms: int = 3550


@dataclass
class Source:
    size: int = 4

    def open_stream(self):
        return BytesIO(b"video")


@dataclass
class Signed:
    link_id: str = "link-1"
    url: str = SIGNED_URL


class Media:
    def __init__(self):
        self.source_calls = []
        self.signed_url_calls = []

    def source(self, media_id):
        self.source_calls.append(media_id)
        return Source()

    def signed_url(self, media_id, *, purpose, ttl_seconds, run_id):
        self.signed_url_calls.append((media_id, purpose, ttl_seconds, run_id))
        return Signed()


class Response:
    def __init__(self, body=None, *, status=200, headers=None):
        self.body = body or {}
        self.status = status
        self.headers = headers or {}

    def json(self):
        return self.body


class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.observer = None

    def request(self, method, url, *, headers=None, params=None, json=None, data=None, timeout=60.0):
        call = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "params": dict(params or {}),
            "json": json,
            "data": data,
            "timeout": timeout,
        }
        self.calls.append(call)
        if self.observer:
            self.observer(call)
        if not self.responses:
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class Credentials:
    def __init__(self, payload=None, app=None):
        self.values = {
            "account": payload or {"access_token": TOKEN},
            "app": app or {"app_id": "app-id", "app_secret": "app-secret"},
        }
        self.replacements = []

    def get(self, credential_ref):
        return self.values[credential_ref]

    def replace(self, credential_ref, payload):
        self.values[credential_ref] = payload
        self.replacements.append((credential_ref, payload))


def graph_calls(http):
    return [call for call in http.calls if "graph." in call["url"]]


def assert_signed_calls(http, token=TOKEN):
    expected = hmac.new(b"app-secret", token.encode(), hashlib.sha256).hexdigest()
    for call in http.calls:
        assert call["params"].get("appsecret_proof") == expected


def test_facebook_start_persists_video_id_before_stream_upload_and_advance_confirms():
    http = FakeHttp(
        Response({"video_id": "video-1", "upload_url": "https://rupload.facebook.com/video-upload/video-1"}),
        Response({"success": True}),
        Response({"success": True}),
        Response(
            {
                "id": "video-1",
                "published": True,
                "permalink_url": "https://facebook.com/reel/1",
                "status": {
                    "video_status": "ready",
                    "publishing_phase": {"publish_status": "published"},
                },
            }
        ),
    )
    entry = Entry()
    upload_saw_id = []
    http.observer = lambda call: upload_saw_id.append(entry.remote_upload_id) if "rupload.facebook.com" in call["url"] else None
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    started = adapter.start(entry, Package(), Account(), Media())
    advanced = adapter.advance(entry, Account())

    assert started.state == "publish_requested"
    assert started.remote_upload_id == "video-1"
    assert entry.remote_upload_id == "video-1"
    assert upload_saw_id == ["video-1"]
    upload = next(call for call in http.calls if "rupload.facebook.com" in call["url"])
    assert upload["url"] == f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/video-1"
    assert upload["headers"]["Authorization"] == f"OAuth {TOKEN}"
    assert upload["headers"]["offset"] == "0"
    assert upload["headers"]["file_size"] == "4"
    assert upload["headers"]["Content-Length"] == "4" and upload["headers"]["X-Entity-Length"] == "4"
    assert hasattr(upload["data"], "read")
    assert advanced.state == "confirmed"
    assert advanced.verified is True
    assert advanced.remote_post_id == "video-1"
    assert_signed_calls(http)


def test_facebook_finish_disconnect_is_outcome_unknown_and_keeps_remote_id():
    http = FakeHttp(Response({"video_id": "video-2"}), Response({"success": True}), ConnectionError("lost"))
    entry = Entry()
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    with pytest.raises(LocalSocialError) as caught:
        adapter.start(entry, Package(), Account(), Media())

    assert caught.value.code == "outcome_unknown"
    assert entry.remote_upload_id == "video-2"


@pytest.mark.parametrize("answer", [
    Response({"error": {"code": 2, "message": "Service temporarily unavailable"}}, status=503),
    Response({"error": {"code": 1, "message": "An unknown error occurred"}}, status=400),
    Response({"error": {"code": 32, "message": "Page request limit reached"}}, status=400),
])
def test_facebook_finish_with_a_temporary_error_is_never_uploaded_again(answer):
    # The Reel may be public in spite of the error: it is asked for by its id, which is reported before finish.
    http = FakeHttp(Response({"video_id": "video-2"}), Response({"success": True}), answer)
    reported = []
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    with pytest.raises(LocalSocialError) as caught:
        adapter.start(Entry(), Package(), Account(), Media(),
                      progress=lambda video_id: reported.append((video_id, len(http.calls))))

    assert caught.value.code == "outcome_unknown"
    assert reported == [("video-2", 2)]


def _reel(*, uploading="complete", publishing="not_started", published=False, video_status="processing"):
    return Response({"published": published, "status": {
        "video_status": video_status, "uploading_phase": {"status": uploading},
        "publishing_phase": {"status": publishing},
    }})


@pytest.mark.parametrize("state", ["uploading", "unknown", "needs_review"])
@pytest.mark.parametrize("answer", [
    Response({"success": True}),
    Response({"error": {"code": 100, "message": "This video is already published"}}, status=400),
])
def test_facebook_reconcile_publishes_the_same_id_when_finish_never_arrived(state, answer):
    http = FakeHttp(_reel(), answer)
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    result = adapter.reconcile(Entry(remote_upload_id="video-2", state=state), Account(), Package())

    assert (result.state, result.remote_upload_id) == ("processing", "video-2")
    assert (http.calls[1]["json"]["upload_phase"], http.calls[1]["json"]["video_id"]) == ("finish", "video-2")


@pytest.mark.parametrize("reel,state,upload_id", [
    (_reel(uploading="in_progress"), "needs_review", ""),
    (_reel(video_status="expired"), "needs_review", ""),
    (_reel(publishing="in_progress"), "processing", "video-2"),
    (_reel(publishing="complete", published=True, video_status="ready"), "confirmed", "video-2"),
])
def test_facebook_reconcile_asks_by_id_and_finishes_only_what_waits_for_it(reel, state, upload_id):
    http = FakeHttp(reel)
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    result = adapter.reconcile(Entry(remote_upload_id="video-2", state="unknown"), Account(), Package())

    assert (result.state, result.remote_upload_id, len(http.calls)) == (state, upload_id, 1)


def test_facebook_reconcile_finds_existing_reel():
    http = FakeHttp(
        Response({"data": [{"id": "video-3", "title": "Title", "description": "Description"}]}),
        Response(
            {
                "published": True,
                "status": {"video_status": "ready", "publishing_phase": {"publish_status": "published"}},
            }
        ),
    )
    entry = Entry()
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    result = adapter.reconcile(entry, Account(), Package())

    assert result.state == "confirmed"
    assert entry.remote_upload_id == "video-3"
    assert http.calls[0]["params"]["since"] == int(NOW - 3600)
    # Graph refuses a request that names a field the video object does not have.
    assert http.calls[0]["params"]["fields"] == "id,title,description,created_time"


def test_facebook_reconcile_does_not_take_the_earlier_version_of_a_corrected_video():
    http = FakeHttp(Response({"data": [{"id": "video-old", "title": "Title", "description": "Description"}]}))
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    assert adapter.reconcile(Entry(), Account(), Package(), frozenset({"video-old"})).state == "needs_review"


def test_facebook_refreshes_expiring_page_token_using_supported_exchange():
    credentials = Credentials(
        {
            "access_token": "old-page-token",
            "page_access_token": "old-page-token",
            "expires_at": NOW + 30,
            "user_access_token": "valid-user-token",
            "user_token_expires_at": NOW + 5000,
        }
    )
    http = FakeHttp(
        Response({"access_token": "new-user-token", "expires_in": 3600}),
        Response({"data": [{"id": "page-1", "access_token": "new-page-token"}]}),
        Response({"id": "page-1"}),
        Response({"tasks": ["CREATE_CONTENT"]}),
    )
    adapter = FacebookReelsAdapter(http, credentials, app_secret_ref="app", now=lambda: NOW)

    result = adapter.health(Account())

    assert result["state"] == "ok"
    assert result["token_expiry"] is None
    assert credentials.values["account"]["page_access_token"] == "new-page-token"
    assert credentials.values["account"]["user_access_token"] == "new-user-token"
    assert http.calls[0]["params"]["grant_type"] == "fb_exchange_token"
    for call, token in zip(http.calls, ("valid-user-token", "new-user-token", "new-page-token", "new-page-token")):
        expected = hmac.new(b"app-secret", token.encode(), hashlib.sha256).hexdigest()
        assert call["params"]["appsecret_proof"] == expected
    assert http.calls[2]["params"]["access_token"] == "new-page-token"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (Response({"error": {"code": 190, "message": "bad token"}}, status=400), "auth_expired"),
        (
            Response(
                {"error": {"code": 100, "message": "invalid request"}},
                status=400,
                headers={"X-App-Usage": json.dumps({"call_count": 96})},
            ),
            "rate_limited",
        ),
        (Response({"error": {"code": 9007, "message": "limit reached"}}, status=400), "quota_exhausted"),
        (Response({"error": {"code": 1, "message": "An unknown error occurred"}}, status=400), "transient"),
        (Response({"error": {"code": 2, "message": "Service unavailable"}}, status=400), "transient"),
        (Response({"error": {"code": 341, "message": "Application limit"}}, status=400), "rate_limited"),
        (Response({"error": {"code": 100, "message": "Invalid parameter"}}, status=400), "invalid_request"),
        (
            Response({"error": {"code": 200, "error_subcode": 459, "message": "checkpoint"}}, status=400),
            "account_challenge",
        ),
    ],
)
def test_meta_error_mapping(response, expected):
    assert map_meta_error(response, provider="facebook").code == expected


def test_instagram_publishing_limit_stops_before_creating_a_container():
    http = FakeHttp(Response({"data": [{"quota_usage": 50, "config": {"quota_total": 50}}]}))
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    with pytest.raises(LocalSocialError) as caught:
        adapter.start(Entry(), Package(), Account(), Media())

    assert caught.value.code == "quota_exhausted"
    assert len(http.calls) == 1


def test_instagram_container_publish_and_verification():
    http = FakeHttp(
        Response({"data": [{"quota_usage": 2, "config": {"quota_total": 50, "quota_duration": 86400}}]}),
        Response({"id": "container-1"}),
        Response({"status_code": "IN_PROGRESS"}),
        Response({"status_code": "FINISHED"}),
        Response({"id": "media-1"}),
        Response({"id": "media-1", "permalink": "https://instagram.com/reel/1", "media_type": "VIDEO"}),
    )
    entry = Entry()
    media = Media()
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    started = adapter.start(entry, Package(), Account(), media)
    processing = adapter.advance(entry, Account())
    confirmed = adapter.advance(entry, Account())

    assert started.state == "processing"
    assert started.detail == {"link_id": "link-1"}
    assert SIGNED_URL not in repr(started)
    assert entry.remote_upload_id == "container-1"
    assert processing.state == "processing"
    assert confirmed.state == "confirmed"
    assert confirmed.remote_post_id == "media-1"
    assert confirmed.verified is True
    assert media.signed_url_calls == [("media-1", "social_publish:instagram", 7200, "entry-1")]
    create = next(call for call in http.calls if call["url"].endswith("/media"))
    assert create["params"]["video_url"] == SIGNED_URL
    assert create["params"]["media_type"] == "REELS"
    assert create["params"]["share_to_feed"] == "true"
    assert create["params"]["thumb_offset"] == "3550"
    assert_signed_calls(http)


@pytest.mark.parametrize("status_code", ["ERROR", "EXPIRED"])
def test_instagram_rejected_and_expired_containers(status_code):
    http = FakeHttp(Response({"status_code": status_code}))
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)
    entry = Entry(remote_upload_id="container-2")

    with pytest.raises(LocalSocialError) as caught:
        adapter.advance(entry, Account())

    assert caught.value.code == "media_rejected"


def test_instagram_reconcile_finds_media_after_publish_disconnect_without_republishing():
    timestamp = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    http = FakeHttp(
        Response({"status_code": "FINISHED"}),
        ConnectionError("lost after request"),
        Response({"status_code": "FINISHED"}),
        Response({"data": [{"id": "media-2", "caption": "Caption", "timestamp": timestamp}]}),
        Response({"id": "media-2", "permalink": "https://instagram.com/reel/2", "media_type": "VIDEO"}),
    )
    entry = Entry(remote_upload_id="container-2")
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    with pytest.raises(LocalSocialError) as caught:
        adapter.advance(entry, Account())
    assert caught.value.code == "outcome_unknown"

    result = adapter.reconcile(entry, Account(), Package())

    assert result.state == "confirmed"
    assert result.remote_post_id == "media-2"
    assert sum(call["url"].endswith("/media_publish") for call in http.calls) == 1
    assert_signed_calls(http)


def test_instagram_advance_confirms_a_container_that_is_already_published():
    # The reel is live but advance stopped at needs_review.
    timestamp = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    http = FakeHttp(
        Response({"status_code": "PUBLISHED"}),
        Response({"data": [{"id": "media-3", "caption": "Caption", "timestamp": timestamp}]}),
        Response({"id": "media-3", "permalink": "https://instagram.com/reel/3", "media_type": "VIDEO"}),
    )
    entry = Entry(remote_upload_id="container-3")
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    result = adapter.advance(entry, Account(), pkg=Package())

    assert result.state == "confirmed" and result.verified is True
    assert result.remote_post_id == "media-3"
    assert not any(call["url"].endswith("/media_publish") for call in http.calls)


@pytest.mark.parametrize("method", ["advance", "reconcile"])
@pytest.mark.parametrize("listed,found", [(["media-old"], None), (["media-new", "media-old"], "media-new")])
def test_instagram_does_not_take_the_earlier_version_of_a_corrected_video(method, listed, found):
    timestamp = datetime.fromtimestamp(NOW, timezone.utc).isoformat()
    http = FakeHttp(
        Response({"status_code": "PUBLISHED"}),
        Response({"data": [{"id": name, "caption": "Caption", "timestamp": timestamp} for name in listed]}),
        Response({"id": "media-new", "permalink": "https://instagram.com/reel/4", "media_type": "VIDEO"}),
    )
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    result = getattr(adapter, method)(
        Entry(remote_upload_id="container-5"), Account(), Package(), frozenset({"media-old"}))

    assert (result.state, result.remote_post_id) == ("confirmed" if found else "needs_review", found)


def test_instagram_published_container_without_a_matching_post_still_needs_review():
    http = FakeHttp(Response({"status_code": "PUBLISHED"}), Response({"data": []}))
    entry = Entry(remote_upload_id="container-4")
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    assert adapter.advance(entry, Account(), pkg=Package()).state == "needs_review"
    assert InstagramReelsAdapter(FakeHttp(Response({"status_code": "PUBLISHED"})), Credentials(),
                                 app_secret_ref="app", now=lambda: NOW).advance(entry, Account()).state == "needs_review"


def test_instagram_login_flow_uses_its_host_and_scope_names():
    credentials = Credentials({"access_token": "instagram-token", "login_flow": "instagram_login"})
    account = Account(
        remote_account_id="ig-1",
        scopes=("instagram_business_basic", "instagram_business_content_publish"),
    )
    http = FakeHttp(Response({"id": "ig-1", "account_type": "BUSINESS"}))
    adapter = InstagramReelsAdapter(http, credentials, app_secret_ref="app", now=lambda: NOW)

    result = adapter.health(account)

    assert result["state"] == "ok"
    assert http.calls[0]["url"] == f"https://graph.instagram.com/{GRAPH_VERSION}/ig-1"
    assert_signed_calls(http, "instagram-token")


def test_instagram_quota_usage_headers_are_exposed():
    headers = {"X-Business-Use-Case-Usage": json.dumps({"business-1": [{"type": "instagram", "call_count": 92}]})}
    http = FakeHttp(Response({"data": [{"quota_usage": 4, "config": {"quota_total": 50, "quota_duration": 86400}}]}, headers=headers))
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    result = adapter.quotas(Account())

    assert result["quota_usage"] == 4
    assert result["quota_total"] == 50
    assert result["usage"]["X-Business-Use-Case-Usage"]["business-1"][0]["call_count"] == 92


def test_instagram_signed_url_is_redacted_from_errors_and_logs(caplog):
    http = FakeHttp(
        Response({"data": [{"quota_usage": 1, "config": {"quota_total": 50}}]}),
        Response({"error": {"code": 100, "message": f"invalid video URL {SIGNED_URL}"}}, status=400),
    )
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    with pytest.raises(LocalSocialError) as caught:
        adapter.start(Entry(), Package(), Account(), Media())

    assert SIGNED_URL not in str(caught.value)
    assert "SIGNED-SECRET" not in caplog.text


@dataclass
class Thumb:
    media_id: str = "thumb-1"
    sha256: str = hashlib.sha256(b"PNGDATA").hexdigest()
    bytes: int = 7
    mime: str = "image/png"


@dataclass
class CoverPackage(Package):
    thumbnail: Thumb | None = field(default_factory=Thumb)


class CoverMedia(Media):
    def __init__(self, *, cover_error=None, issued=False):
        super().__init__()
        self.cover_error = cover_error
        self.issued = issued
        self.jpeg_calls = []

    def jpeg_cover(self, thumbnail):
        self.jpeg_calls.append(thumbnail.media_id)
        if self.cover_error:
            raise self.cover_error
        return "cover-jpeg-1"

    def signed_url(self, media_id, *, purpose, ttl_seconds, run_id):
        self.signed_url_calls.append((media_id, purpose, ttl_seconds, run_id))
        if purpose == "instagram_cover":
            return Signed(link_id="cover-link-1", url="https://media.example/cover.jpg?token=COVER-SECRET")
        return Signed()

    def cover_link_issued(self, run_id):
        return self.issued


def _quota_and_container():
    return (
        Response({"data": [{"quota_usage": 2, "config": {"quota_total": 50, "quota_duration": 86400}}]}),
        Response({"id": "container-1"}),
    )


def test_instagram_container_sends_the_chosen_cover_as_a_jpeg_link():
    http = FakeHttp(*_quota_and_container())
    media = CoverMedia()
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    started = adapter.start(Entry(), CoverPackage(), Account(), media)

    create = next(call for call in http.calls if call["url"].endswith("/media"))
    assert create["params"]["cover_url"] == "https://media.example/cover.jpg?token=COVER-SECRET"
    assert media.jpeg_calls == ["thumb-1"]
    assert ("cover-jpeg-1", "instagram_cover", 7200, "entry-1") in media.signed_url_calls
    assert started.detail == {"link_id": "link-1", "cover_link_id": "cover-link-1"}
    assert "COVER-SECRET" not in repr(started)


def test_instagram_cover_failure_keeps_the_frame_cover_and_still_publishes():
    http = FakeHttp(*_quota_and_container())
    media = CoverMedia(cover_error=ValueError("no pillow"))
    adapter = InstagramReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)

    started = adapter.start(Entry(), CoverPackage(), Account(), media)

    create = next(call for call in http.calls if call["url"].endswith("/media"))
    assert "cover_url" not in create["params"]
    assert create["params"]["thumb_offset"] == "3550"
    assert started.state == "processing"
    assert started.detail == {"link_id": "link-1"}


@pytest.mark.parametrize(
    ("package", "issued", "expected"),
    [
        (CoverPackage(), True, {"state": "set", "code": "cover_url_sent"}),
        (CoverPackage(), False, {"state": "skipped", "code": "cover_unavailable"}),
        (Package(), False, {"state": "set", "code": "frame_offset"}),
    ],
)
def test_instagram_cover_state_reports_whether_a_cover_link_was_sent(package, issued, expected):
    adapter = InstagramReelsAdapter(FakeHttp(), Credentials(), app_secret_ref="app", now=lambda: NOW)
    assert adapter.set_thumbnail(Entry(), Account(), package, CoverMedia(issued=issued)) == expected


class ImageSource:
    size = 7
    sha256 = hashlib.sha256(b"PNGDATA").hexdigest()
    mime = "image/png"

    def open_stream(self):
        return BytesIO(b"PNGDATA")


class ImageMedia(Media):
    def source(self, media_id):
        self.source_calls.append(media_id)
        return ImageSource()


def test_facebook_cover_is_uploaded_as_the_preferred_reel_thumbnail():
    http = FakeHttp(Response({"success": True}))
    adapter = FacebookReelsAdapter(http, Credentials({"access_token": TOKEN, "token_kind": "page"}), app_secret_ref="app", now=lambda: NOW)
    adapter._token = lambda account: TOKEN

    outcome = adapter.set_thumbnail(Entry(remote_upload_id="video-9"), Account(), CoverPackage(), ImageMedia())

    assert outcome == {"state": "set", "code": "custom_image"}
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/video-9/thumbnails")
    assert call["params"]["is_preferred"] == "true"
    assert call["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="source"; filename="cover.png"' in call["data"]
    assert b"\r\n\r\nPNGDATA\r\n--" in call["data"]


def test_facebook_cover_permission_error_is_not_fatal():
    http = FakeHttp(Response({"error": {"code": 200, "message": "Permissions error"}}, status=403))
    adapter = FacebookReelsAdapter(http, Credentials(), app_secret_ref="app", now=lambda: NOW)
    adapter._token = lambda account: TOKEN

    outcome = adapter.set_thumbnail(Entry(remote_upload_id="video-9"), Account(), CoverPackage(), ImageMedia())

    assert outcome["state"] == "failed"
    assert outcome["code"] in {"thumbnail_forbidden", "thumbnail_failed"}


def test_facebook_cover_skips_an_image_that_does_not_match_the_package():
    adapter = FacebookReelsAdapter(FakeHttp(), Credentials(), app_secret_ref="app", now=lambda: NOW)
    package = CoverPackage(thumbnail=Thumb(sha256="0" * 64))
    assert adapter.set_thumbnail(Entry(remote_upload_id="video-9"), Account(), package, ImageMedia()) == {
        "state": "skipped", "code": "image_unavailable",
    }
