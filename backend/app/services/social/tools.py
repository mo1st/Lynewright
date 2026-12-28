"""MCP definitions and safe handlers for social account and publishing tools."""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import re
from typing import Any


_OBJECT = {"type": "object", "additionalProperties": False}
_PLATFORMS = ["youtube", "facebook", "instagram"]
_HIDDEN_KEYS = {"credential_ref", "access_token", "refresh_token", "client_secret", "app_secret",
                "session_uri", "signed_url", "url", "video_bytes", "argv", "command"}
_URL = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_WIN_PATH = re.compile(r"(?i)(?<![A-Za-z0-9])(?:[A-Z]:[\\/]|\\\\)[^\s\"'<>|]+")
_POSIX_PATH = re.compile(r"(?<![A-Za-z0-9:])/(?:[^/\s]+/)+[^\s\"'<>]*")


def model_safe(value: Any) -> Any:
    """Remove credentials, URLs, byte payloads, and absolute host paths recursively."""
    if isinstance(value, dict):
        return {str(key): model_safe(item) for key, item in value.items()
                if str(key).casefold() not in _HIDDEN_KEYS}
    if isinstance(value, (list, tuple)):
        return [model_safe(item) for item in value]
    if isinstance(value, bytes):
        return "[omitted bytes]"
    if isinstance(value, str):
        try:
            from app.services.vps_access.redaction import redact_text
            value = redact_text(value)[0]
        except Exception:
            pass
        value = _URL.sub("[REDACTED:url]", value)
        value = _WIN_PATH.sub("[REDACTED:host path]", value)
        return _POSIX_PATH.sub("[REDACTED:host path]", value)
    return value


def _platform_project(actor: Any) -> str:
    allowed = tuple(getattr(actor, "project_ids", ()) or ())
    if len(allowed) == 1:
        return str(allowed[0])
    try:
        from app.services.assistant_tools import _project
        return _project(actor)[1]
    except Exception:
        return ""


_SOCIAL_ADVICE = {
    "token_expiring": "reconnect this account in Settings > Social accounts before it expires.",
    "auth_expired": "reconnect this account in Settings > Social accounts, then try the post again.",
    "permission_missing": "reconnect this account in Settings > Social accounts and accept every permission.",
    "account_challenge": "open the platform's own app, confirm it is you, then try the post again.",
    "quota_exhausted": "the platform's limit for today is used up. Try the post again tomorrow.",
    "media_rejected": "the platform refused the file or its text. It must be changed before a new try.",
    "invalid_request": "the platform refused the request. It must be changed before a new try.",
    "outcome_unknown": "look at the account first: the post may already be public. Try again only if it is not there.",
    "processing_delayed": "nothing now. Lynewright checks it again.",
}


def _social_advice(event: str) -> str:
    return _SOCIAL_ADVICE.get(event.rpartition(".")[2], "ask your assistant for the state of this post before trying again.")


def _notify(runtime: Any, actor: Any, *, event: str, title: str, body: str, dedupe_key: str) -> None:
    project_id = _platform_project(actor)
    if not project_id:
        return
    tenant_id = str(getattr(actor, "tenant_id", "") or "ten_default")
    try:
        from app.services.vps_access.redaction import redact_text
        title, body = redact_text(title)[0], redact_text(body)[0]
        from app.services.notification_gateway import send_notification

        async def deliver() -> None:
            result = send_notification(
                tenant_id=tenant_id, project_id=project_id, event_class=event,
                title=title, body=body, intent="IMMEDIATE", dedupe_key=dedupe_key,
                actor="system",
            )
            if inspect.isawaitable(result):
                await result

        try:
            asyncio.get_running_loop().create_task(deliver())
        except RuntimeError:
            asyncio.run(deliver())
    except Exception:
        return


def _adapters(db: Any) -> dict[str, Any]:
    from app.services.social.accounts import CredentialStore
    from app.services.social.adapters.base import UrllibHttpClient
    from app.services.social.adapters.facebook_reels import FacebookReelsAdapter
    from app.services.social.adapters.instagram_reels import InstagramReelsAdapter
    from app.services.social.adapters.youtube import YouTubeAdapter

    refs = CredentialStore(db)
    http = UrllibHttpClient()
    adapters: dict[str, Any] = {}
    from app.services.social.accounts import app_credential_ref
    youtube_ref = app_credential_ref(db, "youtube")
    meta_ref = app_credential_ref(db, "meta")
    if youtube_ref:
        adapters["youtube"] = YouTubeAdapter(http, refs, client_id_ref=youtube_ref)
    if meta_ref:
        adapters["facebook"] = FacebookReelsAdapter(http, refs, app_secret_ref=meta_ref)
        adapters["instagram"] = InstagramReelsAdapter(http, refs, app_secret_ref=meta_ref)
    return adapters


def _services(runtime: Any, db: Any, actor: Any) -> tuple[Any, Any, Any, Any, Any]:
    from app.services.platform_services import MediaService
    from app.services.tenant_schema import DEFAULT_TENANT_ID
    from app.services.media_links import MediaLinksService
    from app.services.social.accounts import AccountRegistry, CredentialStore
    from app.services.social.ledger import LedgerService
    from app.services.social.media_delivery import MediaDelivery
    from app.services.social.orchestrator import PublishOrchestrator
    from app.services.social.publisher_mode import PublisherMode

    AccountRegistry.ensure_schema(db)
    LedgerService.ensure_schema(db)
    PublisherMode.ensure_schema(db)
    PublishOrchestrator.ensure_schema(db)
    tenant_id = str(getattr(actor, "tenant_id", "") or DEFAULT_TENANT_ID)
    accounts, ledger, modes = AccountRegistry(db), LedgerService(db), PublisherMode(db)
    credentials = CredentialStore(db)
    links = MediaLinksService(runtime.store, tenant_id=tenant_id)
    media_store = MediaService(runtime.store, tenant_id=tenant_id)
    delivery = MediaDelivery(links, media_store)
    adapters = _adapters(db)
    orchestrator = PublishOrchestrator(
        db, ledger, accounts, modes, adapters, delivery,
        alert=lambda **event: _notify(
            runtime, actor, event=event["event"], title="⚠️ A social account or post needs you",
            body=f"What happened: {event['message']}\nWhat to do: {_social_advice(event['event'])}",
            dedupe_key=event["dedupe_key"],
        ),
    )
    return accounts, ledger, modes, credentials, orchestrator


def _account_summary(account: Any) -> dict[str, Any]:
    return {
        "account_key": account.account_key, "provider": account.provider,
        "brand_id": account.brand_id, "locale": account.locale,
        "remote_account_id": account.remote_account_id, "scopes": list(account.scopes),
        "token_expiry": account.token_expiry, "connection_status": account.connection_status,
        "last_verified_at": account.last_verified_at,
    }


def _package_schema() -> dict[str, Any]:
    text = {"type": "string"}
    return _OBJECT | {
        "required": ["brand_id", "locale", "content_id", "variant_id", "video", "metadata", "approved"],
        "properties": {
            "brand_id": text, "locale": text, "content_id": text, "variant_id": text,
            "approved": {"type": "boolean"},
            "thumbnail": _OBJECT | {"required": ["media_id", "sha256", "bytes", "mime"], "properties": {
                "media_id": text, "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "bytes": {"type": "integer", "minimum": 1}, "mime": {"type": "string", "enum": ["image/jpeg", "image/png"]}}},
            "thumbnail_offset_ms": {"type": "integer", "minimum": 0, "maximum": 86400000},
            "video": _OBJECT | {"required": ["media_id", "sha256", "bytes", "mime", "duration_s", "width", "height"],
                "properties": {"media_id": text, "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                    "bytes": {"type": "integer", "minimum": 1}, "mime": text,
                    "duration_s": {"type": "number", "exclusiveMinimum": 0},
                    "width": {"type": "integer", "minimum": 1}, "height": {"type": "integer", "minimum": 1}}},
            "metadata": _OBJECT | {"required": _PLATFORMS, "properties": {
                "youtube": _OBJECT | {"required": ["title", "description", "tags"], "properties": {
                    "title": text, "description": text, "tags": {"type": "array", "items": text},
                    "playlist": {"type": "string", "minLength": 1, "maxLength": 150},
                    "default_language": text, "default_audio_language": text,
                    "category_id": {"type": ["string", "integer"]}, "categoryId": {"type": ["string", "integer"]},
                    "privacy_status": {"type": "string", "enum": ["public", "private", "unlisted"]}}},
                "instagram": _OBJECT | {"required": ["caption"], "properties": {"caption": text}},
                "facebook": _OBJECT | {"required": ["title", "description"], "properties": {"title": text, "description": text}},
            }},
        },
    }


def _register(runtime: Any, name: str, capability: str, description: str, handler: Any,
              schema: dict[str, Any], *, read_only: bool = False, destructive: bool = False,
              risk_class: str | None = None) -> None:
    def safe_handler(actor: Any, args: dict[str, Any]) -> Any:
        try:
            return model_safe(handler(actor, args))
        except Exception as exc:
            message = str(exc)
            try:
                from app.services.vps_access.redaction import redact_text
                message = redact_text(message)[0]
            except Exception:
                pass
            return model_safe({"error": str(getattr(exc, "code", "") or type(exc).__name__), "message": message})

    if risk_class in {None, "READ_ONLY", "SAFE_OPERATION"}:
        from app.services.assistant_tools import _tool
        _tool(runtime, name, capability, description, safe_handler, schema,
              read_only=read_only, destructive=destructive)
        return
    from app.services.tool_models import CoreToolDefinition
    runtime.register_tool(CoreToolDefinition(
        name=name, capability=capability, description=description, handler=safe_handler,
        input_schema=schema, read_only=read_only, destructive=destructive,
        risk_class=risk_class,
    ))


def social_approval_subject(runtime: Any, name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    with runtime.store.connection() as db:
        from app.services.social.accounts import AccountRegistry
        from app.services.social.ledger import LedgerService
        from app.services.social.publisher_mode import PublisherMode
        AccountRegistry.ensure_schema(db)
        LedgerService.ensure_schema(db)
        PublisherMode.ensure_schema(db)
        accounts, ledger, modes = AccountRegistry(db), LedgerService(db), PublisherMode(db)
        if name == "social.publish.now":
            from app.services.social.orchestrator import PublishOrchestrator
            service = PublishOrchestrator(db, ledger, accounts, modes, {}, None)
            subject = service.approval_subject(str(args.get("content_id") or ""), str(args.get("variant_id") or ""))
            return f"social.publish.now:{subject['content_id']}:{subject['variant_id']}", subject
        if name == "social.publish.retry_safe":
            from app.services.social.orchestrator import PublishOrchestrator
            service = PublishOrchestrator(db, ledger, accounts, modes, {}, None)
            entry_id = str(args.get("entry_id") or "")
            return f"social.publish.retry_safe:{entry_id}", service.retry_subject(entry_id)
        if name == "social.accounts.disconnect":
            account = accounts.get(str(args.get("account_key") or ""))
            subject = {"account_key": account.account_key, "provider": account.provider,
                       "remote_account_id": account.remote_account_id,
                       "connection_status": account.connection_status,
                       "credential_ref_hash": hashlib.sha256(account.credential_ref.encode()).hexdigest()}
            return f"social.accounts.disconnect:{account.account_key}", subject
        if name == "social.publisher_mode.set":
            from app.services.social.content_package import metadata_hash
            account = accounts.get(str(args.get("account_key") or ""))
            from app.services.vps_access.redaction import redact_text
            reason = redact_text(str(args.get("reason") or ""))[0]
            mode = str(args.get("mode") or "")
            subject = {"account_key": account.account_key, "provider": account.provider,
                       "remote_account_id": account.remote_account_id, "mode": mode,
                       "current_mode": modes.get(account.account_key),
                       "reason_hash": metadata_hash({"reason": reason})}
            return f"social.publisher_mode:{account.account_key}:{mode}", subject
    raise ValueError("Unknown social approval action.")


def register_social_tools(runtime: Any, *, direct_enabled: bool) -> None:
    """Register social reads always and publication mutations only in direct mode."""
    string = {"type": "string"}
    optional_brand = _OBJECT | {"properties": {"brand_id": {"type": "string", "maxLength": 80}}}

    def accounts_list(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            from app.services.social.accounts import AccountRegistry
            AccountRegistry.ensure_schema(db)
            accounts = AccountRegistry(db).list(brand_id=args.get("brand_id"))
            return model_safe({"accounts": [_account_summary(item) for item in accounts]})

    def connect_status(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        from app.config import get_settings
        public_url = get_settings().public_url.rstrip("/")
        with runtime.store.connection() as db:
            from app.services.social.accounts import AccountRegistry
            AccountRegistry.ensure_schema(db)
            accounts = AccountRegistry(db).list(brand_id=args.get("brand_id"))
            return model_safe({
                "accounts": [_account_summary(item) for item in accounts],
                "operator_steps": [
                    "Open Dashboard → Settings → Social accounts to configure the provider apps and connect accounts.",
                    f"Meta redirect URI: {public_url}/api/social/oauth/meta/callback",
                    f"Google redirect URI: {public_url}/api/social/oauth/youtube/callback",
                ],
            })

    def health(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            from app.services.social.accounts import check_login

            accounts, _, _, _, orchestrator = _services(runtime, db, actor)
            selected = accounts.list(brand_id=args.get("brand_id"))
            results = []
            for account in selected:
                orchestrator._check_expiring(account)
                state = check_login(accounts, orchestrator.adapters.get(account.provider), account)
                results.append({"account": _account_summary(accounts.get(account.account_key)), "health": state})
            return model_safe({"accounts": results})

    def media_preflight(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            _, _, _, _, orchestrator = _services(runtime, db, actor)
            source = orchestrator.delivery.source(str(args["media_id"]))
            if source.sha256 != args["expected_sha256"]:
                return {"ok": False, "problems": ["Media SHA-256 does not match the expected value."], "platform_ok": {}}
            from app.services.social.media_preflight import preflight
            path = getattr(source, "_path", None)
            if path is None:
                return {"ok": False, "problems": ["Managed media could not be inspected."], "platform_ok": {}}
            result = preflight(path, expected_sha256=args["expected_sha256"], platforms=args["platforms"])
            return model_safe({"ok": result.ok, "platform_ok": result.platform_ok,
                               "problems": result.problems, "probe": result.probe})

    def status(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            _, _, _, _, orchestrator = _services(runtime, db, actor)
            return model_safe(orchestrator.status(str(args["content_id"]), args.get("variant_id")))

    def quotas(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            accounts, _, _, _, orchestrator = _services(runtime, db, actor)
            selected = accounts.list(brand_id=args.get("brand_id"))
            output = {}
            for account in selected:
                adapter = orchestrator.adapters.get(account.provider)
                if account.provider == "youtube":
                    output[account.account_key] = {
                        "upload_cost_units": 1, "uploads_per_day_default_limit": 100,
                        "daily_upload_limit_is_separate": True,
                        "provider": adapter.quotas(account) if adapter else {"state": "not_configured"},
                    }
                else:
                    output[account.account_key] = adapter.quotas(account) if adapter else {"state": "not_configured"}
            return model_safe({"accounts": output})

    read_defs = [
        ("social.accounts.list", "social:read", "List connected social accounts without credentials.", accounts_list, optional_brand),
        ("social.accounts.connect_status", "social:read", "Show account connection state and the operator-only OAuth steps.", connect_status, optional_brand),
        ("social.accounts.health", "social:read", "Check connected accounts against their provider without exposing credentials.", health, optional_brand),
        ("social.media.preflight", "social:read", "Check managed video integrity and destination compatibility.", media_preflight,
         _OBJECT | {"required": ["media_id", "expected_sha256", "platforms"], "properties": {
             "media_id": string, "expected_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
             "platforms": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "enum": _PLATFORMS}}}}),
        ("social.publish.status", "social:read", "Read per-platform publication ledger state.", status,
         _OBJECT | {"required": ["content_id"], "properties": {"content_id": string, "variant_id": string}}),
        ("social.quotas.inspect", "social:read", "Inspect provider quotas, including YouTube's separate 100-upload daily default.", quotas, optional_brand),
    ]
    for name, capability, description, handler, schema in read_defs:
        _register(runtime, name, capability, description, handler, schema, read_only=True, risk_class="READ_ONLY")

    if not direct_enabled:
        return

    def prepare(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            from app.services.social.content_package import parse_content_package
            _, _, _, _, orchestrator = _services(runtime, db, actor)
            return model_safe(orchestrator.prepare(parse_content_package(args["package"])))

    def publish_now(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.mcp_human_approval import current_human_approval
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            return {"status": "awaiting_approval"}
        with runtime.store.connection() as db:
            _, _, _, _, orchestrator = _services(runtime, db, actor)
            return model_safe(orchestrator.publish_now(str(args["content_id"]), str(args["variant_id"]), approval=approval))

    def reconcile(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        with runtime.store.connection() as db:
            _, _, _, _, orchestrator = _services(runtime, db, actor)
            return model_safe(orchestrator.reconcile(str(args["entry_id"]) if args.get("entry_id") else None))

    def retry_safe(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.mcp_human_approval import current_human_approval
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            return {"status": "awaiting_approval"}
        with runtime.store.connection() as db:
            _, _, _, _, orchestrator = _services(runtime, db, actor)
            return model_safe(orchestrator.retry_safe(str(args["entry_id"]), approval=approval))

    def disconnect(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.mcp_human_approval import current_human_approval
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            return {"status": "awaiting_approval"}
        scope, subject = social_approval_subject(runtime, "social.accounts.disconnect", args)
        if approval.get("scope") != scope or approval.get("approval_subject") != subject:
            return {"status": "approval_refused", "message": "The account changed while approval was pending."}
        with runtime.store.connection() as db:
            from app.services.social.accounts import AccountRegistry, disconnect_account
            AccountRegistry.ensure_schema(db)
            account = AccountRegistry(db).get(str(args["account_key"]))
            current_subject = {
                "account_key": account.account_key, "provider": account.provider,
                "remote_account_id": account.remote_account_id,
                "connection_status": account.connection_status,
                "credential_ref_hash": hashlib.sha256(account.credential_ref.encode()).hexdigest(),
            }
            if current_subject != subject:
                return {"status": "approval_refused", "message": "The account changed while approval was pending."}
            try:
                disconnect_account(db, account.account_key)
            except RuntimeError as exc:
                if str(exc) != "publication_in_progress":
                    raise
                return {"status": "refused", "reason": "publication_in_progress"}
            return {"status": "disconnected", "account_key": account.account_key}

    def mode_set(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.mcp_human_approval import current_human_approval
        approval = current_human_approval()
        if not approval or approval.get("decision") != "approve":
            return {"status": "awaiting_approval"}
        scope, subject = social_approval_subject(runtime, "social.publisher_mode.set", args)
        if approval.get("scope") != scope or approval.get("approval_subject") != subject:
            return {"status": "approval_refused", "message": "The account mode or reason changed while approval was pending."}
        with runtime.store.connection() as db:
            from app.services.social.accounts import AccountRegistry
            from app.services.social.ledger import LedgerService
            from app.services.social.publisher_mode import PublisherMode
            from app.services.vps_access.redaction import redact_text
            AccountRegistry.ensure_schema(db)
            LedgerService.ensure_schema(db)
            PublisherMode.ensure_schema(db)
            account = AccountRegistry(db).get(str(args["account_key"]))
            current = PublisherMode(db).get(str(args["account_key"]))
            current_reason = redact_text(str(args["reason"]))[0]
            from app.services.social.content_package import metadata_hash
            current_subject = {
                "account_key": account.account_key, "provider": account.provider,
                "remote_account_id": account.remote_account_id, "mode": str(args["mode"]),
                "current_mode": current,
                "reason_hash": metadata_hash({"reason": current_reason}),
            }
            if current_subject != subject:
                return {"status": "approval_refused", "message": "The current publisher mode changed while approval was pending."}
            if str(args["mode"]) == "buffer" and current != "buffer" and any(
                item.account_key == args["account_key"] and item.publisher == "direct" for item in LedgerService(db).pending()
            ):
                return {"status": "refused", "reason": "publication_in_progress"}
            reason = redact_text(str(args["reason"]))[0][:500]
            PublisherMode(db).set(str(args["account_key"]), str(args["mode"]),
                                  actor=str(getattr(actor, "client_id", "operator")), reason=reason)
            return {"status": "updated", "account_key": args["account_key"], "mode": args["mode"]}

    package_schema = _OBJECT | {"required": ["package"], "properties": {"package": _package_schema()}}
    # project_id only picks which project's Telegram reviewer receives the human approval request
    # (social accounts are tenant-wide); omitted = the connection's default project.
    approval_project = {"project_id": {"type": "string", "description": "Optional authorized project whose linked Telegram reviewer receives the approval request. Omit to use the default authorized project."}}
    id_schema = _OBJECT | {"required": ["entry_id"], "properties": {"entry_id": string, **approval_project}}
    publish_schema = _OBJECT | {"required": ["content_id", "variant_id"], "properties": {"content_id": string, "variant_id": string, **approval_project}}
    write_defs = [
        ("social.publish.prepare", "social:publish", "Prepare direct publication. A cover (thumbnail) and a YouTube playlist (metadata.youtube.playlist) are optional; check both before approval.", prepare, package_schema, False, False, "SAFE_OPERATION"),
        ("social.publish.now", "social:publish", "Publish prepared content to direct accounts after exact human approval.", publish_now, publish_schema, False, True, "PUBLICATION"),
        ("social.publish.reconcile", "social:publish", "Reconcile remote provider state before any retry.", reconcile,
         _OBJECT | {"properties": {"entry_id": string}}, False, False, "SAFE_OPERATION"),
        ("social.publish.retry_safe", "social:publish", "Retry one reviewed entry only after reconciliation proves no remote post exists.", retry_safe, id_schema, False, True, "PUBLICATION"),
        ("social.accounts.disconnect", "social:publish", "Disconnect a social account and remove its stored token after human approval.", disconnect,
         _OBJECT | {"required": ["account_key"], "properties": {"account_key": string, **approval_project}}, False, True, "DESTRUCTIVE"),
        ("social.publisher_mode.set", "social:publish", "Change one account between Buffer, direct, or disabled after human approval.", mode_set,
         _OBJECT | {"required": ["account_key", "mode", "reason"], "properties": {
             "account_key": string, "mode": {"type": "string", "enum": ["buffer", "direct", "disabled"]},
             "reason": {"type": "string", "minLength": 1, "maxLength": 500}, **approval_project}}, False, False, "BOUNDED_CONFIG"),
    ]
    for name, capability, description, handler, schema, read_only, destructive, risk in write_defs:
        _register(runtime, name, capability, description, handler, schema,
                  read_only=read_only, destructive=destructive, risk_class=risk)


__all__ = ["model_safe", "register_social_tools", "social_approval_subject"]
