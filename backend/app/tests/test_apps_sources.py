"""Where the files of an app come from, how they are bounded, and how they are kept."""
from __future__ import annotations

from contextlib import contextmanager
import io
import json
import tarfile

import pytest

from app.services import apps_sources
from app.services.apps_store import data_folder
from app.services.platform_services import PlatformOperationError, PlatformValidationError

COMMIT = "a" * 40


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "apps.sqlite3"))
    return tmp_path


def packed(files: dict[str, bytes], *, links: dict[str, str] | None = None, top: str = "owner-project-aaaa/") -> bytes:
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for name, content in files.items():
            item = tarfile.TarInfo(top + name)
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
        for name, goal in (links or {}).items():
            item = tarfile.TarInfo(top + name)
            item.type, item.linkname = tarfile.SYMTYPE, goal
            archive.addfile(item)
    return target.getvalue()


class GitHub:
    def __init__(self, tmp_path, archive: bytes, status: int = 200, headers: dict | None = None) -> None:
        self.path, self.archive, self.status, self.headers, self.asked = tmp_path / "download", archive, status, headers or {}, []

    def request(self, url, **_):
        self.asked.append(url)
        return {"status_code": self.status, "headers": self.headers, "body": json.dumps({"sha": COMMIT}).encode()}

    @contextmanager
    def stream_to_temp_file(self, url, *, max_bytes, timeout_seconds):
        self.asked.append(url)
        self.path.write_bytes(self.archive)
        yield {"path": str(self.path), "size": len(self.archive)}


def test_a_project_with_a_new_name_is_followed(folder):
    class Moved(GitHub):
        def request(self, url, **_):
            self.asked.append(url)
            if "/repos/old/" in url:
                body = {"message": "Moved Permanently", "url": "https://api.github.com/repositories/42/commits/HEAD"}
            elif url.endswith("/repositories/42"):
                body = {"full_name": "new/project"}
            else:
                body = {"sha": COMMIT}
            return {"status_code": 301 if "message" in body else 200, "headers": {}, "body": json.dumps(body).encode()}

    http = Moved(folder, packed({"app.py": b"print(1)\n"}))
    archive, address = apps_sources.from_github("https://github.com/old/project", http=http)
    assert archive.commit == COMMIT and address == "https://github.com/new/project"
    assert http.asked[-1] == f"https://codeload.github.com/new/project/legacy.tar.gz/{COMMIT}"


def test_a_repository_becomes_one_plain_archive_of_an_exact_commit(folder):
    http = GitHub(folder, packed({"app.py": b"print(1)\n", "docs/a.txt": b"a", "run.sh": b"#!/bin/sh\n"}, links={"secret": "/etc/passwd"}))
    archive, address = apps_sources.from_github("https://github.com/owner/project/tree/main", http=http)
    assert archive.commit == COMMIT and address == "https://github.com/owner/project" and archive.warnings
    assert http.asked == ["https://api.github.com/repos/owner/project/commits/main", f"https://codeload.github.com/owner/project/legacy.tar.gz/{COMMIT}"]
    assert sorted(item["path"] for item in apps_sources.list_files(archive.path)) == ["app.py", "docs/a.txt", "run.sh"]
    assert archive.path.parent == data_folder() / "sources"
    again, _ = apps_sources.from_github("owner/project", http=GitHub(folder, packed({"app.py": b"print(1)\n", "docs/a.txt": b"a", "run.sh": b"#!/bin/sh\n"}, top="other-top/")))
    assert again.sha256 == archive.sha256                          # The same files are the same archive.


def test_github_says_clearly_what_is_wrong(folder):
    with pytest.raises(PlatformOperationError, match="no public repository owner/project with v9"):
        apps_sources.from_github("owner/project", "v9", http=GitHub(folder, b"", status=404))
    with pytest.raises(PlatformOperationError, match="rate limit"):
        apps_sources.from_github("owner/project", http=GitHub(folder, b"", status=403, headers={"X-RateLimit-Remaining": "0"}))
    for url, ref in (("https://example.com/owner/project", ""), ("https://github.com.evil.example/owner/project", ""), ("http://169.254.169.254/a/b", ""), ("owner/project", "../x"), ("owner/project", "a b")):
        with pytest.raises((PlatformValidationError, PlatformOperationError)):
            apps_sources.from_github(url, ref, http=GitHub(folder, b""))


def test_archives_that_climb_out_or_blow_up_are_refused(folder, monkeypatch):
    for name in ("../../outside.py", "/../abs.py", "a/../../b.py"):
        with pytest.raises((PlatformValidationError, PlatformOperationError)):
            apps_sources.from_github("owner/project", http=GitHub(folder, packed({name: b"x"}, top="top/")))
    with pytest.raises((PlatformValidationError, PlatformOperationError)):
        apps_sources.from_github("owner/project", http=GitHub(folder, b"not an archive"))
    with pytest.raises(PlatformValidationError, match="no file"):
        apps_sources.from_github("owner/project", http=GitHub(folder, packed({}, links={"only": "a"})))
    monkeypatch.setattr(apps_sources, "_limits", lambda: (1_000_000, 1_000_000, 100, 1_000_000))
    with pytest.raises((PlatformValidationError, PlatformOperationError)):
        apps_sources.from_github("owner/project", http=GitHub(folder, packed({"zeros": b"\0" * 60_000_000})))
    assert not (folder / "outside.py").exists()


def test_files_by_hand_are_bounded_text(monkeypatch):
    for files in ({}, {"../a": "x"}, {"/a": "x"}, {"a\\b": "x"}, {"a": 5}, {"a": "x\0"}, {"a": "x", "a/b": "y"}, {"con/": "x"}, "x"):
        with pytest.raises(PlatformValidationError):
            apps_sources.from_files(files)
    monkeypatch.setenv("LYNEWRIGHT_APP_FILES_MAX", "2")
    monkeypatch.setenv("LYNEWRIGHT_APP_FILES_MAX_KB", "1")
    with pytest.raises(PlatformValidationError):
        apps_sources.from_files({"a": "1", "b": "2", "c": "3"})
    with pytest.raises(PlatformValidationError):
        apps_sources.from_files({"a": "x" * 2000})
    archive = apps_sources.from_files({"a.py": "one", "b/c.txt": "سلام"})
    assert apps_sources.read_files(archive.path) == ({"a.py": "one", "b/c.txt": "سلام"}, []) and apps_sources.read_files(archive.path, []) == ({}, [])
    with pytest.raises(PlatformValidationError, match="no file missing.py"):
        apps_sources.read_files(archive.path, ["missing.py"])
    changed = apps_sources.change_files(archive.path, {"a.py": None, "new.py": "two"})
    assert apps_sources.read_files(changed.path)[0] == {"b/c.txt": "سلام", "new.py": "two"}
