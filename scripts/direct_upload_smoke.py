#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import sys
import tempfile
import zlib
from urllib.parse import urlsplit

BLOCK_BYTES = 1024 * 1024
TEXT_PATTERN = b"Lynewright direct HTTPS smoke\n"
BINARY_PATTERN = bytes(range(256))
_WEBP_SAMPLE = base64.b64decode("UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEAAUAmJaQAA3AA/v89WAAAAA==")
_WEBP_VP8_CHUNK = _WEBP_SAMPLE[12:8 + int.from_bytes(_WEBP_SAMPLE[4:8], "little")]


def _write_zeros(stream, size: int) -> None:
    block = bytes(BLOCK_BYTES)
    while size:
        chunk = block[:min(len(block), size)]
        stream.write(chunk)
        size -= len(chunk)


def _png_chunk(stream, kind: bytes, payload: bytes) -> None:
    stream.write(struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload)))


def _jpeg_segment(marker: int, payload: bytes) -> bytes:
    return b"\xff" + bytes((marker,)) + struct.pack(">H", len(payload) + 2) + payload


def _write_jpeg(path: Path, size: int) -> None:
    dqt = _jpeg_segment(0xDB, b"\x00" + b"\x01" * 64)
    sof = _jpeg_segment(0xC0, b"\x08" + struct.pack(">HHB", 1, 1, 1) + b"\x01\x11\x00")
    counts = b"\x01" + bytes(15)
    dht = _jpeg_segment(0xC4, b"\x00" + counts + b"\x00") + _jpeg_segment(0xC4, b"\x10" + counts + b"\x00")
    prefix = b"\xff\xd8" + dqt + sof + dht
    suffix = _jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00") + b"\x3f\xff\xd9"
    remaining = size - len(prefix) - len(suffix)
    if remaining < 0:
        raise ValueError("generated JPEG size is too small")
    with path.open("wb") as stream:
        stream.write(prefix)
        while remaining:
            segment_size = min(65537, remaining)
            tail = remaining - segment_size
            if 0 < tail < 4:
                segment_size -= 4 - tail
            if segment_size < 4:
                raise ValueError("generated JPEG size cannot be represented exactly")
            stream.write(_jpeg_segment(0xFE, b"x" * (segment_size - 4)))
            remaining -= segment_size
        stream.write(suffix)


def _write_webp(path: Path, size: int) -> None:
    vp8x = b"\x00" * 4 + b"\x00" * 6
    prefix = b"WEBP" + b"VP8X" + struct.pack("<I", len(vp8x)) + vp8x + _WEBP_VP8_CHUNK
    remaining = size - 8 - len(prefix)
    if remaining < 0 or remaining and (remaining < 8 or remaining & 1):
        raise ValueError("generated WebP size cannot be represented exactly")
    with path.open("wb") as stream:
        stream.write(b"RIFF" + struct.pack("<I", size - 8) + prefix)
        if remaining:
            stream.write(b"JUNK" + struct.pack("<I", remaining - 8))
            _write_zeros(stream, remaining - 8)


def _write_png(path: Path, size: int) -> None:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    image_data = zlib.compress(b"\x00\x00\x00\x00")
    base_size = 8 + 25 + len(image_data) + 12 + 12
    text_size = size - base_size - 12
    if text_size < 8:
        raise ValueError("generated PNG size is too small")
    with path.open("wb") as stream:
        stream.write(b"\x89PNG\r\n\x1a\n")
        _png_chunk(stream, b"IHDR", ihdr)
        _png_chunk(stream, b"IDAT", image_data)
        stream.write(struct.pack(">I", text_size) + b"tEXt")
        crc = zlib.crc32(b"tEXt")
        prefix = b"Comment\x00"
        stream.write(prefix)
        crc = zlib.crc32(prefix, crc)
        remaining = text_size - len(prefix)
        block = b"x" * BLOCK_BYTES
        while remaining:
            chunk = block[:min(len(block), remaining)]
            stream.write(chunk)
            crc = zlib.crc32(chunk, crc)
            remaining -= len(chunk)
        stream.write(struct.pack(">I", crc))
        _png_chunk(stream, b"IEND", b"")


def _vint(value: int) -> bytes:
    for length in range(1, 9):
        if value < (1 << (7 * length)) - 1:
            encoded = value | (1 << (7 * length))
            return encoded.to_bytes(length, "big")
    raise ValueError("generated WebM size is too large")


def _write_webm(path: Path, size: int) -> None:
    header = bytes.fromhex("1a45dfa39f4286810142f7810142f2810442f381084282847765626d4287810442858102")
    segment = b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff"
    remaining = size - len(header) - len(segment)
    if remaining < 0:
        raise ValueError("generated WebM size is too small")
    with path.open("wb") as stream:
        stream.write(header + segment)
        if remaining:
            for length in range(1, 9):
                payload_size = remaining - 1 - length
                if payload_size >= 0 and payload_size < (1 << (7 * length)) - 1:
                    stream.write(b"\xec" + _vint(payload_size))
                    _write_zeros(stream, payload_size)
                    break
            else:
                raise ValueError("generated WebM size is unsupported")


def _write_generated(path: Path, size: int, content_type: str) -> None:
    if size < 1:
        raise ValueError("generated file size must be positive")
    if content_type == "text/plain":
        pattern = TEXT_PATTERN
        block = pattern * max(1, BLOCK_BYTES // len(pattern))
        with path.open("wb") as stream:
            remaining = size
            while remaining:
                chunk = block[:min(len(block), remaining)]
                stream.write(chunk)
                remaining -= len(chunk)
        return
    if content_type == "application/octet-stream":
        block = BINARY_PATTERN * (BLOCK_BYTES // len(BINARY_PATTERN))
        with path.open("wb") as stream:
            remaining = size
            while remaining:
                chunk = block[:min(len(block), remaining)]
                stream.write(chunk)
                remaining -= len(chunk)
        return
    if content_type == "application/json":
        if size < 2:
            raise ValueError("generated JSON size must be at least two bytes")
        with path.open("wb") as stream:
            stream.write(b'"')
            _write_repeated(stream, b"x", size - 2)
            stream.write(b'"')
        return
    if content_type == "image/jpeg":
        _write_jpeg(path, size)
        return
    if content_type == "image/webp":
        _write_webp(path, size)
        return
    if content_type == "image/png":
        _write_png(path, size)
        return
    if content_type in {"video/mp4", "audio/mp4"}:
        if size < 32:
            raise ValueError("generated MP4 size must be at least 32 bytes")
        brand = b"M4A " if content_type == "audio/mp4" else b"isom"
        with path.open("wb") as stream:
            stream.write(struct.pack(">I4s4sI", 16, b"ftyp", brand, 0x200))
            stream.write(struct.pack(">I4s", 8, b"moov"))
            stream.write(struct.pack(">I4s", size - 24, b"mdat"))
            _write_zeros(stream, size - 32)
        return
    if content_type == "video/webm":
        _write_webm(path, size)
        return
    if content_type == "audio/wav":
        if size < 44:
            raise ValueError("generated WAV size must be at least 44 bytes")
        data_size = size - 44 - ((size - 44) % 2)
        with path.open("wb") as stream:
            stream.write(b"RIFF" + struct.pack("<I", size - 8) + b"WAVE")
            stream.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 8000, 1, 8))
            stream.write(b"data" + struct.pack("<I", data_size))
            _write_zeros(stream, data_size)
            if data_size != size - 44:
                stream.write(b"\x00")
        return
    if content_type == "audio/mpeg":
        if size < 10 or size - 10 > 0x0FFFFFFF:
            raise ValueError("generated MPEG size is unsupported")
        tag_size = size - 10
        syncsafe = bytes(((tag_size >> 21) & 0x7F, (tag_size >> 14) & 0x7F, (tag_size >> 7) & 0x7F, tag_size & 0x7F))
        with path.open("wb") as stream:
            stream.write(b"ID3\x04\x00\x00" + syncsafe)
            _write_zeros(stream, tag_size)
        return
    raise ValueError("generated content type is unsupported")


def _write_repeated(stream, pattern: bytes, size: int) -> None:
    block = pattern * max(1, BLOCK_BYTES // len(pattern))
    while size:
        chunk = block[:min(len(block), size)]
        stream.write(chunk)
        size -= len(chunk)


def _sha256(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(BLOCK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _read_url(flag_value: str | None, env_name: str, *, required: bool) -> str | None:
    value = flag_value or os.environ.get(env_name, "").strip()
    if value:
        return value
    if required:
        if sys.stdin.isatty():
            print("Enter the PUT URL (input is not echoed by this tool):", file=sys.stderr)
        value = sys.stdin.readline().strip()
        if not value:
            raise ValueError("PUT URL is required")
        return value
    return None


def _connection(url: str, timeout: float):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("URL must be an HTTP or HTTPS URL")
    if parsed.scheme == "https":
        connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=timeout, context=ssl.create_default_context())
    else:
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    return connection, path


def _abort(connection: http.client.HTTPConnection) -> None:
    if connection.sock is not None:
        connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


def _check(label: str, passed: bool) -> bool:
    print(f"{'PASS' if passed else 'FAIL'}: {label}")
    return passed


def _put(url: str, path: Path, size: int, sha256: str, content_type: str, timeout: float, interrupt_percent: float | None):
    connection, request_path = _connection(url, timeout)
    sent = 0
    target = max(1, int(size * interrupt_percent / 100)) if interrupt_percent is not None else None
    try:
        connection.putrequest("PUT", request_path)
        connection.putheader("Content-Type", content_type)
        connection.putheader("Content-Length", str(size))
        connection.putheader("Connection", "close")
        connection.endheaders()
        with path.open("rb") as stream:
            while chunk := stream.read(BLOCK_BYTES):
                if target is not None and sent + len(chunk) > target:
                    chunk = chunk[:target - sent]
                if chunk:
                    connection.send(chunk)
                    sent += len(chunk)
                    print(f"PUT progress: {sent}/{size} bytes ({sent * 100 / size:.1f}%)")
                if target is not None and sent >= target:
                    _abort(connection)
                    return {"interrupted": True, "sent": sent}
        if sent != size:
            raise ValueError("local file changed while uploading")
        response = connection.getresponse()
        status = response.status
        body = response.read(64 * 1024)
        try:
            payload = json.loads(body) if body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        return {"interrupted": False, "status": status, "payload": payload, "sent": sent, "sha256": sha256}
    finally:
        connection.close()


def _range_check(url: str, source: Path, size: int, start: int, end: int, timeout: float) -> bool:
    connection, path = _connection(url, timeout)
    try:
        connection.request("GET", path, headers={"Range": f"bytes={start}-{end}", "Connection": "close"})
        response = connection.getresponse()
        with source.open("rb") as stream:
            stream.seek(start)
            expected = stream.read(end - start + 1)
        actual = response.read(end - start + 2)
        correct = (
            response.status == 206
            and response.getheader("Content-Range") == f"bytes {start}-{end}/{size}"
            and actual == expected
        )
        return correct
    finally:
        connection.close()


def _download(url: str, source: Path, size: int, expected_sha: str, timeout: float) -> bool:
    connection, path = _connection(url, timeout)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        print(f"Download HTTP status: {response.status}")
        status_ok = _check("download HTTP 200", response.status == 200)
        digest = hashlib.sha256()
        identical = True
        downloaded = 0
        with source.open("rb") as stream:
            while expected := stream.read(BLOCK_BYTES):
                actual = response.read(len(expected))
                if actual != expected:
                    identical = False
                digest.update(actual)
                downloaded += len(actual)
                if len(actual) != len(expected):
                    break
        identical = identical and response.read(1) == b"" and downloaded == size
        hash_ok = digest.hexdigest() == expected_sha
        same = _check("full download bytes match the source", identical)
        hashed = _check("full download SHA-256 matches", hash_ok)
    finally:
        connection.close()

    middle = size // 2
    ranges = ((0, 0, "first-byte range"), (middle, min(size - 1, middle + 31), "middle range"), (size - 1, size - 1, "last-byte range"))
    range_results = [_check(label, _range_check(url, source, size, start, end, timeout)) for start, end, label in ranges]
    return status_ok and same and hashed and all(range_results)


def _run(args) -> int:
    read_put_from_stdin = not args.put_url and not os.environ.get("LYNEWRIGHT_PUT_URL", "").strip()
    put_url = _read_url(args.put_url, "LYNEWRIGHT_PUT_URL", required=True)
    download_url = args.download_url or os.environ.get("LYNEWRIGHT_DOWNLOAD_URL", "").strip() or None
    if not download_url and read_put_from_stdin:
        if sys.stdin.isatty():
            print("Optional download URL (press Enter to skip):", file=sys.stderr)
        download_url = sys.stdin.readline().strip() or None
    if args.timeout <= 0:
        raise ValueError("timeout must be positive")
    if args.interrupt_at_percent is not None and not 0 < args.interrupt_at_percent < 100:
        raise ValueError("interrupt percentage must be between 0 and 100")

    def exercise(path: Path) -> int:
        size, digest = _sha256(path)
        if size == 0:
            raise ValueError("upload file must not be empty")
        print(f"Local size: {size}")
        print(f"Local SHA-256: {digest}")
        outcome = _put(put_url, path, size, digest, args.content_type, args.timeout, args.interrupt_at_percent)
        if outcome["interrupted"]:
            print("HTTP status: connection intentionally closed before a response")
            return 0 if _check("intentional interrupted upload", outcome["sent"] >= size * args.interrupt_at_percent / 100) else 1

        payload = outcome["payload"]
        print(f"HTTP status: {outcome['status']}")
        print(f"state: {payload.get('state', '<missing>')}")
        print(f"media_id: {payload.get('media_id', '<missing>')}")
        print(f"sha256: {payload.get('sha256', '<missing>')}")
        print(f"size: {payload.get('size', '<missing>')}")
        checks = [
            _check("upload HTTP 200", outcome["status"] == 200),
            _check("upload state is completed", payload.get("state") == "completed"),
            _check("server SHA-256 matches local file", payload.get("sha256") == digest),
            _check("server size matches local file", payload.get("size") == size),
            _check("media id returned", bool(payload.get("media_id"))),
        ]
        if download_url and all(checks):
            checks.append(_download(download_url, path, size, digest, args.timeout))
        return 0 if all(checks) else 1

    if args.file is not None:
        if not args.file.is_file():
            raise ValueError("input file is unavailable")
        return exercise(args.file)

    with tempfile.TemporaryDirectory(prefix="direct-https-smoke-") as directory:
        path = Path(directory) / "generated-upload"
        _write_generated(path, args.generate_bytes, args.content_type)
        return exercise(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke-test a managed direct HTTPS upload without printing bearer URLs.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="local file to upload")
    source.add_argument("--generate-bytes", type=int, help="generate an exact-size file for --content-type")
    parser.add_argument("--put-url", help="prefer LYNEWRIGHT_PUT_URL or stdin so bearer material avoids shell history")
    parser.add_argument("--download-url", help="optional media link; also accepts LYNEWRIGHT_DOWNLOAD_URL")
    parser.add_argument("--content-type", default="text/plain")
    parser.add_argument("--interrupt-at-percent", type=float)
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except (OSError, ValueError, http.client.HTTPException, ssl.SSLError, TimeoutError) as exc:
        print(f"FAIL: smoke tool could not complete ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
