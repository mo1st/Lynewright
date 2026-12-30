"""New base images must be pinned, and a locked file, once there is one, must match requirements.txt."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("build_pins", ROOT / "tools" / "verification" / "build_pins.py")
build_pins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_pins)

# Known gaps. Pin one (docs/operations/locked-dependencies.md), then remove it here. Never add to this list.
NOT_PINNED_YET = {
    "backend/Containerfile": ["docker.io/library/python:3.12-slim"],
    "frontend/Containerfile.lynewright": ["docker.io/library/node:24-alpine", "docker.io/library/nginx:alpine"],
    "runner/Containerfile": ["docker.io/library/python:3.12-slim"],
    "templates/cli-wrapper/Containerfile": ["python:3.12-slim"],
    "templates/cli-wrapper/examples/thumbnail/Containerfile": ["python:3.12-slim"],
}
# Example projects that a full release carries; an ordinary checkout may not have them.
BUNDLED_EXAMPLES = {
    "catalogue/sources/template/cli-wrapper/examples/thumbnail/Containerfile": ["python:3.12-slim"],
    "templates/starters/cli-wrapper/Containerfile": ["python:3.12-slim"],
    "templates/starters/cli-wrapper/examples/thumbnail/Containerfile": ["python:3.12-slim"],
}
HASH = "a" * 64


def test_every_new_base_image_has_a_digest() -> None:
    bundled = {path: images for path, images in BUNDLED_EXAMPLES.items() if (ROOT / path).is_file()}
    assert build_pins.unpinned_images() == {**NOT_PINNED_YET, **bundled}


def test_only_real_images_without_a_digest_are_reported(tmp_path: Path) -> None:
    (tmp_path / "Containerfile").write_text(
        f"FROM --platform=linux/amd64 node:24 AS build\nFROM build\nFROM ${{BASE}}\nFROM python@sha256:{HASH}\nFROM scratch\n",
        encoding="utf-8",
    )
    assert build_pins.unpinned_images(tmp_path) == {"Containerfile": ["node:24"]}


def test_the_locked_file_matches_the_requirements() -> None:
    if not build_pins.LOCK.exists():
        pytest.skip("There is no locked file yet; see docs/operations/locked-dependencies.md.")
    assert build_pins.lock_problems(
        build_pins.REQUIREMENTS.read_text(encoding="utf-8"), build_pins.LOCK.read_text(encoding="utf-8"),
    ) == []


def test_a_locked_file_is_made_from_a_pip_report_and_checked() -> None:
    lock = build_pins.lock_from_report({"install": [
        {"metadata": {"name": "Pillow", "version": "12.3.0"},
         "download_info": {"archive_info": {"hashes": {"sha256": HASH}}}},
        {"metadata": {"name": "uvicorn", "version": "0.40.0"},
         "download_info": {"archive_info": {"hashes": {"sha256": HASH}}}},
    ]})
    assert lock == f"pillow==12.3.0 --hash=sha256:{HASH}\nuvicorn==0.40.0 --hash=sha256:{HASH}\n"
    assert build_pins.lock_problems("# note\nPillow>=11,<13\nuvicorn[standard]>=0.30,<1\n", lock) == []
    problems = build_pins.lock_problems("Pillow>=13\nredis>=5\n", lock + "loose>=1\n")
    assert [problem.split(":")[0] for problem in problems] == [
        "Not an exact version with a hash", "Pillow 12.3.0 is outside the range in requirements.txt (>=13)",
        "Missing in the locked file",
    ]


def test_a_package_without_a_hash_is_refused() -> None:
    with pytest.raises(ValueError, match="no hash for local-package"):
        build_pins.lock_from_report({"install": [
            {"metadata": {"name": "local-package", "version": "1"}, "download_info": {"dir_info": {}}},
        ]})
