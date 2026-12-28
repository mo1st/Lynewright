from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.services.social.errors import SocialError
from app.services.social.ledger import (
    LOCK_SECONDS,
    DuplicatePublication,
    IllegalTransition,
    LedgerService,
)


@pytest.fixture
def ledger(tmp_path: Path):
    db = sqlite3.connect(tmp_path / "social-ledger.sqlite3", timeout=20)
    LedgerService.ensure_schema(db)
    clock = [1_000.0]
    service = LedgerService(db, now=lambda: clock[0])
    yield db, service, clock
    db.close()


def _prepare(service: LedgerService, **overrides):
    values = {
        "content_id": "content-1",
        "variant_id": "v1",
        "platform": "youtube",
        "account_key": "main:es:youtube",
        "publisher": "direct",
        "media_hash": "a" * 64,
        "metadata_hash": "b" * 64,
    }
    values.update(overrides)
    return service.prepare(**values)


def test_prepare_is_idempotent_and_rejects_a_rerender(ledger) -> None:
    db, service, _clock = ledger
    first = _prepare(service)
    replay = _prepare(service)
    assert first.entry_id == replay.entry_id
    assert db.execute("SELECT COUNT(*) FROM social_ledger").fetchone()[0] == 1
    with pytest.raises(DuplicatePublication):
        _prepare(service, media_hash="c" * 64)
    assert db.execute("SELECT COUNT(*) FROM social_ledger").fetchone()[0] == 1


def test_records_are_separate_by_platform_account_and_locale(ledger) -> None:
    db, service, _clock = ledger
    entries = [
        _prepare(service),
        _prepare(service, platform="facebook", account_key="main:es:facebook"),
        _prepare(service, account_key="other:es:youtube"),
        _prepare(service, account_key="main:en:youtube"),
    ]
    assert len({entry.entry_id for entry in entries}) == 4
    assert db.execute("SELECT COUNT(*) FROM social_ledger").fetchone()[0] == 4


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("prepared", "uploading"), ("prepared", "failed"), ("prepared", "needs_review"),
        ("uploading", "processing"), ("uploading", "publish_requested"), ("uploading", "confirmed"),
        ("uploading", "failed"), ("uploading", "needs_review"), ("uploading", "unknown"),
        ("processing", "publish_requested"), ("processing", "confirmed"),
        ("processing", "failed"), ("processing", "needs_review"), ("processing", "unknown"),
        ("publish_requested", "confirmed"), ("publish_requested", "processing"),
        ("publish_requested", "failed"), ("publish_requested", "needs_review"), ("publish_requested", "unknown"),
        ("unknown", "confirmed"), ("unknown", "processing"), ("unknown", "needs_review"), ("unknown", "failed"),
        ("needs_review", "prepared"), ("needs_review", "processing"), ("needs_review", "confirmed"),
    ],
)
def test_every_allowed_transition_passes(ledger, source: str, target: str) -> None:
    _db, service, _clock = ledger
    paths = {
        "prepared": (),
        "uploading": ("uploading",),
        "processing": ("uploading", "processing"),
        "publish_requested": ("uploading", "processing", "publish_requested"),
        "unknown": ("uploading", "unknown"),
        "needs_review": ("needs_review",),
    }
    entry = _prepare(service, content_id=f"{source}-{target}")
    for state in paths[source]:
        entry = service.transition(entry.entry_id, state)
    if target == "confirmed":
        entry = service.transition(entry.entry_id, target, remote_post_id="remote-1", verified=True)
    else:
        entry = service.transition(entry.entry_id, target)
    assert entry.state == target


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("prepared", "processing"), ("uploading", "confirmed"), ("unknown", "uploading"),
        ("needs_review", "unknown"), ("confirmed", "failed"), ("failed", "prepared"),
    ],
)
def test_forbidden_and_terminal_transitions_are_rejected(ledger, source: str, target: str) -> None:
    _db, service, _clock = ledger
    paths = {
        "prepared": (),
        "uploading": ("uploading",),
        "unknown": ("uploading", "unknown"),
        "needs_review": ("needs_review",),
        "confirmed": ("uploading", "processing", "confirmed"),
        "failed": ("failed",),
    }
    entry = _prepare(service, content_id=f"forbidden-{source}-{target}")
    for state in paths[source]:
        entry = service.transition(
            entry.entry_id, state,
            remote_post_id="remote-1" if state == "confirmed" else None,
            verified=state == "confirmed",
        )
    with pytest.raises(IllegalTransition):
        service.transition(entry.entry_id, target)


def test_confirmed_requires_remote_id_and_verification(ledger) -> None:
    db, service, _clock = ledger
    entry = _prepare(service)
    entry = service.transition(entry.entry_id, "uploading")
    entry = service.transition(entry.entry_id, "processing")
    with pytest.raises(IllegalTransition):
        service.transition(entry.entry_id, "confirmed", remote_post_id="remote-1")
    with pytest.raises(IllegalTransition):
        service.transition(entry.entry_id, "confirmed", verified=True)
    assert service.get(entry.entry_id).state == "processing"
    assert db.execute("SELECT COUNT(*) FROM social_ledger_events WHERE entry_id=?", (entry.entry_id,)).fetchone()[0] == 3


def test_events_record_the_full_state_path_and_attempts_increment(ledger) -> None:
    db, service, _clock = ledger
    entry = _prepare(service)
    entry = service.transition(entry.entry_id, "uploading")
    entry = service.transition(entry.entry_id, "processing")
    entry = service.transition(entry.entry_id, "publish_requested")
    assert service.bump_attempt(entry.entry_id).attempts == 1
    assert service.bump_attempt(entry.entry_id).attempts == 2
    events = db.execute(
        "SELECT from_state,to_state FROM social_ledger_events WHERE entry_id=? ORDER BY rowid", (entry.entry_id,),
    ).fetchall()
    assert events == [(None, "prepared"), ("prepared", "uploading"), ("uploading", "processing"), ("processing", "publish_requested")]
    assert db.execute("SELECT tenant_id FROM social_ledger WHERE entry_id=?", (entry.entry_id,)).fetchone()[0] == "default"


def test_last_error_is_redacted_pending_excludes_terminal_rows_and_events_are_append_only(ledger) -> None:
    db, service, _clock = ledger
    unknown = _prepare(service, content_id="unknown")
    unknown = service.transition(unknown.entry_id, "uploading")
    unknown = service.transition(unknown.entry_id, "unknown")
    failed = _prepare(service, content_id="failed")
    failed = service.transition(failed.entry_id, "failed", error={"code": "media_rejected", "message": "EAAB-secret-value"})
    confirmed = _prepare(service, content_id="confirmed")
    confirmed = service.transition(confirmed.entry_id, "uploading")
    confirmed = service.transition(confirmed.entry_id, "processing")
    service.transition(confirmed.entry_id, "confirmed", remote_post_id="remote-1", verified=True)

    assert service.get(failed.entry_id).last_error == {
        "code": "media_rejected", "message": "[REDACTED:meta token]",
    }
    assert [entry.entry_id for entry in service.pending()] == [unknown.entry_id]
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE social_ledger_events SET detail_json='{}' WHERE entry_id=?", (unknown.entry_id,))
    db.rollback()


@pytest.mark.parametrize("first,second", [("buffer", "direct"), ("direct", "buffer")])
def test_buffer_and_direct_cannot_double_send(ledger, first: str, second: str) -> None:
    _db, service, _clock = ledger
    _prepare(service, publisher=first)
    with pytest.raises(DuplicatePublication):
        _prepare(service, publisher=second)


def test_account_lock_blocks_steals_expired_lease_and_releases_on_error(ledger) -> None:
    db, service, clock = ledger
    with service.lock("main:es:youtube"):
        with pytest.raises(SocialError) as blocked:
            with service.lock("main:es:youtube"):
                pass
        assert blocked.value.code == "rate_limited"
        assert blocked.value.retry_after == LOCK_SECONDS == 1200
        old_holder = db.execute("SELECT holder FROM social_account_locks").fetchone()[0]
        clock[0] += 1201
        with service.lock("main:es:youtube"):
            new_holder = db.execute("SELECT holder FROM social_account_locks").fetchone()[0]
            assert new_holder != old_holder
    assert db.execute("SELECT COUNT(*) FROM social_account_locks").fetchone()[0] == 0

    with pytest.raises(RuntimeError):
        with service.lock("main:es:youtube"):
            raise RuntimeError("publisher failed")
    assert db.execute("SELECT COUNT(*) FROM social_account_locks").fetchone()[0] == 0


def test_a_working_holder_keeps_its_lock_and_a_replaced_one_must_stop(ledger) -> None:
    db, service, clock = ledger
    key, other = "main:es:youtube", LedgerService(db, now=lambda: clock[0])
    with service.lock(key):
        for _ in range(3):
            clock[0] += 1199
            service.renew_lock(key)
        clock[0] += 1199
        with pytest.raises(SocialError):
            with other.lock(key):
                pass
        clock[0] += 2
        service.renew_lock(key)  # run out, but nobody took it
        clock[0] += 1201
        with other.lock(key):
            with pytest.raises(SocialError) as replaced:
                service.renew_lock(key)
            assert (replaced.value.code, replaced.value.retryable) == ("rate_limited", False)
    service.renew_lock(key)  # nothing held, nothing to keep
    assert db.execute("SELECT COUNT(*) FROM social_account_locks").fetchone()[0] == 0


def test_an_error_is_stored_without_a_change_and_cleared_by_progress(ledger) -> None:
    _db, service, clock = ledger
    entry = service.transition(_prepare(service).entry_id, "uploading")
    clock[0] += 60
    stuck = service.record_error(entry.entry_id, {"code": "transient", "message": "EAAB-secret-value"})
    assert (stuck.state, stuck.updated_at) == ("uploading", entry.updated_at)
    assert stuck.last_error == {"code": "transient", "message": "[REDACTED:meta token]"}
    assert service.transition(entry.entry_id, "needs_review").last_error == stuck.last_error
    assert service.transition(entry.entry_id, "processing").last_error is None
    done = service.transition(entry.entry_id, "failed", error={"code": "media_rejected", "message": "no"})
    assert service.record_error(entry.entry_id, {"code": "transient", "message": ""}).last_error == done.last_error


def test_a_running_upload_stores_its_id_until_it_is_forgotten(ledger) -> None:
    _db, service, clock = ledger
    entry = service.transition(_prepare(service).entry_id, "uploading")
    clock[0] += 60
    kept = service.keep_upload(entry.entry_id, "upload-1")
    assert (kept.remote_upload_id, kept.updated_at) == ("upload-1", clock[0])
    assert service.transition(entry.entry_id, "needs_review").remote_upload_id == "upload-1"
    with pytest.raises(IllegalTransition):  # another call changed it: the upload must stop
        service.keep_upload(entry.entry_id, "upload-2")
    assert service.transition(entry.entry_id, "prepared", remote_upload_id="").remote_upload_id is None


def test_other_posts_are_the_ids_of_the_same_account_under_other_entries(ledger) -> None:
    _db, service, _clock = ledger
    entries = [_prepare(service, content_id=name, account_key=key) for name, key in (
        ("video-1", "main:es:youtube"), ("video-2", "main:es:youtube"), ("video-3", "other:en:youtube"))]
    for number, entry in enumerate(entries, 1):
        service.transition(entry.entry_id, "uploading")
        service.transition(entry.entry_id, "processing", remote_upload_id=f"upload-{number}", remote_post_id=f"post-{number}")
    assert service.other_posts(entries[1]) == {"upload-1", "post-1"}
    assert service.other_posts(entries[2]) == frozenset()


def test_starts_are_counted_apart_from_attempts(ledger) -> None:
    _db, service, _clock = ledger
    entry = _prepare(service)
    assert service.starts(entry.entry_id) == 0
    for state in ("uploading", "needs_review", "prepared", "uploading"):
        service.transition(entry.entry_id, state)
        service.bump_attempt(entry.entry_id)
    assert (service.starts(entry.entry_id), service.get(entry.entry_id).attempts) == (2, 4)


def test_concurrent_prepare_creates_one_row(tmp_path: Path) -> None:
    path = tmp_path / "concurrent-ledger.sqlite3"
    with sqlite3.connect(path) as db:
        LedgerService.ensure_schema(db)
    args = {
        "content_id": "content-race", "variant_id": "en-v1", "platform": "facebook",
        "account_key": "main:en:facebook", "publisher": "direct",
        "media_hash": "d" * 64, "metadata_hash": "e" * 64,
    }

    def prepare() -> str:
        with sqlite3.connect(path, timeout=20) as db:
            return LedgerService(db).prepare(**args).entry_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        entry_ids = list(pool.map(lambda _n: prepare(), range(2)))
    assert entry_ids[0] == entry_ids[1]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM social_ledger").fetchone()[0] == 1


def test_find_same_media_ignores_unpublished_meta_containers_but_counts_youtube_uploads():
    import sqlite3
    from app.services.social.ledger import LedgerService
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    LedgerService.ensure_schema(db)
    def row(entry_id, platform, state, upload=None, post=None, content="pub_old"):
        db.execute(
            "INSERT INTO social_ledger(entry_id,content_id,variant_id,platform,account_key,publisher,media_hash,metadata_hash,"
            "idempotency_key,remote_upload_id,remote_post_id,state,attempts,last_error,verified_at,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,NULL,NULL,1,1)",
            (entry_id, content, "v", platform, f"a:es:{platform}", "direct", "h" * 64, "m", entry_id, upload, post, state),
        )
    row("e1", "instagram", "processing", upload="container-1")
    row("e2", "facebook", "failed")
    row("e4", "facebook", "processing", upload="reel-1", content="pub_fb")
    row("e3", "youtube", "processing", upload="https://upload", post="vid-1")
    ledger = LedgerService(db)
    find = lambda platform: ledger.find_same_media(platform=platform, account_key=f"a:es:{platform}", media_hash="h" * 64, exclude_content_id="pub_new")
    assert find("instagram") == []
    assert [entry.entry_id for entry in find("facebook")] == ["e4"]
    assert [entry.entry_id for entry in find("youtube")] == ["e3"]


def test_find_same_media_ignores_uploads_before_the_current_connection():
    import sqlite3
    from app.services.social.ledger import LedgerService
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    LedgerService.ensure_schema(db)
    db.execute(
        "INSERT INTO social_ledger(entry_id,content_id,variant_id,platform,account_key,publisher,media_hash,metadata_hash,"
        "idempotency_key,remote_upload_id,remote_post_id,state,attempts,last_error,verified_at,created_at,updated_at)"
        " VALUES('e1','pub_old','v','youtube','a:es:youtube','direct',?,'m','k1','u','vid',"
        "'processing',0,NULL,NULL,100,100)", ("h" * 64,),
    )
    ledger = LedgerService(db)
    args = dict(platform="youtube", account_key="a:es:youtube", media_hash="h" * 64, exclude_content_id="pub_new")
    assert len(ledger.find_same_media(**args)) == 1
    assert ledger.find_same_media(**args, since=200.0) == []


def test_reviewed_entry_is_confirmed_only_with_a_verified_post(ledger) -> None:
    # An Instagram reel can be live while its entry stays in needs_review.
    _db, service, _clock = ledger
    entry = service.transition(_prepare(service, content_id="reviewed-live").entry_id, "needs_review")
    with pytest.raises(IllegalTransition):
        service.transition(entry.entry_id, "confirmed")
    confirmed = service.transition(entry.entry_id, "confirmed", remote_post_id="ig-1", verified=True)
    assert confirmed.state == "confirmed" and confirmed.remote_post_id == "ig-1"
