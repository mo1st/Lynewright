#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Check that the repository holds no runtime data, private keys, secret files or oversized files."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
MAX_FILE_BYTES = 5 * 1024 * 1024


def signed_catalogue_paths(root: Path) -> set[str]:
    import json
    from urllib.parse import urlsplit
    index = root / "catalogue" / "dist" / "catalogue.json"
    allow = {"catalogue/dist/catalogue.json", "catalogue/dist/catalogue.json.minisig"}
    if not index.is_file():
        return set()
    payload = json.loads(index.read_text(encoding="utf-8"))
    for entry in payload.get("entries", []):
        if entry.get("kind") not in {"file", "package"}:
            continue
        name = Path(urlsplit(str(entry.get("source", ""))).path).name
        if name:
            allow.add(f"catalogue/dist/artifacts/{name}")
    return allow


# A header followed by key data; code that only names the header is not a key.
PRIVATE_KEY = re.compile(rb"-----begin [a-z0-9 ]*private key-----\r?\n(?:[a-z-]+: [^\n]*\n)*\r?\n?[a-z0-9+/=]{40,}")


def check_tree(root: Path) -> list[str]:
    errors: list[str] = []
    allowed_large = signed_catalogue_paths(root)
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if ".git" in Path(relative).parts:
            continue
        if path.is_dir():
            if relative in {"data", "backend/data", "frontend/data"}:
                errors.append(f"runtime data directory: {relative}")
            continue
        if path.name == ".env" or path.suffix.casefold() in {".pem", ".seed"} or path.name.casefold().endswith((".minisig.key", ".minisig.secret")):
            errors.append(f"sensitive filename: {relative}")
        body = path.read_bytes()
        lowered = body.lower()
        if PRIVATE_KEY.search(lowered):
            errors.append(f"private-key material: {relative}")
        if path.stat().st_size > MAX_FILE_BYTES and relative not in allowed_large:
            errors.append(f"file over 5 MiB outside signed catalogue artifacts: {relative} ({path.stat().st_size} bytes)")
    return errors


def main() -> int:
    errors = check_tree(ROOT)
    if errors:
        print("Repository check failed:\n" + "\n".join(errors), file=sys.stderr)
        return 1
    print("Repository check: clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
