from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.social.accounts import AccountRegistry, SocialAccount
from app.services.social.adapters.base import StepResult
from app.services.social.content_package import ContentPackage, PlatformMetadata, VideoRef, metadata_hash
from app.services.social.errors import SocialError
from app.services.social.ledger import LedgerService
from app.services.social.orchestrator import PublishOrchestrator
from app.services.social.publisher_mode import PublisherMode


MEDIA_HASH = "a" * 64


def _package(content_id: str = "content-1") -> ContentPackage:
    return ContentPackage(
        brand_id="main", locale="es", content_id=content_id, variant_id="v1",
        video=VideoRef("media-1", MEDIA_HASH, 17, "video/mp4", 10.0, 1080, 1920),
        metadata=PlatformMetadata(
            youtube={"title": "title", "description": "", "tags": []},
            instagram={"caption": "caption"},
            facebook={"title": "title", "description": "description"},
        ),
        approved=True,
    )


@dataclass
class _Delivery:
    purposes: list[str]
    revoked: list[str]

    def source(self, media_id: str) -> Any:
        assert media_id == "media-1"
        return SimpleNamespace(size=17, sha256=MEDIA_HASH, _path=Path("/managed/media.mp4"))

    def signed_url(self, media_id: str, *, purpose: str, ttl_seconds: int, run_id: str) -> Any:
        self.purposes.append(purpose)
        return SimpleNamespace(link_id="media-link-1", url="https://media.example/signed", expires_at=2000)

    def revoke(self, link_id: str) -> None:
        self.revoked.append(link_id)


class _Adapter:
    def __init__(self, *, start: Any = None, advance: Any = None, reconcile: Any = None) -> None:
        self.start_result = start or StepResult("processing", remote_upload_id="upload-1")
        self.advance_result = advance or StepResult("confirmed", remote_post_id="post-1", verified=True)
        self.reconcile_result = reconcile or StepResult("needs_review")
        self.starts = 0
        self.advances = 0
        self.reconciles = 0

    def start(self, entry: Any, pkg: Any, account: Any, media: Any) -> StepResult:
        self.starts += 1
        if callable(self.start_result):
            return self.start_result(entry, pkg, account, media)
        if isinstance(self.start_result, Exception):
            raise self.start_result
        return self.start_result

    def advance(self, entry: Any, account: Any) -> StepResult:
        self.advances += 1
        return self.advance_result

    def reconcile(self, entry: Any, account: Any, pkg: Any) -> StepResult:
        self.reconciles += 1
        return self.reconcile_result


@pytest.fixture
def harness(tmp_path: Path):
    db = sqlite3.connect(tmp_path / "social.sqlite3", timeout=20)
    AccountRegistry.ensure_schema(db)
    LedgerService.ensure_schema(db)
    PublisherMode.ensure_schema(db)
    accounts, ledger, modes = AccountRegistry(db), LedgerService(db), PublisherMode(db)
    delivery = _Delivery([], [])
    adapters: dict[str, _Adapter] = {}

    def add_accounts(platforms=("youtube", "facebook", "instagram")) -> None:
        for platform in platforms:
            key = f"main:es:{platform}"
            accounts.upsert(SocialAccount(
                account_key=key, provider=platform, brand_id="main", locale="es",
                remote_account_id=f"remote-{platform}", credential_ref=f"cred-{platform}",
                scopes=(), token_expiry=None, connection_status="connected", last_verified_at=None,
            ))
            modes.set(key, "direct", actor="operator", reason="test")
            adapters[platform] = _Adapter()

    def build() -> PublishOrchestrator:
        return PublishOrchestrator(
            db, ledger, accounts, modes, adapters, delivery,
            now=lambda: 1_000.0, sleep=lambda _seconds: None,
            preflight_fn=lambda *_args, **_kwargs: SimpleNamespace(
                ok=True, platform_ok={"youtube": True, "facebook": True, "instagram": True},
                problems=[], probe={},
            ),
        )

    yield db, accounts, ledger, modes, delivery, adapters, add_accounts, build
    db.close()


def _prepare(orchestrator: PublishOrchestrator, pkg: ContentPackage) -> list[dict[str, Any]]:
    return orchestrator.prepare(pkg)["entries"]


def _approval(orchestrator: PublishOrchestrator, content_id: str, variant_id: str) -> dict[str, Any]:
    return {
        "decision": "approve", "approved_by": "operator", "decision_id": "decision-1",
        "approved_at": 1000, "scope": f"social.publish.now:{content_id}:{variant_id}",
        "approval_subject": orchestrator.approval_subject(content_id, variant_id),
    }


def _retry_approval(orchestrator: PublishOrchestrator, entry_id: str) -> dict[str, Any]:
    return {
        "decision": "approve", "approved_by": "operator", "decision_id": "decision-2",
        "approved_at": 1000, "scope": f"social.publish.retry_safe:{entry_id}",
        "approval_subject": orchestrator.retry_subject(entry_id),
    }


def test_manual_approved_cover_and_playlist_once(harness, monkeypatch):
    from dataclasses import replace
    from app.services.social.content_package import ThumbnailRef
    _, _, _, _, delivery, adapters, add, build = harness
    add()
    before = delivery.source
    thumb = ThumbnailRef("cover", "b"*64, 80, "image/jpeg")
    monkeypatch.setattr(delivery, "source", lambda key: SimpleNamespace(
        sha256=thumb.sha256, size=thumb.bytes, mime=thumb.mime) if key == "cover" else before(key))
    seen = []
    def cover(entry, account, pkg, media):
        assert entry.state == "confirmed" and pkg.thumbnail == thumb
        seen.append(entry.platform)
        if entry.platform == "facebook":
            raise RuntimeError("provider unavailable")
        return {"state":"set","code":"custom_image"}
    def playlist(entry, account, pkg):
        assert entry.state == "confirmed"
        seen.append(pkg.metadata.youtube["playlist"])
        return {"state":"added","code":"existing_playlist"}
    for adapter in adapters.values():
        adapter.set_thumbnail = cover
    adapters["youtube"].add_to_playlist = playlist
    p = replace(_package(), thumbnail=thumb)
    p.metadata.youtube["playlist"] = "Weekly reports"
    o = build()
    o.prepare(p)
    assert not seen
    for _ in range(2):
        o.publish_now(p.content_id, p.variant_id, approval=_approval(o, p.content_id, p.variant_id))
    assert sorted(seen) == sorted(["facebook","instagram","youtube","Weekly reports"])
    entries = {v["platform"]:v for v in build().status(p.content_id)["entries"]}
    assert entries["youtube"]["playlist_state"]["state"] == "added"
    assert entries["facebook"]["thumbnail_state"]["state"] == "failed"
    assert all(a.starts == 1 for a in adapters.values())


def test_success_confirms_each_platform_independently(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts()
    orchestrator, pkg = build(), _package()
    assert len(_prepare(orchestrator, pkg)) == 3
    assert len(orchestrator.status(pkg.content_id, pkg.variant_id)["entries"]) == 3

    result = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    assert result["status"] == "complete"
    assert {entry["state"] for entry in result["entries"]} == {"confirmed"}
    assert all(adapter.starts == 1 and adapter.advances == 1 for adapter in adapters.values())
    assert all(entry.remote_upload_id and entry.remote_post_id for entry in ledger.find(content_id=pkg.content_id))


def test_one_platform_failure_does_not_stop_the_others(harness) -> None:
    _db, _accounts, _ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts()
    adapters["facebook"].start_result = SocialError("media_rejected", "invalid media")
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)

    result = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    states = {entry["platform"]: entry["state"] for entry in result["entries"]}
    assert states == {"youtube": "confirmed", "facebook": "failed", "instagram": "confirmed"}
    assert adapters["youtube"].starts == adapters["instagram"].starts == 1


def test_outcome_unknown_is_not_retried(harness) -> None:
    _db, _accounts, _ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    adapters["youtube"].start_result = SocialError("outcome_unknown", "provider response was lost")
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)

    result = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    assert result["entries"][0]["state"] == "unknown"
    assert adapters["youtube"].starts == 1
    assert adapters["youtube"].advances == 0


def test_retryable_start_error_is_bounded_to_three_attempts(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    adapters["youtube"].start_result = SocialError("transient", "try again")
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)

    result = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    entry = ledger.find(content_id=pkg.content_id)[0]
    assert result["status"] == "in_progress"
    assert adapters["youtube"].starts == 3
    assert entry.attempts == 3


def test_reconcile_can_confirm_without_starting_another_upload(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    adapters["youtube"].reconcile_result = StepResult("confirmed", remote_post_id="verified-post", verified=True)
    orchestrator, pkg = build(), _package()
    entry = ledger.prepare(
        content_id=pkg.content_id, variant_id=pkg.variant_id, platform="youtube",
        account_key="main:es:youtube", publisher="direct", media_hash=MEDIA_HASH,
        metadata_hash="b" * 64,
    )
    orchestrator._store_package(pkg)
    entry = ledger.transition(entry.entry_id, "uploading")
    ledger.transition(entry.entry_id, "processing", remote_upload_id="upload-1")

    result = orchestrator.reconcile(entry.entry_id)

    assert result["entries"][0]["state"] == "confirmed"
    assert ledger.get(entry.entry_id).remote_post_id == "verified-post"
    assert adapters["youtube"].starts == 0


def test_buffer_mode_is_skipped_and_existing_buffer_ledger_blocks_direct(harness) -> None:
    _db, _accounts, ledger, modes, _delivery, _adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    pkg, orchestrator = _package(), build()
    modes.set("main:es:youtube", "buffer", actor="operator", reason="stay on Buffer")
    ledger.prepare(
        content_id=pkg.content_id, variant_id=pkg.variant_id, platform="youtube",
        account_key="main:es:youtube", publisher="buffer", media_hash=MEDIA_HASH,
        metadata_hash="b" * 64,
    )

    buffered = orchestrator.prepare(pkg)
    modes.set("main:es:youtube", "direct", actor="operator", reason="test switch")
    direct = orchestrator.prepare(pkg)

    assert buffered["entries"] == []
    assert buffered["buffer_accounts"][0]["status"] == "handled by Buffer"
    assert direct["problems"] == [{"platform": "youtube", "error": "duplicate_publication"}]


def test_publish_now_replay_does_not_start_a_second_publication(harness) -> None:
    _db, _accounts, _ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)
    first = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    replay = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    assert first["entries"][0]["state"] == "confirmed"
    assert replay == {"status": "complete", "entries": []}
    assert adapters["youtube"].starts == 1


def test_publish_and_retry_require_approval(harness) -> None:
    _db, _accounts, _ledger, _modes, _delivery, _adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)

    assert orchestrator.publish_now(pkg.content_id, pkg.variant_id) == {"status": "awaiting_approval"}


def test_publish_approval_is_refused_if_the_subject_changes(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    entry = orchestrator.prepare(pkg)["entries"][0]
    approval = _approval(orchestrator, pkg.content_id, pkg.variant_id)
    ledger.transition(entry["entry_id"], "failed")

    result = orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=approval)

    assert result["status"] == "approval_refused"
    assert adapters["youtube"].starts == 0


def test_prepared_content_identity_cannot_be_reused_with_changed_metadata(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, _adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)
    changed = replace(pkg, metadata=PlatformMetadata(
        youtube={"title": "changed", "description": "", "tags": []},
        instagram={"caption": "caption"},
        facebook={"title": "title", "description": "description"},
    ))

    with pytest.raises(SocialError) as error:
        orchestrator.prepare(changed)

    assert error.value.code == "invalid_request"
    assert orchestrator._package(pkg.content_id, pkg.variant_id).metadata.youtube["title"] == "title"
    assert ledger.find(content_id=pkg.content_id, variant_id=pkg.variant_id)[0].metadata_hash == metadata_hash(
        pkg.metadata.youtube,
    )


def test_instagram_signed_link_is_revoked_after_processing_and_purpose_is_normalized(harness) -> None:
    _db, _accounts, ledger, _modes, delivery, adapters, add_accounts, build = harness
    add_accounts(("instagram",))

    def start(_entry, _pkg, _account, media):
        media.signed_url("media-1", purpose="social_publish:instagram", ttl_seconds=60, run_id="run-1")
        return StepResult("processing", remote_upload_id="container-1", detail={"link_id": "media-link-1"})

    adapters["instagram"].start_result = start
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)
    orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    assert delivery.purposes == ["instagram"]
    assert delivery.revoked == ["media-link-1"]
    assert ledger.find(content_id=pkg.content_id)[0].state == "confirmed"


def test_instagram_cover_link_is_revoked_with_the_video_link(harness) -> None:
    _db, _accounts, ledger, _modes, delivery, adapters, add_accounts, build = harness
    add_accounts(("instagram",))
    adapters["instagram"].start_result = StepResult(
        "processing", remote_upload_id="container-1",
        detail={"link_id": "media-link-1", "cover_link_id": "cover-link-1"},
    )
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)
    orchestrator.publish_now(pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    assert delivery.revoked == ["media-link-1", "cover-link-1"]
    assert ledger.find(content_id=pkg.content_id)[0].state == "confirmed"


def test_retry_safe_requires_absence_and_failed_entries_are_terminal(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    entry = orchestrator.prepare(pkg)["entries"][0]
    ledger.transition(entry["entry_id"], "uploading")
    ledger.transition(entry["entry_id"], "needs_review")

    retried = orchestrator.retry_safe(entry["entry_id"], approval=_retry_approval(orchestrator, entry["entry_id"]))

    assert retried["status"] == "retried"
    assert retried["entry"]["state"] == "confirmed"
    assert adapters["youtube"].reconciles == 1

    failed = ledger.prepare(
        content_id="content-failed", variant_id="v1", platform="youtube",
        account_key="main:es:youtube", publisher="direct", media_hash=MEDIA_HASH,
        metadata_hash="c" * 64,
    )
    ledger.transition(failed.entry_id, "failed")
    adapters["youtube"].reconciles = 0
    refusal = orchestrator.retry_safe(failed.entry_id, approval=_retry_approval(orchestrator, failed.entry_id))

    assert refusal["reason"] == "failed_entries_are_terminal"
    assert adapters["youtube"].reconciles == 0


def _left_behind(harness, *, state: str = "uploading", age: float = 600.0, starts: int = 1,
                 upload_id: str | None = None, error: str = ""):
    """An entry an earlier call left in this state ``age`` seconds ago."""
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    clock = [10_000.0]
    ledger.now = orchestrator.now = lambda: clock[0]
    entry_id = orchestrator.prepare(pkg)["entries"][0]["entry_id"]
    for earlier in ["uploading", "needs_review", "prepared"] * (starts - 1) + ["uploading"]:
        ledger.transition(entry_id, earlier)
        ledger.bump_attempt(entry_id)
    if state != "uploading":
        ledger.transition(entry_id, state, remote_upload_id=upload_id,
                          error={"code": error, "message": "refused"} if error else None,
                          remote_post_id="post-1" if state == "confirmed" else None, verified=state == "confirmed")
    clock[0] += age
    return orchestrator, pkg, entry_id, adapters["youtube"], ledger


@pytest.mark.parametrize("state", ["uploading", "needs_review", "unknown"])
def test_resume_starts_again_what_never_arrived(harness, state) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, state=state)

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.reconciles, adapter.starts, result["state"]) == (1, 1, "processing")


def test_resume_leaves_a_fresh_upload_alone(harness) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, age=299)

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.reconciles, adapter.starts, result["state"]) == (0, 0, "uploading")


def test_resume_does_not_restart_an_entry_changed_a_moment_ago(harness) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, state="needs_review", age=10)

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.starts, result["state"]) == (0, "needs_review")


def test_resume_takes_over_a_post_the_platform_shows(harness) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness)
    adapter.reconcile_result = StepResult("confirmed", remote_post_id="post-9", verified=True)

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.starts, result["state"], result["remote_post_id"]) == (0, "confirmed", "post-9")


def test_resume_does_not_restart_while_the_platform_holds_an_upload(harness) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, state="processing", upload_id="upload-1")

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.starts, result["state"]) == (0, "needs_review")


def test_resume_does_not_restart_when_the_platform_cannot_be_asked(harness) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness)

    def down(*_args):
        raise SocialError("transient", "not now")

    adapter.reconcile = down

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.starts, result["state"]) == (0, "uploading")


@pytest.mark.parametrize("starts,again,expected", [(5, False, 1), (6, False, 0), (6, True, 1), (20, True, 1)])
def test_only_status_checks_give_up_after_six_starts(harness, starts, again, expected) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, starts=starts)

    orchestrator.resume_entry(entry_id, pkg, again=again)

    assert adapter.starts == expected


def test_resume_goes_on_with_a_reviewed_entry_the_platform_shows(harness) -> None:
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, state="needs_review")
    adapter.reconcile_result = StepResult("processing", remote_post_id="post-9")

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.starts, result["state"], result["remote_post_id"]) == (0, "processing", "post-9")


@pytest.mark.parametrize("state", ["unknown", "needs_review"])
@pytest.mark.parametrize("age,starts,kept", [(299, 0, "upload-1"), (301, 1, None)])
def test_an_upload_that_came_to_nothing_is_forgotten_after_the_settle_time(harness, state, age, starts, kept) -> None:
    orchestrator, pkg, entry_id, adapter, ledger = _left_behind(harness, state=state, upload_id="upload-1", age=age)
    adapter.reconcile_result = StepResult("needs_review", remote_upload_id="")
    adapter.start_result = SocialError("outcome_unknown", "lost")

    orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.starts, ledger.get(entry_id).remote_upload_id) == (starts, kept)


@pytest.mark.parametrize("error,starts", [("auth_expired", 1), ("quota_exhausted", 1), ("transient", 0)])
def test_a_refused_upload_starts_again_without_the_settle_time(harness, error, starts) -> None:
    # The owner connects the account again and taps Retry within five minutes.
    orchestrator, pkg, entry_id, adapter, _ledger = _left_behind(harness, state="needs_review", age=60, error=error)

    orchestrator.resume_entry(entry_id, pkg, again=True)

    assert adapter.starts == starts


def test_an_error_that_changes_no_state_is_stored(harness) -> None:
    orchestrator, pkg, entry_id, adapter, ledger = _left_behind(harness)
    adapter.start_result = SocialError("transient", "not now")

    result = orchestrator.resume_entry(entry_id, pkg)

    entry = ledger.get(entry_id)
    assert (adapter.starts, result["state"], entry.last_error["code"]) == (3, "uploading", "transient")


def test_a_refused_question_does_not_end_the_entry(harness) -> None:
    orchestrator, pkg, entry_id, adapter, ledger = _left_behind(harness, state="unknown", upload_id="upload-1")

    def refuse(*_args):
        raise SocialError("invalid_request", "no such object")

    adapter.reconcile = refuse
    orchestrator.resume_entry(entry_id, pkg, again=True)

    entry = ledger.get(entry_id)
    assert (adapter.starts, entry.state, entry.remote_upload_id) == (0, "needs_review", "upload-1")


def test_a_search_by_title_leaves_out_the_other_posts_of_the_account(harness) -> None:
    # A corrected video has the same title as the version published before it.
    class Searching(_Adapter):
        def reconcile(self, entry: Any, account: Any, pkg: Any, taken: frozenset[str] = frozenset()) -> StepResult:
            return StepResult("needs_review") if "post-1" in taken else StepResult("processing", remote_post_id="post-1")

        def advance(self, entry: Any, account: Any, taken: frozenset[str] = frozenset()) -> StepResult:
            return self.reconcile(entry, account, None, taken)

    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    adapters["youtube"] = Searching()
    orchestrator = build()
    old, new, asked = (orchestrator.prepare(_package(name))["entries"][0]["entry_id"] for name in ("old", "new", "asked"))
    ledger.transition(old, "uploading")
    ledger.transition(old, "confirmed", remote_post_id="post-1", verified=True)
    ledger.transition(new, "uploading")
    ledger.transition(new, "unknown")
    ledger.transition(asked, "uploading")
    ledger.transition(asked, "processing", remote_upload_id="upload-3")

    assert orchestrator.reconcile(new)["entries"][0]["state"] == "needs_review"
    assert orchestrator.advance_entry_once(asked)["state"] == "needs_review"


class _ReportingAdapter(_Adapter):
    """Reports its upload id the way the real adapters do."""

    def start(self, entry: Any, pkg: Any, account: Any, media: Any, *, progress: Any = None) -> StepResult:
        self.starts += 1
        self.start_result()
        progress("upload-1")
        self.public = True
        raise SocialError("outcome_unknown", "the answer was lost")


def _reporting(harness, before_the_report: Any):
    *_rest, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    adapter = adapters["youtube"] = _ReportingAdapter()
    adapter.start_result, adapter.public = before_the_report, False
    orchestrator, pkg = build(), _package()
    entry_id = orchestrator.prepare(pkg)["entries"][0]["entry_id"]
    return orchestrator, pkg, entry_id, adapter, ledger


def test_a_lost_answer_leaves_the_reported_upload_id(harness) -> None:
    orchestrator, pkg, entry_id, adapter, ledger = _reporting(harness, lambda: None)

    orchestrator.start_entry(entry_id, pkg)

    entry = ledger.get(entry_id)
    assert adapter.public and (entry.state, entry.remote_upload_id) == ("unknown", "upload-1")


def test_a_call_that_lost_its_account_lock_makes_nothing_public(harness) -> None:
    db = harness[0]
    orchestrator, pkg, entry_id, adapter, ledger = _reporting(
        harness, lambda: db.execute("UPDATE social_account_locks SET holder='other'"))

    orchestrator.start_entry(entry_id, pkg)

    assert (adapter.starts, adapter.public, ledger.get(entry_id).remote_upload_id) == (1, False, None)


def test_publish_now_reports_a_busy_account(harness) -> None:
    _db, _accounts, ledger, _modes, _delivery, adapters, add_accounts, build = harness
    add_accounts(("youtube",))
    orchestrator, pkg = build(), _package()
    _prepare(orchestrator, pkg)

    with ledger.lock("main:es:youtube"):
        result = orchestrator.publish_now(
            pkg.content_id, pkg.variant_id, approval=_approval(orchestrator, pkg.content_id, pkg.variant_id))

    assert (result["status"], result["entries"][0]["error"]) == ("in_progress", "rate_limited")
    assert adapters["youtube"].starts == 0


def test_reconcile_leaves_a_running_upload_alone(harness) -> None:
    orchestrator, _pkg, entry_id, adapter, _ledger = _left_behind(harness, age=60)

    assert orchestrator.reconcile()["entries"] == [{"entry_id": entry_id, "state": "uploading", "skipped": True}]
    assert adapter.reconciles == 0


@pytest.mark.parametrize("state", ["confirmed", "failed"])
def test_resume_leaves_finished_entries_alone(harness, state) -> None:
    orchestrator, pkg, entry_id, adapter, ledger = _left_behind(harness, state="processing")
    ledger.transition(entry_id, state, remote_post_id="post-1", verified=True)

    result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.reconciles, adapter.starts, result["state"]) == (0, 0, state)


def test_resume_leaves_a_busy_account_alone(harness) -> None:
    orchestrator, pkg, entry_id, adapter, ledger = _left_behind(harness)

    with ledger.lock("main:es:youtube"):
        result = orchestrator.resume_entry(entry_id, pkg)

    assert (adapter.reconciles, adapter.starts, result["state"]) == (0, 0, "uploading")
