"""Streaming access to managed media and short-lived publication links."""
from __future__ import annotations

import hashlib
import io
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Protocol
from urllib.parse import urlsplit


DEFAULT_SIGNED_URL_TTL_SECONDS = 2 * 60 * 60
MAX_SIGNED_URL_TTL_SECONDS = 6 * 60 * 60
MIN_SIGNED_URL_TTL_SECONDS = 1
HASH_CHUNK_BYTES = 1_048_576
_PLATFORMS = {"youtube", "facebook", "instagram", "instagram_cover"}
# Instagram fetches a Reel cover from cover_url and accepts JPEG only, at most 8 MB.
COVER_MAX_BYTES = 8 * 1024 * 1024
_COVER_SOURCE_MAX_BYTES = 20 * 1024 * 1024


class MediaSource(Protocol):
    size: int
    sha256: str
    mime: str

    def open_stream(self) -> BinaryIO: ...


@dataclass(frozen=True)
class _ManagedMediaSource:
    media_id: str
    _path: Path = field(repr=False)
    size: int
    sha256: str
    mime: str

    def open_stream(self) -> BinaryIO:
        return self._path.open("rb")


@dataclass(frozen=True)
class SignedUrl:
    link_id: str
    url: str = field(repr=False)
    expires_at: float


class MediaDelivery:
    """Deliver managed files without staging a second copy.

    cleanup_policy: The orchestrator revokes links only after ledger state leaves
    uploading or processing.
    """

    def __init__(self, media_links_service, media_store, *, now=time.time) -> None:
        self.media_links_service = media_links_service
        self.media_store = media_store
        self.now = now

    def source(self, media_id: str) -> MediaSource:
        from app.services.integration_media_transfer import (
            IntegrationMediaTransferService,
            managed_media_root,
            normalize_media_content_type,
        )

        media = self.media_store.get(str(media_id))
        if type(media) is not dict:
            raise ValueError("Managed media is unavailable.")
        metadata = media.get("metadata") if type(media.get("metadata")) is dict else {}
        stored_as = str(metadata.get("stored_as") or "")
        if not stored_as:
            raise ValueError("Only managed media can be streamed.")
        transfer = IntegrationMediaTransferService(temp_dir=managed_media_root())
        path = transfer.resolve_managed_path(stored_as)
        if not path.is_file():
            raise ValueError("Managed media is unavailable.")

        size = path.stat().st_size
        digest = hashlib.sha256()
        count = 0
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                count += len(chunk)
        if count != size:
            raise ValueError("Managed media changed while its source was being prepared.")

        return _ManagedMediaSource(
            media_id=str(media_id),
            _path=path,
            size=size,
            sha256=digest.hexdigest(),
            mime=normalize_media_content_type(media.get("content_type")),
        )

    def signed_url(
        self,
        media_id: str,
        *,
        purpose: str,
        ttl_seconds: int = DEFAULT_SIGNED_URL_TTL_SECONDS,
        run_id: str = "",
    ) -> SignedUrl:
        if purpose not in _PLATFORMS:
            raise ValueError("purpose must be a supported publishing platform.")
        if type(ttl_seconds) is not int:
            raise ValueError("ttl_seconds must be an integer.")
        ttl_seconds = min(max(ttl_seconds, MIN_SIGNED_URL_TTL_SECONDS), MAX_SIGNED_URL_TTL_SECONDS)

        media = self.media_store.get(str(media_id))
        if type(media) is not dict:
            raise ValueError("Managed media is unavailable.")
        project_id = str(media.get("project_id") or "")
        tenant_id = str(self.media_links_service.tenant_id)
        token = self.media_links_service.issue(
            str(media_id),
            ttl_seconds=ttl_seconds,
            purpose=f"social_publish:{purpose}",
            project_id=project_id,
            run_id=str(run_id or ""),
        )
        try:
            link_id, expires_at = self._issued_link(token, tenant_id)
            url = self.media_links_service.public_url(token, tenant_id=tenant_id)
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError("Social media links must use HTTPS.")
            return SignedUrl(link_id=link_id, url=url, expires_at=expires_at)
        except Exception:
            self.media_links_service.revoke(
                token=token, reason="social_publish_link_setup_failed",
            )
            raise

    def _issued_link(self, token: str, tenant_id: str) -> tuple[str, float]:
        # shortcut: reads the service table for id/expiry; replace when issue() returns link metadata.
        # lookup() would count a local metadata read as a delivery.
        digest = self.media_links_service.token_hash(token)
        with self.media_links_service.store.connection() as db:
            row = db.execute(
                "SELECT id, expires_at FROM platform_media_links WHERE token_hash=? AND tenant_id=?",
                (digest, tenant_id),
            ).fetchone()
        if row is None:
            raise ValueError("Issued media link could not be located.")
        expires_at = self.now() if row[1] is None else float(row[1])
        return str(row[0]), expires_at

    def revoke(self, link_id: str) -> None:
        self.media_links_service.revoke(
            link_id=str(link_id), reason="social_publish_complete",
        )

    def jpeg_cover(self, thumbnail) -> str:
        """Return a managed JPEG copy of a verified PNG/JPEG cover and its media id.

        A JPEG that already fits Instagram's limit is used as is. A PNG is converted
        once per call into a new managed media row next to the source.
        """
        source = self.source(thumbnail.media_id)
        if source.size != thumbnail.bytes or source.sha256 != thumbnail.sha256:
            raise ValueError("Cover image does not match the package.")
        if source.mime == "image/jpeg" and source.size <= COVER_MAX_BYTES:
            return str(thumbnail.media_id)
        if source.mime != "image/png" or source.size > _COVER_SOURCE_MAX_BYTES:
            raise ValueError("Cover image type is not supported.")
        from app.services.safe_image import COVER_FORMATS, open_image

        with source.open_stream() as stream:
            body = stream.read(source.size + 1)
        if len(body) != source.size or hashlib.sha256(body).hexdigest() != source.sha256:
            raise ValueError("Cover image changed while it was read.")
        with open_image(io.BytesIO(body), formats=COVER_FORMATS) as opened:
            image = opened.convert("RGB")
        jpeg = b""
        for quality in (90, 82, 74):
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=quality, optimize=True)
            jpeg = output.getvalue()
            if len(jpeg) <= COVER_MAX_BYTES:
                break
        else:
            raise ValueError("Cover image is too large for Instagram.")

        from app.services.integration_media_transfer import managed_media_root

        media = self.media_store.get(str(thumbnail.media_id))
        stored_as = f"cover_{secrets.token_hex(12)}.stored"
        root = managed_media_root()
        root.mkdir(parents=True, exist_ok=True)
        (root / stored_as).write_bytes(jpeg)
        row = self.media_store.create_managed(
            name="instagram-cover.jpg",
            content_type="image/jpeg",
            metadata={
                "stored_as": stored_as,
                "source": "social_cover",
                "source_media_id": str(thumbnail.media_id),
                "bytes": len(jpeg),
                "sha256": hashlib.sha256(jpeg).hexdigest(),
            },
            project_id=(media.get("project_id") or None) if type(media) is dict else None,
        )
        return str(row["id"])

    def cover_link_issued(self, run_id: str) -> bool:
        """True when an Instagram cover link was issued for this ledger entry."""
        service = self.media_links_service
        with service.store.connection() as db:
            row = db.execute(
                "SELECT 1 FROM platform_media_links WHERE tenant_id=? AND run_id=? AND purpose='social_publish:instagram_cover' LIMIT 1",
                (str(service.tenant_id), str(run_id)),
            ).fetchone()
        return row is not None


__all__ = [
    "DEFAULT_SIGNED_URL_TTL_SECONDS",
    "MAX_SIGNED_URL_TTL_SECONDS",
    "MediaDelivery",
    "MediaSource",
    "SignedUrl",
]
