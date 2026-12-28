from __future__ import annotations

import fnmatch
import ntpath
import os
import re
import stat
from functools import lru_cache
from typing import Any, BinaryIO

from app.services.vps_access.policy import (
    AccessPolicy, DEFAULT_DENY_GLOBS, ProjectPolicy, WRITE_DENY_GLOBS, WRITE_DENY_PATHS,
)


class AccessDenied(Exception):
    def __init__(self, code: str, message: str = "", *, detail: dict[str, Any] | None = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(message or code)


@lru_cache(maxsize=512)
def _writable_pattern(pattern: str) -> re.Pattern[str]:
    """Case-sensitive glob where "*" never crosses a folder and "**" does."""
    parts = pattern.split("/")
    regex = ""
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            regex += ".+" if last else "(?:[^/]+/)*"
            continue
        regex += "".join("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char) for char in part)
        regex += "" if last else "/"
    return re.compile(regex, re.DOTALL)


class PathGuard:
    def __init__(self, policy: AccessPolicy) -> None:
        self.policy = policy

    def project(self, project_id: str) -> ProjectPolicy:
        project = self.policy.projects.get(project_id) if isinstance(project_id, str) else None
        if project is None:
            raise AccessDenied("unknown_project", "Project is not allowlisted.")
        return project

    @staticmethod
    def _inside(root: str, path: str) -> bool:
        try:
            return os.path.normcase(os.path.commonpath((root, path))) == os.path.normcase(root)
        except ValueError:
            return False

    def _denied_path(self, path: str) -> bool:
        for denied in self.policy.deny_paths:
            boundary = os.path.realpath(os.path.abspath(denied))
            if self._inside(boundary, path):
                return True
        return False

    def _denied_name(self, patterns: tuple[str, ...], *relative_paths: str) -> bool:
        for relative in relative_paths:
            parts = [part for part in relative.replace("\\", "/").split("/") if part not in {"", "."}]
            for pattern in patterns:
                folded = pattern.replace("\\", "/").casefold()
                if "/" not in folded:
                    if any(fnmatch.fnmatchcase(part.casefold(), folded) for part in parts):
                        return True
                    continue
                for index in range(len(parts)):
                    suffix = "/".join(parts[index:]).casefold()
                    if fnmatch.fnmatchcase(suffix, folded):
                        return True
        return False

    def _check_writable(self, project: ProjectPolicy, requested: str, relative: str, candidate: str) -> None:
        """Deny rules first, then the project's own list of writable subfolders."""
        if self._denied_name(WRITE_DENY_GLOBS, requested, relative):
            raise AccessDenied("denied_name", "Path matches a file kind that is never writable.")
        if any(self._inside(os.path.realpath(denied), candidate) for denied in WRITE_DENY_PATHS):
            raise AccessDenied("denied_path", "Path is in a system location that is never writable.")
        portable = relative.replace(os.sep, "/")
        if project.writable_paths and not any(
            _writable_pattern(pattern).fullmatch(portable) for pattern in project.writable_paths
        ):
            raise AccessDenied("not_writable", "Path is outside the project's writable folders.")

    def resolve(self, project_id: str, rel_path: str, *, for_write: bool = False) -> str:
        project = self.project(project_id)
        if for_write and not project.writable:
            raise AccessDenied("not_writable", "Project is read-only.")
        if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
            raise AccessDenied("outside_root", "Path must be a non-empty relative path.")
        drive, _tail = ntpath.splitdrive(rel_path)
        if drive or rel_path.startswith(("/", "\\")) or os.path.isabs(rel_path) or ntpath.isabs(rel_path):
            raise AccessDenied("outside_root", "Absolute paths are not allowed.")

        components = rel_path.replace("\\", os.sep).replace("/", os.sep).split(os.sep)
        if any(part == ".." for part in components):
            raise AccessDenied("outside_root", "Parent traversal is not allowed.")
        root = os.path.realpath(os.path.abspath(project.root))
        walked = root
        for component in components:
            if component in {"", "."}:
                continue
            walked = os.path.join(walked, component)
            try:
                item = os.lstat(walked)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(item.st_mode):
                target = os.path.realpath(walked)
                if not self._inside(root, target):
                    raise AccessDenied("symlink_escape", "A path component resolves outside the project root.")
                walked = target

        candidate = os.path.realpath(os.path.join(root, *components))
        if not self._inside(root, candidate):
            raise AccessDenied("outside_root", "Path resolves outside the project root.")
        relative = os.path.relpath(candidate, root)
        patterns = tuple(dict.fromkeys((*DEFAULT_DENY_GLOBS, *self.policy.deny_globs)))
        if self._denied_name(patterns, rel_path, relative):
            raise AccessDenied("denied_name", "Path matches a sensitive-file rule.")
        if self._denied_path(candidate):
            raise AccessDenied("denied_path", "Path is in a denied host location.")

        if for_write:
            self._check_writable(project, rel_path, relative, candidate)

        try:
            item = os.stat(candidate)
        except FileNotFoundError:
            return candidate
        if stat.S_ISREG(item.st_mode):
            if for_write and item.st_nlink > 1:
                raise AccessDenied("hardlink", "Hard-linked files cannot be written.")
        elif stat.S_ISDIR(item.st_mode) and not for_write:
            pass
        else:
            raise AccessDenied("special_file", "Only regular files and listing directories are allowed.")
        return candidate

    def open_for_read(self, project_id: str, rel_path: str) -> BinaryIO:
        path = self.resolve(project_id, rel_path)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise AccessDenied("special_file", "Only regular files can be read.")
            if opened.st_nlink > 1:
                raise AccessDenied("hardlink_refused", "Hard-linked files cannot be read.")
            fresh_path = self.resolve(project_id, rel_path)
            current = os.lstat(fresh_path)
            if current.st_nlink > 1:
                raise AccessDenied("hardlink_refused", "Hard-linked files cannot be read.")
            if (os.path.normcase(fresh_path) != os.path.normcase(path)
                    or stat.S_ISLNK(current.st_mode)
                    or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
                raise AccessDenied("symlink_escape", "File changed while it was being opened.")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
