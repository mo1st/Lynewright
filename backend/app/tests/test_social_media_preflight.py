from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.social.media_preflight import ffprobe_json, preflight


def _probe(
    *,
    duration: float = 60.0,
    width: int = 720,
    height: int = 1280,
    video_codec: str = "h264",
    audio_codec: str = "aac",
) -> dict:
    streams = [{
        "codec_type": "video",
        "codec_name": video_codec,
        "width": width,
        "height": height,
        "avg_frame_rate": "30/1",
    }]
    if audio_codec:
        streams.append({"codec_type": "audio", "codec_name": audio_codec})
    return {
        "format": {
            "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            "duration": str(duration),
            "bit_rate": "400000",
        },
        "streams": streams,
    }


def _mp4_boxes(*names: str) -> bytes:
    boxes = []
    for name in names:
        payload = b"isom" if name == "ftyp" else (b"x" if name == "mdat" else b"")
        boxes.append((len(payload) + 8).to_bytes(4, "big") + name.encode("ascii") + payload)
    return b"".join(boxes)


def _expected(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_preflight_passes_valid_vertical_mp4_and_reports_moov_position(tmp_path: Path) -> None:
    path = tmp_path / "valid.mp4"
    path.write_bytes(_mp4_boxes("ftyp", "moov", "mdat"))

    result = preflight(
        path,
        expected_sha256=_expected(path),
        platforms=["youtube", "facebook", "instagram"],
        probe=lambda _path: _probe(),
    )

    assert result.ok is True
    assert result.platform_ok == {"youtube": True, "facebook": True, "instagram": True}
    assert result.probe["moov_before_mdat"] is True
    assert result.probe["moov_atom_offset_bytes"] == 12
    assert str(tmp_path) not in repr(result)


def test_preflight_rejects_horizontal_video(tmp_path: Path) -> None:
    path = tmp_path / "horizontal.mp4"
    path.write_bytes(b"video")

    result = preflight(
        path,
        expected_sha256=_expected(path),
        platforms=["youtube"],
        probe=lambda _path: _probe(width=1280, height=720),
    )

    assert result.ok is False
    assert any("vertical 9:16" in problem for problem in result.problems)


def test_preflight_rejects_missing_aac_audio(tmp_path: Path) -> None:
    path = tmp_path / "silent.mp4"
    path.write_bytes(b"video")

    result = preflight(
        path,
        expected_sha256=_expected(path),
        platforms=["instagram"],
        probe=lambda _path: _probe(audio_codec=""),
    )

    assert result.ok is False
    assert any("AAC audio" in problem for problem in result.problems)


def test_preflight_checks_duration_per_platform(tmp_path: Path) -> None:
    path = tmp_path / "long.mp4"
    path.write_bytes(b"video")

    result = preflight(
        path,
        expected_sha256=_expected(path),
        platforms=["youtube", "facebook"],
        probe=lambda _path: _probe(duration=180),
    )

    assert result.platform_ok == {"youtube": True, "facebook": False}
    assert any("facebook video duration" in problem for problem in result.problems)


def test_preflight_hash_mismatch_blocks_every_selected_platform(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"
    path.write_bytes(b"video")

    result = preflight(
        path,
        expected_sha256="0" * 64,
        platforms=["youtube", "instagram"],
        probe=lambda _path: _probe(),
    )

    assert result.ok is False
    assert result.platform_ok == {"youtube": False, "instagram": False}
    assert any("SHA-256" in problem for problem in result.problems)


def test_preflight_hevc_is_a_warning_and_late_moov_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "hevc.mp4"
    path.write_bytes(_mp4_boxes("ftyp", "mdat", "moov"))

    result = preflight(
        path,
        expected_sha256=_expected(path),
        platforms=["youtube"],
        probe=lambda _path: _probe(video_codec="hevc"),
    )

    assert result.ok is True
    assert result.probe["moov_before_mdat"] is False
    assert any("compatibility warning" in problem for problem in result.problems)
    assert any("faststart" in problem for problem in result.problems)


def test_ffprobe_json_uses_argv_and_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict]] = []
    path = tmp_path / "video file.mp4"

    def run(args: list[str], **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"streams": []}', stderr="")

    monkeypatch.setattr("app.services.social.media_preflight.subprocess.run", run)

    assert ffprobe_json(str(path)) == {"streams": []}
    assert calls[0][0] == [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    assert calls[0][1]["timeout"] == 30


def test_preflight_with_real_ffprobe_when_ffmpeg_is_available(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("ffmpeg and ffprobe are required for this media integration test.")

    path = tmp_path / "tiny.mp4"
    subprocess.run(
        [
            ffmpeg, "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=3",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-movflags", "+faststart", "-shortest", str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    result = preflight(
        path,
        expected_sha256=_expected(path),
        platforms=["youtube", "facebook", "instagram"],
    )

    assert result.ok is True
    assert result.probe["video_codec"] == "h264"
    assert result.probe["audio"] is True


def _box(kind: bytes, body: bytes) -> bytes:
    return (8 + len(body)).to_bytes(4, "big") + kind + body


def _synthetic_mp4(tmp_path):
    mvhd = _box(b"mvhd", bytes(12) + (1000).to_bytes(4, "big") + (60500).to_bytes(4, "big") + bytes(80))
    tkhd = _box(b"tkhd", bytes(76) + (1080 << 16).to_bytes(4, "big") + (1920 << 16).to_bytes(4, "big"))
    def trak(handler: bytes, entry: bytes, timescale: int, duration: int, samples: int, with_tkhd: bool) -> bytes:
        mdhd = _box(b"mdhd", bytes(12) + timescale.to_bytes(4, "big") + duration.to_bytes(4, "big") + bytes(4))
        hdlr = _box(b"hdlr", bytes(8) + handler + bytes(12))
        stsd = _box(b"stsd", bytes(4) + (1).to_bytes(4, "big") + (16).to_bytes(4, "big") + entry + bytes(8))
        stts = _box(b"stts", bytes(4) + (1).to_bytes(4, "big") + samples.to_bytes(4, "big") + (1).to_bytes(4, "big"))
        stbl = _box(b"stbl", stsd + stts)
        mdia = _box(b"mdia", mdhd + hdlr + _box(b"minf", stbl))
        return _box(b"trak", (tkhd if with_tkhd else b"") + mdia)
    moov = _box(b"moov", mvhd + trak(b"vide", b"avc1", 15360, 929280, 1815, True)
                + trak(b"soun", b"mp4a", 48000, 2904000, 2836, False))
    path = tmp_path / "clip.mp4"
    path.write_bytes(_box(b"ftyp", b"isom" + bytes(4)) + moov + _box(b"mdat", bytes(16)))
    return path


def test_mp4_box_reader_matches_ffprobe_shape_without_ffprobe(tmp_path, monkeypatch):
    from app.services.social import media_preflight as mp
    path = _synthetic_mp4(tmp_path)
    doc = mp.mp4_probe_json(path)
    assert doc["format"]["duration"] == "60.5"
    video = [s for s in doc["streams"] if s["codec_type"] == "video"][0]
    assert (video["codec_name"], video["width"], video["height"]) == ("h264", 1080, 1920)
    assert abs(float(video["avg_frame_rate"]) - 30.0) < 0.01
    assert [s["codec_name"] for s in doc["streams"] if s["codec_type"] == "audio"] == ["aac"]

    def missing(_path):
        raise ValueError("ffprobe is unavailable.")
    monkeypatch.setattr(mp, "ffprobe_json", missing)
    assert mp.default_probe(path)["format"]["duration"] == "60.5"
