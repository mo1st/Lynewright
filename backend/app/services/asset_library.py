"""Project-scoped index for assets already stored as managed media."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator
from contextlib import contextmanager

from app.services.integration_media_transfer import IntegrationMediaTransferService, managed_media_root
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore, PlatformValidationError,
)
from app.services.tenant_schema import DEFAULT_TENANT_ID


ASPECT_SQUARE_MIN = 0.9
ASPECT_SQUARE_MAX = 1.1
MAX_HEADER_BYTES = 64 * 1024
MIN_FREE_BYTES_DEFAULT = 5 * 1024 * 1024 * 1024
_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_ALLOWED_LICENSES = {"cc0", "pdm", "by"}
_ALLOWED_VERIFICATIONS = {"verified", "unverified", "rejected"}
_PHASH_RE = re.compile(r"^[0-9a-f]{16}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ASSET_ID_RE = re.compile(r"^ast_[0-9a-f]{24}$")
_VERSION_ID_RE = re.compile(r"^asv_[0-9a-f]{24}$")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}

ASSET_LIBRARY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS asset_items (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL PRIMARY KEY,
    media_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    phash TEXT NULL,
    mime TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    width INTEGER NULL,
    height INTEGER NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','quarantined','retired')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (tenant_id, project_id, sha256),
    CHECK (phash IS NULL OR (length(phash)=16 AND phash NOT GLOB '*[^0-9a-f]*'))
);
CREATE INDEX IF NOT EXISTS asset_items_project_status ON asset_items (tenant_id, project_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS asset_items_project_kind ON asset_items (tenant_id, project_id, kind, width);
CREATE TABLE IF NOT EXISTS asset_versions (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    version_id TEXT NOT NULL PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    parent_version_id TEXT NULL REFERENCES asset_versions(version_id),
    transform TEXT NOT NULL,
    style_profile TEXT NULL,
    media_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS asset_versions_asset ON asset_versions (tenant_id, project_id, asset_id, created_at DESC);
CREATE TABLE IF NOT EXISTS asset_metadata (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL PRIMARY KEY REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    display_title TEXT NOT NULL DEFAULT '',
    title_en TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    entities_json TEXT NOT NULL DEFAULT '[]',
    roles_json TEXT NOT NULL DEFAULT '[]',
    style_json TEXT NOT NULL DEFAULT '{}'
);
CREATE VIRTUAL TABLE IF NOT EXISTS asset_fts USING fts5(
    asset_id UNINDEXED, text_ar_norm, text_en, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS asset_rights (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL PRIMARY KEY REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    source_url TEXT NOT NULL DEFAULT '',
    creator TEXT NOT NULL DEFAULT '',
    license_code TEXT NOT NULL DEFAULT 'unknown',
    license_url TEXT NOT NULL DEFAULT '',
    attribution TEXT NOT NULL DEFAULT '',
    restrictions TEXT NOT NULL DEFAULT '',
    retrieved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    verification TEXT NOT NULL CHECK (verification IN ('verified','unverified','rejected'))
);
CREATE TABLE IF NOT EXISTS asset_reviews (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    review_id TEXT NOT NULL PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES asset_items(asset_id) ON DELETE CASCADE,
    version_id TEXT NULL REFERENCES asset_versions(version_id),
    rubric_version TEXT NOT NULL,
    evaluator TEXT NOT NULL,
    scores_json TEXT NOT NULL DEFAULT '{}',
    hard_failures_json TEXT NOT NULL DEFAULT '[]',
    decision TEXT NOT NULL CHECK (decision IN ('pass','repair','replace','needs_review')),
    human_decision TEXT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS asset_reviews_latest ON asset_reviews (tenant_id, project_id, asset_id, created_at DESC);
CREATE TABLE IF NOT EXISTS asset_usage (
    tenant_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    usage_id TEXT NOT NULL PRIMARY KEY,
    asset_id TEXT NOT NULL REFERENCES asset_items(asset_id),
    version_id TEXT NOT NULL REFERENCES asset_versions(version_id),
    run_id TEXT NOT NULL,
    beat_id TEXT NOT NULL,
    line_id TEXT NOT NULL,
    committed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (run_id, beat_id, version_id)
);
CREATE INDEX IF NOT EXISTS asset_usage_asset ON asset_usage (tenant_id, project_id, asset_id, committed_at DESC);
"""


class DiskHighWaterError(PlatformOperationError):
    code = "disk_high_water"


def normalize_text(value: Any) -> str:
    text = str(value or "").casefold()
    text = "".join(c for c in text if c not in
        "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0653\u0654\u0655\u0656\u0657\u0658\u0659\u065a\u065b\u065c\u065d\u065e\u065f\u0670\u0640")
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه"}))
    return " ".join(word[2:] if word.startswith("ال") and len(word) > 2 else word for word in text.split())


def _tokens(value: Any) -> list[str]:
    return list(dict.fromkeys(m.group(0) for m in _TOKEN_RE.finditer(normalize_text(value))))


def _text(value: Any, *, label: str, maximum: int = 4000, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str) or len(value) > maximum:
        raise PlatformValidationError(f"{label} must be text up to {maximum} characters.")
    return value


def _json_text(value: Any, *, label: str, default: Any) -> str:
    if value is None:
        value = default
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise PlatformValidationError(f"{label} must be JSON serializable.") from exc
    if len(encoded.encode("utf-8")) > MAX_HEADER_BYTES:
        raise PlatformValidationError(f"{label} exceeds the 64 KiB limit.")
    return encoded


def _metadata_values(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PlatformValidationError("Asset metadata must be an object.")
    out = {
        "display_title": _text(value.get("display_title"), label="display_title", maximum=1000),
        "title_en": _text(value.get("title_en"), label="title_en", maximum=1000),
        "description": _text(value.get("description"), label="description", maximum=8000),
        "tags_json": _json_text(value.get("tags"), label="tags", default=[]),
        "entities_json": _json_text(value.get("entities"), label="entities", default=[]),
        "roles_json": _json_text(value.get("roles"), label="roles", default=[]),
        "style_json": _json_text(value.get("style"), label="style", default={}),
        "transform": _text(value.get("transform"), label="transform", maximum=500, default="original"),
        "style_profile": _text(value.get("style_profile"), label="style_profile", maximum=200) or None,
    }
    return out


def _fts_text(metadata: dict[str, Any]) -> tuple[str, str]:
    values = [metadata[k] for k in ("display_title", "title_en", "description", "tags_json", "entities_json", "roles_json", "style_json")]
    combined = " ".join(v for v in values if v)
    return normalize_text(combined), combined.casefold()


def _rights_values(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise PlatformValidationError("Asset rights must be an object.")
    verification = str(value.get("verification") or "unverified").strip().lower()
    if verification not in _ALLOWED_VERIFICATIONS:
        raise PlatformValidationError("Asset rights verification must be verified, unverified, or rejected.")
    return {
        "source_url": _text(value.get("source_url"), label="source_url", maximum=2000),
        "creator": _text(value.get("creator"), label="creator", maximum=1000),
        "license_code": _text(value.get("license_code"), label="license_code", maximum=100),
        "license_url": _text(value.get("license_url"), label="license_url", maximum=2000),
        "attribution": _text(value.get("attribution"), label="attribution", maximum=4000),
        "restrictions": _text(value.get("restrictions"), label="restrictions", maximum=4000),
        "retrieved_at": _text(value.get("retrieved_at"), label="retrieved_at", maximum=80),
        "verification": verification,
    }


def _safe_dimensions(width: int | None, height: int | None) -> tuple[int | None, int | None]:
    return (width, height) if width is not None and height is not None and width > 0 and height > 0 else (None, None)


def header_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Parse dimensions from image headers only; never decode pixels."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None, None
    data = bytes(data[:MAX_HEADER_BYTES])
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            if len(data) < 24 or data[12:16] != b"IHDR":
                return None, None
            return _safe_dimensions(int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
        if data.startswith(b"\xff\xd8"):
            return _jpeg_dimensions(data)
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp_dimensions(data)
        if data.lstrip().startswith(b"<") or data.lstrip().startswith(b"<?xml"):
            return _svg_dimensions(data)
    except (IndexError, OverflowError, UnicodeError, ValueError):
        return None, None
    return None, None


def read_header_dimensions(stream: Any) -> tuple[int | None, int | None]:
    try:
        data = stream.read(MAX_HEADER_BYTES)
    except Exception:
        return None, None
    return header_dimensions(data[:MAX_HEADER_BYTES]) if isinstance(data, bytes) else (None, None)


def _jpeg_dimensions(data: bytes) -> tuple[int | None, int | None]:
    index = 2
    while index < len(data):
        if data[index] != 0xFF:
            return None, None
        while index < len(data) and data[index] == 0xFF:
            index += 1
        if index >= len(data):
            return None, None
        marker = data[index]; index += 1
        if marker == 0xD9:
            return None, None
        if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
            continue
        if index + 2 > len(data):
            return None, None
        length = int.from_bytes(data[index:index + 2], "big")
        end = index + length
        if length < 2 or end > len(data):
            return None, None
        if marker in _SOF_MARKERS:
            if length < 7:
                return None, None
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return _safe_dimensions(width, height)
        if marker == 0xDA:
            return None, None
        index = end
    return None, None


def _webp_dimensions(data: bytes) -> tuple[int | None, int | None]:
    index = 12
    while index + 8 <= len(data):
        kind = data[index:index + 4]
        size = int.from_bytes(data[index + 4:index + 8], "little")
        payload, end = index + 8, index + 8 + size
        if end > len(data):
            return None, None
        if kind == b"VP8X":
            if size < 10: return None, None
            return _safe_dimensions(1 + int.from_bytes(data[payload+4:payload+7], "little"),
                                    1 + int.from_bytes(data[payload+7:payload+10], "little"))
        if kind == b"VP8L":
            if size < 5 or data[payload] != 0x2F: return None, None
            b1,b2,b3,b4 = data[payload+1:payload+5]
            return _safe_dimensions(1+b1+((b2&0x3F)<<8), 1+((b2>>6)&3)+(b3<<2)+((b4&0x0F)<<10))
        if kind == b"VP8 ":
            if size < 10 or data[payload+3:payload+6] != b"\x9d\x01\x2a": return None, None
            return _safe_dimensions(int.from_bytes(data[payload+6:payload+8],"little")&0x3FFF,
                                    int.from_bytes(data[payload+8:payload+10],"little")&0x3FFF)
        index = end + (size & 1)
    return None, None


def _svg_dimensions(data: bytes) -> tuple[int | None, int | None]:
    text = data.decode("utf-8", errors="ignore")
    root = re.search(r"<svg\b([^>]*)>", text, re.I | re.S)
    if not root: return None, None
    attrs = root.group(1)
    # Only unitless or px lengths are pixel sizes; "100%", "10cm", "2em" fall back to viewBox.
    wm = re.search(r"""(?:^|\s)width\s*=\s*["']\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*["']""", attrs, re.I)
    hm = re.search(r"""(?:^|\s)height\s*=\s*["']\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*["']""", attrs, re.I)
    width = int(float(wm.group(1))) if wm else None
    height = int(float(hm.group(1))) if hm else None
    vb = re.search(r"""(?:^|\s)viewBox\s*=\s*["']([^"']+)""", attrs, re.I)
    if vb:
        nums = re.findall(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", vb.group(1))
        if len(nums) == 4:
            width = width or int(float(nums[2]))
            height = height or int(float(nums[3]))
    return _safe_dimensions(width, height)


def _required_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise PlatformValidationError(f"{label} is required and must be at most 200 characters.")
    return value.strip()


def _bounded_id(value: Any, label: str) -> str:
    return _required_id(value, label)


def _validate_asset_id(value: Any) -> str:
    if not isinstance(value, str) or not _ASSET_ID_RE.fullmatch(value):
        raise PlatformValidationError("asset_id is invalid.")
    return value


def _validate_version_id(value: Any) -> str:
    if not isinstance(value, str) or not _VERSION_ID_RE.fullmatch(value):
        raise PlatformValidationError("version_id is invalid.")
    return value


def _validate_phash(value: Any) -> str:
    if not isinstance(value, str) or not _PHASH_RE.fullmatch(value):
        raise PlatformValidationError("phash must contain exactly 16 lower-case hexadecimal characters.")
    return value


def _excluded_hashes(value: Any) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set, frozenset)):
        raise PlatformValidationError("exclude_sha256 must be a list of SHA-256 values.")
    hashes = list(value)
    if len(hashes) > 1000 or any(not isinstance(x, str) or not _SHA256_RE.fullmatch(x) for x in hashes):
        raise PlatformValidationError("exclude_sha256 contains an invalid SHA-256 value.")
    return list(dict.fromkeys(hashes))


def _decode_metadata(value: dict[str, Any]) -> dict[str, Any]:
    result = {k: value.pop(k, "") for k in ("display_title", "title_en", "description")}
    for name, default in (("tags", "[]"), ("entities", "[]"), ("roles", "[]"), ("style", "{}")):
        result[name] = json.loads(value.pop(f"{name}_json", default) or default)
    return result


def _decode_rights(value: dict[str, Any]) -> dict[str, Any]:
    return {k: value.pop(k, "") for k in
            ("source_url","creator","license_code","license_url","attribution","restrictions","retrieved_at","verification")
            if k in value}


class AssetLibrary:
    def __init__(
        self, store: PlatformStore | None = None, tenant_id: str = DEFAULT_TENANT_ID, *,
        media_root: Path | str | None = None, disk_usage: Callable[[Any], Any] | None = None,
    ) -> None:
        self.store = store or PlatformStore()
        self.tenant_id = str(tenant_id)
        self.media_root = Path(media_root).resolve() if media_root is not None else managed_media_root()
        self._disk_usage = disk_usage or shutil.disk_usage
        try:
            self.min_free_bytes = max(0, int(os.getenv("LYNEWRIGHT_ASSET_LIBRARY_MIN_FREE_BYTES", str(MIN_FREE_BYTES_DEFAULT))))
        except ValueError as exc:
            raise PlatformValidationError("LYNEWRIGHT_ASSET_LIBRARY_MIN_FREE_BYTES must be an integer.") from exc

    @staticmethod
    def ensure_schema(db: sqlite3.Connection) -> None:
        db.execute("PRAGMA foreign_keys=ON")
        expected = {"asset_items", "asset_items_project_status", "asset_items_project_kind", "asset_versions", "asset_versions_asset",
                    "asset_metadata", "asset_fts", "asset_rights", "asset_reviews", "asset_reviews_latest", "asset_usage", "asset_usage_asset"}
        found = {str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE name IN (" + ",".join("?" for _ in expected) + ")", tuple(expected)).fetchall()}
        if not expected.issubset(found):
            db.executescript(ASSET_LIBRARY_SCHEMA_SQL)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self.store.connection() as db:
            self.ensure_schema(db)
            yield db

    def _check_disk_space(self) -> None:
        candidate = self.media_root
        while not candidate.exists() and candidate.parent != candidate:
            candidate = candidate.parent
        try:
            free = int(self._disk_usage(candidate).free)
        except OSError as exc:
            raise DiskHighWaterError("disk_high_water: unable to confirm free space on the managed media volume.") from exc
        if free < self.min_free_bytes:
            raise DiskHighWaterError(f"disk_high_water: managed media volume is below the configured {self.min_free_bytes}-byte free-space threshold.")

    def _media_details(self, project_id: str, media_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT id,project_id,name,content_type,metadata_json FROM platform_media WHERE tenant_id=? AND id=? AND deleted_at IS NULL",
                (self.tenant_id, media_id),
            ).fetchone()
        if row is None or str(row["project_id"] or "") != project_id:
            raise PlatformNotFoundError("Managed media was not found in this project.")
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError) as exc:
            raise PlatformValidationError("Managed media metadata is invalid.") from exc
        sha, size, stored_as = metadata.get("sha256"), metadata.get("bytes"), metadata.get("stored_as")
        if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
            raise PlatformValidationError("Managed media has no valid platform SHA-256.")
        if type(size) is not int or size < 0:
            raise PlatformValidationError("Managed media has no valid platform byte count.")
        if not isinstance(stored_as, str) or not stored_as or Path(stored_as).name != stored_as:
            raise PlatformValidationError("Only existing managed media can be ingested.")
        raw_path = self.media_root / stored_as
        if raw_path.is_symlink():
            raise PlatformValidationError("Managed media path must not be a symbolic link.")
        path = IntegrationMediaTransferService(temp_dir=self.media_root).resolve_managed_path(stored_as)
        if not path.is_file():
            raise PlatformNotFoundError("Managed media bytes were not found.")
        if path.stat().st_size != size:
            raise PlatformConflictError("Managed media size differs from its platform record.")
        with path.open("rb") as stream:
            width, height = read_header_dimensions(stream)
        return {
            "sha256": sha, "bytes": size,
            "mime": str(row["content_type"] or "application/octet-stream").split(";",1)[0].strip().lower(),
            "width": width, "height": height, "media_id": media_id,
        }

    def ingest(
        self, project_id: str, media_id: str, *, rights: dict[str, Any], metadata: dict[str, Any],
        kind: str, idempotency_key: str, phash: str | None = None,
    ) -> dict[str, Any]:
        project_id, media_id = _required_id(project_id, "project_id"), _required_id(media_id, "media_id")
        if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind): raise PlatformValidationError("Unsupported asset kind.")
        _bounded_id(idempotency_key, "idempotency_key")
        if phash is not None: phash = _validate_phash(phash)
        rv, mv = _rights_values(rights), _metadata_values(metadata)
        self._check_disk_space()
        media = self._media_details(project_id, media_id)
        text_ar, text_en = _fts_text(mv)
        status = "active" if rv["license_code"].lower() in _ALLOWED_LICENSES and rv["verification"] == "verified" else "quarantined"
        created, version_id, near = False, None, []
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                found = db.execute(
                    "SELECT asset_id,phash FROM asset_items WHERE tenant_id=? AND project_id=? AND sha256=?",
                    (self.tenant_id, project_id, media["sha256"]),
                ).fetchone()
                if found:
                    asset_id = str(found["asset_id"])
                    prior_hash = str(found["phash"] or "")
                    if phash and prior_hash and prior_hash != phash:
                        raise PlatformConflictError("The exact duplicate already has a different perceptual hash.")
                    if phash:
                        if not prior_hash:
                            db.execute("UPDATE asset_items SET phash=? WHERE tenant_id=? AND project_id=? AND asset_id=?",
                                       (phash,self.tenant_id,project_id,asset_id))
                        near = self._find_near_duplicates(db,project_id,asset_id,phash)
                    version_id = self._record_variant_if_new(db, project_id, asset_id, media, mv)
                else:
                    asset_id, version_id = f"ast_{uuid.uuid4().hex[:24]}", f"asv_{uuid.uuid4().hex[:24]}"
                    db.execute(
                        """INSERT INTO asset_items
                        (tenant_id,project_id,asset_id,media_id,sha256,phash,mime,bytes,width,height,kind,status)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (self.tenant_id,project_id,asset_id,media_id,media["sha256"],phash,media["mime"],media["bytes"],
                         media["width"],media["height"],kind,status),
                    )
                    db.execute(
                        """INSERT INTO asset_versions
                        (tenant_id,project_id,version_id,asset_id,parent_version_id,transform,style_profile,media_id,sha256)
                        VALUES (?,?,?,?,NULL,?,?,?,?)""",
                        (self.tenant_id,project_id,version_id,asset_id,mv["transform"],mv["style_profile"],media_id,media["sha256"]),
                    )
                    db.execute(
                        """INSERT INTO asset_metadata
                        (tenant_id,project_id,asset_id,display_title,title_en,description,tags_json,entities_json,roles_json,style_json)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (self.tenant_id,project_id,asset_id,mv["display_title"],mv["title_en"],mv["description"],
                         mv["tags_json"],mv["entities_json"],mv["roles_json"],mv["style_json"]),
                    )
                    db.execute(
                        """INSERT INTO asset_rights
                        (tenant_id,project_id,asset_id,source_url,creator,license_code,license_url,attribution,restrictions,retrieved_at,verification)
                        VALUES (?,?,?,?,?,?,?,?,?,COALESCE(?,CURRENT_TIMESTAMP),?)""",
                        (self.tenant_id,project_id,asset_id,rv["source_url"],rv["creator"],rv["license_code"],rv["license_url"],
                         rv["attribution"],rv["restrictions"],rv["retrieved_at"] or None,rv["verification"]),
                    )
                    db.execute("INSERT INTO asset_fts(asset_id,text_ar_norm,text_en) VALUES (?,?,?)",(asset_id,text_ar,text_en))
                    created = True
                    if phash: near = self._find_near_duplicates(db,project_id,asset_id,phash)
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return {"asset_id":asset_id,"created":created,"version_id":version_id,"near_duplicates":near}

    def _record_variant_if_new(self, db: sqlite3.Connection, project_id: str, asset_id: str,
                               media: dict[str, Any], metadata: dict[str, Any]) -> str | None:
        tenant = self.tenant_id
        found = db.execute(
            "SELECT version_id FROM asset_versions WHERE tenant_id=? AND project_id=? AND asset_id=? AND transform=?",
            (tenant,project_id,asset_id,metadata["transform"]),
        ).fetchone()
        if found: return None
        parent = db.execute(
            "SELECT version_id FROM asset_versions WHERE tenant_id=? AND project_id=? AND asset_id=? ORDER BY created_at DESC,version_id DESC LIMIT 1",
            (tenant,project_id,asset_id),
        ).fetchone()
        version_id = f"asv_{uuid.uuid4().hex[:24]}"
        db.execute(
            """INSERT INTO asset_versions
            (tenant_id,project_id,version_id,asset_id,parent_version_id,transform,style_profile,media_id,sha256)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (tenant,project_id,version_id,asset_id,str(parent["version_id"]) if parent else None,
             metadata["transform"],metadata["style_profile"],media["media_id"],media["sha256"]),
        )
        return version_id

    def search(
        self, project_id: str, query: str, *, kind: str | None = None, style_profile: str | None = None,
        min_width: int | None = None, aspect: str | None = None, exclude_sha256: Any = (), limit: int = 20,
        include_unverified: bool = False,
    ) -> list[dict[str, Any]]:
        project_id = _required_id(project_id,"project_id")
        if not isinstance(query,str) or len(query)>1000: raise PlatformValidationError("query must be text up to 1,000 characters.")
        if aspect is not None and (not isinstance(aspect, str) or aspect not in {"portrait","square","landscape"}): raise PlatformValidationError("aspect must be portrait, square, or landscape.")
        if kind is not None and (not isinstance(kind, str) or not _KIND_RE.fullmatch(kind)): raise PlatformValidationError("Unsupported asset kind.")
        if style_profile is not None: style_profile = _text(style_profile,label="style_profile",maximum=200)
        if min_width is not None and (type(min_width) is not int or min_width<0): raise PlatformValidationError("min_width must be a non-negative integer.")
        if type(limit) is not int or not 1<=limit<=100: raise PlatformValidationError("limit must be an integer from 1 to 100.")
        if type(include_unverified) is not bool: raise PlatformValidationError("include_unverified must be a boolean.")
        excluded = _excluded_hashes(exclude_sha256)
        terms = _tokens(query)
        if not terms: return []
        match = " OR ".join('"'+term.replace('"','""')+'"' for term in terms[:24])
        clauses = ["asset_fts MATCH ?","i.tenant_id=?","i.project_id=?","i.status='active'",
            "((r.verification='verified' AND lower(r.license_code) IN ('cc0','pdm','by')) OR ?=1)"]
        params: list[Any] = [match,self.tenant_id,project_id,int(include_unverified)]
        if kind is not None: clauses.append("i.kind=?"); params.append(kind)
        if style_profile is not None:
            clauses.append("EXISTS (SELECT 1 FROM asset_versions v WHERE v.tenant_id=i.tenant_id AND v.project_id=i.project_id AND v.asset_id=i.asset_id AND v.style_profile=?)")
            params.append(style_profile)
        if min_width is not None: clauses.append("i.width>=?"); params.append(min_width)
        if aspect is not None:
            clauses.extend(["i.width IS NOT NULL","i.height IS NOT NULL","i.width>0","i.height>0"])
            ratio="CAST(i.width AS REAL)/i.height"
            if aspect=="portrait": clauses.append(f"{ratio}<?"); params.append(ASPECT_SQUARE_MIN)
            elif aspect=="square": clauses.append(f"{ratio}>=? AND {ratio}<=?"); params.extend([ASPECT_SQUARE_MIN,ASPECT_SQUARE_MAX])
            else: clauses.append(f"{ratio}>?"); params.append(ASPECT_SQUARE_MAX)
        if excluded:
            clauses.append("i.sha256 NOT IN ("+",".join("?" for _ in excluded)+")"); params.extend(excluded)
        filters = clauses[1:]
        filter_params = params[1:]
        candidate_limit = max(limit * 4, 64)
        with self._connection() as db:
            while True:
                sql = f"""WITH candidates AS MATERIALIZED (
                    SELECT asset_id,text_ar_norm,text_en,bm25(asset_fts) AS rank
                    FROM asset_fts WHERE asset_fts MATCH ? ORDER BY rank LIMIT ?
                )
                SELECT i.*,m.display_title,m.title_en,m.description,m.tags_json,m.entities_json,m.roles_json,m.style_json,
                    r.source_url,r.creator,r.license_code,r.license_url,r.attribution,r.restrictions,r.retrieved_at,r.verification,
                    c.text_ar_norm,c.text_en,c.rank AS rank
                FROM candidates c JOIN asset_items i ON i.asset_id=c.asset_id
                JOIN asset_metadata m ON m.asset_id=i.asset_id JOIN asset_rights r ON r.asset_id=i.asset_id
                WHERE {' AND '.join(filters)} ORDER BY c.rank LIMIT ?"""
                query_params = [match, candidate_limit, *filter_params, limit]
                rows = db.execute(sql, query_params).fetchall()
                if len(rows) >= limit:
                    break
                total = int(db.execute("SELECT COUNT(*) FROM asset_fts WHERE asset_fts MATCH ?", (match,)).fetchone()[0])
                if candidate_limit >= total:
                    break
                candidate_limit = min(total, candidate_limit * 2)
        results=[]
        for row in rows:
            item=dict(row); hay=set(_tokens(item.pop("text_ar_norm","")))|set(_tokens(item.pop("text_en","")))
            item["metadata"]=_decode_metadata(item); item["rights"]=_decode_rights(item)
            item["explain"]=[term for term in terms if term in hay]
            item["rank"]=float(item.pop("rank") or 0.0); results.append(item)
        return results

    @staticmethod
    def _human_review_state(db: sqlite3.Connection, tenant_id: str, project_id: str,
                            asset_id: str) -> tuple[set[str], bool]:
        approved_versions: set[str] = set()
        refused = False
        rows = db.execute(
            "SELECT version_id,human_decision FROM asset_reviews WHERE tenant_id=? AND project_id=? AND asset_id=?",
            (tenant_id, project_id, asset_id),
        ).fetchall()
        for row in rows:
            raw = row["human_decision"]
            try:
                value = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                value = raw
            decision = (str(value.get("decision") or "").strip().lower()
                        if isinstance(value, dict) else str(value or "").strip().lower())
            if decision in {"replace", "reject", "rejected", "refuse", "refused"}:
                refused = True
            elif decision == "pass" and row["version_id"]:
                approved_versions.add(str(row["version_id"]))
        return approved_versions, refused

    def is_human_approved(self, project_id: str, asset_id: str, version_id: str) -> bool:
        project_id = _required_id(project_id, "project_id")
        asset_id, version_id = _validate_asset_id(asset_id), _validate_version_id(version_id)
        with self._connection() as db:
            approved, refused = self._human_review_state(db, self.tenant_id, project_id, asset_id)
        return version_id in approved and not refused

    def search_approved(self, project_id: str, query: str, *, kind: str = "icon",
                        style_profile: str | None = None, limit: int = 3) -> list[dict[str, Any]]:
        """Search only rights-cleared versions with an explicit human pass and no refusal history."""
        project_id = _required_id(project_id, "project_id")
        if not isinstance(query, str) or len(query) > 1000:
            raise PlatformValidationError("query must be text up to 1,000 characters.")
        if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
            raise PlatformValidationError("Unsupported asset kind.")
        if style_profile is not None:
            style_profile = _text(style_profile, label="style_profile", maximum=200)
        if type(limit) is not int or not 1 <= limit <= 3:
            raise PlatformValidationError("limit must be an integer from 1 to 3.")
        terms = _tokens(query)
        if not terms:
            return []
        match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms[:24])
        candidate_limit = max(64, limit * 8)
        results: list[dict[str, Any]] = []
        with self._connection() as db:
            total = int(db.execute(
                "SELECT COUNT(*) FROM asset_fts WHERE asset_fts MATCH ?", (match,)
            ).fetchone()[0])
            while True:
                sql = """WITH candidates AS MATERIALIZED (
                    SELECT asset_id,text_ar_norm,text_en,bm25(asset_fts) AS rank
                    FROM asset_fts WHERE asset_fts MATCH ? ORDER BY rank LIMIT ?
                )
                SELECT i.*,m.display_title,m.title_en,m.description,m.tags_json,m.entities_json,m.roles_json,m.style_json,
                    r.source_url,r.creator,r.license_code,r.license_url,r.attribution,r.restrictions,r.retrieved_at,r.verification,
                    v.version_id,v.style_profile,v.media_id AS version_media_id,v.sha256 AS version_sha256,
                    pm.content_type AS version_content_type,v.created_at AS version_created_at,
                    c.text_ar_norm,c.text_en,c.rank,
                    review.version_id AS review_version_id,review.human_decision
                FROM candidates c JOIN asset_items i ON i.asset_id=c.asset_id
                JOIN asset_metadata m ON m.asset_id=i.asset_id
                JOIN asset_rights r ON r.asset_id=i.asset_id
                JOIN asset_versions v ON v.tenant_id=i.tenant_id AND v.project_id=i.project_id
                    AND v.asset_id=i.asset_id
                JOIN platform_media pm ON pm.tenant_id=i.tenant_id AND pm.project_id=i.project_id AND pm.id=v.media_id
                LEFT JOIN asset_reviews review ON review.tenant_id=i.tenant_id AND review.project_id=i.project_id
                    AND review.asset_id=i.asset_id
                WHERE i.tenant_id=? AND i.project_id=? AND i.status='active'
                    AND r.verification='verified' AND lower(r.license_code) IN ('cc0','pdm','by')
                    AND i.kind=?"""
                params: list[Any] = [match, candidate_limit, self.tenant_id, project_id, kind]
                if style_profile is not None:
                    sql += " AND v.style_profile=?"
                    params.append(style_profile)
                sql += " ORDER BY c.rank,v.created_at DESC,review.created_at DESC"
                rows = db.execute(sql, params).fetchall()
                states: dict[str, tuple[set[str], bool]] = {}
                candidates: dict[tuple[str, str], dict[str, Any]] = {}
                for row in rows:
                    asset_id = str(row["asset_id"])
                    approved_versions, refused = states.setdefault(asset_id, (set(), False))
                    raw_review = row["human_decision"]
                    try:
                        review_value = json.loads(raw_review) if isinstance(raw_review, str) else raw_review
                    except (TypeError, ValueError):
                        review_value = raw_review
                    decision = (str(review_value.get("decision") or "").strip().lower()
                                if isinstance(review_value, dict) else str(review_value or "").strip().lower())
                    if decision in {"replace", "reject", "rejected", "refuse", "refused"}:
                        states[asset_id] = (approved_versions, True)
                    elif decision == "pass" and row["review_version_id"]:
                        approved_versions.add(str(row["review_version_id"]))
                    version_id = str(row["version_id"])
                    candidates.setdefault((asset_id, version_id), dict(row))
                results = []
                seen_assets: set[str] = set()
                for (asset_id, version_id), raw in candidates.items():
                    approved, refused = states[asset_id]
                    if refused or version_id not in approved or asset_id in seen_assets:
                        continue
                    metadata = _decode_metadata(dict(raw))
                    tags = metadata.get("tags") if isinstance(metadata.get("tags"), list) else []
                    rank = float(raw["rank"] or 0.0)
                    results.append({
                        "asset_id": asset_id, "version_id": version_id,
                        "media_id": str(raw["version_media_id"]), "sha256": str(raw["version_sha256"]),
                        "content_type": str(raw["version_content_type"] or raw.get("mime") or "").split(";", 1)[0].strip().lower()[:50],
                        "title": str(metadata.get("title_en") or metadata.get("display_title") or "")[:200],
                        "tags": [str(tag)[:60] for tag in tags if isinstance(tag, (str, int, float))][:20],
                        "style_profile": str(raw.get("style_profile") or "")[:200],
                        "license": str(raw.get("license_code") or "").lower()[:30],
                        "review_status": "approved",
                        "relevance": round(1.0 / (1.0 + abs(rank)), 4),
                    })
                    seen_assets.add(asset_id)
                    if len(results) >= limit:
                        break
                if len(results) >= limit or candidate_limit >= total:
                    break
                candidate_limit = min(total, candidate_limit * 2)
        return results

    def find_by_sha256(self, project_id: str, sha256: str) -> dict[str, Any] | None:
        """The project asset whose exact bytes have this SHA-256, if any (additive)."""
        project_id = _required_id(project_id, "project_id")
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            raise PlatformValidationError("sha256 must be a lowercase SHA-256 digest.")
        with self._connection() as db:
            row = db.execute("SELECT asset_id,media_id,status FROM asset_items WHERE tenant_id=? AND project_id=? AND sha256=?",
                             (self.tenant_id, project_id, sha256)).fetchone()
        return {"asset_id": str(row["asset_id"]), "media_id": str(row["media_id"]),
                "status": str(row["status"])} if row else None

    def get(self, project_id: str, asset_id: str) -> dict[str, Any]:
        project_id=_required_id(project_id,"project_id"); asset_id=_validate_asset_id(asset_id)
        with self._connection() as db:
            row=db.execute(
                """SELECT i.*,m.display_title,m.title_en,m.description,m.tags_json,m.entities_json,m.roles_json,m.style_json
                FROM asset_items i JOIN asset_metadata m ON m.asset_id=i.asset_id
                WHERE i.tenant_id=? AND i.project_id=? AND i.asset_id=?""",
                (self.tenant_id,project_id,asset_id)).fetchone()
            if not row: raise PlatformNotFoundError("Asset not found.")
            asset=dict(row); metadata=_decode_metadata(asset)
            versions=[dict(v) for v in db.execute(
                """SELECT version_id,asset_id,parent_version_id,transform,style_profile,media_id,sha256,created_at
                FROM asset_versions WHERE tenant_id=? AND project_id=? AND asset_id=? ORDER BY created_at,version_id""",
                (self.tenant_id,project_id,asset_id)).fetchall()]
            rights_row=db.execute(
                "SELECT source_url,creator,license_code,license_url,attribution,restrictions,retrieved_at,verification FROM asset_rights WHERE tenant_id=? AND project_id=? AND asset_id=?",
                (self.tenant_id,project_id,asset_id)).fetchone()
            reviews=db.execute(
                """SELECT r.* FROM asset_reviews r WHERE r.tenant_id=? AND r.project_id=? AND r.asset_id=?
                AND r.review_id=(SELECT x.review_id FROM asset_reviews x WHERE x.tenant_id=r.tenant_id AND x.project_id=r.project_id
                    AND x.asset_id=r.asset_id AND COALESCE(x.version_id,'')=COALESCE(r.version_id,'')
                    ORDER BY x.created_at DESC,x.review_id DESC LIMIT 1) ORDER BY r.created_at DESC,r.review_id DESC""",
                (self.tenant_id,project_id,asset_id)).fetchall()
            ids=list(dict.fromkeys([str(asset["media_id"]),*(str(v["media_id"]) for v in versions)]))
            placeholders=",".join("?" for _ in ids)
            media_rows=db.execute(
                f"SELECT id,name,content_type,project_id FROM platform_media WHERE tenant_id=? AND project_id=? AND id IN ({placeholders})",
                (self.tenant_id,project_id,*ids)).fetchall()
            media_by_id={str(m["id"]):dict(m) for m in media_rows}
        for version in versions: version["media_reference"]=media_by_id.get(version["media_id"])
        latest=[]
        for review in reviews:
            item=dict(review); item["scores"]=json.loads(item.pop("scores_json") or "{}")
            item["hard_failures"]=json.loads(item.pop("hard_failures_json") or "[]"); latest.append(item)
        asset["metadata"]=metadata
        return {"asset":asset,"versions":versions,"rights":_decode_rights(dict(rights_row)) if rights_row else None,
                "latest_reviews":latest,"media_reference":media_by_id.get(str(asset["media_id"]))}

    def record_usage(self, project_id: str, asset_id: str, version_id: str, run_id: str, beat_id: str, line_id: str) -> dict[str, Any]:
        project_id=_required_id(project_id,"project_id"); asset_id=_validate_asset_id(asset_id); version_id=_validate_version_id(version_id)
        run_id,beat_id,line_id=(_bounded_id(run_id,"run_id"),_bounded_id(beat_id,"beat_id"),_bounded_id(line_id,"line_id"))
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                exists=db.execute(
                    """SELECT 1 FROM asset_items i JOIN asset_versions v ON v.asset_id=i.asset_id
                    WHERE i.tenant_id=? AND i.project_id=? AND i.asset_id=? AND v.version_id=?""",
                    (self.tenant_id,project_id,asset_id,version_id)).fetchone()
                if not exists: raise PlatformNotFoundError("Asset version not found.")
                prior=db.execute("SELECT usage_id FROM asset_usage WHERE run_id=? AND beat_id=? AND version_id=?",
                                 (run_id,beat_id,version_id)).fetchone()
                if prior: result={"usage_id":str(prior["usage_id"]),"created":False}
                else:
                    usage_id=f"asu_{uuid.uuid4().hex[:24]}"
                    db.execute("INSERT INTO asset_usage(tenant_id,project_id,usage_id,asset_id,version_id,run_id,beat_id,line_id) VALUES(?,?,?,?,?,?,?,?)",
                        (self.tenant_id,project_id,usage_id,asset_id,version_id,run_id,beat_id,line_id))
                    result={"usage_id":usage_id,"created":True}
                db.commit(); return result
            except sqlite3.IntegrityError:
                db.rollback()
                with self._connection() as retry:
                    prior=retry.execute("SELECT usage_id FROM asset_usage WHERE run_id=? AND beat_id=? AND version_id=?",
                                        (run_id,beat_id,version_id)).fetchone()
                if prior: return {"usage_id":str(prior["usage_id"]),"created":False}
                raise
            except BaseException: db.rollback(); raise

    def quarantine(self, project_id: str, asset_id: str, reason: str) -> dict[str, Any]:
        project_id=_required_id(project_id,"project_id"); asset_id=_validate_asset_id(asset_id)
        reason=_text(reason,label="reason",maximum=2000)
        if not reason.strip(): raise PlatformValidationError("reason is required.")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                changed=db.execute("UPDATE asset_items SET status='quarantined' WHERE tenant_id=? AND project_id=? AND asset_id=?",
                                   (self.tenant_id,project_id,asset_id)).rowcount
                if changed!=1: raise PlatformNotFoundError("Asset not found.")
                review_id=f"asr_{uuid.uuid4().hex[:24]}"
                db.execute(
                    """INSERT INTO asset_reviews(tenant_id,project_id,review_id,asset_id,rubric_version,evaluator,scores_json,hard_failures_json,decision,reason)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (self.tenant_id,project_id,review_id,asset_id,"asset-library@1","asset_library","{}",
                     json.dumps(["quarantine: "+reason],ensure_ascii=False),"needs_review",reason))
                db.commit()
            except BaseException: db.rollback(); raise
        return {"asset_id":asset_id,"status":"quarantined","review_id":review_id}

    def set_phash(self, project_id: str, asset_id: str, phash: str, *, algorithm: str = "dhash64", computed_by: str) -> dict[str, Any]:
        project_id=_required_id(project_id,"project_id"); asset_id=_validate_asset_id(asset_id); phash=_validate_phash(phash)
        if algorithm!="dhash64": raise PlatformValidationError("Only the dhash64 algorithm is supported.")
        computed_by=_bounded_id(computed_by,"computed_by")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=db.execute("SELECT phash FROM asset_items WHERE tenant_id=? AND project_id=? AND asset_id=?",
                               (self.tenant_id,project_id,asset_id)).fetchone()
                if not row: raise PlatformNotFoundError("Asset not found.")
                current=str(row["phash"] or "")
                if current and current!=phash: raise PlatformConflictError("The asset already has a different perceptual hash.")
                db.execute("UPDATE asset_items SET phash=? WHERE tenant_id=? AND project_id=? AND asset_id=?",
                           (phash,self.tenant_id,project_id,asset_id))
                near=self._find_near_duplicates(db,project_id,asset_id,phash); db.commit()
            except BaseException: db.rollback(); raise
        return {"asset_id":asset_id,"phash":phash,"algorithm":algorithm,"computed_by":computed_by,"near_duplicates":near}

    def _find_near_duplicates(self, db: sqlite3.Connection, project_id: str, asset_id: str, phash: str) -> list[str]:
        rows=db.execute("SELECT asset_id,phash FROM asset_items WHERE tenant_id=? AND project_id=? AND asset_id<>? AND phash IS NOT NULL",
                        (self.tenant_id,project_id,asset_id)).fetchall()
        target=int(phash,16)
        return sorted(str(row["asset_id"]) for row in rows if (target^int(str(row["phash"]),16)).bit_count()<=6)

    def referenced_media_ids(self, project_id: str) -> set[str]:
        project_id=_required_id(project_id,"project_id")
        with self._connection() as db:
            rows=db.execute(
                """SELECT DISTINCT media_id FROM (
                SELECT i.media_id media_id FROM asset_items i WHERE i.tenant_id=? AND i.project_id=? AND
                  (i.status='active' OR EXISTS(SELECT 1 FROM asset_usage u WHERE u.tenant_id=i.tenant_id AND u.project_id=i.project_id AND u.asset_id=i.asset_id))
                UNION SELECT v.media_id media_id FROM asset_versions v JOIN asset_items i ON i.asset_id=v.asset_id
                WHERE i.tenant_id=? AND i.project_id=? AND v.tenant_id=i.tenant_id AND v.project_id=i.project_id AND
                  (i.status='active' OR EXISTS(SELECT 1 FROM asset_usage u WHERE u.tenant_id=i.tenant_id AND u.project_id=i.project_id AND u.asset_id=i.asset_id))
                ) WHERE media_id IS NOT NULL AND media_id<>''""",
                (self.tenant_id,project_id,self.tenant_id,project_id)).fetchall()
        return {str(row["media_id"]) for row in rows}

def referenced_media_ids(project_id: str, *, store: PlatformStore | None = None, tenant_id: str = DEFAULT_TENANT_ID) -> set[str]:
    """Return active or used asset media references for a project."""
    return AssetLibrary(store, tenant_id).referenced_media_ids(project_id)
