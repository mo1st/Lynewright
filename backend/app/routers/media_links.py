"""Public bearer endpoint for revocable managed-media links."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
import time
from urllib.parse import quote

import anyio
from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from app.services.managed_uploads import (
    HTTPS_MAX_UPLOAD_BYTES, MAX_EXPORT_BYTES, ManagedUploads, _file_identity, file_type_fits,
    write_upload_stream,
)
from app.services.media_links import MediaLinksService, _open_verified_managed
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError, PlatformStore
from app.services.client_address import client_address


router = APIRouter(tags=["media-links"])
logger = logging.getLogger(__name__)
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Media link not found.")


def _rate_limit(token_hash: str, client_ip: str, *, resource: str = "media_link") -> bool:
    from app.services.rate_limiter import RateLimiterUnavailable, get_rate_limiter

    try:
        limiter = get_rate_limiter()
        token_ok = limiter.consume(namespace=f"{resource}_token", key=token_hash, maximum=120, window_seconds=60)
        ip_ok = limiter.consume(namespace=f"{resource}_ip", key=client_ip, maximum=600, window_seconds=60)
    except RateLimiterUnavailable as exc:
        label = "Upload" if resource == "media_upload" else "Media link"
        raise HTTPException(status_code=503, detail=f"{label} service is temporarily unavailable.") from exc
    return token_ok and ip_ok


def _upload_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _content_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    if not raw.isdecimal() or len(raw) > 12:
        raise HTTPException(status_code=400, detail="Upload Content-Length is invalid.")
    return int(raw)


async def _rate_limited_upload(store: PlatformStore, grant: str, request: Request) -> tuple[str, dict]:
    digest = _upload_token_hash(grant)
    try:
        allowed = _rate_limit(digest, client_address(request), resource="media_upload")
    except HTTPException:
        raise
    if not allowed:
        raise HTTPException(status_code=429, detail="Upload rate limit exceeded.")
    row = await asyncio.to_thread(ManagedUploads.lookup_grant, store, grant)
    if row is None:
        raise HTTPException(status_code=404, detail="Upload grant not found.")
    return digest, row


def _grant_http_error(row: dict, *, now: float | None = None) -> HTTPException | None:
    if row["grant_state"] == "revoked":
        return HTTPException(status_code=403, detail="Upload grant was revoked.")
    if row["grant_state"] not in {"issued", "in_progress", "used"}:
        return HTTPException(status_code=403, detail="Upload grant is unavailable.")
    current = time.time() if now is None else now
    if row["grant_expires_at"] <= current or row["expires_at"] <= current:
        return HTTPException(status_code=410, detail="Upload grant has expired.")
    if row["grant_state"] == "in_progress":
        return HTTPException(status_code=409, detail="Upload is already in progress.")
    if row["grant_state"] == "used" and row["state"] != "completed":
        return HTTPException(status_code=409, detail="Upload grant has already been used.")
    return None


async def _fail_upload(service: ManagedUploads, upload_id: str, digest: str) -> None:
    try:
        await asyncio.to_thread(service.fail_https, upload_id, digest)
    except Exception as exc:
        logger.warning("Media upload failure cleanup failed (%s).", type(exc).__name__)


async def _retry_upload(service: ManagedUploads, upload_id: str, digest: str) -> None:
    try:
        await asyncio.shield(asyncio.to_thread(service.retry_https, upload_id, digest))
    except Exception as exc:
        logger.warning("Media upload retry cleanup failed (%s).", type(exc).__name__)


@router.put("/api/media/u/{grant}")
async def put_media_upload(grant: str, request: Request) -> dict:
    store = PlatformStore()
    digest, row = await _rate_limited_upload(store, grant, request)
    unavailable = _grant_http_error(row)
    if unavailable:
        raise unavailable
    expected = int(row["size"])
    content_length = _content_length(request)

    if row["grant_state"] == "used":
        if content_length is not None and content_length != expected:
            raise HTTPException(status_code=409, detail="Upload retry does not match the committed bytes.")
        try:
            size, actual_digest = await write_upload_stream(
                request.stream(), None, expected_bytes=expected, max_bytes=expected,
            )
        except PlatformValidationError:
            raise HTTPException(status_code=409, detail="Upload retry does not match the committed bytes.") from None
        if size != expected or actual_digest != row["sha256"]:
            raise HTTPException(status_code=409, detail="Upload retry does not match the committed bytes.")
        return ManagedUploads._view(row)

    service = ManagedUploads(store, row["tenant_id"], row["project_id"], row["subject"])
    if content_length is not None and (content_length > expected or content_length > HTTPS_MAX_UPLOAD_BYTES):
        raise HTTPException(status_code=413, detail="Upload exceeds its declared size.")
    if content_length is not None and content_length < expected:
        raise HTTPException(status_code=400, detail="Upload size does not match its declaration.")
    try:
        claimed = await asyncio.to_thread(service.claim_grant, digest)
    except PlatformNotFoundError:
        raise HTTPException(status_code=404, detail="Upload grant not found.") from None
    except PlatformConflictError:
        raise HTTPException(status_code=409, detail="Upload grant is unavailable.") from None

    stage, final = service._stage(row["id"]), service._final(row["id"])
    commit_started = False
    terminal_failure = False
    commit_task = None
    try:
        size, actual_digest = await write_upload_stream(
            request.stream(), stage, expected_bytes=expected, max_bytes=HTTPS_MAX_UPLOAD_BYTES,
            progress=lambda received: service.update_https_progress(row["id"], digest, received),
        )
        if claimed["sha256"] and actual_digest != claimed["sha256"]:
            terminal_failure = True
            raise HTTPException(status_code=409, detail="Upload SHA-256 does not match its declaration.")
        if not await asyncio.to_thread(file_type_fits, claimed["content_type"], stage):
            terminal_failure = True
            raise HTTPException(status_code=415, detail="Upload content type does not match its bytes.")
        identity = await asyncio.to_thread(_file_identity, stage)
        if size != expected or identity[2] != expected:
            raise HTTPException(status_code=400, detail="Upload size does not match its declaration.")
        commit_started = True
        commit_task = asyncio.create_task(asyncio.to_thread(service.commit_https, row["id"], digest, actual_digest, identity))
        return await asyncio.shield(commit_task)
    except HTTPException:
        if not (commit_started and not stage.exists() and final.exists()):
            if terminal_failure:
                await _fail_upload(service, row["id"], digest)
            else:
                await _retry_upload(service, row["id"], digest)
        raise
    except PlatformConflictError:
        if not (commit_started and not stage.exists() and final.exists()):
            if commit_started:
                await _fail_upload(service, row["id"], digest)
            else:
                await _retry_upload(service, row["id"], digest)
        raise HTTPException(status_code=409, detail="Upload could not be committed.") from None
    except PlatformValidationError as exc:
        terminal_failure = "exceeds" in str(exc).lower()
        if not (commit_started and not stage.exists() and final.exists()):
            if terminal_failure:
                await _fail_upload(service, row["id"], digest)
            else:
                await _retry_upload(service, row["id"], digest)
        status = 413 if terminal_failure else 400
        detail = "Upload exceeds its declared size." if terminal_failure else "Upload size does not match its declaration."
        raise HTTPException(status_code=status, detail=detail) from None
    except asyncio.CancelledError:
        if commit_task is not None:
            try:
                await asyncio.shield(commit_task)
            except BaseException:
                pass
        if not (commit_started and not stage.exists() and final.exists()):
            await _retry_upload(service, row["id"], digest)
        raise
    except Exception:
        if not (commit_started and not stage.exists() and final.exists()):
            if commit_started:
                await _fail_upload(service, row["id"], digest)
            else:
                await _retry_upload(service, row["id"], digest)
        raise HTTPException(status_code=500, detail="Upload could not be committed.") from None


@router.delete("/api/media/u/{grant}")
async def delete_media_upload(grant: str, request: Request) -> dict:
    store = PlatformStore()
    digest, row = await _rate_limited_upload(store, grant, request)
    if row["grant_state"] == "revoked":
        raise HTTPException(status_code=403, detail="Upload grant was revoked.")
    if row["grant_state"] == "used" or row["state"] == "completed":
        raise HTTPException(status_code=409, detail="A completed upload cannot be cancelled.")
    service = ManagedUploads(store, row["tenant_id"], row["project_id"], row["subject"])
    try:
        return await asyncio.to_thread(service.cancel_from_grant, digest)
    except PlatformNotFoundError:
        raise HTTPException(status_code=404, detail="Upload grant not found.") from None
    except PlatformConflictError:
        raise HTTPException(status_code=409, detail="Upload cannot be cancelled.") from None


def _range_bounds(value: str | None, size: int) -> tuple[int, int] | None:
    if not value:
        return None
    match = _RANGE.fullmatch(value.strip())
    if match is None or "," in value:
        raise ValueError("unsupported range")
    first, last = match.groups()
    if not first and not last:
        raise ValueError("empty range")
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
    else:
        suffix = int(last)
        if suffix <= 0:
            raise ValueError("invalid suffix range")
        start, end = max(0, size - suffix), size - 1
    if start >= size or end < start:
        raise ValueError("unsatisfiable range")
    return start, end


def _content_disposition(name: str, content_type: str) -> str:
    safe_name = Path(str(name or "download")).name.replace("\r", "").replace("\n", "")[:200] or "download"
    inline = content_type.startswith(("image/", "audio/", "video/")) or content_type == "application/pdf"
    return f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(safe_name, safe='')}"


class _DeliveryResponse(StreamingResponse):
    def __init__(self, *args, service, link, expected_bytes: int, complete_transfer: bool, stream=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.stream = stream
        self.service = service
        self.link = link
        self.expected_bytes = expected_bytes
        self.complete_transfer = complete_transfer

    async def __call__(self, scope, receive, send):
        sent = 0
        finished = False

        async def tracked_send(message):
            nonlocal sent, finished
            await send(message)
            if message.get("type") == "http.response.body":
                sent += len(message.get("body", b""))
                if not message.get("more_body", False):
                    finished = True

        args = (str(self.link["id"]), str(self.link.get("project_id") or ""), str(self.link["media_id"]))
        try:
            # SQLite writes are synchronous: keep them off the event loop (each is one short transaction).
            await run_in_threadpool(self.service.record_delivery, *args, "transfer_started")
            await super().__call__(scope, receive, tracked_send)
        finally:
            if self.stream is not None:
                self.stream.close()
            if not finished or sent != self.expected_bytes:
                state = "interrupted"
            elif self.complete_transfer:
                state = "transfer_completed"
            else:
                state = "range_completed"
            try:
                # Shielded so a cancelled request still records its final state.
                with anyio.CancelScope(shield=True):
                    await run_in_threadpool(self.service.record_delivery, *args, state)
            except Exception as exc:
                # Never let a cleanup failure replace the error (or success) already in flight.
                logger.error("media delivery state %s was not recorded: %s", state, type(exc).__name__)


def _serve(token: str, request: Request, *, head: bool, tenant_id: str) -> Response:
    from app.services.integration_media_transfer import normalize_media_content_type

    service = MediaLinksService(PlatformStore(), tenant_id=tenant_id)
    digest = service.token_hash(token)
    client_ip = client_address(request)
    try:
        allowed = _rate_limit(digest, client_ip)
    except HTTPException:
        service._access_record(digest, None, "rate_limiter_unavailable")
        raise
    if not allowed:
        service._access_record(digest, None, "rate_limited")
        raise HTTPException(status_code=429, detail="Media link rate limit exceeded.")
    try:
        # The content digest is verified exactly once per request, when the pinned stream is opened below.
        link = service.lookup(token, verify_content=False)
    except PlatformNotFoundError:
        raise _not_found() from None
    try:
        requested = _range_bounds(request.headers.get("range"), int(link["size"]))
    except ValueError:
        headers = {
            "Content-Range": f"bytes */{int(link['size'])}",
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        raise HTTPException(status_code=416, detail="Range not satisfiable.", headers=headers) from None
    size = int(link["size"])
    status = 206 if requested else 200
    start, end = requested if requested else (0, size - 1)
    length = max(0, end - start + 1)
    media_type = normalize_media_content_type(link.get("content_type"))
    headers = {
        "Content-Type": media_type,
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": _content_disposition(str(link.get("name") or "download"), media_type),
    }
    if requested:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    try:
        recorded_bytes = link["metadata"].get("bytes")
        hash_content = type(recorded_bytes) is not int or recorded_bytes <= MAX_EXPORT_BYTES
        stream = _open_verified_managed(link["raw_path"], link["metadata"], hash_content=hash_content)
    except (OSError, PlatformConflictError):
        raise _not_found() from None
    if head:
        stream.close()
        return Response(status_code=status, headers=headers)

    def chunks():
        stream.seek(start)
        remaining = length
        while remaining:
            chunk = stream.read(min(64 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk

    return _DeliveryResponse(
        chunks(), status_code=status, headers=headers, service=service, link=link,
        expected_bytes=length, complete_transfer=requested is None, stream=stream,
    )


@router.get("/api/media/l/{token}")
def get_media_link(
    token: str, request: Request, tenant_id: str = Query(default="", max_length=256),
) -> Response:
    if not tenant_id:
        raise _not_found()
    try:
        return _serve(token, request, head=False, tenant_id=tenant_id)
    except PlatformValidationError:
        raise _not_found() from None


@router.head("/api/media/l/{token}")
def head_media_link(
    token: str, request: Request, tenant_id: str = Query(default="", max_length=256),
) -> Response:
    if not tenant_id:
        raise _not_found()
    try:
        return _serve(token, request, head=True, tenant_id=tenant_id)
    except PlatformValidationError:
        raise _not_found() from None


__all__ = ["get_media_link", "head_media_link", "router"]
