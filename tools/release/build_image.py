#!/usr/bin/env python3
"""Build a release image from a clean, recorded Git tree."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = {"backend": "backend/Containerfile", "dashboard": "frontend/Containerfile.lynewright"}


def recorded_revision():
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
    revision = git("rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("HEAD is not a recorded SHA-1 commit.")
    if git("status", "--porcelain=v1", "--untracked-files=all"):
        raise ValueError("Release builds require a clean worktree.")
    return revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", choices=FILES)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--engine", choices=("podman", "docker"), default="podman")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", args.tag):
        parser.error("invalid image tag")
    try:
        revision = recorded_revision()
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", "--format=tar", revision], cwd=ROOT, stdout=archive, check=True)
            if recorded_revision() != revision:
                raise ValueError("Worktree revision changed before build.")
            archive.seek(0)
            return subprocess.run([args.engine, "build", "-f", FILES[args.component], "--build-arg", f"LYNEWRIGHT_REVISION={revision}", "-t", args.tag, "-"], cwd=ROOT, stdin=archive, check=False).returncode
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(f"Release build refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
