"""Validate media bytes and technical properties before social publishing."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import struct
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable


# https://support.google.com/youtube/answer/15424877
PLATFORM_DURATION_SECONDS: dict[str, tuple[float, float]] = {
    "youtube": (0.0, 180.0),
    # https://developers.facebook.com/documentation/video-api/guides/reels-publishing#requirements
    "facebook": (3.0, 90.0),
    # https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media#reels-specs
    "instagram": (3.0, 900.0),
}
# YouTube's 256 GB upload ceiling; duration is checked separately.
# https://support.google.com/youtube/answer/71673
YOUTUBE_MAX_FILE_BYTES = 256_000_000_000
# The current Facebook Reels Publishing API spec publishes no maximum file size.
# https://developers.facebook.com/documentation/video-api/guides/reels-publishing
FACEBOOK_MAX_FILE_BYTES = None
# Meta's current Reels API spec lists 300 MB; older examples list 1 GB.
# https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media#reels-specs
INSTAGRAM_MAX_FILE_BYTES = 300_000_000
PLATFORM_MAX_FILE_BYTES: dict[str, int | None] = {
    "youtube": YOUTUBE_MAX_FILE_BYTES,
    "facebook": FACEBOOK_MAX_FILE_BYTES,
    "instagram": INSTAGRAM_MAX_FILE_BYTES,
}
PLATFORM_MIN_FPS = {"youtube": 23.0, "facebook": 24.0, "instagram": 23.0}
SUPPORTED_PLATFORMS = tuple(PLATFORM_DURATION_SECONDS)
HASH_CHUNK_BYTES = 1_048_576
FFPROBE_TIMEOUT_SECONDS = 30
EXPECTED_RATIO = 9 / 16
RATIO_TOLERANCE = 0.02
MIN_WIDTH = 720
MIN_HEIGHT = 1280
_MIN_FPS = 23.0
_MAX_FPS = 60.0
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass
class PreflightResult:
    ok: bool
    platform_ok: dict[str, bool]
    problems: list[str]
    probe: dict[str, Any]


def ffprobe_json(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Run ffprobe without a shell and return its JSON document."""
    try:
        completed = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", os.fspath(path),
            ],
            capture_output=True,
            text=True,
            timeout=FFPROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("ffprobe timed out.") from None
    except OSError:
        raise ValueError("ffprobe is unavailable.") from None
    if completed.returncode != 0:
        raise ValueError("ffprobe could not inspect the media.")
    try:
        result = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError):
        raise ValueError("ffprobe returned invalid JSON.") from None
    if type(result) is not dict:
        raise ValueError("ffprobe returned invalid JSON.")
    return result


_MP4_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
_MP4_VIDEO_CODECS = {b"avc1": "h264", b"avc3": "h264", b"hvc1": "hevc", b"hev1": "hevc"}
_MP4_AUDIO_CODECS = {b"mp4a": "aac"}


def _mp4_boxes(data: bytes, start: int, end: int):
    offset = start
    while offset + 8 <= end:
        size = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        header = 8
        if size == 1:
            if offset + 16 > end:
                return
            size = int.from_bytes(data[offset + 8:offset + 16], "big")
            header = 16
        elif size == 0:
            size = end - offset
        if size < header or offset + size > end:
            return
        yield kind, offset + header, offset + size
        offset += size


def _mp4_full_box_times(data: bytes, start: int) -> tuple[int, int]:
    """Return (timescale, duration) from an mvhd or mdhd full box body."""
    version = data[start]
    if version == 1:
        return int.from_bytes(data[start + 20:start + 24], "big"), int.from_bytes(data[start + 24:start + 32], "big")
    return int.from_bytes(data[start + 12:start + 16], "big"), int.from_bytes(data[start + 16:start + 20], "big")


def mp4_probe_json(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read duration, frame size, frame rate and codecs from MP4 boxes (no ffprobe needed).

    Returns an ffprobe-shaped document with only the fields preflight uses. The moov box is read
    into memory once; it is small for short videos.
    """
    media = Path(path)
    with media.open("rb") as handle:
        file_size = media.stat().st_size
        moov: bytes | None = None
        offset = 0
        while offset + 8 <= file_size:
            handle.seek(offset)
            header = handle.read(16)
            size = int.from_bytes(header[0:4], "big")
            kind = header[4:8]
            if size == 1:
                size = int.from_bytes(header[8:16], "big")
            elif size == 0:
                size = file_size - offset
            if size < 8:
                break
            if kind == b"moov":
                if size > 64 * 1024 * 1024:
                    raise ValueError("MP4 moov box is too large.")
                handle.seek(offset)
                moov = handle.read(size)
                break
            offset += size
    if moov is None:
        raise ValueError("MP4 moov box not found.")
    duration = None
    streams: list[dict[str, Any]] = []
    for kind, start, end in _mp4_boxes(moov, 8, len(moov)):
        if kind == b"mvhd":
            timescale, value = _mp4_full_box_times(moov, start)
            if timescale:
                duration = value / timescale
        if kind != b"trak":
            continue
        track: dict[str, Any] = {}

        def walk(begin: int, finish: int) -> None:
            for sub, s0, s1 in _mp4_boxes(moov, begin, finish):
                if sub == b"tkhd":
                    track["width"] = int.from_bytes(moov[s1 - 8:s1 - 6], "big")
                    track["height"] = int.from_bytes(moov[s1 - 4:s1 - 2], "big")
                elif sub == b"mdhd":
                    track["timescale"], track["duration"] = _mp4_full_box_times(moov, s0)
                elif sub == b"hdlr":
                    track["handler"] = moov[s0 + 8:s0 + 12]
                elif sub == b"stsd" and s0 + 16 <= s1:
                    track["entry"] = moov[s0 + 12:s0 + 16]
                elif sub == b"stts" and s0 + 8 <= s1:
                    count = int.from_bytes(moov[s0 + 4:s0 + 8], "big")
                    samples = 0
                    for index in range(min(count, 100_000)):
                        base = s0 + 8 + index * 8
                        if base + 8 > s1:
                            break
                        samples += int.from_bytes(moov[base:base + 4], "big")
                    track["samples"] = samples
                elif sub in _MP4_CONTAINERS:
                    walk(s0, s1)

        walk(start, end)
        handler = track.get("handler")
        entry = track.get("entry", b"")
        if handler == b"vide":
            stream: dict[str, Any] = {
                "codec_type": "video", "codec_name": _MP4_VIDEO_CODECS.get(entry, entry.decode("latin-1")),
                "width": track.get("width"), "height": track.get("height"),
            }
            if track.get("timescale") and track.get("duration") and track.get("samples"):
                seconds = track["duration"] / track["timescale"]
                stream["duration"] = str(seconds)
                stream["avg_frame_rate"] = str(track["samples"] / seconds) if seconds > 0 else ""
            streams.append(stream)
        elif handler == b"soun":
            streams.append({"codec_type": "audio", "codec_name": _MP4_AUDIO_CODECS.get(entry, entry.decode("latin-1"))})
    document: dict[str, Any] = {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}, "streams": streams}
    if duration is not None:
        document["format"]["duration"] = str(duration)
    return document


def default_probe(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Use ffprobe when installed; otherwise read the MP4 boxes directly."""
    try:
        return ffprobe_json(path)
    except ValueError as exc:
        if str(exc) != "ffprobe is unavailable.":
            raise
    return mp4_probe_json(path)


def _file_sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            count += len(chunk)
    return digest.hexdigest(), count


def _moov_info(path: Path) -> tuple[int | None, bool | None]:
    """Return the moov offset and whether it precedes mdat, without reading payloads."""
    try:
        file_size = path.stat().st_size
        offset = 0
        moov_offset: int | None = None
        mdat_offset: int | None = None
        with path.open("rb") as stream:
            while offset + 8 <= file_size:
                stream.seek(offset)
                header = stream.read(8)
                if len(header) != 8:
                    break
                atom_size, atom_type = struct.unpack(">I4s", header)
                header_size = 8
                if atom_size == 1:
                    extended = stream.read(8)
                    if len(extended) != 8:
                        return None, None
                    atom_size = struct.unpack(">Q", extended)[0]
                    header_size = 16
                elif atom_size == 0:
                    atom_size = file_size - offset
                if atom_size < header_size or offset + atom_size > file_size:
                    return None, None
                if atom_type == b"moov":
                    moov_offset = offset
                elif atom_type == b"mdat":
                    mdat_offset = offset
                offset += atom_size
    except OSError:
        return None, None
    if moov_offset is None:
        return None, None
    return moov_offset, mdat_offset is not None and moov_offset < mdat_offset


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _fps(value: Any) -> float | None:
    try:
        result = float(Fraction(str(value)))
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _container(format_info: dict[str, Any]) -> tuple[str, bool]:
    names = [name.strip().lower() for name in str(format_info.get("format_name") or "").split(",")]
    accepted = [name for name in names if name in {"mp4", "mov"}]
    return (accepted[0] if accepted else "", bool(accepted))


def _probe_summary(probe_doc: dict[str, Any], moov_offset: int | None, moov_before_mdat: bool | None) -> tuple[dict[str, Any], bool]:
    format_info = probe_doc.get("format")
    format_info = format_info if type(format_info) is dict else {}
    streams = probe_doc.get("streams")
    streams = streams if type(streams) is list else []
    videos = [stream for stream in streams if type(stream) is dict and stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if type(stream) is dict and stream.get("codec_type") == "audio"]
    video = videos[0] if videos else {}
    audio_codecs = [str(stream.get("codec_name") or "").lower() for stream in audios]

    container, container_ok = _container(format_info)
    video_codec = str(video.get("codec_name") or "").lower()
    audio_codec = "aac" if "aac" in audio_codecs else (audio_codecs[0] if audio_codecs else "")
    width = video.get("width")
    height = video.get("height")
    width = width if type(width) is int and width > 0 else None
    height = height if type(height) is int and height > 0 else None
    duration = _number(format_info.get("duration"))
    if duration is None:
        duration = _number(video.get("duration"))
    fps = _fps(video.get("avg_frame_rate")) or _fps(video.get("r_frame_rate"))
    bitrate_value = format_info.get("bit_rate")
    try:
        bitrate = int(bitrate_value) if bitrate_value is not None else None
    except (TypeError, ValueError, OverflowError):
        bitrate = None

    summary = {
        "container": container,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "fps": fps,
        "duration": duration,
        "width": width,
        "height": height,
        "audio": audio_codec == "aac",
        "bitrate": bitrate,
        "moov_atom_offset_bytes": moov_offset,
        "moov_before_mdat": moov_before_mdat,
    }
    return summary, container_ok


def preflight(
    path: str | os.PathLike[str],
    *,
    expected_sha256: str,
    platforms: list[str],
    probe: Callable[[str], dict[str, Any]] = default_probe,
) -> PreflightResult:
    """Check integrity and destination compatibility without returning host paths."""
    if type(expected_sha256) is not str or not _SHA256.fullmatch(expected_sha256):
        raise ValueError("expected_sha256 must be 64 lowercase hexadecimal characters.")
    if type(platforms) is not list or not platforms or any(p not in SUPPORTED_PLATFORMS for p in platforms):
        raise ValueError("platforms must contain supported destinations.")
    selected = list(dict.fromkeys(platforms))
    media_path = Path(path)
    problems: list[str] = []
    integrity_ok = False
    try:
        actual_sha256, actual_bytes = _file_sha256(media_path)
        integrity_ok = actual_sha256 == expected_sha256
        if not integrity_ok:
            problems.append("Media SHA-256 does not match the expected value.")
    except OSError:
        actual_bytes = 0
        problems.append("Media bytes could not be read for integrity verification.")

    try:
        probe_doc = probe(os.fspath(media_path))
        if type(probe_doc) is not dict:
            raise ValueError
    except Exception:
        probe_doc = {}
        problems.append("Media inspection failed.")

    moov_offset, moov_before_mdat = _moov_info(media_path)
    summary, container_ok = _probe_summary(probe_doc, moov_offset, moov_before_mdat)
    if not container_ok:
        problems.append("Video container must be MP4 or MOV.")
    video_codec = summary["video_codec"]
    codec_ok = video_codec in {"h264", "hevc"}
    if not codec_ok:
        problems.append("Video codec must be H.264 or HEVC.")
    elif video_codec == "hevc":
        problems.append("HEVC is accepted with a compatibility warning; H.264 is preferred.")
    if summary["audio_codec"] != "aac":
        problems.append("An AAC audio stream is required.")
    width = summary["width"]
    height = summary["height"]
    ratio_ok = (
        width is not None and height is not None
        and height > width
        and abs((width / height) / EXPECTED_RATIO - 1.0) <= RATIO_TOLERANCE
    )
    dimensions_ok = width is not None and height is not None and width >= MIN_WIDTH and height >= MIN_HEIGHT
    if not ratio_ok:
        problems.append("Video must be vertical 9:16 within 2 percent.")
    if not dimensions_ok:
        problems.append("Video must be at least 720x1280.")
    fps = summary["fps"]
    common_fps_ok = fps is not None and _MIN_FPS <= fps <= _MAX_FPS
    if not common_fps_ok:
        problems.append("Video frame rate must be between 23 and 60 FPS.")
    duration = summary["duration"]
    if duration is None or duration <= 0:
        problems.append("Video duration could not be determined.")
    if moov_offset is not None and moov_before_mdat is False:
        problems.append("The moov atom follows media data; faststart is recommended for URL fetch.")

    common_ok = (
        integrity_ok and container_ok and codec_ok
        and summary["audio_codec"] == "aac"
        and ratio_ok and dimensions_ok and common_fps_ok
        and duration is not None and duration > 0
    )
    platform_ok: dict[str, bool] = {}
    for platform in selected:
        min_duration, max_duration = PLATFORM_DURATION_SECONDS[platform]
        platform_duration_ok = duration is not None and min_duration <= duration <= max_duration
        if not platform_duration_ok:
            problems.append(
                f"{platform} video duration must be between {min_duration:g} and {max_duration:g} seconds."
            )
        platform_fps_ok = fps is not None and PLATFORM_MIN_FPS[platform] <= fps <= _MAX_FPS
        if common_fps_ok and not platform_fps_ok:
            problems.append(
                f"{platform} video frame rate must be between {PLATFORM_MIN_FPS[platform]:g} and 60 FPS."
            )
        max_bytes = PLATFORM_MAX_FILE_BYTES[platform]
        file_size_ok = max_bytes is None or actual_bytes <= max_bytes
        if not file_size_ok:
            problems.append(f"{platform} video exceeds its {max_bytes}-byte file-size limit.")
        platform_ok[platform] = common_ok and platform_duration_ok and platform_fps_ok and file_size_ok

    return PreflightResult(
        ok=all(platform_ok.values()),
        platform_ok=platform_ok,
        problems=list(dict.fromkeys(problems)),
        probe=summary,
    )


__all__ = [
    "FACEBOOK_MAX_FILE_BYTES",
    "FFPROBE_TIMEOUT_SECONDS",
    "INSTAGRAM_MAX_FILE_BYTES",
    "PLATFORM_DURATION_SECONDS",
    "PLATFORM_MAX_FILE_BYTES",
    "PreflightResult",
    "YOUTUBE_MAX_FILE_BYTES",
    "ffprobe_json",
    "preflight",
]
