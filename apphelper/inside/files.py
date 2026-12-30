# SPDX-License-Identifier: AGPL-3.0-or-later
"""Moves files in and out of a work volume, inside a closed container without network.

Archives of other people are only ever opened here, never on the computer itself.
``unpack``  source archive (stdin)  -> /work/src, and a short JSON about it on stdout
``pack``    /work/src/<root> and /work/out -> a tar stream with /app on stdout
``look``    JSON about the finished program: size, files, names at the top
``jobin``   input files (stdin, tar) -> /job/inputs, and links to the program
``jobout``  the output files of a job -> a tar stream on stdout
"""
from __future__ import annotations

import glob
import json
import os
import stat
import sys
import tarfile
from pathlib import Path, PurePosixPath

WORK = Path(os.environ.get("LYNEWRIGHT_WORK", "/work"))
JOB = Path(os.environ.get("LYNEWRIGHT_JOB", "/job"))
PROGRAM = "/app"
IMAGE = Path(os.environ.get("LYNEWRIGHT_IMAGE", "/lynewright-image"))  # the image of the program, read-only


class Problem(Exception):
    """A sentence for the person."""


def plain_folder(base: Path, relative: str) -> Path:
    """A folder or file under ``base`` that is reached without any link."""
    current = base
    for part in PurePosixPath(relative).parts:
        if part in {"", ".", "..", "/"}:
            raise Problem(f"{relative} is not a path inside the project.")
        current = current / part
        if current.is_symlink():
            raise Problem(f"{relative} is a link. Use the real folder or file.")
    return current


def unpack(settings: dict) -> dict:
    source = WORK / "src"
    for folder in (source, WORK / "home", WORK / "tmp"):
        folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    total = count = 0
    skipped: list[str] = []
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
        for member in archive:
            count += 1
            total += max(0, member.size)
            if count > settings["max_files"] or total > settings["max_bytes"]:
                raise Problem("The source is larger than the space for this build.")
            try:
                archive.extract(member, source, filter="data")
            except tarfile.FilterError:
                skipped.append(member.name[:200])
    while sys.stdin.buffer.read(65_536):
        pass
    root = settings.get("root") or "."
    folder = source if root == "." else plain_folder(source, root)
    if not folder.is_dir():
        raise Problem(f"The folder {root} is not in the source.")
    found = {"files": count, "bytes": total, "skipped": skipped[:20]}
    wanted = settings.get("containerfile") or ""
    if wanted:
        for base, place in ((folder, root), (source, ".")):
            candidate = plain_folder(base, wanted)
            if candidate.is_file():
                break
        else:
            raise Problem(f"The container file {wanted} is not in the source.")
        if candidate.stat().st_size > 200_000:
            raise Problem("The container file is too large.")
        found["containerfile"] = candidate.read_text(encoding="utf-8", errors="strict")
        found["context"] = place
        context = folder if place == root else source
        for name in (candidate.name + ".containerignore", candidate.name + ".dockerignore", ".containerignore", ".dockerignore"):
            ignore = context / name
            if ignore.is_file() and not ignore.is_symlink() and ignore.stat().st_size < 200_000:
                found["ignore"] = ignore.read_text(encoding="utf-8", errors="replace")
                break
    return found


def _tree(folder: Path):
    """Everything below a folder, without following links and without devices or sockets."""
    pending = [folder]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                    yield Path(entry.path), info
                elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    yield Path(entry.path), info


def _parts(settings: dict):
    root = settings.get("root") or "."
    yield (WORK / "src" if root == "." else plain_folder(WORK / "src", root)), "app"
    if (WORK / "out").is_dir() and not (WORK / "out").is_symlink():
        yield WORK / "out", "app/.out"


def look(settings: dict) -> dict:
    size = files = 0
    for folder, _name in _parts(settings):
        for _path, info in _tree(folder):
            size += info.st_size if stat.S_ISREG(info.st_mode) else 0
            files += 1
    return {"bytes": size, "files": files}


def pack(settings: dict) -> None:
    def owned(item: tarfile.TarInfo) -> tarfile.TarInfo:
        item.uid = item.gid = 0
        item.uname = item.gname = ""
        if item.isdir():
            item.mode = 0o755
        elif item.isreg():
            item.mode = 0o755 if item.mode & 0o111 else 0o644
        return item

    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        for folder, name in _parts(settings):
            top = tarfile.TarInfo(name)
            top.type = tarfile.DIRTYPE
            archive.addfile(owned(top))
            for path, _info in _tree(folder):
                relative = path.relative_to(folder).as_posix()
                if name == "app" and (relative == ".out" or relative.startswith(".out/")) and (WORK / "out").is_dir():
                    continue
                archive.add(path, arcname=f"{name}/{relative}", recursive=False, filter=owned)


def jobin(settings: dict) -> dict:
    """Inputs go to /job/inputs. Names of the program are linked, so ``main.py`` also works in /job."""
    inputs = JOB / "inputs"
    inputs.mkdir(mode=0o755, exist_ok=True)
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for member in archive:
            if member.isreg() and "/" not in member.name:
                archive.extract(member, inputs, filter="data")
    seen = IMAGE / PROGRAM.lstrip("/")
    if settings.get("link") and seen.is_dir():
        for name in os.listdir(seen):
            place = JOB / name
            if not place.is_symlink() and not place.exists():
                place.symlink_to(f"{PROGRAM}/{name}")
    return {"ready": True}


def outputs(pattern: str, folder: str = "") -> list[str]:
    root = JOB.resolve()
    found = []
    places = [Path(text) for text in glob.glob(str(root / pattern), recursive=False)]
    if folder and (root / folder).is_dir() and not (root / folder).is_symlink():
        places += [path for path, _info in _tree(root / folder)]
    for path in places:
        try:
            relative = path.relative_to(root)
            plain_folder(root, relative.as_posix())
        except (ValueError, Problem):
            continue
        if relative.parts and relative.parts[0] != "inputs" and stat.S_ISREG(path.lstat().st_mode):
            found.append(relative.as_posix())
    return sorted(set(found))


def jobout(settings: dict) -> None:
    names = outputs(settings["glob"], settings.get("folder", ""))
    if len(names) > settings["max_files"]:
        raise Problem("The program wrote more files than allowed.")
    if sum((JOB / name).lstat().st_size for name in names) > settings["max_bytes"]:
        raise Problem("The output is larger than max_output_bytes.")
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT, dereference=False) as archive:
        for name in names:
            item = tarfile.TarInfo(name)
            item.size = (JOB / name).lstat().st_size
            with open(os.open(JOB / name, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
                archive.addfile(item, handle)


def main() -> int:
    action, settings = sys.argv[1], json.loads(sys.argv[2])
    try:
        result = {"unpack": unpack, "pack": pack, "look": look, "jobin": jobin, "jobout": jobout}[action](settings)
        if result is not None:
            print(json.dumps(result))
        return 0
    except Problem as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (tarfile.TarError, EOFError, UnicodeDecodeError) as exc:
        print(f"The files could not be read: {exc}", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"The files could not be written: {exc.strerror or exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
