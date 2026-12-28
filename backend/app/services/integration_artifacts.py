"""Provider-neutral artifact materialisation for integration results.

Integrations may return an artifact URL after an asynchronous operation.  The
host turns that explicit artifact into durable managed media before a channel
ever tries to deliver it.  The core does not know whether the artifact is a
video, image, or document; the integration supplies only the URL and media
metadata while the host owns storage, bounds, and tenant/project scope.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

from app.services.platform_services import (
    MediaService, PlatformConflictError, PlatformStore, PlatformValidationError,
)


MAX_ARTIFACT_BYTES = 250_000_000
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")


def _managed_media_root() -> Path:
    return Path(os.getenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", "/app/backend/data/media")).resolve()


def materialize_artifact_bytes(
    *,
    tenant_id: str,
    project_id: str | None,
    origin_url: str,
    body: bytes | bytearray | Path,
    name: str,
    content_type: str,
    integration_id: str = "",
    max_bytes: int = MAX_ARTIFACT_BYTES,
    store: PlatformStore | None = None,
) -> dict[str, Any]:
    """Persist explicitly returned artifact bytes or a streamed staging file.

    Repeated status polls are idempotent by origin URL within the same tenant
    and project.  The media file is atomically written under the configured
    root; an incomplete transfer can never become a platform media record.
    """

    if not origin_url or not isinstance(body, (bytes, bytearray, Path)):
        raise ValueError("An artifact origin and byte body are required.")
    if not 1 <= int(max_bytes) <= MAX_ARTIFACT_BYTES:
        raise ValueError("Artifact size bound is invalid.")
    raw = bytes(body) if isinstance(body, (bytes, bytearray)) else None
    if raw is not None:
        size = len(raw)
    else:
        if body.is_symlink() or not body.is_file():
            raise ValueError("Artifact source file is unavailable.")
        size = body.stat().st_size
    if size > int(max_bytes):
        raise ValueError("Artifact exceeds the configured size bound.")
    media = MediaService(store or PlatformStore(), tenant_id=tenant_id)
    for existing in media.list(project_id=project_id):
        metadata = existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
        if str(metadata.get("origin_url") or "") == origin_url:
            return existing

    root = _managed_media_root()
    root.mkdir(parents=True, exist_ok=True)
    stored_as = f"media-{secrets.token_hex(12)}.stored"
    staging = root / f".{stored_as}.part"
    final = root / stored_as
    digest = hashlib.sha256()
    try:
        with staging.open("xb") as handle:
            if raw is not None:
                handle.write(raw)
                digest.update(raw)
            else:
                copied = 0
                with body.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > int(max_bytes):
                            raise ValueError("Artifact exceeds the configured size bound.")
                        handle.write(chunk)
                        digest.update(chunk)
                if copied != size:
                    raise ValueError("Artifact source changed while being copied.")
            handle.flush()
            os.fsync(handle.fileno())
        staging.replace(final)
        metadata = {
            "transfer": "integration_artifact",
            "mode": "bounded_memory" if raw is not None else "streamed",
            "bytes": size,
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "stored_as": stored_as,
            "storage_kind": "managed_file",
            "origin_url": origin_url,
            "integration_id": str(integration_id or ""),
        }
        try:
            return media.create_managed(
                name=str(name or "artifact")[:255],
                content_type=str(content_type or "application/octet-stream")[:120],
                metadata=metadata,
                project_id=project_id,
            )
        except Exception:
            final.unlink(missing_ok=True)
            raise
    except Exception:
        staging.unlink(missing_ok=True)
        raise


def materialize_artifact_file(
    *,
    tenant_id: str,
    project_id: str | None,
    integration_id: str,
    source_system: str,
    remote_job_id: str,
    manifest_sha256: str,
    artifact_path: str,
    expected_sha256: str,
    expected_bytes: int,
    source_path: Path | str,
    name: str,
    content_type: str,
    store: PlatformStore | None = None,
    max_bytes: int = MAX_ARTIFACT_BYTES,
) -> dict[str, Any]:
    """Stream a verified remote artifact into managed storage exactly once.

    The identity receipt and media row share a single SQLite transaction. Two
    concurrent result polls may stage the same bytes, but only one can create
    the managed row; later callers resolve to that row through the durable
    manifest/path binding.
    """
    from execution_contracts import validate_relative_path

    try:
        normalized_path = validate_relative_path(artifact_path)
    except ValueError as exc:
        raise PlatformValidationError("Executor artifact path is invalid.") from exc
    if (
        not str(tenant_id).strip() or not str(project_id or "").strip()
        or not str(integration_id).strip() or not str(source_system).strip()
        or not str(remote_job_id).strip()
        or not _SHA256_RE.fullmatch(str(manifest_sha256))
        or not _SHA256_RE.fullmatch(str(expected_sha256))
    ):
        raise PlatformValidationError("Executor artifact identity is incomplete or invalid.")
    if not 0 <= int(expected_bytes) <= min(int(max_bytes), MAX_ARTIFACT_BYTES):
        raise PlatformValidationError("Executor artifact exceeds the configured import bound.")
    normalized_type = str(content_type or "application/octet-stream").split(";", 1)[0].strip()
    if len(normalized_type) > 120 or not _CONTENT_TYPE_RE.fullmatch(normalized_type):
        raise PlatformValidationError("Executor artifact content type is invalid.")

    source = Path(source_path)
    if source.is_symlink() or not source.is_file():
        raise PlatformValidationError("Executor artifact staging file is unavailable.")
    root = _managed_media_root()
    root.mkdir(parents=True, exist_ok=True)
    stored_as = f"media-{secrets.token_hex(12)}.stored"
    staging = root / f".{stored_as}.part"
    final = root / stored_as
    digest = hashlib.sha256()
    copied = 0
    try:
        with source.open("rb") as incoming, staging.open("xb") as outgoing:
            os.chmod(staging, 0o600)
            while chunk := incoming.read(1024 * 1024):
                copied += len(chunk)
                if copied > min(int(max_bytes), MAX_ARTIFACT_BYTES):
                    raise PlatformValidationError("Executor artifact exceeds the configured import bound.")
                outgoing.write(chunk)
                digest.update(chunk)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        actual_sha256 = digest.hexdigest()
        if copied != int(expected_bytes) or actual_sha256 != str(expected_sha256):
            raise PlatformValidationError("Executor artifact bytes do not match the immutable manifest.")
        staging.replace(final)
        try:
            directory_fd = os.open(root, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # Some supported filesystems do not allow directory fsync. The
            # file itself was flushed before it became visible.
            pass

        identity = {
            "transfer": "executor_artifact",
            "storage_kind": "managed_file",
            "stored_as": stored_as,
            "bytes": copied,
            "size_bytes": copied,
            "sha256": actual_sha256,
            "integration_id": str(integration_id),
            "artifact_identity": {
                "source_system": str(source_system),
                "remote_job_id": str(remote_job_id),
                "manifest_sha256": str(manifest_sha256),
                "path": normalized_path,
                "sha256": actual_sha256,
                "bytes": copied,
            },
        }
        media_id: str
        reused = False
        platform_store = store or PlatformStore()
        media = MediaService(platform_store, tenant_id=tenant_id)
        with platform_store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT b.artifact_sha256,b.artifact_bytes,b.media_id,m.*
                   FROM integration_artifact_bindings b
                   LEFT JOIN platform_media m ON m.tenant_id=b.tenant_id AND m.id=b.media_id
                   WHERE b.tenant_id=? AND b.project_scope=? AND b.integration_id=?
                     AND b.source_system=? AND b.remote_job_id=?
                     AND b.manifest_sha256=? AND b.artifact_path=?""",
                (
                    str(tenant_id), str(project_id), str(integration_id), str(source_system),
                    str(remote_job_id), str(manifest_sha256), normalized_path,
                ),
            ).fetchone()
            if existing is not None:
                if str(existing["artifact_sha256"]) != actual_sha256 or int(existing["artifact_bytes"]) != copied:
                    db.rollback()
                    raise PlatformConflictError("Executor manifest identity was already imported with different bytes.")
                if existing["id"] is None or existing["deleted_at"] is not None:
                    db.rollback()
                    raise PlatformConflictError("This executor artifact was imported and later deleted.")
                media_id = str(existing["media_id"])
                reused = True
                db.commit()
            else:
                media_id = f"med_{secrets.token_hex(12)}"
                identity["origin_url"] = (
                    f"executor://{source_system}/{remote_job_id}/{manifest_sha256}/{normalized_path}"
                )
                db.execute(
                    """INSERT INTO platform_media
                       (id,tenant_id,project_id,name,url,content_type,metadata_json)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        media_id, str(tenant_id), str(project_id), str(name or Path(normalized_path).name)[:255],
                        f"managed://{media_id}", normalized_type,
                        json.dumps(identity, ensure_ascii=False, sort_keys=True),
                    ),
                )
                db.execute(
                    """INSERT INTO integration_artifact_bindings
                       (tenant_id,project_scope,integration_id,source_system,remote_job_id,
                        manifest_sha256,artifact_path,artifact_sha256,artifact_bytes,media_id)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(tenant_id), str(project_id), str(integration_id), str(source_system),
                        str(remote_job_id), str(manifest_sha256), normalized_path,
                        actual_sha256, copied, media_id,
                    ),
                )
                db.commit()
        if reused:
            final.unlink(missing_ok=True)
        return media.get(media_id)
    except Exception:
        staging.unlink(missing_ok=True)
        final.unlink(missing_ok=True)
        raise


def find_bound_artifact_media(
    *,
    tenant_id: str,
    project_id: str,
    integration_id: str,
    source_system: str,
    remote_job_id: str,
    manifest_sha256: str,
    artifact_path: str,
    expected_sha256: str,
    expected_bytes: int,
    store: PlatformStore | None = None,
) -> dict[str, Any] | None:
    """Resolve an already committed executor import without downloading again."""
    from execution_contracts import validate_relative_path

    try:
        normalized_path = validate_relative_path(artifact_path)
    except ValueError as exc:
        raise PlatformValidationError("Executor artifact path is invalid.") from exc
    if not _SHA256_RE.fullmatch(str(manifest_sha256)) or not _SHA256_RE.fullmatch(str(expected_sha256)):
        raise PlatformValidationError("Executor artifact identity hash is invalid.")
    platform_store = store or PlatformStore()
    with platform_store.connection() as db:
        row = db.execute(
            """SELECT b.artifact_sha256,b.artifact_bytes,b.media_id,m.id,m.deleted_at
               FROM integration_artifact_bindings b
               LEFT JOIN platform_media m ON m.tenant_id=b.tenant_id AND m.id=b.media_id
               WHERE b.tenant_id=? AND b.project_scope=? AND b.integration_id=?
                 AND b.source_system=? AND b.remote_job_id=?
                 AND b.manifest_sha256=? AND b.artifact_path=?""",
            (
                str(tenant_id), str(project_id), str(integration_id), str(source_system),
                str(remote_job_id), str(manifest_sha256), normalized_path,
            ),
        ).fetchone()
    if row is None:
        return None
    if str(row["artifact_sha256"]) != str(expected_sha256) or int(row["artifact_bytes"]) != int(expected_bytes):
        raise PlatformConflictError("Executor manifest identity was already imported with different bytes.")
    if row["id"] is None or row["deleted_at"] is not None:
        raise PlatformConflictError("This executor artifact was imported and later deleted.")
    record = MediaService(platform_store, tenant_id=tenant_id).get(str(row["media_id"]))
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    stored_as = str(metadata.get("stored_as") or "")
    if not stored_as or Path(stored_as).name != stored_as:
        raise PlatformConflictError("The committed executor artifact is missing from managed storage.")
    root = _managed_media_root()
    path = root / stored_as
    if path.is_symlink() or not path.is_file() or path.resolve().parent != root:
        raise PlatformConflictError("The committed executor artifact failed its storage ownership check.")
    if path.stat().st_size != int(expected_bytes):
        raise PlatformConflictError("The committed executor artifact failed its size check.")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != str(expected_sha256):
        raise PlatformConflictError("The committed executor artifact failed its integrity check.")
    return record


def extract_media_refs(value: Any, *, limit: int = 12) -> list[dict[str, Any]]:
    """Extract only explicit media/artifact references from a result document.

    This is deliberately schema-light: future integrations can return
    ``media_refs``, ``artifacts`` or ``artifact_urls`` without a new channel
    adapter.  Arbitrary URLs are ignored so a normal API response cannot turn
    into an unsolicited Telegram attachment.
    """

    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    explicit_keys = {"media_refs", "media", "artifacts", "artifact_urls", "artifact_url", "media_url", "artifact_media_url"}

    def add(candidate: Any, inherited: dict[str, Any] | None = None) -> None:
        if len(refs) >= limit:
            return
        base = dict(inherited or {})
        if isinstance(candidate, str):
            base.setdefault("url", candidate)
        elif isinstance(candidate, dict):
            base.update(candidate)
        else:
            return
        media_id = str(base.get("media_id") or base.get("artifact_media_id") or "").strip()
        url = str(base.get("url") or base.get("media_url") or base.get("artifact_media_url") or "").strip()
        if not media_id and url.startswith("managed://"):
            media_id = url.removeprefix("managed://").split("?", 1)[0].strip()
        if not media_id and not url:
            return
        if url and not (url.startswith("managed://") or url.startswith("https://")) and not media_id:
            return
        key = (media_id, url)
        if key in seen:
            return
        seen.add(key)
        ref: dict[str, Any] = {}
        if media_id:
            ref["media_id"] = media_id
        if url:
            ref["url"] = url
        for key in ("content_type", "name", "caption"):
            if base.get(key):
                ref[key] = str(base[key])
        refs.append(ref)

    def walk(node: Any, inherited: dict[str, Any] | None = None, depth: int = 0) -> None:
        if len(refs) >= limit or depth > 5:
            return
        if isinstance(node, dict):
            for key in explicit_keys:
                if key not in node:
                    continue
                item = node[key]
                if isinstance(item, list):
                    for value_item in item:
                        add(value_item, {k: node.get(k) for k in ("content_type", "name", "caption") if node.get(k)})
                else:
                    add(item, {k: node.get(k) for k in ("content_type", "name", "caption") if node.get(k)})
            if node.get("media_id") or node.get("artifact_media_id"):
                add(node)
            for key, child in node.items():
                if key in explicit_keys or key in {"media_id", "artifact_media_id"}:
                    continue
                if isinstance(child, (dict, list)):
                    walk(child, inherited, depth + 1)
        elif isinstance(node, list):
            for child in node:
                walk(child, inherited, depth + 1)

    walk(value)
    return refs


__all__ = [
    "MAX_ARTIFACT_BYTES", "extract_media_refs", "materialize_artifact_bytes",
    "materialize_artifact_file", "find_bound_artifact_media",
]
