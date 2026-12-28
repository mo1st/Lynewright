"""Coordinate direct publishing through the shared ledger and provider adapters."""
from __future__ import annotations

import hashlib
import json
import random
import re
import time
from typing import Any, Callable

from app.services.publish_platforms import SETTLE_SECONDS

_PLATFORMS = ("youtube", "facebook", "instagram")
_TERMINAL = {"confirmed", "failed"}
_RESUMABLE = {"uploading", "processing", "publish_requested"}
# Status checks start an entry again at most this often; a repeated publish call always may.
_MAX_STARTS = 6
# The platform said no: nothing was posted, so there is nothing to wait for.
_REFUSED = {"auth_expired", "permission_missing", "account_challenge", "quota_exhausted"}
# Pauses stay well below the life of the account lock.
_LONGEST_PAUSE = 900.0


class PublishOrchestrator:
    def __init__(
        self, db, ledger, accounts, modes, adapters: dict[str, Any], delivery, *,
        now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
        preflight_fn: Callable[..., Any] | None = None,
        alert: Callable[..., Any] | None = None,
    ) -> None:
        self.db, self.ledger, self.accounts, self.modes = db, ledger, accounts, modes
        self.adapters, self.delivery, self.now, self.sleep = adapters, delivery, now, sleep
        self.preflight_fn, self.alert = preflight_fn, alert
        self._signed_links: dict[str, list[str]] = {}
        self.ensure_schema(db)

    @staticmethod
    def ensure_schema(db) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS social_manual_extras (
            entry_id TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
            code TEXT NOT NULL, PRIMARY KEY(entry_id,kind))""")
        db.execute("""CREATE TABLE IF NOT EXISTS social_publish_packages (
            content_id TEXT NOT NULL, variant_id TEXT NOT NULL, package_json TEXT NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY(content_id,variant_id))""")

    @staticmethod
    def _metadata(pkg: Any) -> dict[str, Any]:
        from dataclasses import asdict
        return asdict(pkg.metadata)

    @staticmethod
    def _package_json(pkg: Any) -> str:
        from dataclasses import asdict
        return json.dumps(asdict(pkg), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def _store_package(self, pkg: Any) -> None:
        encoded = self._package_json(pkg)
        with self.db:
            self.db.execute(
                "INSERT INTO social_publish_packages(content_id,variant_id,package_json,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(content_id,variant_id) DO NOTHING",
                (pkg.content_id, pkg.variant_id, encoded, float(self.now())),
            )
            row = self.db.execute(
                "SELECT package_json FROM social_publish_packages WHERE content_id=? AND variant_id=?",
                (pkg.content_id, pkg.variant_id),
            ).fetchone()
            if row is None or str(row[0]) != encoded:
                from app.services.social.errors import SocialError
                raise SocialError("invalid_request", "A prepared content identity cannot be reused with different metadata or media.")

    def _package(self, content_id: str, variant_id: str) -> Any:
        from app.services.social.content_package import parse_content_package
        row = self.db.execute(
            "SELECT package_json FROM social_publish_packages WHERE content_id=? AND variant_id=?",
            (content_id, variant_id),
        ).fetchone()
        if row is None:
            raise ValueError("Prepared social content was not found.")
        return parse_content_package(json.loads(str(row[0])))

    def approval_subject(self, content_id: str, variant_id: str) -> dict[str, Any]:
        from app.services.social.content_package import metadata_hash
        pkg = self._package(content_id, variant_id)
        entries = [
            entry for entry in self.ledger.find(content_id=content_id, variant_id=variant_id)
            if entry.publisher == "direct" and entry.state in _RESUMABLE | {"prepared"}
        ]
        entries.sort(key=lambda entry: (entry.platform, entry.account_key, entry.entry_id))
        return {
            "content_id": content_id,
            "variant_id": variant_id,
            "account_keys": sorted({entry.account_key for entry in entries}),
            "metadata_hash": metadata_hash(self._metadata(pkg)),
            "cover_sha256": pkg.thumbnail.sha256 if pkg.thumbnail else "",
            "thumbnail_offset_ms": pkg.thumbnail_offset_ms,
            "playlist": pkg.metadata.youtube.get("playlist", ""),
            "entries": [{"entry_id": entry.entry_id, "state": entry.state,
                         "idempotency_key": entry.idempotency_key} for entry in entries],
        }

    def retry_subject(self, entry_id: str) -> dict[str, Any]:
        entry = self.ledger.get(entry_id)
        return {
            "entry_id": entry.entry_id, "content_id": entry.content_id,
            "variant_id": entry.variant_id, "account_key": entry.account_key,
            "platform": entry.platform, "state": entry.state,
            "idempotency_key": entry.idempotency_key,
            "media_hash": entry.media_hash, "metadata_hash": entry.metadata_hash,
            "remote_upload_id_hash": hashlib.sha256((entry.remote_upload_id or "").encode()).hexdigest(),
            "remote_post_id": entry.remote_post_id,
        }

    @staticmethod
    def _approved(approval: Any, scope: str, subject: dict[str, Any]) -> bool:
        return (
            isinstance(approval, dict) and approval.get("decision") == "approve"
            and bool(str(approval.get("approved_by") or "").strip())
            and bool(str(approval.get("decision_id") or "").strip())
            and bool(approval.get("approved_at"))
            and approval.get("scope") == scope
            and approval.get("approval_subject") == subject
        )

    def _alert(self, account: Any, event: str, message: str, key: str) -> None:
        if self.alert is None:
            return
        try:
            from app.services.vps_access.redaction import redact_text
            self.alert(account=account, event=event, message=redact_text(message)[0], dedupe_key=key)
        except Exception:
            return

    def _check_expiring(self, account: Any) -> None:
        expiry = getattr(account, "token_expiry", None)
        try:
            if expiry is not None and float(expiry) <= float(self.now()) + 7 * 86400 and not self._renews_itself(account):
                self._alert(account, "social.token_expiring", f"The {account.provider} token for {account.account_key} expires within seven days.",
                            f"social-token-expiry:{account.account_key}:{int(float(expiry))}")
        except (TypeError, ValueError, OverflowError):
            return

    def _renews_itself(self, account: Any) -> bool:
        """Whether the stored login has a refresh token: its access token runs out all the time, and that is normal."""
        from app.services.social.accounts import CredentialStore
        try:
            return bool(CredentialStore(self.db).get(account.credential_ref).get("refresh_token"))
        except Exception:
            return False

    def _accounts_by_platform(self, brand_id: str, locale: str) -> dict[str, Any]:
        """The accounts a post may go to. One marked "needs reconnect" is tried like any other: it fails with
        the real reason instead of being left out without a word, and one that works again just works."""
        return {account.provider: account for account in self.accounts.list(brand_id=brand_id)
                if account.locale == locale and account.connection_status != "disconnected"}

    def prepare(
        self, pkg: Any, *, services: list[str] | tuple[str, ...] | None = None,
        preflight_check: Any | None = None,
    ) -> dict[str, Any]:
        from app.services.social.errors import SocialError
        if not getattr(pkg, "approved", False):
            raise SocialError("invalid_request", "Content must be approved before publishing is prepared.")
        if not all((getattr(pkg, "content_id", ""), getattr(pkg, "variant_id", ""))):
            raise SocialError("invalid_request", "Content identity is required.")
        source = self.delivery.source(pkg.video.media_id)
        if pkg.thumbnail:
            cover = self.delivery.source(pkg.thumbnail.media_id)
            if (cover.size, cover.sha256, cover.mime) != (pkg.thumbnail.bytes, pkg.thumbnail.sha256, pkg.thumbnail.mime):
                raise SocialError("invalid_request", "Cover does not match the approved content package.")
        if int(source.size) != int(pkg.video.bytes) or str(source.sha256) != pkg.video.sha256:
            raise SocialError("invalid_request", "Media does not match the approved content package.")
        media_path = getattr(source, "_path", None)
        if media_path is None:
            raise SocialError("invalid_request", "Managed media could not be inspected.")
        selected = tuple(_PLATFORMS if services is None else services)
        if not selected or not set(selected) <= set(_PLATFORMS):
            raise SocialError("invalid_request", "Choose one or more supported social platforms.")
        check = preflight_check
        if check is None:
            if self.preflight_fn is None:
                from app.services.social.media_preflight import preflight
                check = preflight(media_path, expected_sha256=pkg.video.sha256, platforms=list(selected))
            else:
                check = self.preflight_fn(media_path, expected_sha256=pkg.video.sha256, platforms=list(selected))
        self._store_package(pkg)
        by_platform = self._accounts_by_platform(pkg.brand_id, pkg.locale)
        entries, buffers, disabled, missing, problems = [], [], [], [], []
        for platform in selected:
            account = by_platform.get(platform)
            if account is None:
                missing.append(platform)
                continue
            self._check_expiring(account)
            mode = self.modes.get(account.account_key)
            if mode == "buffer":
                buffers.append({"account_key": account.account_key, "platform": platform, "status": "handled by Buffer"})
                continue
            if mode == "disabled":
                disabled.append({"account_key": account.account_key, "platform": platform, "status": "disabled"})
                continue
            if mode != "direct":
                problems.append({"platform": platform, "error": "unknown_publisher_mode"})
                continue
            if not bool((getattr(check, "platform_ok", {}) or {}).get(platform, False)):
                problems.append({"platform": platform, "error": "preflight_failed"})
                continue
            from app.services.social.content_package import metadata_hash
            try:
                entry = self.ledger.prepare(
                    content_id=pkg.content_id, variant_id=pkg.variant_id, platform=platform,
                    account_key=account.account_key, publisher="direct", media_hash=pkg.video.sha256,
                    metadata_hash=metadata_hash(getattr(pkg.metadata, platform)),
                )
            except Exception as exc:
                from app.services.social.ledger import DuplicatePublication
                if isinstance(exc, DuplicatePublication):
                    problems.append({"platform": platform, "error": "duplicate_publication"})
                    continue
                raise
            entries.append(self._entry_summary(entry))
        return {
            "status": "prepared" if entries else "no_direct_entries",
            "thumbnail_media_id": pkg.thumbnail.media_id if pkg.thumbnail else None,
            "youtube_playlist": pkg.metadata.youtube.get("playlist"),
            "entries": entries, "buffer_accounts": buffers, "disabled_accounts": disabled,
            "missing_platforms": missing, "problems": problems,
            "preflight": {
                "ok": bool(getattr(check, "ok", False)),
                "platform_ok": dict(getattr(check, "platform_ok", {}) or {}),
                "problems": list(getattr(check, "problems", []) or []),
                "probe": dict(getattr(check, "probe", {}) or {}),
            },
        }

    def start_entry(self, entry_id: str, pkg: Any | None = None) -> dict[str, Any]:
        """Start one prepared platform entry without polling its processing state."""
        entry = self.ledger.get(entry_id)
        if entry.state != "prepared":
            return self._entry_summary(entry)
        try:
            with self.ledger.lock(entry.account_key):
                entry = self.ledger.get(entry_id)
                if entry.state != "prepared":
                    return self._entry_summary(entry)
                if self.modes.get(entry.account_key) != "direct":
                    entry = self.ledger.transition(
                        entry_id, "needs_review",
                        error={"code": "publisher_mode_changed", "message": "Publisher mode changed before upload."},
                    )
                    return self._entry_summary(entry) | {"error": "publisher_mode_changed"}
                account = self.accounts.get(entry.account_key)
                adapter = self.adapters.get(entry.platform)
                if adapter is None:
                    from app.services.social.errors import SocialError
                    return self._entry_summary(self._mark_error(
                        entry, SocialError("auth_expired", "The provider adapter is not configured.", provider=entry.platform),
                    ))
                content = pkg or self._package(entry.content_id, entry.variant_id)
                entry = self.ledger.transition(entry_id, "uploading")
                entry = self._start(entry, content, account, adapter)
                return self._entry_summary(entry)
        except Exception as exc:
            current = self.ledger.get(entry_id)
            return self._entry_summary(current) | {"error": type(exc).__name__}

    def resume_entry(self, entry_id: str, pkg: Any, *, again: bool = False) -> dict[str, Any]:
        """Go on with an entry an earlier call left behind, under the same approval.

        The platform is asked first. The entry starts again only when nothing of it is there,
        nothing touched it for a while (a fresh post is not listed at once) and no other call
        works on this account. ``again`` marks a repeated publish call: it may start an entry
        however often it was started, while status checks stop after _MAX_STARTS.
        """
        from app.services.social.errors import SocialError

        entry = self.ledger.get(entry_id)
        if entry.state in _TERMINAL | {"prepared"}:
            return self._entry_summary(entry)
        try:
            with self.ledger.lock(entry.account_key):
                entry = self.ledger.get(entry_id)
                if entry.state == "uploading" and self._settling(entry):
                    return self._entry_summary(entry)
                quiet = not self._settling(entry)
                absent = self._reconcile_one(entry).get("no_remote_post") is True
                entry = self.ledger.get(entry_id)
                if absent and quiet and entry.state == "needs_review" and (
                    again or self.ledger.starts(entry_id) < _MAX_STARTS
                ):
                    self.ledger.transition(entry_id, "prepared", remote_upload_id="")
        except SocialError as exc:
            return self._entry_summary(self.ledger.get(entry_id)) | {"error": exc.code}
        return self.start_entry(entry_id, pkg)

    def _settling(self, entry: Any) -> bool:
        if entry.state == "needs_review" and (entry.last_error or {}).get("code") in _REFUSED:
            return False
        return float(self.now()) - float(entry.updated_at or 0) < SETTLE_SECONDS

    def advance_entry_once(self, entry_id: str) -> dict[str, Any]:
        """Advance one pending entry by exactly one provider status request."""
        from app.services.social.errors import SocialError

        entry = self.ledger.get(entry_id)
        if entry.state not in _RESUMABLE:
            return self._entry_summary(entry)
        try:
            with self.ledger.lock(entry.account_key):
                entry = self.ledger.get(entry_id)
                if entry.state not in _RESUMABLE:
                    return self._entry_summary(entry)
                if self.modes.get(entry.account_key) != "direct":
                    return self._entry_summary(self.ledger.transition(
                        entry_id, "needs_review",
                        error={"code": "publisher_mode_changed", "message": "Publisher mode changed during publication."},
                    )) | {"error": "publisher_mode_changed"}
                account = self.accounts.get(entry.account_key)
                adapter = self.adapters.get(entry.platform)
                if adapter is None:
                    return self._entry_summary(self._mark_error(
                        entry, SocialError("auth_expired", "The provider adapter is not configured.", provider=entry.platform),
                    ))
                step = self._adapter_advance(adapter, entry, account)
                if step.state == "unknown":
                    entry = self._mark_error(
                        self.ledger.get(entry_id),
                        SocialError("outcome_unknown", "Provider status is unknown.", provider=entry.platform),
                    )
                    self._revoke_if_left_processing(entry)
                    return self._entry_summary(entry) | {"error": "outcome_unknown"}
                if step.state == "confirmed" and (not step.remote_post_id or not step.verified):
                    entry = self._mark_error(
                        self.ledger.get(entry_id),
                        SocialError("invalid_request", "Provider confirmation was not verifiable.", provider=entry.platform),
                    )
                    self._revoke_if_left_processing(entry)
                    return self._entry_summary(entry) | {"error": "invalid_confirmation"}
                current = self.ledger.get(entry_id)
                if step.state != current.state:
                    entry = self.ledger.transition(
                        entry_id, step.state, remote_upload_id=step.remote_upload_id,
                        remote_post_id=step.remote_post_id, verified=bool(step.verified),
                    )
                    self._revoke_if_left_processing(entry)
                elif (
                    (step.remote_upload_id and current.remote_upload_id != step.remote_upload_id)
                    or (step.remote_post_id and current.remote_post_id != step.remote_post_id)
                ):
                    return self._entry_summary(current) | {"error": "remote_id_changed_without_ledger_transition"}
                else:
                    entry = current
                return self._entry_summary(entry) | {"detail": dict(step.detail or {})}
        except SocialError as exc:
            current = self._mark_error(self.ledger.get(entry_id), exc)
            self._revoke_if_left_processing(current)
            return self._entry_summary(current) | {"error": exc.code}
        except Exception as exc:
            return self._entry_summary(self.ledger.get(entry_id)) | {"error": type(exc).__name__}

    @staticmethod
    def _entry_summary(entry: Any) -> dict[str, Any]:
        return {
            "entry_id": entry.entry_id, "content_id": entry.content_id,
            "variant_id": entry.variant_id, "platform": entry.platform,
            "account_key": entry.account_key, "publisher": entry.publisher,
            "state": entry.state, "attempts": entry.attempts,
            "remote_post_id": entry.remote_post_id, "verified": entry.verified_at is not None,
        }

    def _extras(self, entry_id):
        return {kind + "_state": {"state": state, "code": code} for kind, state, code in self.db.execute(
            "SELECT kind,state,code FROM social_manual_extras WHERE entry_id=?", (entry_id,))}

    def _queue_extras(self, entry, pkg):
        kinds = ["thumbnail"] if pkg.thumbnail else []
        if entry.platform == "youtube" and pkg.metadata.youtube.get("playlist"):
            kinds.append("playlist")
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO social_manual_extras VALUES(?,?,'pending','awaiting_video')",
                                [(entry.entry_id, kind) for kind in kinds])

    def _finish_manual(self, entry_id, result):
        entry = self.ledger.get(entry_id)
        if entry.state != "confirmed" or entry.publisher != "direct":
            return result
        for kind, method in (("thumbnail", "set_thumbnail"), ("playlist", "add_to_playlist")):
            with self.db:
                claimed = self.db.execute(
                    "UPDATE social_manual_extras SET state='processing',code='result_pending' "
                    "WHERE entry_id=? AND kind=? AND state='pending'", (entry_id, kind)).rowcount
            if not claimed:
                continue
            try:
                pkg = self._package(entry.content_id, entry.variant_id)
                action = getattr(self.adapters[entry.platform], method)
                args = (entry, self.accounts.get(entry.account_key), pkg)
                outcome = action(*args, self.delivery) if kind == "thumbnail" else action(*args)
                state, code = outcome["state"], outcome["code"]
                if state not in ("set", "added", "failed", "skipped") or not re.fullmatch(r"[a-z0-9_]{1,80}", code):
                    raise ValueError("Unexpected provider outcome")
            except Exception:
                state, code = "failed", kind + "_failed"
            with self.db:
                self.db.execute("UPDATE social_manual_extras SET state=?,code=? WHERE entry_id=? AND kind=?",
                                (state, code, entry_id, kind))
            if state in ("failed", "skipped"):
                self._alert_entry(entry, code, f"Video published. Check {kind} on {entry.platform}.")
        return result | self._extras(entry_id)

    def status(self, content_id: str, variant_id: str | None = None) -> dict[str, Any]:
        return {"entries": [{
            "entry_id": entry.entry_id, "content_id": entry.content_id,
            "variant_id": entry.variant_id, "platform": entry.platform,
            "account_key": entry.account_key, "publisher": entry.publisher,
            "media_hash": entry.media_hash, "metadata_hash": entry.metadata_hash,
            "state": entry.state, "attempts": entry.attempts,
            "remote_post_id": entry.remote_post_id, "verified": entry.verified_at is not None,
            "last_error": entry.last_error,
            **self._extras(entry.entry_id),
        } for entry in self.ledger.find(content_id=content_id, variant_id=variant_id)]}

    def publish_now(self, content_id: str, variant_id: str, *, approval: dict[str, Any] | None = None) -> dict[str, Any]:
        scope = f"social.publish.now:{content_id}:{variant_id}"
        subject = self.approval_subject(content_id, variant_id)
        if not approval or approval.get("decision") != "approve":
            return {"status": "awaiting_approval"}
        if not self._approved(approval, scope, subject):
            return {"status": "approval_refused", "message": "The approval no longer matches the prepared content. Prepare it again and request a new approval."}
        pkg = self._package(content_id, variant_id)
        results = []
        for entry in self.ledger.find(content_id=content_id, variant_id=variant_id):
            if entry.publisher != "direct" or entry.state in _TERMINAL or entry.state == "unknown" or entry.state == "needs_review":
                continue
            self._queue_extras(entry, pkg)
            results.append(self._finish_manual(entry.entry_id, self._drive_entry(entry.entry_id, pkg)))
        return {"status": "complete" if all(item["state"] in _TERMINAL for item in results) else "in_progress",
                "entries": results}

    def _drive_entry(self, entry_id: str, pkg: Any) -> dict[str, Any]:
        from app.services.social.errors import SocialError
        try:
            entry = self.ledger.get(entry_id)
            account = self.accounts.get(entry.account_key)
            adapter = self.adapters.get(entry.platform)
            if adapter is None:
                return self._entry_summary(self._mark_error(
                    entry, SocialError("auth_expired", "The provider adapter is not configured.", provider=entry.platform),
                ))
            with self.ledger.lock(entry.account_key):
                entry = self.ledger.get(entry_id)
                if entry.state == "prepared":
                    entry = self.ledger.transition(entry_id, "uploading")
                    entry = self._start(entry, pkg, account, adapter)
                elif entry.state == "uploading":
                    result = self._reconcile_one(entry)
                    entry = self.ledger.get(entry_id)
                    if entry.state == "needs_review" and result.get("no_remote_post"):
                        return self._entry_summary(entry) | {"error": "explicit_retry_required"}
                if entry.state in {"processing", "publish_requested"}:
                    entry = self._advance(entry, account, adapter)
                return self._entry_summary(entry)
        except SocialError as exc:
            current = self._mark_error(self.ledger.get(entry_id), exc)
            return self._entry_summary(current) | {"error": exc.code}
        except Exception as exc:
            current = self.ledger.get(entry_id)
            return self._entry_summary(current) | {"error": type(exc).__name__}

    def _pause_for_retry(self, exc: Any, attempt: int, deadline: float, entry: Any) -> bool:
        if not getattr(exc, "retryable", False) or attempt >= 2:
            return False
        retry_after = getattr(exc, "retry_after", None)
        delay = max(0.0, float(retry_after)) if retry_after is not None else min(30.0, 2.0 ** attempt) * random.uniform(0.75, 1.25)
        remaining = deadline - float(self.now())
        if remaining <= 0 or delay > min(remaining, _LONGEST_PAUSE):
            return False
        self.ledger.renew_lock(entry.account_key)
        self.sleep(delay)
        return True

    def _start(self, entry: Any, pkg: Any, account: Any, adapter: Any) -> Any:
        from app.services.social.errors import SocialError
        deadline = float(self.now()) + (1800 if entry.platform == "instagram" else 900)
        for attempt in range(3):
            self.ledger.renew_lock(entry.account_key)
            self.ledger.bump_attempt(entry.entry_id)
            try:
                result = self._adapter_start(adapter, entry, pkg, account)
                if account.connection_status == "needs_reconnect":
                    self.accounts.record_login(account.account_key, True)
                entry = self.ledger.transition(
                    entry.entry_id, result.state, remote_upload_id=result.remote_upload_id,
                    remote_post_id=result.remote_post_id, verified=bool(result.verified),
                )
                if entry.platform == "instagram":
                    links = [str(result.detail[key]) for key in ("link_id", "cover_link_id") if result.detail.get(key)]
                    if links:
                        self._signed_links[entry.entry_id] = links
                self._revoke_if_left_processing(entry)
                return entry
            except SocialError as exc:
                if exc.code == "outcome_unknown":
                    entry = self._mark_error(self.ledger.get(entry.entry_id), exc)
                    self._revoke_if_left_processing(entry)
                    return entry
                if self._pause_for_retry(exc, attempt, deadline, entry):
                    continue
                # Retries are used up (or the error is final): record it and tell the owner.
                # A retryable code keeps the current state. A refused upload is not online, so
                # its id must not stand in the way of a later one.
                return self._mark_error(self.ledger.get(entry.entry_id), exc, remote_upload_id="")
        return self.ledger.get(entry.entry_id)

    def _adapter_start(self, adapter: Any, entry: Any, pkg: Any, account: Any) -> Any:
        """Let an adapter report its upload id before anything can become public. The id survives a
        lost answer or a stopped process, and a call that lost its account lock goes no further."""
        import inspect
        media = _InstagramMedia(self.delivery) if entry.platform == "instagram" else self.delivery
        if "progress" not in inspect.signature(adapter.start).parameters:
            return adapter.start(entry, pkg, account, media)

        def progress(remote_upload_id: str) -> None:
            self.ledger.renew_lock(entry.account_key)
            self.ledger.keep_upload(entry.entry_id, remote_upload_id)

        return adapter.start(entry, pkg, account, media, progress=progress)

    def _adapter_advance(self, adapter: Any, entry: Any, account: Any) -> Any:
        """Give the adapter the content package when it accepts one (YouTube privacy,
        Instagram finding a post whose publish reply was lost)."""
        import inspect
        options = self._taken(adapter.advance, entry)
        if "pkg" in inspect.signature(adapter.advance).parameters:
            options["pkg"] = self._package(entry.content_id, entry.variant_id)
        return adapter.advance(entry, account, **options)

    def _taken(self, question: Any, entry: Any) -> dict[str, Any]:
        """The ids of the account's other posts, for an adapter that looks for a post by its title:
        a corrected video has the same title as the earlier version."""
        import inspect
        return {"taken": self.ledger.other_posts(entry)} if "taken" in inspect.signature(question).parameters else {}

    def _advance(self, entry: Any, account: Any, adapter: Any) -> Any:
        from app.services.social.errors import SocialError
        deadline = float(self.now()) + (1800 if entry.platform == "instagram" else 900)
        for poll in range(100):
            self.ledger.renew_lock(entry.account_key)
            step = None
            for retry in range(3):
                try:
                    step = self._adapter_advance(adapter, entry, account)
                    break
                except SocialError as exc:
                    if exc.code == "outcome_unknown":
                        entry = self._mark_error(self.ledger.get(entry.entry_id), exc)
                        self._revoke_if_left_processing(entry)
                        return entry
                    if self._pause_for_retry(exc, retry, deadline, entry):
                        continue
                    entry = self._mark_error(self.ledger.get(entry.entry_id), exc)
                    self._revoke_if_left_processing(entry)
                    return entry
            if step is None:
                return self.ledger.get(entry.entry_id)
            if step.state == "unknown":
                from app.services.social.errors import SocialError
                entry = self._mark_error(self.ledger.get(entry.entry_id), SocialError("outcome_unknown", "Provider status is unknown.", provider=entry.platform))
                self._revoke_if_left_processing(entry)
                return entry
            if step.state == "confirmed" and (not step.remote_post_id or not step.verified):
                entry = self._mark_error(self.ledger.get(entry.entry_id), SocialError("invalid_request", "Provider confirmation was not verifiable.", provider=entry.platform))
                self._revoke_if_left_processing(entry)
                return entry
            current = self.ledger.get(entry.entry_id)
            if step.state != current.state:
                entry = self.ledger.transition(
                    entry.entry_id, step.state, remote_upload_id=step.remote_upload_id,
                    remote_post_id=step.remote_post_id, verified=bool(step.verified),
                )
                self._revoke_if_left_processing(entry)
                if step.state not in {"processing", "publish_requested"}:
                    return entry
            else:
                entry = current
            if float(self.now()) >= deadline:
                break
            delay = min(30.0, 2.0 ** min(poll, 5)) * random.uniform(0.75, 1.25)
            self.sleep(min(delay, max(0.0, deadline - float(self.now()))))
        entry = self.ledger.get(entry.entry_id)
        if entry.state in _RESUMABLE:
            # Still not finished when polling stops: the state is kept (reconcile resumes it),
            # but the owner must know the post is delayed.
            self._alert_entry(entry, "processing_delayed",
                              f"{entry.platform} is still processing {entry.content_id}; reconcile will check it again.")
        return entry

    def _mark_error(self, entry: Any, exc: Any, *, remote_upload_id: str | None = None, asked: bool = False) -> Any:
        code = str(getattr(exc, "code", "transient"))
        message = exc.to_safe_dict()["message"] if callable(getattr(exc, "to_safe_dict", None)) else str(exc)
        targets = {
            "auth_expired": "needs_review", "permission_missing": "needs_review",
            "account_challenge": "needs_review", "quota_exhausted": "needs_review",
            "media_rejected": "failed", "invalid_request": "failed", "outcome_unknown": "unknown",
        }
        from app.services.social.ledger import IllegalTransition
        target = targets.get(code, entry.state)
        if asked and code == "invalid_request":
            target = "needs_review"  # A refused question says nothing about the post: never final.
        error = {"code": code, "message": message}
        try:
            if target == entry.state:
                entry = self.ledger.record_error(entry.entry_id, error)
            else:
                entry = self.ledger.transition(entry.entry_id, target, error=error, remote_upload_id=remote_upload_id)
        except IllegalTransition:
            entry = self.ledger.record_error(entry.entry_id, error)
        except Exception:
            entry = self.ledger.get(entry.entry_id)
        if code == "auth_expired" and self.adapters.get(entry.platform) is not None:  # not: "no adapter is set up"
            try:
                self.accounts.record_login(entry.account_key, False)
            except Exception:
                pass
        # Every error the orchestrator records reaches the owner, including retryable codes
        # whose retries ran out (state kept) and final failures (state failed).
        self._alert_entry(entry, code, f"{entry.platform} publication for {entry.content_id} needs attention: {message}")
        return self.ledger.get(entry.entry_id)

    def _alert_entry(self, entry: Any, code: str, message: str) -> None:
        account = None
        try:
            account = self.accounts.get(entry.account_key)
        except Exception:
            pass
        self._alert(account, f"social.publish.{code}", message, f"social-publish:{entry.entry_id}:{code}")

    def _revoke_if_left_processing(self, entry: Any) -> None:
        if entry.platform != "instagram" or entry.state == "processing":
            return
        link_ids = self._signed_links.pop(entry.entry_id, [])
        if not link_ids:
            service = getattr(self.delivery, "media_links_service", None)
            store = getattr(service, "store", None)
            tenant_id = str(getattr(service, "tenant_id", ""))
            if store is not None:
                try:
                    with store.connection() as db:
                        rows = db.execute(
                            "SELECT id FROM platform_media_links WHERE tenant_id=? AND run_id=? AND purpose IN ('social_publish:instagram','social_publish:instagram_cover') AND revoked_at IS NULL",
                            (tenant_id, entry.entry_id),
                        ).fetchall()
                    link_ids = [str(row[0]) for row in rows]
                except Exception:
                    link_ids = []
        for link_id in link_ids:
            try:
                self.delivery.revoke(link_id)
            except Exception:
                continue

    def _reconcile_one(self, entry: Any) -> dict[str, Any]:
        from app.services.social.errors import SocialError
        try:
            pkg = self._package(entry.content_id, entry.variant_id)
            account = self.accounts.get(entry.account_key)
            adapter = self.adapters.get(entry.platform)
            if adapter is None:
                return {"entry_id": entry.entry_id, "state": entry.state, "error": "adapter_unavailable"}
            result = adapter.reconcile(entry, account, pkg, **self._taken(adapter.reconcile, entry))
            current = self.ledger.get(entry.entry_id)
            if result.state == "confirmed" and (not result.remote_post_id or not result.verified):
                raise SocialError("invalid_request", "Provider confirmation was not verifiable.", provider=entry.platform)
            # An empty id says that nothing became of the upload: true once the platform had time to show it.
            upload_id = (result.remote_upload_id or None) if self._settling(current) else result.remote_upload_id
            if result.state != current.state:
                current = self.ledger.transition(
                    entry.entry_id, result.state, remote_upload_id=upload_id,
                    remote_post_id=result.remote_post_id, verified=bool(result.verified),
                )
                self._revoke_if_left_processing(current)
            elif (result.remote_upload_id and current.remote_upload_id != result.remote_upload_id) or (result.remote_post_id and current.remote_post_id != result.remote_post_id):
                return {"entry_id": current.entry_id, "state": current.state, "error": "remote_id_changed_without_ledger_transition"}
            return {"entry_id": current.entry_id, "state": current.state,
                    "no_remote_post": result.state == "needs_review" and not current.remote_post_id
                    and (upload_id == "" or not current.remote_upload_id)}
        except SocialError as exc:
            current = self._mark_error(self.ledger.get(entry.entry_id), exc, asked=True)
            self._revoke_if_left_processing(current)
            return {"entry_id": current.entry_id, "state": current.state, "error": exc.code}
        except Exception as exc:
            return {"entry_id": entry.entry_id, "state": self.ledger.get(entry.entry_id).state, "error": type(exc).__name__}

    def reconcile(self, entry_id: str | None = None) -> dict[str, Any]:
        if entry_id:
            entries = [self.ledger.get(entry_id)]
        else:
            entries = sorted(self.ledger.pending(), key=lambda item: (item.state != "unknown", item.updated_at, item.entry_id))
            pending = self.db.execute(
                "SELECT DISTINCT x.entry_id FROM social_manual_extras x JOIN social_ledger l "
                "ON l.entry_id=x.entry_id WHERE x.state='pending' AND l.state='confirmed'").fetchall()
            entries.extend(self.ledger.get(row[0]) for row in pending)
        results = []
        for entry in entries:
            if entry.state == "confirmed" and self._extras(entry.entry_id):
                results.append(self._finish_manual(entry.entry_id, self._entry_summary(entry)))
                continue
            if entry.state not in _RESUMABLE | {"unknown", "needs_review"} or (
                entry.state == "uploading" and self._settling(entry)  # its upload may still run
            ):
                results.append({"entry_id": entry.entry_id, "state": entry.state, "skipped": True})
                continue
            results.append(self._finish_manual(entry.entry_id, self._reconcile_one(entry)))
        return {"entries": results}

    def retry_safe(self, entry_id: str, *, approval: dict[str, Any] | None = None) -> dict[str, Any]:
        from app.services.social.errors import SocialError
        entry = self.ledger.get(entry_id)
        scope = f"social.publish.retry_safe:{entry_id}"
        subject = self.retry_subject(entry_id)
        if not approval or approval.get("decision") != "approve":
            return {"status": "awaiting_approval"}
        if not self._approved(approval, scope, subject):
            return {"status": "approval_refused", "message": "The entry changed while approval was pending."}
        if entry.state == "failed":
            return {"status": "refused", "entry": self._entry_summary(entry), "reason": "failed_entries_are_terminal"}
        reconciled = self._reconcile_one(entry)
        current = self.ledger.get(entry_id)
        if current.state == "confirmed":
            return {"status": "refused", "entry": self._finish_manual(entry_id, self._entry_summary(current)),
                    "reason": "reconciliation_did_not_prove_absence"}
        if reconciled.get("no_remote_post") is not True or current.remote_post_id:
            return {"status": "refused", "entry": self._entry_summary(current), "reason": "reconciliation_did_not_prove_absence"}
        if current.state == "failed":
            return {"status": "refused", "entry": self._entry_summary(current), "reason": "failed_entries_are_terminal"}
        if current.state != "needs_review":
            return {"status": "refused", "entry": self._entry_summary(current), "reason": "entry_is_not_retryable"}
        current = self.ledger.transition(entry_id, "prepared", remote_upload_id="")
        result = self._finish_manual(entry_id, self._drive_entry(entry_id, self._package(current.content_id, current.variant_id)))
        return {"status": "retried", "entry": result}


class _InstagramMedia:
    """Normalize the prefixed purpose at the adapter boundary."""
    def __init__(self, delivery: Any) -> None:
        self.delivery = delivery

    def source(self, media_id: str) -> Any:
        return self.delivery.source(media_id)

    def revoke(self, link_id: str) -> None:
        self.delivery.revoke(link_id)

    def jpeg_cover(self, thumbnail: Any) -> str:
        return self.delivery.jpeg_cover(thumbnail)

    def signed_url(self, media_id: str, *, purpose: str, ttl_seconds: int, run_id: str) -> Any:
        if purpose == "social_publish:instagram":
            purpose = "instagram"
        return self.delivery.signed_url(media_id, purpose=purpose, ttl_seconds=ttl_seconds, run_id=run_id)


__all__ = ["PublishOrchestrator"]
