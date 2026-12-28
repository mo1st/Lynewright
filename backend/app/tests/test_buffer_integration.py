"""Buffer publisher against a mocked GraphQL endpoint."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.integrations.buffer.manifest import BUFFER_MANIFEST
from app.integrations.buffer.provider import ENDPOINT, BufferPublisher
from app.services.platform_services import PlatformOperationError, PlatformValidationError


SECRET = "buffer-secret-key-value"
MEDIA_URL = "https://lw.example/api/media/l/tok123?tenant_id=t"
SEO = {
    "youtube": {"title": "Pencils <wow> " + "x" * 200, "description": "Choosing pencils", "tags": ["office"]},
    "instagram": {"caption": "Pencils! #office"},
    "facebook": {"caption": "Pencils on Facebook"},
    "tiktok": {"caption": "t" * 3000},
    "hashtags": ["office", "#stationery"],
}


class FakeBuffer:
    def __init__(self, channels, *, post_results=None, statuses=None):
        self.channels = channels
        self.post_results = post_results or {}
        self.statuses = list(statuses or [])
        self.calls: list[dict] = []

    def request(self, url, *, method, headers, json_body, max_bytes, timeout_seconds):
        assert url == ENDPOINT and method == "POST"
        assert headers["Authorization"] == f"Bearer {SECRET}"
        assert "User-Agent" not in headers  # the host sets its honest agent
        self.calls.append(json_body)
        if self.statuses:
            status, extra = self.statuses.pop(0)
            if status != 200:
                return {"status_code": status, "headers": extra, "body": b""}
        query = json_body["query"]
        if "account" in query:
            data = {"account": {"organizations": [{"id": "org1", "name": "Main account"}]}}
        elif "channels" in query:
            data = {"channels": self.channels}
        else:
            channel = json_body["variables"]["input"]["channelId"]
            data = {"createPost": self.post_results.get(channel) or {
                "__typename": "PostActionSuccess", "post": {"id": f"post-{channel}", "status": "sending", "dueAt": None},
            }}
        return {"status_code": 200, "headers": {}, "body": json.dumps({"data": data}).encode()}

    def posts(self):
        return [c["variables"]["input"] for c in self.calls if "createPost" in c["query"]]


def make_sdk(http, *, content_type="video/mp4"):
    storage: dict = {}
    revoked: list[str] = []

    def use_declared(name, operation):
        assert name == "buffer_api_key"
        return operation(SECRET)

    sdk = SimpleNamespace(
        http=http,
        credentials=SimpleNamespace(use_declared=use_declared),
        media=SimpleNamespace(
            get=lambda media_id: {"id": media_id, "content_type": content_type},
            issue_publication_link=lambda media_id: {"url": MEDIA_URL, "link_hash_sha256": "h" * 64, "expires_in_seconds": 259200},
            revoke_publication_link=lambda url: revoked.append(url) or True,
        ),
        storage=SimpleNamespace(get=storage.get, set=storage.__setitem__),
        invocation_context=SimpleNamespace(idempotency_key="idem-key-0001"),
    )
    return sdk, storage, revoked


ALL = [
    {"id": "yt", "name": "Main account", "service": "youtube"},
    {"id": "ig", "name": "main", "service": "instagram"},
    {"id": "fb", "name": "Main account", "service": "facebook"},
    {"id": "tt", "name": "main", "service": "tiktok"},
    {"id": "li", "name": "Other", "service": "linkedin"},
]


def publish(sdk, **payload):
    return BufferPublisher(sleep=lambda _s: None).invoke(
        sdk, "publish_video", {"video": {"media_id": "med_video1"}, "metadata": SEO, **payload},
    )


def test_manifest_declares_credential_by_name_and_publication_risk():
    assert BUFFER_MANIFEST["credential_refs"] == ["buffer_api_key"]
    schema = BufferPublisher.operation_schemas["publish_video"]
    assert (schema["risk_class"], schema["read_only"], schema["requires_review_gate"]) == ("PUBLICATION", False, True)
    assert BufferPublisher.operation_schemas["list_channels"]["risk_class"] == "READ_ONLY"


def test_list_channels_reads_every_organization():
    http = FakeBuffer(ALL)
    sdk, _, _ = make_sdk(http)
    result = BufferPublisher().invoke(sdk, "list_channels", {})
    assert [c["service"] for c in result["channels"]] == ["youtube", "instagram", "facebook", "tiktok", "linkedin"]
    assert http.calls[1]["variables"] == {"input": {"organizationId": "org1"}}
    assert SECRET not in json.dumps(result)


def test_publish_posts_each_supported_channel_with_service_metadata():
    http = FakeBuffer(ALL)
    sdk, storage, revoked = make_sdk(http)
    result = publish(sdk)
    assert result["status"] == "published" and result["published"] == 4
    assert {p["channel_id"]: p["post_id"] for p in result["posts"]} == {
        "yt": "post-yt", "ig": "post-ig", "fb": "post-fb", "tt": "post-tt",
    }
    posts = {p["channelId"]: p for p in http.posts()}
    assert set(posts) == {"yt", "ig", "fb", "tt"}
    for post in posts.values():
        assert post["schedulingType"] == "automatic" and post["mode"] == "shareNow"
        assert post["assets"] == [{"video": {"url": MEDIA_URL, "metadata": {"thumbnailOffset": 2000}}}]
    youtube = posts["yt"]["metadata"]["youtube"]
    assert len(youtube["title"]) <= 100 and "<" not in youtube["title"] and ">" not in youtube["title"]
    assert youtube | {"title": None} == {"title": None, "categoryId": "22", "privacy": "public",
                                        "madeForKids": False, "notifySubscribers": True, "isAiGenerated": False}
    assert posts["yt"]["text"].startswith("Choosing pencils") and "#office #stationery" in posts["yt"]["text"]
    assert posts["ig"]["metadata"] == {"instagram": {"type": "reel", "shouldShareToFeed": True, "isAiGenerated": True}}
    assert posts["ig"]["text"].count("#office") == 1
    assert posts["fb"]["metadata"] == {"facebook": {"type": "reel"}}
    assert posts["tt"]["metadata"] == {"tiktok": {"isAiGenerated": True}}
    assert len(posts["tt"]["text"]) <= 2200
    assert revoked == []
    dumped = json.dumps(result)
    assert SECRET not in dumped and MEDIA_URL not in dumped
    assert set(storage["buffer.publish.idem-key-0001"]) == {"yt", "ig", "fb", "tt"}


def test_service_filter_and_queue_mode():
    http = FakeBuffer(ALL)
    sdk, _, _ = make_sdk(http)
    result = publish(sdk, services=["tiktok"], mode="addToQueue")
    assert [p["service"] for p in result["posts"]] == ["tiktok"]
    assert http.posts()[0]["mode"] == "addToQueue"


def test_no_linked_supported_channel_is_a_clean_noop():
    http = FakeBuffer([{"id": "li", "name": "x", "service": "linkedin"}])
    sdk, _, revoked = make_sdk(http)
    result = publish(sdk)
    assert result["status"] == "nothing_to_publish" and result["posts"] == []
    assert http.posts() == [] and revoked == []


def test_mutation_error_per_channel_gives_partial_result():
    http = FakeBuffer(ALL, post_results={"ig": {"__typename": "MutationError", "message": "Reel too long"}})
    sdk, _, revoked = make_sdk(http)
    result = publish(sdk, fail_on_partial=False)
    assert result["status"] == "partial" and result["failed"] == 1
    failed = [p for p in result["posts"] if not p["ok"]]
    assert failed == [{"channel_id": "ig", "channel_name": "main", "service": "instagram", "ok": False, "error": "Reel too long"}]
    assert revoked == []


def test_all_channels_failing_revokes_link_and_fails_stage():
    error = {"__typename": "MutationError", "message": "nope"}
    http = FakeBuffer(ALL[:2], post_results={"yt": error, "ig": error})
    sdk, _, revoked = make_sdk(http)
    with pytest.raises(PlatformOperationError, match="published nothing"):
        publish(sdk)
    assert revoked == [MEDIA_URL]


def test_retry_does_not_repost_channels_already_published():
    http = FakeBuffer(ALL[:2])
    sdk, storage, _ = make_sdk(http)
    storage["buffer.publish.idem-key-0001"] = {"yt": {"post_id": "post-old", "post_status": "sent"}}
    result = publish(sdk)
    assert [p["channelId"] for p in http.posts()] == ["ig"]
    assert result["posts"][0]["post_id"] == "post-old" and result["posts"][0]["reused"] is True


def test_rate_limit_waits_retry_after_once():
    waits = []
    http = FakeBuffer(ALL[:1], statuses=[(429, {"Retry-After": "3"})])
    sdk, _, _ = make_sdk(http)
    BufferPublisher(sleep=waits.append).invoke(sdk, "list_channels", {})
    assert waits == [3]


def test_long_rate_limit_is_reported_not_slept():
    http = FakeBuffer(ALL, statuses=[(429, {"retry-after": "900"})])
    sdk, _, _ = make_sdk(http)
    with pytest.raises(PlatformOperationError, match="retry after 900"):
        BufferPublisher(sleep=lambda _s: pytest.fail("must not sleep")).invoke(sdk, "list_channels", {})


def test_unauthorized_key_is_reported_without_echoing_it():
    http = FakeBuffer(ALL, statuses=[(401, {})])
    sdk, _, _ = make_sdk(http)
    with pytest.raises(PlatformOperationError) as failure:
        BufferPublisher().invoke(sdk, "list_channels", {})
    assert "buffer_api_key" in str(failure.value) and SECRET not in str(failure.value)


@pytest.mark.parametrize("payload, message", [
    ({"video": "not-media"}, "managed media id"),
    ({"mode": "now"}, "Mode"),
    ({"services": ["linkedin"]}, "service filter"),
])
def test_invalid_inputs_are_refused(payload, message):
    sdk, _, _ = make_sdk(FakeBuffer(ALL))
    with pytest.raises(PlatformValidationError, match=message):
        publish(sdk, **payload)


def test_non_video_and_missing_display_titlee_refused_before_posting():
    http = FakeBuffer(ALL)
    sdk, _, _ = make_sdk(http, content_type="image/png")
    with pytest.raises(PlatformValidationError, match="video"):
        publish(sdk)
    http = FakeBuffer(ALL)
    sdk, _, _ = make_sdk(http)
    with pytest.raises(PlatformValidationError, match="youtube.title"):
        BufferPublisher().invoke(sdk, "publish_video", {"video": "med_v", "metadata": {"youtube": {}}})
    assert http.posts() == []


def test_missing_idempotency_key_is_refused():
    sdk, _, _ = make_sdk(FakeBuffer(ALL))
    sdk.invocation_context = None
    with pytest.raises(PlatformValidationError, match="idempotency"):
        publish(sdk)


class StrictStorage:
    """Behaves like IntegrationStorage: a missing key raises, it never returns None."""

    def __init__(self):
        self.values = {}

    def get(self, key):
        from app.services.platform_services import PlatformNotFoundError
        if key not in self.values:
            raise PlatformNotFoundError("Integration storage value not found.")
        return self.values[key]

    def set(self, key, value):
        self.values[key] = value


def test_first_publish_with_no_ledger_posts_and_records_it():
    http = FakeBuffer(ALL[:3])
    sdk, _, revoked = make_sdk(http)
    sdk.storage = StrictStorage()
    result = publish(sdk, services=["youtube", "instagram", "facebook"])
    assert result["status"] == "published" and result["published"] == 3
    assert set(sdk.storage.values["buffer.publish.idem-key-0001"]) == {"yt", "ig", "fb"}
    assert revoked == []
    # A retry with the same key now reuses the ledger and posts nothing new.
    before = len(http.posts())
    again = publish(sdk, services=["youtube", "instagram", "facebook"])
    assert len(http.posts()) == before and all(p.get("reused") for p in again["posts"])


def test_buffer_declares_a_150_second_budget_and_host_applies_it():
    from app.integrations.buffer.manifest import BUFFER_MANIFEST
    from app.services.integration_definition_compiler import IntegrationDefinitionCompiler
    from app.services.integration_lifecycle import IntegrationActivationContext

    adapter = BufferPublisher()
    assert adapter.execution_timeout_seconds == 150 and adapter.invoke_with_lifecycle(lambda: "ran") == "ran"
    result = IntegrationDefinitionCompiler().compile(
        {"id": BUFFER_MANIFEST["id"], "manifest": BUFFER_MANIFEST, "source": "bundled"})
    assert result.definition is not None, result.reason
    registered = []

    class Registry:
        def register(self, **kwargs):
            registered.append(kwargs)
            return SimpleNamespace(dispose=lambda: None)

    result.definition.activate(IntegrationActivationContext(
        integration_id=BUFFER_MANIFEST["id"], configuration={}, contributions=Registry()))
    services = [item for item in registered if (item.get("metadata") or {}).get("operation_schemas")]
    assert services[0]["metadata"]["execution_timeout_seconds"] == 150


def test_ledger_is_written_after_each_successful_post():
    http = FakeBuffer(ALL[:3])
    sdk, _, _ = make_sdk(http)
    sdk.storage = StrictStorage()
    writes = []
    original = sdk.storage.set
    sdk.storage.set = lambda key, value: (writes.append(sorted(value)), original(key, value))
    publish(sdk, services=["youtube", "instagram", "facebook"])
    assert writes == [["yt"], ["ig", "yt"], ["fb", "ig", "yt"]]


# --- cover frame position ------------------------------------------------------
import struct as _struct

from app.integrations.buffer.provider import mp4_duration_ms


def _box(kind, body):
    return _struct.pack(">I", 8 + len(body)) + kind + body


def _mp4(duration_ms, *, version=0, timescale=1000, large_mdat=False):
    if version == 0:
        mvhd = bytes([0, 0, 0, 0]) + _struct.pack(">IIII", 0, 0, timescale, duration_ms * timescale // 1000)
    else:
        mvhd = bytes([1, 0, 0, 0]) + _struct.pack(">QQIQ", 0, 0, timescale, duration_ms * timescale // 1000)
    mdat_body = b"\x00" * 64
    mdat = (_struct.pack(">I", 1) + b"mdat" + _struct.pack(">Q", 16 + len(mdat_body)) + mdat_body) if large_mdat else _box(b"mdat", mdat_body)
    return _box(b"ftyp", b"isom\x00\x00\x02\x00") + mdat + _box(b"moov", _box(b"mvhd", mvhd + b"\x00" * 80))


@pytest.mark.parametrize("version, timescale, large", [(0, 1000, False), (1, 90000, True), (0, 15360, False)])
def test_mp4_duration_is_read_from_the_movie_header(version, timescale, large):
    # A timescale that does not divide the duration rounds down by at most 1 ms.
    assert abs(mp4_duration_ms(_mp4(61_533, version=version, timescale=timescale, large_mdat=large)) - 61_533) <= 1


def test_mp4_without_movie_header_has_no_duration():
    assert mp4_duration_ms(_box(b"ftyp", b"isom") + _box(b"mdat", b"x" * 10)) is None
    assert mp4_duration_ms(b"not an mp4") is None


def _thumb_sdk(video_bytes):
    http = FakeBuffer(ALL[:3])
    sdk, _, _ = make_sdk(http)
    reads = []
    sdk.media.read_managed = lambda media_id, max_bytes: reads.append(media_id) or video_bytes
    return sdk, http, reads


def _offsets(http):
    return {p["channelId"]: p["assets"][0]["video"]["metadata"]["thumbnailOffset"] for p in http.posts()}


def test_cover_from_end_uses_the_real_video_length_on_every_channel():
    sdk, http, reads = _thumb_sdk(_mp4(61_533))
    result = publish(sdk, services=["youtube", "instagram", "facebook"], thumbnail_from_end_ms=30)
    assert _offsets(http) == {"yt": 61_503, "ig": 61_503, "fb": 61_503}
    assert result["thumbnail"] == {"offset_ms": 61_503, "source": "from_end", "duration_ms": 61_533, "clamped": False}
    assert reads == ["med_video1"]


def test_cover_offset_from_start_and_clamping():
    sdk, http, _ = _thumb_sdk(_mp4(10_000))
    result = publish(sdk, services=["youtube"], thumbnail_offset_ms=999_999)
    assert _offsets(http) == {"yt": 9_999} and result["thumbnail"]["clamped"] is True
    sdk, http, _ = _thumb_sdk(_mp4(10_000))
    assert publish(sdk, services=["youtube"], thumbnail_from_end_ms=50_000)["thumbnail"]["offset_ms"] == 0


def test_default_cover_is_unchanged_and_does_not_read_the_video():
    sdk, http, reads = _thumb_sdk(_mp4(10_000))
    result = publish(sdk, services=["youtube"])
    assert _offsets(http) == {"yt": 2000} and reads == []
    assert result["thumbnail"] == {"offset_ms": 2000, "source": "default", "duration_ms": None}


@pytest.mark.parametrize("extra, message", [
    ({"thumbnail_offset_ms": 1, "thumbnail_from_end_ms": 1}, "not both"),
    ({"thumbnail_offset_ms": -1}, "0 or more"),
    ({"thumbnail_from_end_ms": True}, "whole number"),
])
def test_invalid_cover_arguments_are_refused_before_posting(extra, message):
    sdk, http, _ = _thumb_sdk(_mp4(10_000))
    with pytest.raises(PlatformValidationError, match=message):
        publish(sdk, **extra)
    assert http.posts() == []


def test_unreadable_video_length_is_refused_before_posting():
    sdk, http, _ = _thumb_sdk(b"not an mp4")
    with pytest.raises(PlatformValidationError, match="length could not be read"):
        publish(sdk, thumbnail_from_end_ms=30)
    assert http.posts() == []


def test_partial_publish_fails_stage_and_retry_posts_only_missing_channel():
    http = FakeBuffer(ALL[:2], post_results={"ig": {"__typename": "MutationError", "message": "Reel too long"}})
    sdk, storage, revoked = make_sdk(http)
    with pytest.raises(PlatformOperationError, match="failed on: instagram: Reel too long"):
        publish(sdk)
    assert revoked == [] and set(storage["buffer.publish.idem-key-0001"]) == {"yt"}
    http.post_results = {}
    result = publish(sdk)
    assert result["status"] == "published"
    assert [p["channelId"] for p in http.posts()] == ["yt", "ig", "ig"]
