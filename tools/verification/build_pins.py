"""Check that images are built from exact, known inputs.

    python tools/verification/build_pins.py            list what is not pinned yet
    python tools/verification/build_pins.py lock FILE  turn a pip report into a locked file (standard output)

See docs/operations/locked-dependencies.md. Changes nothing and needs no network.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = ROOT / "backend" / "requirements.txt"
LOCK = ROOT / "backend" / "requirements.lock"
_SKIPPED_FOLDERS = {"node_modules", ".git", ".venv"}


def unpinned_images(root: Path = ROOT) -> dict[str, list[str]]:
    """Base images without a digest, per build file. Build arguments and earlier stages are not images."""
    found: dict[str, list[str]] = {}
    for path in sorted([*root.rglob("Containerfile*"), *root.rglob("Dockerfile*")]):
        if path.name.lower() in {"containerfile.py", "dockerfile.py"}:  # A program, on a disk that ignores upper case.
            continue
        if not path.is_file() or _SKIPPED_FOLDERS & set(path.relative_to(root).parts):
            continue
        stages: set[str] = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
            if match is None:
                continue
            image, stage = match.groups()
            if "$" not in image and image != "scratch" and image not in stages and "@sha256:" not in image:
                found.setdefault(path.relative_to(root).as_posix(), []).append(image)
            if stage:
                stages.add(stage)
    return found


def lock_problems(requirements: str, lock: str) -> list[str]:
    """Why a locked file cannot be trusted to build what requirements.txt asks for."""
    problems: list[str] = []
    locked: dict[str, str] = {}
    for entry in re.sub(r"\\\s*\n", " ", lock).splitlines():
        entry = entry.split(" #")[0].strip()
        if not entry or entry.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9._-]+)==([^\s;]+)((?:\s+--hash=sha256:[0-9a-f]{64})+)", entry)
        if match is None:
            problems.append(f"Not an exact version with a hash: {entry[:80]}")
        else:
            locked[canonicalize_name(match[1])] = match[2]
    for line in requirements.splitlines():
        line = line.split(" #")[0].strip()
        if not line or line.startswith(("#", "-")):
            continue
        try:
            wanted = Requirement(line)
        except InvalidRequirement:
            problems.append(f"Not understood in requirements.txt: {line[:80]}")
            continue
        version = locked.get(canonicalize_name(wanted.name))
        if version is None:
            problems.append(f"Missing in the locked file: {wanted.name}")
        elif not wanted.specifier.contains(version, prereleases=True):
            problems.append(f"{wanted.name} {version} is outside the range in requirements.txt ({wanted.specifier})")
    return problems


def lock_from_report(report: dict[str, Any]) -> str:
    """The locked file for the packages in a ``pip install --dry-run --report`` answer."""
    lines = []
    for item in report["install"]:
        name, version = item["metadata"]["name"], item["metadata"]["version"]
        digest = item["download_info"].get("archive_info", {}).get("hashes", {}).get("sha256")
        if not digest:
            raise ValueError(f"The report has no hash for {name}.")
        lines.append(f"{canonicalize_name(name)}=={version} --hash=sha256:{digest}")
    return "\n".join(sorted(lines)) + "\n"


def main(arguments: list[str]) -> int:
    if len(arguments) == 2 and arguments[0] == "lock":
        sys.stdout.write(lock_from_report(json.loads(Path(arguments[1]).read_text(encoding="utf-8"))))
        return 0
    if arguments:
        print(__doc__)
        return 2
    problems = [f"{path}: {image} has no digest" for path, images in unpinned_images().items() for image in images]
    if LOCK.exists():
        problems += lock_problems(REQUIREMENTS.read_text(encoding="utf-8"), LOCK.read_text(encoding="utf-8"))
    else:
        problems.append("backend/requirements.lock does not exist: Python packages are not locked")
    print("\n".join(problems) or "Everything is pinned.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
