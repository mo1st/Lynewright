"""Durable managed upload primitives."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import struct
import time
import unicodedata
import zlib
from pathlib import Path

from app.config import get_settings
from app.services.integration_media_transfer import managed_media_root
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformStore, PlatformValidationError


def fsync_directory(path: Path) -> None:
    """Sync directory entries on POSIX; Windows cannot fsync directories."""
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

MAX_UPLOAD_BYTES = 8_000_000
MAX_EXPORT_BYTES = 17_000_000
MAX_CHUNK_BYTES = 32_000
_UPLOAD_SETTINGS = get_settings()
HTTPS_MAX_UPLOAD_BYTES = _UPLOAD_SETTINGS.media_upload_https_max_bytes
PROJECT_QUOTA_BYTES = _UPLOAD_SETTINGS.media_upload_project_quota_bytes
TENANT_QUOTA_BYTES = _UPLOAD_SETTINGS.media_upload_tenant_quota_bytes
UPLOAD_GRANT_TTL_SECONDS = _UPLOAD_SETTINGS.media_upload_grant_ttl_seconds
MAX_ACTIVE_HTTPS_PROJECT_UPLOADS = _UPLOAD_SETTINGS.media_upload_https_sessions_per_project
HTTPS_IDLE_SECONDS = _UPLOAD_SETTINGS.media_upload_https_idle_seconds
MIN_FREE_DISK_BYTES = _UPLOAD_SETTINGS.media_upload_min_free_bytes
MAX_ACTIVE_PROJECT_UPLOADS = 64
MAX_ACTIVE_TENANT_UPLOADS = 256
SESSION_SECONDS = 24 * 60 * 60
TERMINAL_RETENTION_SECONDS = 30 * 24 * 60 * 60
STREAM_BLOCK_BYTES = 1024 * 1024
PROGRESS_BYTES = 8 * 1024 * 1024
STALE_HTTPS_ATTEMPT_SECONDS = 660
# Documents and data keep their declared type when the first bytes belong to that family.
_ZIP = b"PK\x03\x04"
_DOCUMENT_STARTS = {
    "application/pdf": b"%PDF-", "application/zip": _ZIP, "application/epub+zip": _ZIP, "application/gzip": b"\x1f\x8b",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _ZIP,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _ZIP,
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": _ZIP,
    "application/vnd.oasis.opendocument.text": _ZIP, "application/vnd.oasis.opendocument.spreadsheet": _ZIP,
}
_PLAIN_TEXT_TYPES = frozenset({"text/plain", "text/csv", "text/markdown"})
CHUNK_UPLOAD_CONTENT_TYPES = (frozenset({"image/png", "application/json", "application/octet-stream"})
                              | _PLAIN_TEXT_TYPES | frozenset(_DOCUMENT_STARTS))
HTTPS_UPLOAD_CONTENT_TYPES = CHUNK_UPLOAD_CONTENT_TYPES | frozenset({
    "image/jpeg", "image/png", "image/webp", "application/json", "text/plain",
    "application/octet-stream", "video/mp4", "video/webm", "audio/wav", "audio/mpeg", "audio/mp4",
})
_HASH = re.compile(r"^[0-9a-f]{64}$")
_ID = re.compile(r"^upl_[0-9a-f]{32}$")


async def write_upload_stream(chunks, path: Path | None, *, expected_bytes: int | None, max_bytes: int,
                              progress=None) -> tuple[int, str]:
    """Hash an async body while writing bounded blocks away from the event loop."""
    handle = None
    written = updated_bytes = 0
    updated_at = time.monotonic()
    digest = hashlib.sha256()

    try:
        if path is not None:
            def open_stage():
                stream = path.open("r+b")
                stream.truncate(0)
                return stream
            handle = await asyncio.to_thread(open_stage)
        async for incoming in chunks:
            for offset in range(0, len(incoming), STREAM_BLOCK_BYTES):
                block = incoming[offset:offset + STREAM_BLOCK_BYTES]
                if written + len(block) > max_bytes or (expected_bytes is not None and written + len(block) > expected_bytes):
                    raise PlatformValidationError("Upload exceeds its declared size.")
                if handle is not None:
                    await asyncio.to_thread(handle.write, block)
                digest.update(block)
                written += len(block)
                now = time.monotonic()
                if progress is not None and (written - updated_bytes >= PROGRESS_BYTES or now - updated_at >= 2):
                    await asyncio.to_thread(progress, written)
                    updated_bytes, updated_at = written, now
        if expected_bytes is not None and written != expected_bytes:
            raise PlatformValidationError("Upload size does not match its declaration.")
        if handle is not None:
            def sync_stage():
                handle.flush()
                os.fsync(handle.fileno())
            await asyncio.to_thread(sync_stage)
            handle.close()
            handle = None
        if progress is not None and updated_bytes != written:
            await asyncio.to_thread(progress, written)
        return written, digest.hexdigest()
    except BaseException:
        if handle is not None:
            await asyncio.shield(asyncio.to_thread(handle.close))
        if path is not None:
            await asyncio.shield(asyncio.to_thread(path.unlink, missing_ok=True))
        raise


def content_type_fits(declared: str, detected: str, start: bytes) -> bool:
    """True when the bytes may be stored under the declared type.

    ``application/octet-stream`` takes a file of any kind: it is stored as it is and only ever offered as a download.
    """
    if declared in (detected, "application/octet-stream"):
        return True
    if declared in _PLAIN_TEXT_TYPES:
        return detected in ("text/plain", "application/json")
    return declared in _DOCUMENT_STARTS and start.startswith(_DOCUMENT_STARTS[declared])


def file_type_fits(declared: str, path: Path) -> bool:
    with path.open("rb") as stream:
        start = stream.read(16)
    return content_type_fits(declared, _content_type_file(path), start)


def _begin_durable(db) -> None:
    db.execute("PRAGMA synchronous=FULL")
    db.execute("BEGIN IMMEDIATE")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _invalid_json_constant(_value):
    raise ValueError("Non-finite JSON value.")


def _content_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        position, header, image_data = 8, False, False
        while position + 12 <= len(data):
            length = int.from_bytes(data[position:position + 4], "big")
            end = position + 12 + length
            if end > len(data):
                break
            kind = data[position + 4:position + 8]
            payload = data[position + 8:position + 8 + length]
            expected = int.from_bytes(data[position + 8 + length:end], "big")
            if zlib.crc32(kind + payload) != expected:
                break
            if not header:
                if kind != b"IHDR" or length != 13:
                    break
                width, height = struct.unpack(">II", payload[:8])
                if not 0 < width <= 16384 or not 0 < height <= 16384:
                    break
                header = True
            elif kind == b"IHDR":
                break
            if kind == b"IDAT":
                image_data = True
            if kind == b"IEND":
                if length == 0 and image_data and end == len(data):
                    return "image/png"
                break
            position = end
        return "application/octet-stream"
    if len(data) >= 16 and data[4:8] == b"ftyp":
        offset, boxes = 0, set()
        while offset + 8 <= len(data):
            size = int.from_bytes(data[offset:offset + 4], "big")
            if size < 8 or offset + size > len(data):
                break
            boxes.add(data[offset + 4:offset + 8])
            offset += size
        if offset == len(data) and {b"ftyp", b"moov", b"mdat"} <= boxes:
            return "video/mp4"
        return "application/octet-stream"
    try:
        text = data.decode("utf-8")
        if "\x00" in text:
            return "application/octet-stream"
        try:
            json.loads(text, parse_constant=_invalid_json_constant)
            return "application/json"
        except (ValueError, RecursionError):
            return "text/plain"
    except UnicodeDecodeError:
        return "application/octet-stream"


_JPEG_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})


def _jpeg_scan_marker(stream, size: int) -> bool:
    data_seen = False
    while stream.tell() < size:
        start = stream.tell()
        block = stream.read(min(64 * 1024, size - start))
        if not block:
            return False
        offset = 0
        while True:
            index = block.find(b"\xff", offset)
            if index < 0:
                data_seen |= offset < len(block)
                break
            data_seen |= index > offset
            code_index = index + 1
            while code_index < len(block) and block[code_index] == 0xFF:
                code_index += 1
            if code_index == len(block):
                stream.seek(start + index)
                return data_seen
            marker = block[code_index]
            if marker == 0x00 or 0xD0 <= marker <= 0xD7:
                data_seen |= marker == 0x00
                offset = code_index + 1
                continue
            stream.seek(start + index)
            return data_seen
    return False


def _valid_jpeg(stream, size: int) -> bool:
    if size < 4:
        return False
    stream.seek(0)
    if stream.read(2) != b"\xff\xd8":
        return False
    has_frame = has_scan = False
    while stream.tell() < size:
        if stream.read(1) != b"\xff":
            return False
        marker_byte = stream.read(1)
        while marker_byte == b"\xff":
            marker_byte = stream.read(1)
        if not marker_byte:
            return False
        marker = marker_byte[0]
        if marker == 0xD9:
            return has_frame and has_scan and stream.tell() == size
        if marker in {0x00, 0xD8} or 0xD0 <= marker <= 0xD7:
            return False
        if marker == 0x01:
            continue
        length_bytes = stream.read(2)
        if len(length_bytes) != 2:
            return False
        length = int.from_bytes(length_bytes, "big")
        end = stream.tell() + length - 2
        if length < 2 or end > size:
            return False
        if marker in _JPEG_SOF_MARKERS:
            if has_frame or length < 8:
                return False
            frame = stream.read(6)
            if len(frame) != 6:
                return False
            components = frame[5]
            width, height = int.from_bytes(frame[3:5], "big"), int.from_bytes(frame[1:3], "big")
            if length != 8 + 3 * components or not components or not 1 <= width <= 16384 or not 1 <= height <= 16384:
                return False
            has_frame = True
        elif marker == 0xDA:
            if not has_frame or length < 8:
                return False
            component_count = stream.read(1)
            if len(component_count) != 1 or not component_count[0] or length != 6 + 2 * component_count[0]:
                return False
            stream.seek(end)
            if not _jpeg_scan_marker(stream, size):
                return False
            has_scan = True
            continue
        stream.seek(end)
    return False


def _valid_webp(stream, size: int) -> bool:
    if size < 20:
        return False
    stream.seek(0)
    header = stream.read(20)
    if header[:4] != b"RIFF" or int.from_bytes(header[4:8], "little") != size - 8 or header[8:12] != b"WEBP":
        return False
    kind, length = header[12:16], int.from_bytes(header[16:20], "little")
    if kind not in {b"VP8 ", b"VP8L", b"VP8X"} or 20 + length + (length & 1) > size:
        return False
    if kind == b"VP8X":
        if length != 10:
            return False
        chunk = stream.read(10)
        width = int.from_bytes(chunk[4:7], "little") + 1
        height = int.from_bytes(chunk[7:10], "little") + 1
        return width <= 16384 and height <= 16384
    if kind == b"VP8 ":
        if length < 10:
            return False
        frame = stream.read(10)
        width = int.from_bytes(frame[6:8], "little") & 0x3FFF
        height = int.from_bytes(frame[8:10], "little") & 0x3FFF
        return not frame[0] & 1 and frame[3:6] == b"\x9d\x01\x2a" and 1 <= width <= 16384 and 1 <= height <= 16384
    if length < 5:
        return False
    frame = stream.read(5)
    dimensions = int.from_bytes(frame[1:5], "little")
    width, height, version = (dimensions & 0x3FFF) + 1, ((dimensions >> 14) & 0x3FFF) + 1, dimensions >> 29
    return frame[0] == 0x2F and version == 0 and width <= 16384 and height <= 16384


def _content_type_file(path: Path) -> str:
    """Sniff managed HTTPS files without loading large media into memory."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        prefix = stream.read(4096)
        if prefix.startswith(b"\xff\xd8"):
            return "image/jpeg" if _valid_jpeg(stream, size) else "application/octet-stream"
        if len(prefix) >= 12 and prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
            return "image/webp" if _valid_webp(stream, size) else "application/octet-stream"
        if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
            position, header, image_data = 8, False, False
            while position + 12 <= size:
                stream.seek(position)
                raw = stream.read(8)
                if len(raw) != 8:
                    break
                length, kind = int.from_bytes(raw[:4], "big"), raw[4:]
                end = position + 12 + length
                if end > size:
                    break
                crc, ihdr = zlib.crc32(kind), bytearray()
                remaining = length
                while remaining:
                    block = stream.read(min(1024 * 1024, remaining))
                    if not block:
                        return "application/octet-stream"
                    if kind == b"IHDR":
                        ihdr.extend(block)
                    crc = zlib.crc32(block, crc)
                    remaining -= len(block)
                stored_crc = stream.read(4)
                if len(stored_crc) != 4 or crc != int.from_bytes(stored_crc, "big"):
                    break
                if not header:
                    if kind != b"IHDR" or length != 13:
                        break
                    width, height = struct.unpack(">II", ihdr[:8])
                    if not 0 < width <= 16384 or not 0 < height <= 16384:
                        break
                    header = True
                elif kind == b"IHDR":
                    break
                if kind == b"IDAT":
                    image_data = True
                position = end
                if kind == b"IEND":
                    if length == 0 and image_data and position == size:
                        return "image/png"
                    break
            return "application/octet-stream"
        if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
            offset, boxes, audio_brand = 0, set(), False
            while offset + 8 <= size:
                stream.seek(offset)
                raw = stream.read(8)
                if len(raw) != 8:
                    break
                box_size, kind = int.from_bytes(raw[:4], "big"), raw[4:]
                if box_size < 8 or offset + box_size > size:
                    break
                if kind == b"ftyp":
                    brands = stream.read(min(box_size - 8, 4096))
                    audio_brand = any(brand in brands for brand in (b"M4A ", b"M4B ", b"M4P "))
                boxes.add(kind)
                offset += box_size
            if offset == size and {b"ftyp", b"moov", b"mdat"} <= boxes:
                return "audio/mp4" if audio_brand else "video/mp4"
        if prefix.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in prefix[:1024].lower():
            return "video/webm"
        if len(prefix) >= 12 and prefix[:4] == b"RIFF" and prefix[8:12] == b"WAVE":
            return "audio/wav"
        if prefix.startswith(b"ID3") or (len(prefix) >= 2 and prefix[0] == 0xff and prefix[1] & 0xe0 == 0xe0):
            return "audio/mpeg"
        if size <= MAX_UPLOAD_BYTES:
            stream.seek(0)
            return _content_type(stream.read(MAX_UPLOAD_BYTES + 1))
        # shortcut: JSON validation remains bounded to the existing chunk-size body cap; upgrade to a
        # streaming JSON validator if larger HTTPS JSON uploads become a supported use case.
        import codecs

        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            stream.seek(0)
            while block := stream.read(64 * 1024):
                if "\x00" in decoder.decode(block):
                    return "application/octet-stream"
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return "application/octet-stream"
        return "text/plain"


def open_managed_file(root: Path, name: str) -> int:
    """Open a regular managed file without following a final-component link."""
    if os.name == "posix":
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise PlatformConflictError("Safe managed-file opening is unsupported on this host.")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
    if os.name == "nt":
        import ctypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        create.restype = ctypes.c_void_p
        handle = create(str(root / name), 0x80000000, 1, None, 3, 0x00200080, None)
        if handle == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_last_error(), "Managed-file open failed")
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except Exception:
            kernel.CloseHandle(ctypes.c_void_p(handle))
            raise
        return fd
    raise PlatformConflictError("Safe managed-file opening is unsupported on this host.")


def _read_managed(path: Path, limit: int):
    """Read bounded bytes from a pinned regular file, outside write transactions."""
    fd = open_managed_file(path.parent, path.name)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        attributes = getattr(before, "st_file_attributes", None)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or (os.name == "nt" and attributes is None) or (attributes or 0) & 0x400:
            raise OSError("Managed file is unavailable.")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if identity(before) != identity(after):
            raise OSError("Managed file changed while reading.")
        return data, identity(after)


def _file_identity(path, *, allow_directory=False):
    value = path.stat(follow_symlinks=False)
    if stat.S_ISDIR(value.st_mode) and allow_directory:
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise OSError("Managed upload is unavailable.")
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)


def _hash_file(path: Path):
    if path.is_symlink():
        raise OSError("Managed upload is unavailable.")
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise OSError("Managed upload is unavailable.")
        identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        while block := stream.read(STREAM_BLOCK_BYTES):
            size += len(block)
            digest.update(block)
        after = os.fstat(stream.fileno())
        if identity != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise OSError("Managed upload changed while reading.")
    return size, digest.hexdigest(), identity



class ManagedUploads:
    """Bounded, durable uploads; every operation is bound to client and project."""

    def __init__(self, store: PlatformStore, tenant_id: str, project_id: str, subject: str, *, now=time.time):
        if not tenant_id or not project_id or not subject:
            raise PlatformValidationError("Upload scope is required.")
        self.store, self.tenant_id, self.project_id, self.subject, self.now = store, tenant_id, project_id, subject, now
        self.root = managed_media_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.staging = self.root / ".mcp-uploads"
        if self.staging.is_symlink():
            raise PlatformValidationError("Upload staging directory cannot be a link.")
        self.staging.mkdir(mode=0o700, exist_ok=True)
        fsync_directory(self.root)
        with self.store.connection() as db:
            self.schema(db)

    @staticmethod
    def schema(db):
        db.executescript("""
        CREATE TABLE IF NOT EXISTS managed_upload_sessions (
          id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
          subject TEXT NOT NULL, idempotency_key TEXT NOT NULL, name TEXT NOT NULL,
          size INTEGER NOT NULL, sha256 TEXT NOT NULL, content_type TEXT NOT NULL,
          state TEXT NOT NULL, transport TEXT NOT NULL DEFAULT 'mcp_chunks',
          received INTEGER NOT NULL DEFAULT 0, reservation_active INTEGER NOT NULL DEFAULT 1,
          media_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL, provenance_json TEXT NOT NULL DEFAULT '{}',
          UNIQUE(tenant_id,project_id,subject,idempotency_key)
        );
        CREATE TABLE IF NOT EXISTS managed_upload_chunks (
          upload_id TEXT NOT NULL, offset INTEGER NOT NULL, size INTEGER NOT NULL,
          sha256 TEXT NOT NULL, PRIMARY KEY(upload_id,offset)
        );
        CREATE INDEX IF NOT EXISTS managed_upload_scope ON managed_upload_sessions(tenant_id,project_id,state);
        CREATE TABLE IF NOT EXISTS managed_upload_grants (
          id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, upload_id TEXT NOT NULL,
          state TEXT NOT NULL CHECK(state IN ('issued','in_progress','used','revoked')),
          expires_at REAL NOT NULL, created_at REAL NOT NULL, attempt_updated_at REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS managed_upload_grant_upload ON managed_upload_grants(upload_id,state);
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(managed_upload_sessions)")}
        if "transport" not in columns:
            try:
                db.execute("ALTER TABLE managed_upload_sessions ADD COLUMN transport TEXT NOT NULL DEFAULT 'mcp_chunks'")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        if "reservation_active" not in columns:
            try:
                db.execute("ALTER TABLE managed_upload_sessions ADD COLUMN reservation_active INTEGER NOT NULL DEFAULT 1")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        if "provenance_json" not in columns:
            try:
                db.execute("ALTER TABLE managed_upload_sessions ADD COLUMN provenance_json TEXT NOT NULL DEFAULT '{}'")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        db.execute("""CREATE TRIGGER IF NOT EXISTS managed_upload_release_on_media_delete
            AFTER UPDATE OF deleted_at ON platform_media WHEN NEW.deleted_at IS NOT NULL
            BEGIN UPDATE managed_upload_sessions SET reservation_active=0
            WHERE tenant_id=NEW.tenant_id AND media_id=NEW.id; END""")

    def _row(self, db, upload_id):
        if not isinstance(upload_id, str) or not _ID.fullmatch(upload_id):
            raise PlatformNotFoundError("Upload not found.")
        row = db.execute("SELECT * FROM managed_upload_sessions WHERE id=? AND tenant_id=? AND project_id=? AND subject=?",
                         (upload_id, self.tenant_id, self.project_id, self.subject)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Upload not found.")
        return row

    def _stage(self, upload_id):
        return self.staging / (upload_id + ".part")

    def _final(self, upload_id):
        return self.root / (upload_id + ".stored")

    @staticmethod
    def _view(row):
        result = {key: row[key] for key in ("id", "name", "state", "size", "received", "sha256", "content_type", "media_id", "created_at", "expires_at")}
        if row["transport"] == "https":
            result["transport"] = "https"
        if row["media_id"]:
            source = json.loads(row["provenance_json"] or "{}")
            result.update({"provenance": source.get("kind", "mcp_upload"), "retention_policy": "managed_media"})
            if source:
                result["source"] = source
        return result

    @staticmethod
    def _https_expiry(row, now):
        return min(row["created_at"] + SESSION_SECONDS, max(row["expires_at"], now + HTTPS_IDLE_SECONDS))

    def begin(self, *, name, size, sha256, content_type, idempotency_key, transport="mcp_chunks", provenance=None):
        if not isinstance(name, str) or not 1 <= len(name) <= 200 or name in {".", ".."} or any(c in name for c in "/\\") or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in name):
            raise PlatformValidationError("A bounded filename is required.")
        if not isinstance(transport, str) or transport not in {"mcp_chunks", "https"}:
            raise PlatformValidationError("Upload transport is invalid.")
        source = {} if provenance is None else provenance
        if not isinstance(source, dict) or (source and (set(source) != {"kind", "workspace_id", "revision", "manifest_sha256"}
                       or source["kind"] != "workspace_export" or not isinstance(source["workspace_id"], str)
                       or not re.fullmatch(r"pws_[a-f0-9]{32}", source["workspace_id"])
                       or type(source["revision"]) is not int or source["revision"] < 0
                       or not isinstance(source["manifest_sha256"], str) or not _HASH.fullmatch(source["manifest_sha256"]))):
            raise PlatformValidationError("Upload provenance is invalid.")
        if source and transport != "mcp_chunks":
            raise PlatformValidationError("Internal artifact provenance is only supported for chunk uploads.")
        size_limit = MAX_EXPORT_BYTES if source else HTTPS_MAX_UPLOAD_BYTES if transport == "https" else MAX_UPLOAD_BYTES
        if type(size) is not int or not 0 <= size <= size_limit:
            raise PlatformValidationError("Upload size or digest is invalid.")
        if sha256 is None and transport == "https":
            sha256 = ""
        elif not isinstance(sha256, str) or not _HASH.fullmatch(sha256):
            raise PlatformValidationError("Upload size or digest is invalid.")
        allowed_types = HTTPS_UPLOAD_CONTENT_TYPES if transport == "https" else CHUNK_UPLOAD_CONTENT_TYPES
        if content_type not in allowed_types:
            raise PlatformValidationError("This content type is not supported for upload.")
        if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 128:
            raise PlatformValidationError("A bounded idempotency key is required.")
        source_json = json.dumps(source, sort_keys=True, separators=(",", ":"))
        with self.store.connection() as db, db:
            _begin_durable(db)
            old = db.execute("SELECT * FROM managed_upload_sessions WHERE tenant_id=? AND project_id=? AND subject=? AND idempotency_key=?",
                             (self.tenant_id, self.project_id, self.subject, idempotency_key)).fetchone()
            if old:
                old_sha_matches = old["sha256"] == sha256 or (transport == "https" and not sha256 and old["state"] == "completed")
                if (old["name"], old["size"], old["content_type"], old["provenance_json"], old["transport"]) != (name, size, content_type, source_json, transport) or not old_sha_matches:
                    raise PlatformConflictError("Idempotency key was used for a different upload.")
                return self._view(old)
            project_active = db.execute("SELECT COUNT(*) FROM managed_upload_sessions WHERE tenant_id=? AND project_id=? AND state='prepared'", (self.tenant_id, self.project_id)).fetchone()[0]
            tenant_active = db.execute("SELECT COUNT(*) FROM managed_upload_sessions WHERE tenant_id=? AND state='prepared'", (self.tenant_id,)).fetchone()[0]
            if project_active >= MAX_ACTIVE_PROJECT_UPLOADS or tenant_active >= MAX_ACTIVE_TENANT_UPLOADS:
                raise PlatformConflictError("Too many active uploads.")
            if transport == "https":
                https_active = db.execute("SELECT COUNT(*) FROM managed_upload_sessions WHERE tenant_id=? AND project_id=? AND transport='https' AND state='prepared'", (self.tenant_id, self.project_id)).fetchone()[0]
                if https_active >= MAX_ACTIVE_HTTPS_PROJECT_UPLOADS:
                    raise PlatformConflictError(
                        f"{https_active} HTTPS uploads are open for this project; unused uploads expire after {HTTPS_IDLE_SECONDS} seconds."
                    )
                outstanding = db.execute("SELECT COALESCE(SUM(size-received),0) FROM managed_upload_sessions WHERE state='prepared' AND reservation_active=1").fetchone()[0]
                try:
                    free_bytes = shutil.disk_usage(self.root).free
                except OSError:
                    raise PlatformConflictError("Managed media free space could not be checked.") from None
                if free_bytes - outstanding - size < MIN_FREE_DISK_BYTES:
                    raise PlatformConflictError("Managed media free-space floor would be crossed.")
            project = db.execute("SELECT COALESCE(SUM(size),0) FROM managed_upload_sessions WHERE tenant_id=? AND project_id=? AND reservation_active=1", (self.tenant_id, self.project_id)).fetchone()[0]
            tenant = db.execute("SELECT COALESCE(SUM(size),0) FROM managed_upload_sessions WHERE tenant_id=? AND reservation_active=1", (self.tenant_id,)).fetchone()[0]
            if project + size > PROJECT_QUOTA_BYTES or tenant + size > TENANT_QUOTA_BYTES:
                raise PlatformConflictError("Upload storage quota is exhausted.")
            upload_id = "upl_" + secrets.token_hex(16)
            now = self.now()
            expires_at = now + (HTTPS_IDLE_SECONDS if transport == "https" else SESSION_SECONDS)
            db.execute("INSERT INTO managed_upload_sessions(id,tenant_id,project_id,subject,idempotency_key,name,size,sha256,content_type,state,transport,created_at,expires_at,provenance_json) VALUES(?,?,?,?,?,?,?,?,?,'prepared',?,?,?,?)",
                       (upload_id, self.tenant_id, self.project_id, self.subject, idempotency_key, name, size, sha256, content_type, transport, now, expires_at, source_json))
            fd = os.open(self._stage(upload_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.flush()
                os.fsync(f.fileno())
            fsync_directory(self.staging)
            return self._view(self._row(db, upload_id))

    def issue_grant(self, upload_id):
        token = secrets.token_urlsafe(32)
        digest = _digest(token.encode("utf-8"))
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            now = self.now()
            if row["transport"] != "https" or row["state"] != "prepared" or row["expires_at"] <= now:
                raise PlatformConflictError("HTTPS upload is not writable.")
            if db.execute("SELECT 1 FROM managed_upload_grants WHERE upload_id=? AND state='in_progress'", (upload_id,)).fetchone():
                raise PlatformConflictError("An HTTPS upload is already in progress.")
            db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state='issued'", (upload_id,))
            db.execute("UPDATE managed_upload_sessions SET expires_at=? WHERE id=?",
                       (self._https_expiry(row, now), upload_id))
            db.execute("INSERT INTO managed_upload_grants(id,token_hash,upload_id,state,expires_at,created_at) VALUES(?,?,?,'issued',?,?)",
                       ("ugr_" + secrets.token_hex(12), digest, upload_id, now + UPLOAD_GRANT_TTL_SECONDS, now))
        return token, UPLOAD_GRANT_TTL_SECONDS

    @classmethod
    def lookup_grant(cls, store: PlatformStore, token: str):
        if not isinstance(token, str) or not 20 <= len(token) <= 200:
            return None
        digest = _digest(token.encode("utf-8"))
        with store.connection() as db:
            cls.schema(db)
            row = db.execute(
                """SELECT g.id AS grant_id,g.token_hash,g.upload_id,g.state AS grant_state,
                          g.expires_at AS grant_expires_at,g.attempt_updated_at,
                          s.* FROM managed_upload_grants g
                   JOIN managed_upload_sessions s ON s.id=g.upload_id
                   WHERE g.token_hash=?""", (digest,),
            ).fetchone()
            return dict(row) if row else None

    def claim_grant(self, token_hash):
        with self.store.connection() as db, db:
            _begin_durable(db)
            grant = db.execute(
                """SELECT g.id AS grant_id,g.state AS grant_state,g.expires_at AS grant_expires_at,
                          s.* FROM managed_upload_grants g JOIN managed_upload_sessions s ON s.id=g.upload_id
                   WHERE g.token_hash=?""", (token_hash,),
            ).fetchone()
            if grant is None:
                raise PlatformNotFoundError("Upload grant not found.")
            now = self.now()
            if (grant["grant_state"] != "issued" or grant["grant_expires_at"] <= now
                    or grant["transport"] != "https" or grant["state"] != "prepared"
                    or grant["expires_at"] <= now):
                raise PlatformConflictError("Upload grant is unavailable.")
            changed = db.execute("UPDATE managed_upload_grants SET state='in_progress',attempt_updated_at=? WHERE id=? AND state='issued'",
                                 (now, grant["grant_id"])).rowcount
            if changed != 1:
                raise PlatformConflictError("Upload grant is unavailable.")
            expires_at = self._https_expiry(grant, now)
            db.execute("UPDATE managed_upload_sessions SET received=0,expires_at=? WHERE id=? AND state='prepared'",
                       (expires_at, grant["id"]))
            result = dict(grant)
            result["expires_at"] = expires_at
            return result

    def update_https_progress(self, upload_id, token_hash, received):
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            if row["transport"] != "https" or row["state"] != "prepared" or not 0 <= received <= row["size"]:
                raise PlatformConflictError("HTTPS upload is no longer writable.")
            grant = db.execute("SELECT id FROM managed_upload_grants WHERE token_hash=? AND upload_id=? AND state='in_progress'",
                               (token_hash, upload_id)).fetchone()
            if grant is None:
                raise PlatformConflictError("Upload grant is unavailable.")
            now = self.now()
            db.execute("UPDATE managed_upload_sessions SET received=?,expires_at=? WHERE id=?",
                       (received, self._https_expiry(row, now), upload_id))
            db.execute("UPDATE managed_upload_grants SET attempt_updated_at=? WHERE id=?", (now, grant["id"]))

    def fail_https(self, upload_id, token_hash):
        with self.store.connection() as db, db:
            _begin_durable(db)
            db.execute("UPDATE managed_upload_sessions SET state='failed',reservation_active=0 WHERE id=? AND transport='https' AND state='prepared'",
                       (upload_id,))
            db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE token_hash=? AND state IN ('issued','in_progress')",
                       (token_hash,))
        for path in (self._stage(upload_id), self._final(upload_id)):
            path.unlink(missing_ok=True)
        fsync_directory(self.staging)
        fsync_directory(self.root)

    def retry_https(self, upload_id, token_hash):
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            if row["transport"] != "https" or row["state"] != "prepared":
                raise PlatformConflictError("HTTPS upload is no longer writable.")
            grant = db.execute(
                "SELECT id FROM managed_upload_grants WHERE token_hash=? AND upload_id=? AND state IN ('issued','in_progress')",
                (token_hash, upload_id),
            ).fetchone()
            if grant is None:
                raise PlatformConflictError("Upload grant is unavailable.")
            changed = db.execute(
                "UPDATE managed_upload_sessions SET received=0 WHERE id=? AND state='prepared'", (upload_id,),
            ).rowcount
            if changed != 1:
                raise PlatformConflictError("HTTPS upload is no longer writable.")
            db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE id=?", (grant["id"],))
        stage = self._stage(upload_id)
        stage.unlink(missing_ok=True)
        fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(self.staging)

    def commit_https(self, upload_id, token_hash, digest, identity):
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            if row["state"] == "completed":
                return self._view(row)
            now = self.now()
            grant = (db.execute("SELECT id,attempt_updated_at FROM managed_upload_grants WHERE token_hash=? AND upload_id=? AND state='in_progress'",
                                (token_hash, upload_id)).fetchone() if token_hash else None)
            if (row["state"] != "prepared" or row["transport"] != "https"
                    or (row["expires_at"] <= now and (grant is None or grant["attempt_updated_at"] <= now - STALE_HTTPS_ATTEMPT_SECONDS))
                    or row["received"] != row["size"]
                    or (row["sha256"] and row["sha256"] != digest)):
                raise PlatformConflictError("HTTPS upload changed before commit.")
            if token_hash and grant is None:
                raise PlatformConflictError("Upload grant is unavailable.")
            stage, final = self._stage(upload_id), self._final(upload_id)
            try:
                source = stage if stage.exists() else final
                if _file_identity(source) != identity or (source == stage and final.exists()):
                    raise PlatformConflictError("HTTPS upload changed before commit.")
                with source.open("r+b") as stream:
                    stream.flush()
                    os.fsync(stream.fileno())
                if source == stage:
                    fsync_directory(self.staging)
                    stage.replace(final)
                    fsync_directory(self.staging)
                fsync_directory(self.root)
            except OSError:
                raise
            media_id = "med_" + secrets.token_hex(12)
            source = json.loads(row["provenance_json"] or "{}")
            metadata = {"stored_as": final.name, "storage_kind": "managed_file", "sha256": digest,
                        "bytes": row["size"], "transfer": source.get("kind", "mcp_upload"),
                        "transport": "https", "provenance": source}
            db.execute("INSERT INTO platform_media(id,tenant_id,project_id,name,url,content_type,metadata_json) VALUES(?,?,?,?,?,?,?)",
                       (media_id, self.tenant_id, self.project_id, row["name"], "managed://" + media_id,
                        row["content_type"], json.dumps(metadata)))
            changed = db.execute("UPDATE managed_upload_sessions SET state='completed',media_id=?,sha256=?,received=size WHERE id=? AND state='prepared'",
                                 (media_id, digest, upload_id)).rowcount
            if changed != 1:
                raise PlatformConflictError("Upload state changed during commit.")
            if token_hash:
                changed = db.execute("UPDATE managed_upload_grants SET state='used',attempt_updated_at=? WHERE id=? AND state='in_progress'",
                                     (self.now(), grant["id"])).rowcount
                if changed != 1:
                    raise PlatformConflictError("Upload grant changed during commit.")
            else:
                db.execute("UPDATE managed_upload_grants SET state='used',attempt_updated_at=? WHERE upload_id=? AND state IN ('issued','in_progress')",
                           (self.now(), upload_id))
            return self._view(self._row(db, upload_id))

    def cancel_from_grant(self, token_hash):
        with self.store.connection() as db, db:
            _begin_durable(db)
            grant = db.execute("SELECT upload_id FROM managed_upload_grants WHERE token_hash=?", (token_hash,)).fetchone()
            if grant is None:
                raise PlatformNotFoundError("Upload grant not found.")
            row = self._row(db, grant["upload_id"])
            if row["transport"] != "https" or row["state"] == "completed":
                raise PlatformConflictError("Upload cannot be cancelled.")
            if row["state"] == "prepared":
                db.execute("UPDATE managed_upload_sessions SET state='cancelled',reservation_active=0 WHERE id=? AND state='prepared'", (row["id"],))
            db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (row["id"],))
            result = self._view(self._row(db, row["id"]))
        self._stage(row["id"]).unlink(missing_ok=True)
        fsync_directory(self.staging)
        return result

    def append(self, upload_id, offset, content_base64):
        if type(offset) is not int or offset < 0 or not isinstance(content_base64, str) or len(content_base64) > ((MAX_CHUNK_BYTES + 2) // 3) * 4:
            raise PlatformValidationError("Invalid upload chunk.")
        try:
            data = base64.b64decode(content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PlatformValidationError("Invalid upload chunk encoding.") from exc
        if not 1 <= len(data) <= MAX_CHUNK_BYTES:
            raise PlatformValidationError("Invalid upload chunk size.")
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            if row["transport"] != "mcp_chunks":
                raise PlatformConflictError("HTTPS uploads must use the direct upload route.")
            if row["state"] != "prepared" or row["expires_at"] <= self.now():
                raise PlatformConflictError("Upload is not writable.")
            if offset < row["received"]:
                old = db.execute("SELECT size,sha256 FROM managed_upload_chunks WHERE upload_id=? AND offset=?", (upload_id, offset)).fetchone()
                if old and old["size"] == len(data) and old["sha256"] == _digest(data):
                    return self._view(row)
                raise PlatformConflictError("Chunk overlaps existing upload data.")
            if offset != row["received"] or offset + len(data) > row["size"]:
                raise PlatformConflictError("Chunk offset or size does not match the upload.")
            path = self._stage(upload_id)
            if path.is_symlink() or not path.is_file():
                raise PlatformConflictError("Upload staging data is unavailable.")
            if db.execute("SELECT COUNT(*) FROM managed_upload_chunks WHERE upload_id=?", (upload_id,)).fetchone()[0] >= 1024:
                raise PlatformValidationError("Upload exceeds the maximum chunk count.")
            with path.open("r+b") as f:
                f.truncate(offset)
                f.seek(offset)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            db.execute("INSERT INTO managed_upload_chunks(upload_id,offset,size,sha256) VALUES(?,?,?,?)", (upload_id, offset, len(data), _digest(data)))
            db.execute("UPDATE managed_upload_sessions SET received=? WHERE id=?", (offset + len(data), upload_id))
            return self._view(self._row(db, upload_id))

    def ingest(self, *, name, body, content_type, idempotency_key, provenance=None):
        """Use the upload lifecycle for internally produced, bounded artifact bytes."""
        limit = MAX_EXPORT_BYTES if isinstance(provenance, dict) and provenance.get("kind") == "workspace_export" else MAX_UPLOAD_BYTES
        if not isinstance(body, bytes) or len(body) > limit:
            raise PlatformValidationError("Artifact exceeds the bounded ingestion limit.")
        digest = _digest(body)
        intent = {"name": name, "size": len(body), "sha256": digest, "content_type": content_type,
                  "idempotency_key": idempotency_key, "provenance": provenance}
        session = self.begin(**intent)
        while session["state"] == "prepared" and session["received"] < len(body):
            offset = session["received"]
            chunk = base64.b64encode(body[offset:offset + MAX_CHUNK_BYTES]).decode("ascii")
            try:
                session = self.append(session["id"], offset, chunk)
            except PlatformConflictError:
                refreshed = self.begin(**intent)
                if refreshed["state"] != "completed" and refreshed["received"] <= offset:
                    raise
                session = refreshed
        return self.finalize(session["id"], digest)

    def cancel(self, upload_id):
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            if row["state"] == "completed":
                raise PlatformConflictError("A completed upload cannot be cancelled.")
            if row["state"] == "prepared":
                db.execute("UPDATE managed_upload_sessions SET state='cancelled',reservation_active=0 WHERE id=? AND state='prepared'", (upload_id,))
            db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (upload_id,))
            result = self._view(self._row(db, upload_id))
        if result["state"] == "cancelled":
            self._stage(upload_id).unlink(missing_ok=True)
            fsync_directory(self.staging)
        return result

    def finalize(self, upload_id, sha256):
        with self.store.connection() as db:
            row = self._row(db, upload_id)
            if row["state"] == "completed":
                if sha256 != row["sha256"]:
                    raise PlatformConflictError("Finalization digest does not match the upload intent.")
                media = db.execute("SELECT 1 FROM platform_media WHERE id=? AND tenant_id=? AND project_id=? AND deleted_at IS NULL", (row["media_id"], self.tenant_id, self.project_id)).fetchone()
                if media is None:
                    raise PlatformNotFoundError("Completed artifact is no longer available.")
                return self._view(row)
            if row["state"] != "prepared" or row["expires_at"] <= self.now():
                raise PlatformConflictError("Upload cannot be finalized.")
            if row["transport"] == "https":
                if (row["received"] != row["size"] or not isinstance(sha256, str) or not _HASH.fullmatch(sha256)
                        or (row["sha256"] and sha256 != row["sha256"])):
                    raise PlatformConflictError("HTTPS upload is not ready to finalize.")
                snapshot = dict(row)
                path = self._stage(upload_id) if self._stage(upload_id).exists() else self._final(upload_id)
            else:
                if sha256 != row["sha256"]:
                    raise PlatformConflictError("Finalization digest does not match the upload intent.")
                snapshot = dict(row)
                path = None
        if snapshot["transport"] == "https":
            try:
                size, actual_digest, identity = _hash_file(path)
                fits = file_type_fits(snapshot["content_type"], path)
            except OSError:
                raise PlatformConflictError("Upload staging data is unavailable.") from None
            if size != snapshot["size"] or actual_digest != sha256:
                raise PlatformValidationError("Upload size or SHA-256 does not match the declaration.")
            if not fits:
                raise PlatformValidationError("Upload content type does not match the bytes.")
            return self.commit_https(upload_id, None, actual_digest, identity)
        stage, final = self._stage(upload_id), self._final(upload_id)
        try:
            data, identity = _read_managed(stage, snapshot["size"])
            path = stage
        except FileNotFoundError:
            try:
                data, identity = _read_managed(final, snapshot["size"])
                path = final
            except OSError:
                raise PlatformConflictError("Upload staging data is unavailable.") from None
        except OSError:
            raise PlatformConflictError("Upload staging data is unavailable.") from None
        if len(data) != snapshot["size"] or snapshot["received"] != snapshot["size"] or _digest(data) != snapshot["sha256"]:
            raise PlatformValidationError("Upload size or SHA-256 does not match the declaration.")
        if not content_type_fits(snapshot["content_type"], _content_type(data), data[:16]):
            raise PlatformValidationError("Upload content type does not match the bytes.")
        with self.store.connection() as db, db:
            _begin_durable(db)
            row = self._row(db, upload_id)
            if row["state"] == "completed":
                media = db.execute("SELECT 1 FROM platform_media WHERE id=? AND tenant_id=? AND project_id=? AND deleted_at IS NULL", (row["media_id"], self.tenant_id, self.project_id)).fetchone()
                if media is None:
                    raise PlatformNotFoundError("Completed artifact is no longer available.")
                return self._view(row)
            if row["state"] != "prepared" or row["expires_at"] <= self.now() or any(row[key] != snapshot[key] for key in ("size", "received", "sha256", "content_type")):
                raise PlatformConflictError("Upload changed during finalization.")
            try:
                if _file_identity(path) != identity:
                    raise PlatformConflictError("Upload changed during finalization.")
            except OSError:
                raise PlatformConflictError("Upload data is unavailable.") from None
            if path == stage:
                if final.exists():
                    raise PlatformConflictError("Upload final data already exists.")
                with stage.open("r+b") as f:
                    f.flush()
                    os.fsync(f.fileno())
                fsync_directory(self.staging)
                stage.replace(final)
                fsync_directory(self.staging)
                fsync_directory(self.root)
            else:
                with final.open("r+b") as f:
                    f.flush()
                    os.fsync(f.fileno())
                fsync_directory(self.staging)
                fsync_directory(self.root)
            media_id = "med_" + secrets.token_hex(12)
            source = json.loads(row["provenance_json"] or "{}")
            metadata = {"stored_as": final.name, "storage_kind": "managed_file", "sha256": row["sha256"], "bytes": row["size"], "transfer": source.get("kind", "mcp_upload"), "provenance": source}
            db.execute("INSERT INTO platform_media(id,tenant_id,project_id,name,url,content_type,metadata_json) VALUES(?,?,?,?,?,?,?)",
                       (media_id, self.tenant_id, self.project_id, row["name"], "managed://" + media_id, row["content_type"], json.dumps(metadata)))
            changed = db.execute("UPDATE managed_upload_sessions SET state='completed',media_id=? WHERE id=? AND state='prepared'", (media_id, upload_id)).rowcount
            if changed != 1:
                raise PlatformConflictError("Upload state changed during finalization.")
            return self._view(self._row(db, upload_id))

    @classmethod
    def recover(cls, store: PlatformStore, *, now=time.time, grace_seconds=3600, verify_completed_https=True):
        """Sweep available storage; optionally hash completed HTTPS files outside write locks."""
        try:
            root = managed_media_root()
            staging = root / ".mcp-uploads"
            with os.scandir(root) as entries:
                root_entries = list(entries)
            if staging.is_symlink():
                raise OSError("Upload staging directory is unavailable.")
            with os.scandir(staging) as entries:
                stage_entries = list(entries)
        except OSError:
            return {"removed": 0, "failed": 0, "unavailable": 1}
        with store.connection() as db:
            cls.schema(db)
            rows = [dict(row) for row in db.execute("SELECT s.*,m.deleted_at AS media_deleted_at FROM managed_upload_sessions s LEFT JOIN platform_media m ON m.id=s.media_id AND m.tenant_id=s.tenant_id").fetchall()]
        removed = failed = unavailable = 0
        for row in rows:
            upload_id = str(row["id"])
            if not _ID.fullmatch(upload_id):
                continue
            stage = staging / (upload_id + ".part")
            final = root / (upload_id + ".stored")
            if row["transport"] == "https" and row["state"] == "prepared":
                with store.connection() as db:
                    active = db.execute("SELECT MAX(attempt_updated_at) FROM managed_upload_grants WHERE upload_id=? AND state='in_progress'", (upload_id,)).fetchone()[0]
                if active is not None and active > now() - STALE_HTTPS_ATTEMPT_SECONDS:
                    continue
                if active is not None:
                    with store.connection() as db, db:
                        _begin_durable(db)
                        db.execute("UPDATE managed_upload_grants SET state='issued' WHERE upload_id=? AND state='in_progress' AND attempt_updated_at<=?",
                                   (upload_id, now() - STALE_HTTPS_ATTEMPT_SECONDS))
            if row["state"] == "prepared" and row["expires_at"] <= now():
                if row["transport"] != "https":
                    try:
                        try:
                            _read_managed(stage, row["received"])
                        except FileNotFoundError:
                            _read_managed(final, row["size"])
                    except (OSError, PlatformConflictError):
                        unavailable += 1
                        continue
                with store.connection() as db, db:
                    _begin_durable(db)
                    db.execute("UPDATE managed_upload_sessions SET state='expired',reservation_active=CASE WHEN transport='https' THEN 0 ELSE reservation_active END WHERE id=? AND state='prepared' AND expires_at<=?", (upload_id, now()))
                    db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (upload_id,))
                continue
            if row["state"] == "prepared":
                if row["transport"] == "https":
                    if not stage.exists() and final.exists() and row["received"] == row["size"]:
                        try:
                            size, digest, _identity = _hash_file(final)
                            service = cls(store, row["tenant_id"], row["project_id"], row["subject"], now=now)
                            if size != row["size"]:
                                raise PlatformValidationError("Recovered upload size does not match.")
                            service.finalize(upload_id, digest)
                        except PlatformValidationError:
                            with store.connection() as db, db:
                                _begin_durable(db)
                                failed += db.execute("UPDATE managed_upload_sessions SET state='failed',reservation_active=0 WHERE id=? AND state='prepared'", (upload_id,)).rowcount
                                db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (upload_id,))
                        except (OSError, PlatformConflictError):
                            unavailable += 1
                        continue
                    try:
                        identity = _file_identity(stage)
                    except FileNotFoundError:
                        if row["received"]:
                            with store.connection() as db, db:
                                _begin_durable(db)
                                changed = db.execute("UPDATE managed_upload_sessions SET state='failed',reservation_active=0 WHERE id=? AND state='prepared' AND received=?", (upload_id, row["received"])).rowcount
                                if changed:
                                    db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (upload_id,))
                                    failed += changed
                        else:
                            unavailable += 1
                        continue
                    except OSError:
                        unavailable += 1
                        continue
                    if identity[2] < row["received"]:
                        with store.connection() as db, db:
                            _begin_durable(db)
                            failed += db.execute("UPDATE managed_upload_sessions SET state='failed',reservation_active=0 WHERE id=? AND state='prepared' AND received=?", (upload_id, row["received"])).rowcount
                            db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (upload_id,))
                    elif identity[2] > row["received"]:
                        with store.connection() as db, db:
                            _begin_durable(db)
                            current = db.execute("SELECT state,received FROM managed_upload_sessions WHERE id=?", (upload_id,)).fetchone()
                            try:
                                unchanged = _file_identity(stage) == identity
                            except OSError:
                                unchanged = False
                            if unchanged and current and current["state"] == "prepared" and current["received"] == row["received"]:
                                with stage.open("r+b") as stream:
                                    stream.truncate(row["received"])
                                    stream.flush()
                                    os.fsync(stream.fileno())
                    continue
                try:
                    data, identity = _read_managed(stage, row["received"])
                except (OSError, PlatformConflictError):
                    unavailable += 1
                    continue
                if len(data) < row["received"]:
                    with store.connection() as db, db:
                        _begin_durable(db)
                        try:
                            unchanged = _file_identity(stage) == identity
                        except OSError:
                            unchanged = False
                        if unchanged:
                            failed += db.execute("UPDATE managed_upload_sessions SET state='failed',reservation_active=0 WHERE id=? AND state='prepared' AND received=?", (upload_id, row["received"])).rowcount
                elif identity[2] > row["received"]:
                    with store.connection() as db, db:
                        _begin_durable(db)
                        current = db.execute("SELECT state,received FROM managed_upload_sessions WHERE id=?", (upload_id,)).fetchone()
                        try:
                            unchanged = _file_identity(stage) == identity
                        except OSError:
                            unchanged = False
                        if unchanged and current and current["state"] == "prepared" and current["received"] == row["received"]:
                            with stage.open("r+b") as stream:
                                stream.truncate(row["received"])
                                stream.flush()
                                os.fsync(stream.fileno())
                continue
            if row["state"] == "failed" and row["reservation_active"]:
                with store.connection() as db, db:
                    _begin_durable(db)
                    db.execute("UPDATE managed_upload_sessions SET reservation_active=0 WHERE id=? AND state='failed'", (upload_id,))
                    db.execute("UPDATE managed_upload_grants SET state='revoked' WHERE upload_id=? AND state!='used'", (upload_id,))
            if row["state"] != "completed":
                continue
            if row["media_deleted_at"] is not None:
                with store.connection() as db, db:
                    _begin_durable(db)
                    db.execute("UPDATE managed_upload_sessions SET reservation_active=0 WHERE id=? AND state='completed'", (upload_id,))
                continue
            try:
                if row["transport"] == "https" and not verify_completed_https:
                    identity = _file_identity(final)
                    healthy = identity[2] == row["size"]
                elif row["transport"] == "https":
                    size, digest, identity = _hash_file(final)
                    healthy = size == row["size"] and digest == row["sha256"]
                else:
                    data, identity = _read_managed(final, row["size"])
                    healthy = len(data) == row["size"] and _digest(data) == row["sha256"]
            except (OSError, PlatformConflictError):
                unavailable += 1
                continue
            if healthy:
                continue
            with store.connection() as db, db:
                _begin_durable(db)
                try:
                    unchanged = _file_identity(final) == identity
                except OSError:
                    unchanged = False
                if unchanged:
                    changed = db.execute("UPDATE managed_upload_sessions SET state='failed',reservation_active=0 WHERE id=? AND state='completed' AND sha256=? AND size=? AND media_id=?", (upload_id, row["sha256"], row["size"], row["media_id"])).rowcount
                    if changed:
                        db.execute("UPDATE platform_media SET deleted_at=CURRENT_TIMESTAMP WHERE id=? AND tenant_id=? AND project_id=?", (row["media_id"], row["tenant_id"], row["project_id"]))
                        failed += 1
        cutoff = now() - grace_seconds
        for directory, entries, suffix in ((staging, stage_entries, ".part"), (root, root_entries, ".stored")):
            for entry in entries:
                if not entry.name.endswith(suffix) or not _ID.fullmatch(entry.name[:-len(suffix)]):
                    continue
                path = directory / entry.name
                try:
                    if path.lstat().st_mtime > cutoff:
                        continue
                except OSError:
                    unavailable += 1
                    continue
                upload_id = entry.name[:-len(suffix)]
                with store.connection() as db, db:
                    _begin_durable(db)
                    current = db.execute("SELECT state,media_id FROM managed_upload_sessions WHERE id=?", (upload_id,)).fetchone()
                    if current and (current["state"] == "prepared" or (suffix == ".stored" and current["media_id"])):
                        continue
                    try:
                        if path.lstat().st_mtime <= cutoff:
                            path.unlink()
                            fsync_directory(directory)
                            removed += 1
                    except FileNotFoundError:
                        pass
                    except OSError:
                        unavailable += 1
        for row in rows:
            upload_id = str(row["id"])
            if not _ID.fullmatch(upload_id) or row["media_id"]:
                continue
            try:
                roots_before = (_file_identity(root, allow_directory=True), _file_identity(staging, allow_directory=True))
                def absent(path):
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        return True
                    return False
                missing = absent(staging / (upload_id + ".part")) and absent(root / (upload_id + ".stored"))
                if not missing or roots_before != (_file_identity(root, allow_directory=True), _file_identity(staging, allow_directory=True)):
                    continue
            except OSError:
                unavailable += 1
                continue
            with store.connection() as db, db:
                _begin_durable(db)
                db.execute("UPDATE managed_upload_sessions SET reservation_active=0 WHERE id=? AND state IN ('failed','expired','cancelled')", (upload_id,))
                old = db.execute("SELECT id FROM managed_upload_sessions WHERE id=? AND state IN ('cancelled','expired','failed') AND media_id IS NULL AND reservation_active=0 AND created_at<?", (upload_id, now() - TERMINAL_RETENTION_SECONDS)).fetchone()
                if old:
                    db.execute("DELETE FROM managed_upload_chunks WHERE upload_id=?", (upload_id,))
                    db.execute("DELETE FROM managed_upload_grants WHERE upload_id=?", (upload_id,))
                    db.execute("DELETE FROM managed_upload_sessions WHERE id=?", (upload_id,))
        return {"removed": removed, "failed": failed, "unavailable": unavailable}
