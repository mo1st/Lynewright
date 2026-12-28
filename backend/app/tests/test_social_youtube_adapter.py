from __future__ import annotations

import io
import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services.social.errors import SocialError
from app.services.social.adapters import youtube
from app.services.social.adapters.youtube import YouTubeAdapter


SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=private-session-key"
CHANNEL = "UC123"
VIDEO = "video123"
TITLE = "A short lesson"
NOW = 1_700_000_000.0


class Response:
    def __init__(self, status, payload=None, headers=None):
        self.status = status
        self.headers = headers or {}
        self.body = b""
        self.payload = payload or {}

    def json(self):
        return self.payload


class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, *, headers=None, params=None, json=None, data=None, timeout=60.0):
        self.requests.append({"method": method, "url": url, "headers": headers or {},
                              "params": params, "json": json, "data": data, "timeout": timeout})
        if not self.responses:
            raise AssertionError(f"unexpected request {method} {url}")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class Credentials:
    def __init__(self, *, expiry=NOW + 3600):
        self.values = {
            "account-cred": {"access_token": "old-access-secret", "refresh_token": "refresh-secret", "expires_at": expiry},
            "oauth-client": {"client_id": "client-id", "client_secret": "client-secret"},
        }
        self.replaced = []

    def get(self, ref):
        return self.values[ref]

    def replace(self, ref, payload):
        self.values[ref] = payload
        self.replaced.append((ref, payload))


class TrackingStream(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class Source:
    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.sha256 = "a" * 64
        self.mime = "video/mp4"
        self.streams = []

    def open_stream(self):
        stream = TrackingStream(self.data)
        self.streams.append(stream)
        return stream


class Media:
    def __init__(self, source):
        self.value = source

    def source(self, media_id):
        assert media_id == "media-1"
        return self.value


def package(size=5, *, privacy="public"):
    return SimpleNamespace(
        video=SimpleNamespace(media_id="media-1", bytes=size, sha256="a" * 64),
        metadata=SimpleNamespace(youtube={"title": TITLE, "description": "Summary", "tags": ["short"],
                                         "privacy_status": privacy, "default_language": "en"}),
    )


def entry(*, upload_id=None, post_id=None, created_at=NOW):
    return SimpleNamespace(remote_upload_id=upload_id, remote_post_id=post_id, created_at=created_at)


def adapter(http, credentials=None, *, chunk_size=8 * 1024 * 1024):
    return YouTubeAdapter(http, credentials or Credentials(), client_id_ref="oauth-client",
                          now=lambda: NOW, chunk_size=chunk_size)


def response(status, payload=None, headers=None):
    return Response(status, payload, headers)


def video_status(upload_status="processed", privacy="public", processing="succeeded"):
    return response(200, {"items": [{"id": VIDEO, "status": {"uploadStatus": upload_status,
                                                                     "privacyStatus": privacy},
                                      "processingDetails": {"processingStatus": processing}}]})


def test_start_streams_chunks_then_advance_confirms_processed_video():
    data = b"x" * (256 * 1024 + 5)
    source = Source(data)
    http = FakeHttp(
        response(200, headers={"Location": SESSION}),
        response(308, headers={"Range": f"bytes=0-{256 * 1024 - 1}"}),
        response(201, {"id": VIDEO}),
        video_status(upload_status="uploaded", processing="processing"),
        video_status(),
    )
    publisher = adapter(http, chunk_size=256 * 1024)
    started = publisher.start(entry(), package(len(data)), SimpleNamespace(credential_ref="account-cred"), Media(source))
    assert (started.state, started.remote_upload_id, started.remote_post_id) == ("processing", SESSION, VIDEO)
    assert started.detail == {}
    first, second = http.requests[1:3]
    assert first["headers"]["Content-Range"] == f"bytes 0-{256 * 1024 - 1}/{len(data)}"
    assert len(first["data"]) == 256 * 1024
    assert second["headers"]["Content-Range"] == f"bytes {256 * 1024}-{len(data) - 1}/{len(data)}"
    assert max(size for stream in source.streams for size in stream.read_sizes) <= 256 * 1024
    assert publisher.advance(entry(upload_id=SESSION, post_id=VIDEO), SimpleNamespace(credential_ref="account-cred")).state == "processing"
    confirmed = publisher.advance(entry(upload_id=SESSION, post_id=VIDEO), SimpleNamespace(credential_ref="account-cred"))
    assert (confirmed.state, confirmed.verified) == ("confirmed", True)
    assert not http.responses


def test_resumes_from_server_offset_after_503(monkeypatch):
    monkeypatch.setattr(youtube.time, "sleep", lambda _: None)
    size = 256 * 1024 + 5
    source = Source(b"x" * size)
    http = FakeHttp(
        response(200, headers={"Location": SESSION}),
        response(308, headers={"Range": f"bytes=0-{256 * 1024 - 1}"}),
        response(503),
        response(308, headers={"Range": f"bytes=0-{256 * 1024 - 1}"}),
        response(201, {"id": VIDEO}),
    )
    result = adapter(http, chunk_size=256 * 1024).start(
        entry(), package(size), SimpleNamespace(credential_ref="account-cred"), Media(source))
    assert result.remote_post_id == VIDEO
    assert http.requests[3]["headers"]["Content-Range"] == f"bytes */{size}"
    assert http.requests[4]["headers"]["Content-Range"] == f"bytes {256 * 1024}-{size - 1}/{size}"


def test_expired_token_refreshes_and_replaces_credentials():
    credentials = Credentials(expiry=NOW + 10)
    http = FakeHttp(response(200, {"access_token": "new-access", "expires_in": 3600}),
                    response(200, headers={"Location": SESSION}), response(201, {"id": VIDEO}))
    result = adapter(http, credentials).start(entry(), package(), SimpleNamespace(credential_ref="account-cred"),
                                               Media(Source(b"video")))
    assert result.remote_post_id == VIDEO
    assert len(credentials.replaced) == 1
    assert credentials.values["account-cred"]["access_token"] == "new-access"
    assert "refresh_token=refresh-secret" in http.requests[0]["data"].decode()
    assert all(request["headers"].get("Authorization") == "Bearer new-access" for request in http.requests[1:])


def test_invalid_grant_maps_to_auth_expired():
    credentials = Credentials(expiry=0)
    http = FakeHttp(response(400, {"error": "invalid_grant"}))
    with pytest.raises(SocialError) as raised:
        adapter(http, credentials).health(SimpleNamespace(credential_ref="account-cred", scopes=()))
    assert raised.value.code == "auth_expired"
    assert raised.value.retryable is False


def test_401_refreshes_once_then_returns_auth_expired():
    http = FakeHttp(response(401), response(200, {"access_token": "new-access", "expires_in": 3600}),
                    response(401))
    with pytest.raises(SocialError) as raised:
        adapter(http).health(SimpleNamespace(credential_ref="account-cred", scopes=(youtube._UPLOAD_SCOPE, youtube._READ_SCOPE)))
    assert raised.value.code == "auth_expired"
    assert sum(request["url"] == youtube._TOKEN for request in http.requests) == 1


def test_quota_exhaustion_is_classified():
    http = FakeHttp(response(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}))
    with pytest.raises(SocialError) as raised:
        adapter(http).start(entry(), package(), SimpleNamespace(credential_ref="account-cred"), Media(Source(b"video")))
    assert raised.value.code == "quota_exhausted"


def test_rate_limit_preserves_retry_after():
    http = FakeHttp(response(429, headers={"Retry-After": "7"}))
    with pytest.raises(SocialError) as raised:
        adapter(http).start(entry(), package(), SimpleNamespace(credential_ref="account-cred"), Media(Source(b"video")))
    assert (raised.value.code, raised.value.retry_after) == ("rate_limited", 7.0)
    assert raised.value.retryable is True


def test_rejected_video_reports_provider_reason():
    http = FakeHttp(response(200, {"items": [{"status": {"uploadStatus": "rejected", "rejectionReason": "copyright"}}]}))
    with pytest.raises(SocialError) as raised:
        adapter(http).advance(entry(post_id=VIDEO), SimpleNamespace(credential_ref="account-cred"))
    assert raised.value.code == "media_rejected"
    assert "copyright" in str(raised.value)


def test_disconnect_after_final_chunk_is_unknown_and_does_not_leak_secrets():
    http = FakeHttp(response(200, headers={"Location": SESSION}), ConnectionError(f"lost {SESSION} old-access-secret"))
    with pytest.raises(SocialError) as raised:
        adapter(http).start(entry(), package(), SimpleNamespace(credential_ref="account-cred"), Media(Source(b"video")))
    assert raised.value.code == "outcome_unknown"
    assert SESSION not in str(raised.value) and "old-access-secret" not in str(raised.value)


def test_the_session_is_reported_before_every_chunk():
    seen = []
    http = FakeHttp(
        response(200, headers={"Location": SESSION}),
        response(308, headers={"Range": f"bytes=0-{256 * 1024 - 1}"}),
        response(201, {"id": VIDEO}),
    )
    data = b"x" * (256 * 1024 + 5)
    adapter(http, chunk_size=256 * 1024).start(
        entry(), package(len(data)), SimpleNamespace(credential_ref="account-cred"), Media(Source(data)),
        progress=lambda upload_id: seen.append((upload_id, len(http.requests))),
    )
    assert seen == [(SESSION, 1), (SESSION, 2)]


@pytest.mark.parametrize("size,code", [(5, "outcome_unknown"), (256 * 1024 + 5, "transient")])
def test_server_errors_are_final_only_for_the_last_chunk(monkeypatch, size, code):
    # After the last chunk the video may be public in spite of the error: never a second upload.
    monkeypatch.setattr(youtube.time, "sleep", lambda _seconds: None)
    http = FakeHttp(response(200, headers={"Location": SESSION}),
                    *[response(status) for _ in range(5) for status in (503, 308)], response(503))
    with pytest.raises(SocialError) as raised:
        adapter(http, chunk_size=256 * 1024).start(
            entry(), package(size), SimpleNamespace(credential_ref="account-cred"), Media(Source(b"x" * size)))
    assert raised.value.code == code


def test_reconcile_finds_completed_upload_by_session_status():
    http = FakeHttp(response(201, {"id": VIDEO}), video_status(privacy="unlisted"))
    result = adapter(http).reconcile(entry(upload_id=SESSION), SimpleNamespace(credential_ref="account-cred"),
                                     package(privacy="unlisted"))
    assert (result.state, result.remote_post_id, result.verified) == ("confirmed", VIDEO, True)
    assert http.requests[0]["headers"]["Content-Range"] == "bytes */5"
    assert SESSION not in str(result.detail)


def _recent_uploads(*seconds_after: float, title: str = TITLE) -> FakeHttp:
    def item(seconds: float, number: int) -> dict:
        published = datetime.fromtimestamp(NOW + seconds, timezone.utc).isoformat().replace("+00:00", "Z")
        return {"snippet": {"title": title, "publishedAt": published,
                            "resourceId": {"videoId": VIDEO if not number else f"{VIDEO}{number}"}}}
    return FakeHttp(
        response(200, {"items": [{"id": CHANNEL, "contentDetails": {"relatedPlaylists": {"uploads": "uploads-1"}}}]}),
        response(200, {"items": [item(seconds, number) for number, seconds in enumerate(seconds_after)]}),
    )


@pytest.mark.parametrize("seconds_after", [300, 9 * 3600])
def test_reconcile_finds_recent_exact_title_in_uploads_playlist(seconds_after):
    http = _recent_uploads(seconds_after)
    result = adapter(http).reconcile(entry(), SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL), package())
    assert (result.state, result.remote_post_id) == ("processing", VIDEO)
    assert http.requests[1]["params"]["maxResults"] == 50


def test_reconcile_does_not_take_an_older_video_with_the_same_title():
    result = adapter(_recent_uploads(-2 * 3600)).reconcile(
        entry(), SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL), package())
    assert result.state == "needs_review"


def test_two_recent_videos_with_the_same_title_never_count_as_missing():
    with pytest.raises(SocialError) as raised:
        adapter(_recent_uploads(60, 600)).reconcile(
            entry(), SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL), package())
    assert raised.value.code == "outcome_unknown"


@pytest.mark.parametrize("uploads,known,found", [((-600,), VIDEO, None), ((60, -600), f"{VIDEO}1", VIDEO)])
def test_the_earlier_version_of_a_corrected_video_is_not_taken_for_the_new_one(uploads, known, found):
    result = adapter(_recent_uploads(*uploads)).reconcile(
        entry(), SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL), package(), frozenset({known}))
    assert (result.state, result.remote_post_id) == ("processing" if found else "needs_review", found)


def test_reconcile_with_no_matching_recent_upload_needs_review():
    http = FakeHttp(response(200, {"items": [{"id": CHANNEL, "contentDetails": {"relatedPlaylists": {"uploads": "uploads-1"}}}]}),
                    response(200, {"items": []}))
    result = adapter(http).reconcile(entry(), SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL), package())
    assert result.state == "needs_review"


def test_health_checks_channel_and_required_scopes():
    account = SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL,
                              scopes=(youtube._UPLOAD_SCOPE, youtube._READ_SCOPE))
    result = adapter(FakeHttp(response(200, {"items": [{"id": CHANNEL}]}))).health(account)
    assert (result["state"], result["token_expiry"]) == ("ok", NOW + 3600)
    missing = adapter(FakeHttp()).health(SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL, scopes=()))
    assert missing["state"] == "needs_reconnect"


def test_http_error_and_step_details_never_include_session_uri_or_tokens():
    http = FakeHttp(response(200, headers={"Location": SESSION}), response(400, {"error": "bad metadata old-access-secret"}))
    with pytest.raises(SocialError) as raised:
        adapter(http).start(entry(), package(), SimpleNamespace(credential_ref="account-cred"), Media(Source(b"video")))
    assert SESSION not in str(raised.value) and "old-access-secret" not in str(raised.value)
    assert http.requests[0]["json"]["status"]["containsSyntheticMedia"] is False


def test_set_thumbnail_uses_youtube_thumbnail_endpoint_and_failure_is_nonfatal():
    image = b"jpeg"
    source = Source(image)
    source.sha256 = hashlib.sha256(image).hexdigest()
    source.mime = "image/jpeg"
    pkg = package()
    pkg.thumbnail = SimpleNamespace(
        media_id="media-1", bytes=len(image), sha256=source.sha256, mime="image/jpeg",
    )
    account = SimpleNamespace(credential_ref="account-cred")
    http = FakeHttp(response(200))

    result = adapter(http).set_thumbnail(entry(post_id=VIDEO), account, pkg, Media(source))

    assert result == {"state": "set", "code": "custom_image"}
    request = http.requests[0]
    assert request["url"] == youtube._THUMBNAILS
    assert request["params"] == {"uploadType": "media", "videoId": VIDEO}
    assert request["headers"]["Content-Type"] == "image/jpeg"
    assert request["data"] == image
    assert request["timeout"] == 90.0

    forbidden = adapter(FakeHttp(response(403)))
    assert forbidden.set_thumbnail(entry(post_id=VIDEO), account, pkg, Media(source)) == {
        "state": "failed", "code": "thumbnail_forbidden",
    }


FORCE_SSL = "https://www.googleapis.com/auth/youtube.force-ssl"


def playlist_package(title="Weekly reports", privacy="public"):
    pkg = package(privacy=privacy)
    pkg.metadata.youtube["playlist"] = title
    return pkg


def playlist_account(*scopes):
    return SimpleNamespace(credential_ref="account-cred", scopes=scopes or (FORCE_SSL,))


def test_add_to_playlist_uses_existing_playlist_on_a_later_page_and_adds_once():
    http = FakeHttp(
        response(200, {"items": [{"id": "PLother", "snippet": {"title": "Other"}}], "nextPageToken": "p2"}),
        response(200, {"items": [{"id": "PLreports", "snippet": {"title": " Weekly reports "}}]}),
        response(200, {"items": []}),
        response(200, {"id": "item-1"}),
    )
    result = adapter(http).add_to_playlist(entry(post_id=VIDEO), playlist_account(), playlist_package())
    assert result == {"state": "added", "code": "existing_playlist", "playlist_id": "PLreports"}
    assert http.requests[1]["params"]["pageToken"] == "p2"
    assert http.requests[2]["params"] == {"part": "id", "playlistId": "PLreports", "videoId": VIDEO}
    insert = http.requests[3]
    assert insert["method"] == "POST" and insert["url"].endswith("/playlistItems")
    assert insert["json"] == {"snippet": {"playlistId": "PLreports",
                                          "resourceId": {"kind": "youtube#video", "videoId": VIDEO}}}


def test_add_to_playlist_creates_missing_playlist_with_video_privacy_and_language():
    http = FakeHttp(response(200, {"items": []}), response(200, {"id": "PLnew"}), response(200, {"id": "item-1"}))
    result = adapter(http).add_to_playlist(
        entry(post_id=VIDEO), playlist_account(), playlist_package(privacy="unlisted"))
    assert result == {"state": "added", "code": "created_playlist", "playlist_id": "PLnew"}
    create = http.requests[1]
    assert create["params"] == {"part": "snippet,status"}
    assert create["json"] == {"snippet": {"title": "Weekly reports", "defaultLanguage": "en"},
                              "status": {"privacyStatus": "unlisted"}}


def test_add_to_playlist_skips_a_video_already_in_the_playlist():
    http = FakeHttp(response(200, {"items": [{"id": "PLreports", "snippet": {"title": "Weekly reports"}}]}),
                    response(200, {"items": [{"id": "item-1"}]}))
    result = adapter(http).add_to_playlist(entry(post_id=VIDEO), playlist_account(), playlist_package())
    assert result == {"state": "added", "code": "already_in_playlist", "playlist_id": "PLreports"}
    assert len(http.requests) == 2


def test_add_to_playlist_without_scope_or_title_makes_no_request():
    http = FakeHttp()
    publisher = adapter(http)
    upload_only = playlist_account("https://www.googleapis.com/auth/youtube.upload")
    assert publisher.add_to_playlist(entry(post_id=VIDEO), upload_only, playlist_package()) == {
        "state": "skipped", "code": "playlist_scope_missing"}
    assert publisher.add_to_playlist(entry(post_id=VIDEO), playlist_account(), package()) == {
        "state": "skipped", "code": "not_requested"}
    assert http.requests == []


def test_add_to_playlist_failures_are_reported_not_raised():
    forbidden = adapter(FakeHttp(response(403, {"error": {"errors": [{"reason": "insufficientPermissions"}]}})))
    assert forbidden.add_to_playlist(entry(post_id=VIDEO), playlist_account(), playlist_package()) == {
        "state": "failed", "code": "playlist_forbidden"}
    quota = adapter(FakeHttp(response(200, {"items": []}),
                             response(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})))
    assert quota.add_to_playlist(entry(post_id=VIDEO), playlist_account(), playlist_package()) == {
        "state": "failed", "code": "playlist_quota_exhausted"}
    broken = adapter(FakeHttp(ConnectionError("down")))
    assert broken.add_to_playlist(entry(post_id=VIDEO), playlist_account(), playlist_package()) == {
        "state": "failed", "code": "playlist_failed"}


@pytest.mark.parametrize("session_status", [308, 404, 410])
def test_reconcile_with_stale_upload_uri_falls_back_to_recent_uploads(session_status):
    http = FakeHttp(response(session_status),
                    response(200, {"items": [{"id": CHANNEL, "contentDetails": {"relatedPlaylists": {"uploads": "uploads-1"}}}]}),
                    response(200, {"items": []}))
    result = adapter(http).reconcile(entry(upload_id=SESSION),
                                     SimpleNamespace(credential_ref="account-cred", remote_account_id=CHANNEL), package())
    assert (result.state, result.remote_upload_id) == ("needs_review", "")  # "": nothing became of this upload


def test_quotas_match_current_official_costs():
    quotas = adapter(FakeHttp()).quotas(SimpleNamespace())
    assert quotas["costs"] == {
        "videos.insert": 1, "videos.list": 1, "channels.list": 1, "playlistItems.list": 1,
    }
    assert "separate default limit of 100 calls per day" in quotas["note"]
