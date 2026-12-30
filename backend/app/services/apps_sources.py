"""Source archives of apps: where they come from, how they are checked, kept and thrown away.

Every source ends as one plain archive with the files at its top. It is stored once under its own
hash, so two versions with the same files share it, and it goes when no version names it any more.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
import gzip
import hashlib
import io
import os
from pathlib import Path
import re
import sqlite3
import tarfile
import tempfile
from typing import Any
from urllib.parse import quote

from execution_contracts.models import validate_relative_path

from app.services.apps_store import data_folder, setting
from app.services.platform_services import PlatformConflictError, PlatformOperationError, PlatformValidationError

MAX_FILE_PATH = 512


class _Bounded(io.RawIOBase):
    """Counts what a compressed stream expands to, so that a small file cannot fill the memory."""

    def __init__(self, stream: Any, largest: int) -> None:
        self._stream, self._left = stream, largest

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self._stream.read(len(buffer))
        self._left -= len(data)
        if self._left < 0:
            raise PlatformValidationError("The source is too large when it is unpacked.")
        buffer[:len(data)] = data
        return len(data)


def _limits() -> tuple[int, int, int, int]:
    from app.services.integration_drafts import (
        MAX_SOURCE_ARCHIVE_BYTES, MAX_SOURCE_ARCHIVE_EXPANDED_BYTES, MAX_SOURCE_ARCHIVE_FILES, MAX_SOURCE_ARCHIVE_TAR_BYTES,
    )
    return MAX_SOURCE_ARCHIVE_BYTES, MAX_SOURCE_ARCHIVE_EXPANDED_BYTES, MAX_SOURCE_ARCHIVE_FILES, MAX_SOURCE_ARCHIVE_TAR_BYTES


def safe_path(value: Any) -> str:
    text = str(value or "")
    try:
        validate_relative_path(text)
    except ValueError as exc:
        raise PlatformValidationError(f"The file name {text[:120]!r} is not allowed. Use names like src/main.py.") from exc
    if len(text) > MAX_FILE_PATH or text.split("/")[0] == ".git":
        raise PlatformValidationError(f"The file name {text[:120]!r} is not allowed.")
    return text


def _members(path: Path, *, strip_top: bool = False) -> Iterator[tuple[str, tarfile.TarInfo, Any]]:
    """The checked entries of an archive. Links and special files are named, but carry no content."""
    _, expanded, most_files, tar_bytes = _limits()
    count = total = 0
    seen: set[str] = set()
    try:
        with path.open("rb") as raw, gzip.GzipFile(fileobj=raw, mode="rb") as opened, \
                tarfile.open(fileobj=io.BufferedReader(_Bounded(opened, tar_bytes)), mode="r|") as archive:
            for member in archive:
                name = member.name.rstrip("/").removeprefix("./")
                if strip_top:
                    name = name.partition("/")[2]
                if name in {"", "."}:
                    continue
                safe = safe_path(name) if name.split("/")[0] != ".git" else ""
                if not safe:
                    continue
                if safe in seen:
                    raise PlatformValidationError("The source names the same file twice.")
                seen.add(safe)
                if member.isfile():
                    count, total = count + 1, total + member.size
                    if count > most_files or total > expanded:
                        raise PlatformValidationError(
                            f"The source is too large: at most {most_files} files and {expanded // 1_000_000} MB are possible.")
                yield safe, member, archive.extractfile(member) if member.isfile() else None
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise PlatformValidationError("The source is not a readable .tar.gz file.") from exc


class _Writer:
    """Writes the plain form: sorted by the caller, no owner and no time, so equal files give an equal hash."""

    def __init__(self, target: Any) -> None:
        self._gzip = gzip.GzipFile(filename="", fileobj=target, mode="wb", mtime=0, compresslevel=6)
        self._tar = tarfile.open(fileobj=self._gzip, mode="w", format=tarfile.PAX_FORMAT)

    def add(self, name: str, size: int, stream: Any, *, executable: bool = False) -> None:
        entry = tarfile.TarInfo(name)
        entry.size, entry.mode, entry.mtime = size, 0o755 if executable else 0o644, 0
        self._tar.addfile(entry, stream)

    def __enter__(self) -> "_Writer":
        return self

    def __exit__(self, failed: Any, *_: Any) -> None:
        # After a fault the half file is thrown away; closing in this order still frees both.
        try:
            if failed is None:
                self._tar.close()
        finally:
            self._gzip.close()


class Archive:
    """A finished archive in the managed folder that is not yet named by a version."""

    def __init__(self, path: Path, sha256: str, size: int, *, commit: str = "", warnings: list[str] | None = None) -> None:
        self.path, self.sha256, self.size, self.commit, self.warnings = path, sha256, size, commit, warnings or []


def _folder(name: str) -> Path:
    folder = data_folder() / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def source_path(sha256: str) -> Path:
    return data_folder() / "sources" / f"{sha256}.tar.gz"


def _publish(write: Callable[[Any], None], *, commit: str = "", warnings: list[str] | None = None) -> Archive:
    """Write to a private file first, then give it its final name in one step."""
    folder = _folder("sources")
    handle, name = tempfile.mkstemp(prefix=".new-", dir=folder)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as target:
            write(target)
        size = temporary.stat().st_size
        if size > _limits()[0]:
            raise PlatformValidationError(f"The source is too large: at most {_limits()[0] // 1_000_000} MB are possible.")
        digest = hashlib.sha256()
        with temporary.open("rb") as stream:
            while chunk := stream.read(1 << 20):
                digest.update(chunk)
        final = source_path(digest.hexdigest())
        os.replace(temporary, final)
        return Archive(final, digest.hexdigest(), size, commit=commit, warnings=warnings)
    finally:
        temporary.unlink(missing_ok=True)


def repack(path: Path, *, strip_top: bool, commit: str = "", changes: dict[str, str | None] | None = None) -> Archive:
    """The same files in the plain form, optionally with some files changed (text) or taken out (None)."""
    changes = dict(changes or {})
    left_out: list[str] = []

    def write(target: Any) -> None:
        files = 0
        with _Writer(target) as output:
            for name, member, stream in _members(path, strip_top=strip_top):
                if name in changes:
                    continue
                if stream is not None:
                    output.add(name, member.size, stream, executable=bool(member.mode & 0o100))
                    files += 1
                elif not member.isdir():
                    left_out.append(name)
            for name, text in sorted(changes.items()):
                if text is not None:
                    body = text.encode("utf-8")
                    output.add(name, len(body), io.BytesIO(body))
                    files += 1
        if not files:
            raise PlatformValidationError("There is no file in this source.")

    archive = _publish(write, commit=commit)
    if left_out:
        shown = ", ".join(left_out[:5]) + (" and more" if len(left_out) > 5 else "")
        archive.warnings.append(f"Links to other files are left out: {shown}.")
    return archive


def checked_files(files: Any, *, allow_removal: bool = False) -> dict[str, str | None]:
    """Files as an assistant or a person sends them: a limited number of readable texts with safe names."""
    most, most_bytes = setting("LYNEWRIGHT_APP_FILES_MAX"), setting("LYNEWRIGHT_APP_FILES_MAX_KB") * 1000
    if not isinstance(files, dict) or not files:
        raise PlatformValidationError("Send at least one file, as a name and its text.")
    if len(files) > most:
        raise PlatformValidationError(f"At most {most} files can be sent at once.")
    result: dict[str, str | None] = {}
    total = 0
    for name, text in files.items():
        path = safe_path(name)
        if text is None and allow_removal:
            result[path] = None
            continue
        if not isinstance(text, str) or "\x00" in text:
            raise PlatformValidationError(f"The file {path} must be text.")
        try:
            total += len(text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise PlatformValidationError(f"The file {path} must be text.") from exc
        result[path] = text
    if total > most_bytes:
        raise PlatformValidationError(f"The files are larger than {most_bytes // 1000} KB together.")
    names = set(result)
    if any("/".join(name.split("/")[:depth]) in names for name in names for depth in range(1, name.count("/") + 1)):
        raise PlatformValidationError("A file and a folder cannot have the same name.")
    return result


def _write_files(target: Any, files: dict[str, str | None]) -> None:
    with _Writer(target) as output:
        for name, text in sorted(files.items()):
            body = str(text).encode("utf-8")
            output.add(name, len(body), io.BytesIO(body))


def from_files(files: Any) -> Archive:
    checked = checked_files(files)
    return _publish(lambda target: _write_files(target, checked))


def files_sha256(files: Any) -> str:
    """The hash that the archive of exactly these files has, without storing it."""
    packed = io.BytesIO()
    _write_files(packed, checked_files(files))
    return hashlib.sha256(packed.getvalue()).hexdigest()


def differing_files(before: Path, after: Path) -> list[str]:
    """Names of files that are new, gone or have another content."""
    first, second = ({name: hashlib.file_digest(stream, "sha256").hexdigest() for name, _, stream in _members(path) if stream is not None}
                     for path in (before, after))
    return sorted(name for name in set(first) | set(second) if first.get(name) != second.get(name))


def change_files(path: Path, changes: Any) -> Archive:
    return repack(path, strip_top=False, changes=checked_files(changes, allow_removal=True))


def list_files(path: Path) -> list[dict[str, Any]]:
    return sorted(({"path": name, "bytes": member.size} for name, member, _ in _members(path) if member.isfile()),
                  key=lambda item: item["path"])


def read_files(path: Path, names: list[str] | None = None) -> tuple[dict[str, str], list[str]]:
    """Text files within the limit for one answer, and the names of those that were left out."""
    wanted = {safe_path(name) for name in names} if names is not None else None
    left = setting("LYNEWRIGHT_APP_FILES_MAX_KB") * 1000
    texts: dict[str, str] = {}
    skipped: list[str] = []
    for name, member, stream in _members(path):
        if stream is None or (wanted is not None and name not in wanted):
            continue
        if member.size > left or len(texts) >= setting("LYNEWRIGHT_APP_FILES_MAX"):
            skipped.append(name)
            continue
        body = stream.read()
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            text = "\x00"
        if "\x00" in text:
            skipped.append(name)
            continue
        texts[name] = text
        left -= member.size
    if wanted is not None and (missing := wanted - set(texts) - set(skipped)):
        raise PlatformValidationError(f"There is no file {sorted(missing)[0]} in this app.")
    return texts, sorted(skipped)


# ---- GitHub


def github_reference(url: str, ref: str = "") -> tuple[str, str, str]:
    """Owner, repository and the branch, tag or commit that was asked for (empty: the default branch)."""
    from app.services.integration_drafts import IntegrationDraftService

    text, wanted = str(url or "").strip().rstrip("/"), str(ref or "").strip()
    # A link copied from the browser names its branch: https://github.com/owner/repository/tree/main
    match = re.fullmatch(r"(https?://(?:www\.)?github\.com/[^/]+/[^/]+)/(?:tree|commit|releases/tag)/([^?#]+)", text, re.I)
    if match:
        text, wanted = match.group(1), wanted or match.group(2)
    elif re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
        text = f"https://github.com/{text}"
    if wanted and (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", wanted) or ".." in wanted):
        raise PlatformValidationError("The branch, tag or commit is not valid.")
    owner, repository, _ = IntegrationDraftService._github_parts(text)
    return owner, repository, wanted


def _github_reader(http: Any) -> Any:
    """The guarded reading of GitHub that integration drafts use, without a draft."""
    from app.services.integration_drafts import IntegrationDraftService
    from app.services.platform_services import HTTPService

    reader = object.__new__(IntegrationDraftService)
    reader.http = http or HTTPService()
    return reader


def from_github(url: str, ref: str = "", *, http: Any = None) -> tuple[Archive, str]:
    """Download one exact commit. Returns the archive and the address without the commit."""
    owner, repository, wanted = github_reference(url, ref)
    reader = _github_reader(http)

    def newest() -> dict[str, Any]:
        return reader._github_json(f"https://api.github.com/repos/{quote(owner)}/{quote(repository)}/commits/{quote(wanted or 'HEAD', safe='')}")

    try:
        answer = newest()
        moved = re.match(r"https://api\.github\.com/repositories/\d{1,15}(?=/|$)", str(answer.get("url") or ""))
        if not answer.get("sha") and moved:  # The project has a new name or owner. Ask once for it.
            owner, repository, _ = github_reference(str(reader._github_json(moved[0]).get("full_name") or ""), "")
            answer = newest()
        commit = str(answer.get("sha") or "").lower()
    except PlatformOperationError as exc:
        if "rate limit" in str(exc):
            raise
        raise PlatformOperationError(
            f"GitHub shows no public repository {owner}/{repository}{f' with {wanted}' if wanted else ''}. Private ones cannot be read.") from exc
    if not re.fullmatch(r"[a-f0-9]{40,64}", commit):
        raise PlatformOperationError("GitHub did not name an exact version of this repository.")
    download = f"https://codeload.github.com/{quote(owner)}/{quote(repository)}/legacy.tar.gz/{commit}"
    with reader.http.stream_to_temp_file(download, max_bytes=_limits()[0], timeout_seconds=90) as transfer:
        archive = repack(Path(transfer["path"]), strip_top=True, commit=commit)
    return archive, f"https://github.com/{owner}/{repository}"


# ---- keeping and throwing away


def require_room(db: sqlite3.Connection, archive: Archive, *, tenant_id: str, project_id: str) -> None:
    """Called inside the transaction that adds the version, so two at once cannot both take the last room."""
    def used(where: str, values: tuple[Any, ...]) -> int:
        return int(db.execute(f"""SELECT COALESCE(SUM(size),0) FROM (SELECT MAX(source_bytes) size FROM app_versions
                                  WHERE source_sha256<>? AND {where} GROUP BY source_sha256)""", (archive.sha256, *values)).fetchone()[0])

    for name, where, values, whose in (
        ("LYNEWRIGHT_APP_SOURCE_PROJECT_MB", "tenant_id=? AND project_id=?", (tenant_id, project_id), "this project"),
        ("LYNEWRIGHT_APP_SOURCE_TOTAL_MB", "1=1", (), "this server"),
    ):
        if used(where, values) + archive.size > setting(name) * 1_000_000:
            raise PlatformConflictError(f"The room for source files of {whose} is full. Delete an app that is no longer needed.")


def drop_unused(db: sqlite3.Connection, *hashes: str) -> None:
    """Delete archives that no version names. Call it with the write lock held, after the rows are gone."""
    for sha256 in set(hashes):
        if re.fullmatch(r"[a-f0-9]{64}", str(sha256)) and db.execute(
                "SELECT 1 FROM app_versions WHERE source_sha256=? LIMIT 1", (sha256,)).fetchone() is None:
            source_path(sha256).unlink(missing_ok=True)
