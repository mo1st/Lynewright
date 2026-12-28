from __future__ import annotations

import hashlib
import io
import sqlite3
import struct
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.integrations.social_direct import manifest as direct_manifest
from app.integrations.social_direct import provider
from app.services.platform_services import PlatformNotFoundError, PlatformOperationError, PlatformValidationError
from app.services.production_integrations import discover_shipped_manifests
from app.services.integration_definition_compiler import COMPILED, IntegrationDefinitionCompiler
from app.services.social.adapters.youtube import _video_payload
from app.services.social.content_package import VideoRef, from_seo_document


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def _mp4(duration_ms: int = 10_000) -> bytes:
    mvhd = b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, 1000, duration_ms)
    return _box(b"moov", _box(b"mvhd", mvhd))


class Source:
    def __init__(self, path: Path, data: bytes, mime: str) -> None:
        self._path = path
        self.size = len(data)
        self.sha256 = hashlib.sha256(data).hexdigest()
        self.mime = mime

    def open_stream(self):
        return self._path.open("rb")


class Storage:
    def __init__(self) -> None:
        self.values: dict[str, dict] = {}

    def get(self, key: str):
        if key not in self.values:
            raise PlatformNotFoundError("not found")
        return self.values[key]

    def set(self, key: str, value: dict) -> None:
        self.values[key] = dict(value)


class MediaStore:
    def __init__(self, sources: dict[str, Source]) -> None:
        self.sources = sources

    def get(self, media_id: str) -> dict:
        return {"content_type": self.sources[media_id].mime, "project_id": "project-1"}


class AccountRegistry:
    def __init__(self) -> None:
        self.by_platform: dict[str, SimpleNamespace] = {}

    def add(self, platform: str) -> None:
        self.by_platform[platform] = SimpleNamespace(
            provider=platform, account_key=f"main:es:{platform}", remote_account_id=f"account-{platform}",
        )

    def resolve(self, _brand: str, _locale: str) -> list[SimpleNamespace]:
        return list(self.by_platform.values())

    def get(self, account_key: str) -> SimpleNamespace:
        return next(account for account in self.by_platform.values() if account.account_key == account_key)


class Modes:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, account_key: str) -> str:
        return self.values.get(account_key, "direct")


class Entry:
    def __init__(self, content_id: str, variant_id: str, platform: str, account_key: str) -> None:
        self.entry_id = f"entry-{platform}"
        self.content_id = content_id
        self.variant_id = variant_id
        self.platform = platform
        self.account_key = account_key
        self.state = "prepared"
        self.remote_upload_id = None
        self.remote_post_id = None
        self.last_error = None


class Ledger:
    def __init__(self) -> None:
        self.entries: dict[str, Entry] = {}

    def find(self, *, content_id: str, variant_id: str | None = None) -> list[Entry]:
        return [
            entry for entry in self.entries.values()
            if entry.content_id == content_id and (variant_id is None or entry.variant_id == variant_id)
        ]

    def find_same_media(self, *, platform: str, account_key: str, media_hash: str, exclude_content_id: str, since=None) -> list[Entry]:
        return [
            entry for entry in self.entries.values()
            if entry.platform == platform and entry.account_key == account_key
            and getattr(entry, "media_hash", None) == media_hash and entry.content_id != exclude_content_id
            and entry.state != "failed"
        ]

    def get(self, entry_id: str) -> Entry:
        return self.entries[entry_id]

    def lock(self, _account_key: str):
        return nullcontext()


class Adapter:
    def __init__(self, platform: str) -> None:
        self.platform = platform
        self.start_calls = 0
        self.advance_calls = 0
        self.thumbnail_calls = 0
        self.cover_offsets: list[int] = []
        self.thumbnail_result = {"state": "set", "code": "custom_image"}

        self.playlist_calls: list[str] = []
        self.playlist_result = {"state": "added", "code": "created_playlist", "playlist_id": "PLweekly"}

    def set_thumbnail(self, _entry, _account, _pkg, _delivery):
        self.thumbnail_calls += 1
        return dict(self.thumbnail_result)

    def add_to_playlist(self, _entry, _account, pkg):
        self.playlist_calls.append(pkg.metadata.youtube["playlist"])
        return dict(self.playlist_result)

    def permalink_for(self, _entry, _account) -> str:
        return ""


class Delivery:
    def __init__(self, sources: dict[str, Source]) -> None:
        self.sources = sources

    def source(self, media_id: str) -> Source:
        return self.sources[media_id]


class Orchestrator:
    def __init__(self, ledger, accounts, modes, delivery, adapters) -> None:
        self.ledger = ledger
        self.accounts = accounts
        self.modes = modes
        self.delivery = delivery
        self.adapters = adapters
        self.packages: dict[tuple[str, str], object] = {}
        self.start_order: list[str] = []
        self.reconcile_order: list[str] = []
        self.failures: set[str] = set()
        self.absent: set[str] = set()
        self.prepare_calls = 0

    def prepare(self, pkg, *, services, preflight_check):
        self.prepare_calls += 1
        self.packages[(pkg.content_id, pkg.variant_id)] = pkg
        prepared, buffers, disabled, missing = [], [], [], []
        for platform in services:
            account = self.accounts.by_platform.get(platform)
            if account is None:
                missing.append(platform)
                continue
            mode = self.modes.get(account.account_key)
            if mode == "buffer":
                buffers.append({"platform": platform, "account_key": account.account_key})
                continue
            if mode == "disabled":
                disabled.append({"platform": platform, "account_key": account.account_key})
                continue
            entry = next((item for item in self.ledger.find(
                content_id=pkg.content_id, variant_id=pkg.variant_id,
            ) if item.platform == platform), None)
            if entry is None:
                entry = Entry(pkg.content_id, pkg.variant_id, platform, account.account_key)
                self.ledger.entries[entry.entry_id] = entry
            prepared.append({"entry_id": entry.entry_id, "state": entry.state})
        return {
            "entries": prepared, "buffer_accounts": buffers, "disabled_accounts": disabled,
            "missing_platforms": missing, "problems": [], "preflight": preflight_check,
        }

    def start_entry(self, entry_id: str, pkg) -> dict:
        entry = self.ledger.get(entry_id)
        if entry.state != "prepared":
            return {"entry_id": entry_id, "state": entry.state}
        self.start_order.append(entry.platform)
        adapter = self.adapters[entry.platform]
        adapter.start_calls += 1
        adapter.cover_offsets.append(pkg.thumbnail_offset_ms)
        if entry.platform in self.failures:
            entry.state = "failed"
            entry.last_error = {"code": "media_rejected", "message": "ACCESS_TOKEN_SENTINEL"}
        else:
            entry.state = "processing"
            entry.remote_upload_id = f"upload-{entry.platform}"
        return {"entry_id": entry_id, "state": entry.state}

    def reconcile(self, entry_id: str) -> dict:
        self.reconcile_order.append(entry_id)
        return {"entries": [{"entry_id": entry_id, "state": self.ledger.get(entry_id).state}]}

    def resume_entry(self, entry_id: str, pkg, *, again: bool = False) -> dict:
        entry = self.ledger.get(entry_id)
        if entry.state in {"confirmed", "failed", "prepared"}:
            return {"entry_id": entry_id, "state": entry.state}
        self.reconcile(entry_id)
        if entry.platform in self.absent:
            entry.state = "prepared"
        return self.start_entry(entry_id, pkg)

    def advance_entry_once(self, entry_id: str) -> dict:
        entry = self.ledger.get(entry_id)
        self.adapters[entry.platform].advance_calls += 1
        entry.state = "confirmed"
        entry.remote_post_id = f"remote-{entry.platform}"
        permalink = {
            "instagram": "https://www.instagram.com/reel/remote-instagram/",
            "facebook": "https://www.facebook.com/reel/remote-facebook/",
        }.get(entry.platform, "")
        return {"state": entry.state, "detail": {
            "permalink": permalink,
            "access_token": "ACCESS_TOKEN_SENTINEL",
            "signed_url": "https://media.invalid/video?sig=SIGNED_URL_SENTINEL",
        }}

    def _package(self, content_id: str, variant_id: str):
        return self.packages[(content_id, variant_id)]


class Sdk:
    def __init__(self, sources: dict[str, Source]) -> None:
        self.tenant_id = "tenant-1"
        self.project_id = "project-1"
        self.storage = Storage()
        self.media = MediaStore(sources)


def _seo() -> dict:
    return {
        "item_id": "video-1",
        "display_title": "Titre du rapport",
        "short_text": "Le rapport est-il prêt ?",
        "hashtags": ["rapport"],
        "youtube": {"title": "Titre YouTube", "description": "Description YouTube", "tags": ["rapports"]},
        "instagram": {"caption": "Commentaire Instagram #rapport"},
        "facebook": {"caption": "Description Facebook"},
    }


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_DIRECT", "1")
    video_path = tmp_path / "video.mp4"
    video_path.write_bytes(_mp4())
    thumb_path = tmp_path / "thumbnail.jpg"
    thumb_path.write_bytes(b"small jpeg payload")
    sources = {
        "med_video1": Source(video_path, video_path.read_bytes(), "video/mp4"),
        "med_thumb1": Source(thumb_path, thumb_path.read_bytes(), "image/jpeg"),
    }
    sdk = Sdk(sources)
    accounts, modes, ledger = AccountRegistry(), Modes(), Ledger()
    for platform in ("youtube", "instagram", "facebook"):
        accounts.add(platform)
    adapters = {platform: Adapter(platform) for platform in ("youtube", "instagram", "facebook")}
    delivery = Delivery(sources)
    orchestrator = Orchestrator(ledger, accounts, modes, delivery, adapters)

    @contextmanager
    def social_context(_sdk):
        yield ledger, accounts, modes, orchestrator, delivery, adapters

    monkeypatch.setattr(provider, "_social_context", social_context)
    monkeypatch.setattr(provider.DirectSocialPublisher, "inline_wait_seconds", 0)
    from app.services.social import media_preflight
    monkeypatch.setattr(media_preflight, "preflight", lambda *_args, **_kwargs: SimpleNamespace(
        probe={"duration": 10.0, "width": 720, "height": 1280}, platform_ok={
            "youtube": True, "instagram": True, "facebook": True,
        },
    ))
    return SimpleNamespace(
        sdk=sdk, accounts=accounts, modes=modes, ledger=ledger, adapters=adapters,
        delivery=delivery, orchestrator=orchestrator, publisher=provider.DirectSocialPublisher(),
    )


def _payload(**changes) -> dict:
    value = {
        "idempotency_key": "example-line-key-01",
        "video": "med_video1",
        "metadata": _seo(),
        "services": ["youtube", "instagram", "facebook"],
        "locale": "es",
    }
    value.update(changes)
    return value


def test_seo_maps_to_direct_platform_limits_and_youtube_payload():
    document = _seo()
    document["youtube"]["tags"] = ["a" * 300, "b" * 210]
    document["instagram"]["caption"] = "Commentaire " + " ".join(f"#tag{i}" for i in range(31))
    package = from_seo_document(
        document,
        video=VideoRef("med_video1", "a" * 64, 100, "video/mp4", 10, 720, 1280),
        content_id="pub_test",
        locale="es",
        youtube_privacy="unlisted",
        append_shorts_tag=False,
    )

    payload, privacy = _video_payload(package.metadata.youtube)
    assert payload["snippet"] == {
        "title": "Titre YouTube",
        "description": "Description YouTube",
        "tags": ["a" * 300],
        "categoryId": "27",
        "defaultLanguage": "es",
        "defaultAudioLanguage": "es",
    }
    assert payload["status"] == {
        "privacyStatus": "unlisted", "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": False,
    }
    assert privacy == "unlisted"
    assert package.metadata.instagram["caption"].endswith("#tag29")
    assert package.metadata.facebook == {"title": "Titre du rapport", "description": "Description Facebook"}


def test_publish_and_status_succeed_with_safe_ids_urls_and_one_poll_per_platform(harness, caplog):
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    assert started["state"] == "running"
    assert started["status"] == "processing"  # the line engine polls on result["status"]
    assert set(started["platforms"]) == {"youtube", "instagram", "facebook"}

    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})

    assert result["state"] == "succeeded" and result["status"] == "succeeded"
    assert {platform: item["state"] for platform, item in result["platforms"].items()} == {
        "youtube": "published", "instagram": "published", "facebook": "published",
    }
    assert result["platforms"]["youtube"]["remote_id"] == "remote-youtube"
    assert result["platforms"]["youtube"]["url"] == "https://youtube.com/shorts/remote-youtube"
    assert result["platforms"]["instagram"]["url"] == "https://www.instagram.com/reel/remote-instagram/"
    assert result["platforms"]["facebook"]["url"] == "https://www.facebook.com/reel/remote-facebook/"
    assert all(adapter.advance_calls == 1 for adapter in harness.adapters.values())
    serialized = repr({"stages": [{"output": result}], "timeline": [{"detail": result}]}) + caplog.text
    for sentinel in ("ACCESS_TOKEN_SENTINEL", "SIGNED_URL_SENTINEL", "signed_url"):
        assert sentinel not in serialized


def test_the_queue_never_repeats_a_check_of_a_working_publication_itself(harness, tmp_path):
    """The queue would send the same request again and only get its stored answer: "running" for ever."""
    from app.services.line_runner import ContractStepRunStore
    from app.services.platform_services import PlatformStore

    def connect():
        db = sqlite3.connect(tmp_path / "queue.sqlite3")
        db.row_factory = sqlite3.Row
        return db

    working = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    queue = ContractStepRunStore(PlatformStore(connect), tenant_id="ten_default")
    queue.schedule(contract="lynewright.social.direct", operation="status", payload={}, run_key="poll",
                   project_id="project", actor=None, notify_failure=False, metadata={"phase": "poll"})

    checked = queue.complete_step(queue.claim_next(worker_id="w"), worker_id="w", result=working)

    assert (working["state"], checked["status"]) == ("running", "succeeded")


def test_retry_reconciles_before_start_and_only_starts_new_missing_platform(harness):
    harness.accounts.by_platform.pop("facebook")
    first = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    assert first["platforms"]["facebook"]["state"] == "skipped"
    assert harness.adapters["youtube"].start_calls == 1
    assert harness.adapters["instagram"].start_calls == 1
    assert harness.adapters["facebook"].start_calls == 0

    harness.accounts.add("facebook")
    retry = harness.publisher.invoke(harness.sdk, "publish_video", _payload())

    assert retry["state"] == "running"
    assert harness.orchestrator.reconcile_order == ["entry-youtube", "entry-instagram"]
    assert [platform for platform in harness.orchestrator.start_order] == ["youtube", "instagram", "facebook"]
    assert [adapter.start_calls for adapter in harness.adapters.values()] == [1, 1, 1]


def test_same_idempotency_key_rejects_changed_publication_input(harness):
    harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    changed = _seo()
    changed["youtube"]["description"] = "different copy"

    with pytest.raises(PlatformValidationError, match="different publication input"):
        harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=changed))

    assert [adapter.start_calls for adapter in harness.adapters.values()] == [1, 1, 1]


def test_status_recovers_a_prepared_entry_without_polling_twice(harness):
    start_entry = harness.orchestrator.start_entry
    harness.orchestrator.start_entry = lambda entry_id, _pkg: {"entry_id": entry_id, "state": "prepared"}
    started = harness.publisher.invoke(
        harness.sdk, "publish_video", _payload(services=["youtube"]),
    )
    harness.orchestrator.start_entry = start_entry

    recovered = harness.publisher.invoke(
        harness.sdk, "status", {"publication_id": started["publication_id"]},
    )
    assert recovered["state"] == "running"
    assert harness.adapters["youtube"].start_calls == 1
    assert harness.adapters["youtube"].advance_calls == 0
    complete = harness.publisher.invoke(
        harness.sdk, "status", {"publication_id": started["publication_id"]},
    )
    assert complete["state"] == "succeeded"
    assert harness.adapters["youtube"].advance_calls == 1


def test_buffer_and_disabled_accounts_are_skipped_without_starts(harness):
    harness.modes.values = {
        "main:es:youtube": "buffer",
        "main:es:instagram": "disabled",
    }
    result = harness.publisher.invoke(harness.sdk, "publish_video", _payload())

    assert result["platforms"]["youtube"]["error_code"] == "publisher_mode_buffer"
    assert result["platforms"]["instagram"]["error_code"] == "publisher_mode_disabled"
    assert result["platforms"]["facebook"]["state"] == "running"
    assert harness.adapters["youtube"].start_calls == harness.adapters["instagram"].start_calls == 0
    assert harness.adapters["facebook"].start_calls == 1


def test_real_mp4_duration_sets_instagram_cover_offset_and_youtube_thumbnail_failure_is_nonfatal(harness):
    harness.adapters["youtube"].thumbnail_result = {"state": "failed", "code": "thumbnail_forbidden"}
    started = harness.publisher.invoke(
        harness.sdk, "publish_video",
        _payload(thumbnail="med_thumb1", thumbnail_from_end_ms=30),
    )
    assert harness.adapters["instagram"].cover_offsets == [9_970]

    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})

    assert result["state"] == "succeeded"
    assert result["platforms"]["youtube"]["state"] == "published"
    assert result["platforms"]["youtube"]["thumbnail_state"] == {
        "state": "failed", "code": "thumbnail_forbidden",
    }
    # A failed YouTube cover does not stop the Facebook and Instagram cover steps.
    assert result["platforms"]["instagram"]["thumbnail_state"] == {"state": "set", "code": "custom_image"}
    assert result["platforms"]["facebook"]["thumbnail_state"] == {"state": "set", "code": "custom_image"}
    assert harness.adapters["youtube"].thumbnail_calls == 1
    assert harness.adapters["instagram"].thumbnail_calls == 1
    assert harness.adapters["facebook"].thumbnail_calls == 1


def _playlist_seo(title="Résumés de la semaine") -> dict:
    document = _seo()
    document["youtube"]["playlist"] = title
    return document


def test_named_playlist_is_added_once_after_youtube_confirms(harness):
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=_playlist_seo()))
    assert started["platforms"]["youtube"]["playlist_state"] == {
        "state": "pending", "code": "awaiting_video_processing"}
    assert harness.adapters["youtube"].playlist_calls == []

    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
    again = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})

    assert result["state"] == "succeeded"
    assert result["platforms"]["youtube"]["playlist_state"] == {
        "state": "added", "code": "created_playlist", "playlist_id": "PLweekly"}
    assert again["platforms"]["youtube"]["playlist_state"]["state"] == "added"
    assert harness.adapters["youtube"].playlist_calls == ["Résumés de la semaine"]
    assert "playlist_state" not in result["platforms"]["instagram"]
    assert "playlist_state" not in result["platforms"]["facebook"]


def test_playlist_failure_never_fails_the_publication(harness):
    harness.adapters["youtube"].playlist_result = {"state": "failed", "code": "playlist_forbidden"}
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=_playlist_seo()))
    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
    assert result["state"] == "succeeded"
    assert result["platforms"]["youtube"]["playlist_state"] == {"state": "failed", "code": "playlist_forbidden"}


def test_without_a_playlist_no_playlist_step_runs(harness):
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
    assert result["state"] == "succeeded"
    assert all("playlist_state" not in item for item in result["platforms"].values())
    assert harness.adapters["youtube"].playlist_calls == []


def test_an_interrupted_playlist_step_is_reported_not_repeated(harness):
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=_playlist_seo()))
    publication_id = started["publication_id"]
    record = provider._load_state(harness.sdk, publication_id)
    record["playlist_states"]["youtube"] = {"state": "adding", "code": "playlist"}
    provider._save_state(harness.sdk, publication_id, record)

    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": publication_id})

    assert result["platforms"]["youtube"]["playlist_state"] == {"state": "failed", "code": "playlist_result_unknown"}
    assert harness.adapters["youtube"].playlist_calls == []


def test_playlist_title_is_checked_and_empty_means_none():
    video = VideoRef("med_video1", "a" * 64, 100, "video/mp4", 10, 720, 1280)
    named = from_seo_document(_playlist_seo("  Bedtime  "), video=video, content_id="pub_test")
    assert named.metadata.youtube["playlist"] == "Bedtime"
    assert "playlist" not in from_seo_document(_playlist_seo(""), video=video, content_id="pub_test").metadata.youtube
    for bad in ("x" * 151, "a <b>", "line\nbreak", 7):
        with pytest.raises(Exception):
            from_seo_document(_playlist_seo(bad), video=video, content_id="pub_test")


def test_without_a_cover_image_instagram_keeps_the_frame_cover_and_no_cover_step_runs(harness):
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})

    assert result["platforms"]["instagram"]["thumbnail_state"] == {"state": "set", "code": "frame_offset"}
    assert result["platforms"]["facebook"]["thumbnail_state"] == {"state": "skipped", "code": "reels_api_unsupported"}
    assert result["platforms"]["youtube"]["thumbnail_state"] == {"state": "skipped", "code": "not_provided"}
    assert sum(adapter.thumbnail_calls for adapter in harness.adapters.values()) == 0


@pytest.mark.parametrize("fail_on_partial", [True, False])
def test_partial_failure_records_successes_and_obeys_fail_on_partial(harness, fail_on_partial):
    harness.orchestrator.failures.add("facebook")
    started = harness.publisher.invoke(
        harness.sdk, "publish_video", _payload(fail_on_partial=fail_on_partial),
    )

    if fail_on_partial:
        with pytest.raises(PlatformOperationError, match="was partial") as error:
            harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
        assert "ACCESS_TOKEN_SENTINEL" not in str(error.value)
        states = {entry.platform: entry.state for entry in harness.ledger.find(
            content_id=started["publication_id"], variant_id="video-1",
        )}
        assert states == {"youtube": "confirmed", "instagram": "confirmed", "facebook": "failed"}
    else:
        result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
        assert result["state"] == "partial"
        assert result["platforms"]["facebook"]["error_code"] == "media_rejected"
        assert "ACCESS_TOKEN_SENTINEL" not in repr(result)


def test_unsafe_metadata_fails_before_prepare_or_upload(harness):
    metadata = _seo()
    metadata["youtube"]["title"] = "x" * 101

    with pytest.raises(PlatformValidationError):
        harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=metadata))

    assert harness.orchestrator.prepare_calls == 0
    assert all(adapter.start_calls == 0 for adapter in harness.adapters.values())


def test_manifest_is_hidden_until_opted_in_and_provider_checks_flag(harness, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_SOCIAL_DIRECT", raising=False)
    hidden = {item.manifest["id"] for item in discover_shipped_manifests()}
    assert direct_manifest.SOCIAL_DIRECT_MANIFEST["id"] not in hidden
    with pytest.raises(PlatformNotFoundError):
        harness.publisher.invoke(harness.sdk, "status", {"publication_id": "pub_" + "a" * 32})

    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_DIRECT", "1")
    visible = {item.manifest["id"] for item in discover_shipped_manifests()}
    assert direct_manifest.SOCIAL_DIRECT_MANIFEST["id"] in visible
    compiled = IntegrationDefinitionCompiler().compile({
        "id": direct_manifest.SOCIAL_DIRECT_MANIFEST["id"],
        "manifest": direct_manifest.SOCIAL_DIRECT_MANIFEST,
        "source": "bundled",
    })
    assert compiled.outcome == COMPILED
    assert compiled.definition is not None
    assert compiled.definition.contract_versions == {"lynewright.social.direct": "1.0.0"}


def test_manifest_has_no_host_async_and_start_waits_inline(harness, monkeypatch):
    from app.integrations.social_direct.manifest import SOCIAL_DIRECT_MANIFEST
    assert not SOCIAL_DIRECT_MANIFEST["provides"][0].get("async_operations")
    monkeypatch.setattr(provider.DirectSocialPublisher, "inline_wait_seconds", 30)
    monkeypatch.setattr(provider.DirectSocialPublisher, "inline_poll_interval", 0)
    result = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    assert result["status"] == result["state"] == "succeeded"
    assert {platform: item["state"] for platform, item in result["platforms"].items()} == {
        "youtube": "published", "instagram": "published", "facebook": "published",
    }


def test_meta_error_message_keeps_codes_but_no_token():
    from types import SimpleNamespace
    from app.services.social.adapters.meta_common import map_meta_error
    resp = SimpleNamespace(status=400, headers={}, json=lambda: {"error": {
        "message": "Invalid parameter access_token=EAABsecretTOKENvalue1234567", "type": "OAuthException",
        "code": 100, "error_subcode": 33}})
    err = map_meta_error(resp, provider="facebook")
    text = str(err.to_safe_dict())
    assert "HTTP 400 code 100/33 OAuthException" in text
    assert "EAABsecretTOKENvalue1234567" not in text


def test_fresh_key_never_uploads_the_same_video_twice(harness):
    first = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
    video_sha = hashlib.sha256(_mp4()).hexdigest()
    for entry in harness.ledger.entries.values():
        entry.media_hash = video_sha
        entry.state = "confirmed"
        entry.remote_post_id = f"post-{entry.platform}"
    starts_before = {platform: adapter.start_calls for platform, adapter in harness.adapters.items()}

    second = harness.publisher.invoke(harness.sdk, "publish_video", _payload(idempotency_key="example-line-key-02"))

    assert second["publication_id"] != first["publication_id"]
    assert {platform: item["state"] for platform, item in second["platforms"].items()} == {
        "youtube": "skipped", "instagram": "skipped", "facebook": "skipped",
    }
    assert {item.get("error_code") for item in second["platforms"].values()} == {"already_published"}
    assert {platform: adapter.start_calls for platform, adapter in harness.adapters.items()} == starts_before


def _publish_file(tmp_path, harness, document, *, name="med_meta1", mime="application/json"):
    import json
    data = json.dumps(document).encode("utf-8") if not isinstance(document, bytes) else document
    path = tmp_path / f"{name}.json"
    path.write_bytes(data)
    source = Source(path, data, mime)
    harness.delivery.sources[name] = source
    harness.sdk.media.sources[name] = source
    return {"media_id": name, "sha256": source.sha256, "bytes": source.size, "path": "out/details.json"}


def test_metadata_may_be_a_stage_json_artifact_with_its_youtube_category(tmp_path, harness):
    """A render stage writes details.json; a deterministic line has no inline document."""
    document = {"schema": "example.publish.v1", "youtube": {"title": "Which box is full?", "description": "Long",
                "tags": ["boxes"], "category_id": "20"}, "instagram": {"caption": "Short #shorts"},
                "facebook": {"caption": "Long"}, "thumbnail": {"hook": "WHO?"}}
    artifact = _publish_file(tmp_path, harness, document)
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload(
        metadata=artifact, thumbnail="med_thumb1", brand_id="second-brand", locale="en"))
    (pkg,) = harness.orchestrator.packages.values()
    result = harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
    assert result["state"] == "succeeded"
    assert pkg.metadata.youtube["title"] == "Which box is full?"
    assert pkg.metadata.youtube["category_id"] == "20"
    assert pkg.metadata.facebook["description"] == "Long"
    assert pkg.brand_id == "second-brand" and pkg.thumbnail is not None


def test_metadata_file_must_match_its_digest_and_be_a_json_object(tmp_path, harness):
    artifact = _publish_file(tmp_path, harness, {"youtube": {"title": "t"}})
    with pytest.raises(PlatformValidationError, match="digest"):
        harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata={**artifact, "sha256": "0" * 64}))
    listed = _publish_file(tmp_path, harness, ["not", "an", "object"], name="med_meta2")
    with pytest.raises(PlatformValidationError, match="object"):
        harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=listed))
    image = {"media_id": "med_thumb1"}
    with pytest.raises(PlatformValidationError, match="JSON file"):
        harness.publisher.invoke(harness.sdk, "publish_video", _payload(metadata=image))
    assert not harness.ledger.entries


def test_youtube_category_defaults_to_education_unless_the_document_names_one():
    video = VideoRef("med_video1", "a" * 64, 100, "video/mp4", 10, 720, 1280)
    base = {"youtube": {"title": "t", "description": "d"}}
    assert from_seo_document(base, video=video, content_id="pub_x").metadata.youtube["category_id"] == "27"
    named = {"youtube": {"title": "t", "description": "d", "category_id": "20"}}
    assert from_seo_document(named, video=video, content_id="pub_x").metadata.youtube["category_id"] == "20"
    odd = {"youtube": {"title": "t", "description": "d", "category_id": "Office"}}
    assert from_seo_document(odd, video=video, content_id="pub_x").metadata.youtube["category_id"] == "27"


@pytest.mark.parametrize("call", ["publish_video", "status"])
def test_an_upload_that_never_arrived_is_started_again(harness, call):
    started = harness.publisher.invoke(harness.sdk, "publish_video", _payload(services=["youtube"]))
    harness.ledger.entries["entry-youtube"].state = "uploading"
    harness.orchestrator.absent.add("youtube")

    again = harness.publisher.invoke(harness.sdk, call, _payload(services=["youtube"]) if call == "publish_video"
                                     else {"publication_id": started["publication_id"]})

    assert again["state"] == "running"
    assert harness.orchestrator.reconcile_order == ["entry-youtube"]
    assert harness.adapters["youtube"].start_calls == 2
    assert harness.adapters["youtube"].advance_calls == 0


def test_a_partial_result_names_the_missing_platforms(harness):
    harness.orchestrator.failures.add("instagram")
    started = None
    try:
        started = harness.publisher.invoke(harness.sdk, "publish_video", _payload())
        harness.publisher.invoke(harness.sdk, "status", {"publication_id": started["publication_id"]})
    except PlatformOperationError as exc:
        assert "Missing: instagram (media_rejected)." in str(exc)
    else:
        pytest.fail("A partial publication must fail the step.")


def test_publishing_that_failed_everywhere_says_so(harness):
    harness.orchestrator.failures.update({"youtube", "instagram"})

    result = harness.publisher.invoke(harness.sdk, "publish_video", _payload(services=["youtube", "instagram"]))

    assert result["state"] == "failed"
    assert result["error"] == ("Direct publishing failed everywhere. "
                               "Missing: youtube (media_rejected), instagram (media_rejected).")


class _Killed(BaseException):
    """The process is gone: nothing after this line of the call runs."""


class _Reply:
    body = b""

    def __init__(self, status, payload=None, headers=None):
        self.status, self.payload, self.headers = status, payload or {}, headers or {}

    def json(self):
        return self.payload


_DOWN = {"error": {"code": 2, "message": "Service temporarily unavailable"}}


class _Platforms:
    """YouTube and Facebook as their adapters see them; neither ever lists a fresh post.

    ``faults`` holds the outcomes of the next requests by name: "refused" (server error, nothing done), "lost"
    (never arrived), "unanswered" (done, answer lost), "error" (done, server error) and "killed" (done, then the
    calling process ends). ``during`` runs once in the middle of the named request.
    """

    def __init__(self):
        self.faults, self.during, self.calls = {}, {}, []
        self.sessions, self.videos, self.reels = {}, [], {}

    def public(self, platform):
        return len(self.videos) if platform == "youtube" else sum(reel["public"] for reel in self.reels.values())

    def request(self, method, url, *, headers=None, params=None, json=None, data=None, timeout=60.0):
        name, act = self._route(method, url, headers or {}, params or {}, json or {}, data)
        self.calls.append(name)
        fault = self.faults[name].pop(0) if self.faults.get(name) else ""
        if fault == "lost":
            raise ConnectionError
        reply = _Reply(503, _DOWN) if fault == "refused" else act()
        if name in self.during:
            self.during.pop(name)()
        if fault == "unanswered":
            raise ConnectionError
        if fault == "killed":
            raise _Killed
        return _Reply(503, _DOWN) if fault == "error" else reply

    def _route(self, method, url, headers, params, body, data):
        if "uploadType=resumable" in url:
            return "session", self._session
        if "upload_id=" in url:
            if headers["Content-Range"].startswith("bytes */"):
                return "session state", lambda: self._session_state(url)
            last, size = headers["Content-Range"].split("-")[1].split("/")
            final = int(last) + 1 == int(size)
            return "last chunk" if final else "chunk", lambda: self._chunk(url, int(last) + 1, final)
        if url.endswith("/channels"):
            return "channel", lambda: _Reply(200, {"items": [
                {"id": "account-youtube", "contentDetails": {"relatedPlaylists": {"uploads": "uploads"}}}]})
        if url.endswith("/playlistItems"):
            return "listing", lambda: _Reply(200, {"items": []})
        if url.endswith("/videos"):
            return "video", lambda: _Reply(200, {"items": [{
                "id": params["id"], "status": {"uploadStatus": "processed", "privacyStatus": "public"},
                "processingDetails": {"processingStatus": "succeeded"}}]})
        if "rupload" in url:
            return "file", lambda: self._file(url.rsplit("/", 1)[1], data)
        if url.endswith("/video_reels") and method == "GET":
            return "listing", lambda: _Reply(200, {"data": []})
        if url.endswith("/video_reels"):
            return body["upload_phase"], lambda: self._start() if body["upload_phase"] == "start" else self._finish(body["video_id"])
        return "reel", lambda: self._reel(self.reels[url.rsplit("/", 1)[1]])

    def _session(self):
        url = f"https://www.googleapis.com/upload/youtube/v3/videos?upload_id={len(self.sessions) + 1}"
        self.sessions[url] = {"got": 0, "video": ""}
        return _Reply(200, headers={"Location": url})

    def _chunk(self, url, got, final):
        self.sessions[url]["got"] = got
        if final and not self.sessions[url]["video"]:
            self.videos.append(f"video-{len(self.videos) + 1}")
            self.sessions[url]["video"] = self.videos[-1]
        return self._session_state(url)

    def _session_state(self, url):
        session = self.sessions[url]
        if session["video"]:
            return _Reply(201, {"id": session["video"]})
        return _Reply(308, headers={"Range": f"bytes=0-{session['got'] - 1}"} if session["got"] else {})

    def _start(self):
        self.reels[f"reel-{len(self.reels) + 1}"] = {"uploaded": False, "public": False}
        return _Reply(200, {"video_id": list(self.reels)[-1]})

    def _file(self, video_id, data):
        while data.read(1024 * 1024):
            pass
        self.reels[video_id]["uploaded"] = True
        return _Reply(200, {"success": True})

    def _finish(self, video_id):
        reel = self.reels[video_id]
        if reel["public"] or not reel["uploaded"]:
            return _Reply(400, {"error": {"code": 100, "message": "Not possible for this video"}})
        reel["public"] = True
        return _Reply(200, {"success": True})

    def _reel(self, reel):
        ended = {"status": "complete" if reel["public"] else "not_started"}
        return _Reply(200, {"published": reel["public"], "status": {
            "video_status": "ready" if reel["public"] else "processing", "publishing_phase": ended,
            "uploading_phase": {"status": "complete" if reel["uploaded"] else "in_progress"}}})


@pytest.fixture
def live(tmp_path, monkeypatch):
    """The real publisher, orchestrator, ledger and adapters; only the platforms and the clock are played."""
    from app.services.run_failure_channel import is_technical_failure
    from app.services.social.accounts import AccountRegistry as Accounts, SocialAccount
    from app.services.social import media_preflight
    from app.services.social.adapters import youtube
    from app.services.social.adapters.facebook_reels import FacebookReelsAdapter
    from app.services.social.ledger import LedgerService
    from app.services.social.orchestrator import PublishOrchestrator
    from app.services.social.publisher_mode import PublisherMode

    monkeypatch.setenv("LYNEWRIGHT_SOCIAL_DIRECT", "1")
    video = tmp_path / "video.mp4"
    video.write_bytes(_mp4() + bytes(600 * 1024))
    sources = {"med_video1": Source(video, video.read_bytes(), "video/mp4")}
    db, clock, platforms = sqlite3.connect(tmp_path / "social.sqlite3"), [1_800_000_000.0], _Platforms()
    for table in (Accounts, LedgerService, PublisherMode):
        table.ensure_schema(db)
    accounts, modes = Accounts(db), PublisherMode(db)
    for platform in ("youtube", "facebook"):
        accounts.upsert(SocialAccount(
            account_key=f"main:es:{platform}", provider=platform, brand_id="main", locale="es",
            remote_account_id=f"account-{platform}", credential_ref=platform, scopes=(), token_expiry=None,
            connection_status="connected", last_verified_at=None))
        modes.set(f"main:es:{platform}", "direct", actor="operator", reason="test")
    secrets = SimpleNamespace(get=lambda _ref: {
        "access_token": "token", "refresh_token": "refresh", "app_secret": "secret", "expires_at": 9e12})

    def now():
        return clock[0]

    def sleep(seconds):
        clock[0] += seconds

    @contextmanager
    def social_context(_sdk):
        ledger, delivery = LedgerService(db, now=now), Delivery(sources)
        adapters = {
            "youtube": youtube.YouTubeAdapter(platforms, secrets, client_id_ref="app", now=now, chunk_size=256 * 1024),
            "facebook": FacebookReelsAdapter(platforms, secrets, app_secret_ref="app", now=now),
        }
        yield ledger, accounts, modes, PublishOrchestrator(
            db, ledger, accounts, modes, adapters, delivery, now=now, sleep=sleep), delivery, adapters

    monkeypatch.setattr(youtube.time, "sleep", sleep)
    monkeypatch.setattr(provider, "_social_context", social_context)
    monkeypatch.setattr(provider.DirectSocialPublisher, "inline_wait_seconds", 0)
    monkeypatch.setattr(media_preflight, "preflight", lambda *_args, **_kwargs: SimpleNamespace(
        ok=True, problems=[], probe={"duration": 10.0, "width": 720, "height": 1280},
        platform_ok={"youtube": True, "facebook": True}))
    publisher, sdk = provider.DirectSocialPublisher(), Sdk(sources)

    def status():
        [publication_id] = db.execute("SELECT content_id FROM social_ledger").fetchone()
        return publisher.invoke(sdk, "status", {"publication_id": publication_id})

    def one_try(platform):
        try:
            result = publisher.invoke(sdk, "publish_video", _payload(services=[platform]))
            for _ in range(200):
                if result["status"] != "processing":
                    return result.get("error", "")
                clock[0] += 60
                result = status()
            return "still running"
        except _Killed:  # a killed process does not give its account lock back
            db.execute("INSERT INTO social_account_locks VALUES(?,'gone',?)", (f"main:es:{platform}", clock[0] + 1200))
            db.commit()
            return "The attempt exceeded its 150-second execution budget"

    def publish(platform, pauses=(330, 600, 1800, 3600)):
        """The step with its automatic tries, as the line engine runs it. Returns "" or the last error."""
        error = one_try(platform)
        for pause in pauses:
            if not error or not is_technical_failure(error):
                break
            clock[0] += pause
            error = one_try(platform)
        return error

    yield SimpleNamespace(platforms=platforms, publish=publish, status=status, clock=clock)
    db.close()


@pytest.mark.parametrize("platform,faults", [
    ("youtube", {}),
    ("youtube", {"last chunk": ["unanswered"]}),
    ("youtube", {"last chunk": ["lost"]}),
    ("youtube", {"last chunk": ["error"], "session state": ["refused"]}),
    ("youtube", {"last chunk": ["refused"] * 5 + ["error"]}),
    ("youtube", {"last chunk": ["killed"]}),
    ("youtube", {"chunk": ["killed"]}),
    ("youtube", {"session": ["refused"] * 25}),  # more than the six starts that status checks may make
    ("facebook", {}),
    ("facebook", {"finish": ["unanswered"]}),
    ("facebook", {"finish": ["lost", "lost"]}),
    ("facebook", {"finish": ["error"]}),
    ("facebook", {"finish": ["refused"]}),
    ("facebook", {"finish": ["killed"]}),
    ("facebook", {"file": ["killed"]}),
    ("facebook", {"file": ["refused"] * 25}),
    ("facebook", {"start": ["unanswered"]}),
])
def test_a_disturbed_publication_ends_with_exactly_one_public_post(live, platform, faults):
    live.platforms.faults = {name: list(outcomes) for name, outcomes in faults.items()}

    assert live.publish(platform) == ""
    assert live.platforms.public(platform) == 1


@pytest.mark.parametrize("platform,request_name,first", [("youtube", "chunk", "session"), ("facebook", "file", "start")])
@pytest.mark.parametrize("seconds,uploads", [(1100, 1), (1300, 2)])
def test_an_upload_that_outlives_its_account_lock_makes_nothing_public(live, platform, request_name, first, seconds, uploads):
    """While the upload hangs, a status check of another process comes by: it waits, or it takes the account over."""
    def meanwhile():
        live.clock[0] += seconds
        live.status()

    live.platforms.during[request_name] = meanwhile

    assert live.publish(platform) == ""
    assert (live.platforms.calls.count(first), live.platforms.public(platform)) == (uploads, 1)
