"""Independent source/build artifact validation shared with isolated workers."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import tarfile
from typing import Callable

from .source_build import NodeMcpBuildIntent
from .source_dependencies import verify_node_dependency_bundle


class SourceInputError(ValueError):
    pass


NODE_BUILD_MEMORY_RESERVE_BYTES = 256 * 1024 * 1024
NODE_BUILD_RUNTIME_ARTIFACT_BYTES = 250_000_000


def assert_build_memory_compatible(intent: NodeMcpBuildIntent, verified_inputs: dict) -> None:
    dependencies = verified_inputs["dependencies"]
    # All expected work files share the build tmpfs, leaving the remainder for Node and npm.
    workspace = (int(verified_inputs["expanded_bytes"]) + int(dependencies["expanded_bytes"])
                 + 2 * int(dependencies["tarball_bytes"]) + NODE_BUILD_RUNTIME_ARTIFACT_BYTES)
    minimum = workspace + NODE_BUILD_MEMORY_RESERVE_BYTES
    if intent.memory_bytes < minimum:
        raise SourceInputError(f"source_build_memory_budget_too_small: requires at least {minimum} bytes.")


def digest_file(path: Path, check: Callable[[], None] = lambda: None) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            check()
            result.update(chunk)
    return result.hexdigest()


def safe_path(value: str) -> bool:
    return (bool(value) and len(value) <= 1024 and not value.startswith("/")
            and "\\" not in value and ":" not in value
            and all(part not in {"", ".", ".."} and len(part) <= 255 for part in value.split("/"))
            and all(ord(char) >= 32 and ord(char) != 127 for char in value))


def bounded_tar_headers(stream, *, max_bytes: int, check=lambda: None):
    """Bound extension metadata before tarfile can allocate a PAX/GNU record."""
    total = 0
    entries = 0
    while True:
        check()
        header = stream.read(512)
        total += len(header)
        if not header:
            break
        if len(header) != 512 or total > max_bytes:
            raise SourceInputError("Tar stream is truncated or exceeds its bound.")
        if header == bytes(512):
            # Consume all trailing data as well, including concatenated gzip streams.
            while chunk := stream.read(1024 * 1024):
                check(); total += len(chunk)
                if total > max_bytes:
                    raise SourceInputError("Tar stream exceeds its expansion bound.")
                if any(chunk):
                    raise SourceInputError("Tar stream contains trailing non-padding data.")
            break
        try:
            member = tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape")
        except (ValueError, tarfile.HeaderError) as exc:
            raise SourceInputError("Tar header is invalid.") from exc
        entries += 1
        if entries > 200_000 or member.size < 0 or member.size > max_bytes or (member.type in {b'x', b'g', b'L', b'K'} and member.size > 65_536):
            raise SourceInputError("Tar entry or extension metadata exceeds its bound.")
        remaining = ((member.size + 511) // 512) * 512
        while remaining:
            check()
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise SourceInputError("Tar member is truncated.")
            remaining -= len(chunk); total += len(chunk)
            if total > max_bytes:
                raise SourceInputError("Tar stream exceeds its expansion bound.")


def inspect_source(path: Path, *, source_root: str = ".", check: Callable[[], None] = lambda: None) -> dict:
    if path.is_symlink() or not path.is_file() or not 1 <= path.stat().st_size <= 50_000_000:
        raise SourceInputError("Source input is not a bounded regular archive.")
    with gzip.open(path, "rb") as stream:
        bounded_tar_headers(stream, max_bytes=300_000_000, check=check)
    metadata = {}
    prefix = "" if source_root == "." else source_root + "/"
    seen = set()
    files = set()
    root = ""
    total = 0
    with tarfile.open(path, "r|gz") as archive:
        for member in archive:
            check()
            name = member.name.rstrip("/") if member.isdir() else member.name
            if not safe_path(name) or name in seen or member.mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                raise SourceInputError("Source contains unsafe, duplicate or privileged paths.")
            seen.add(name)
            root = root or name.split("/")[0]
            if name.split("/")[0] != root or len(seen) > 10_000:
                raise SourceInputError("Source has multiple roots or too many entries.")
            if member.isdir() and member.size == 0:
                continue
            if not member.isfile() or member.size < 0 or "/" not in name:
                raise SourceInputError("Source contains a link or special file.")
            total += member.size
            if total > 250_000_000:
                raise SourceInputError("Source files exceed their expansion budget.")
            relative = name.partition("/")[2]
            files.add(relative)
            wanted = relative in {prefix + "package.json", prefix + "package-lock.json"}
            if wanted and member.size > 5_000_000:
                raise SourceInputError("Source package metadata exceeds its limit.")
            stream = archive.extractfile(member)
            if stream is None:
                raise SourceInputError("Source file is truncated.")
            remaining = member.size
            collected = bytearray()
            while remaining:
                check()
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise SourceInputError("Source file is truncated.")
                remaining -= len(chunk)
                if wanted:
                    collected.extend(chunk)
            if wanted:
                metadata[relative.rsplit("/", 1)[-1]] = bytes(collected)
    if set(metadata) != {"package.json", "package-lock.json"}:
        raise SourceInputError("Source is missing its package manifest or lockfile.")
    return {"root": root, "metadata": metadata, "expanded_bytes": total, "files": files}


def verify_build_inputs(intent: NodeMcpBuildIntent, source: Path, dependencies: Path,
                        *, check: Callable[[], None] = lambda: None) -> dict:
    if source.stat().st_size != intent.source.archive_bytes or digest_file(source, check) != intent.source.archive_sha256:
        raise SourceInputError("Source archive differs from the approved input.")
    report = inspect_source(source, source_root=intent.source_root, check=check)
    lock = report["metadata"]["package-lock.json"]
    if hashlib.sha256(lock).hexdigest() != intent.lockfile_sha256:
        raise SourceInputError("Source lockfile differs from the approved lockfile.")
    from .npm_lock import parse_npm_lockfile
    parse_npm_lockfile(lock)
    package = json.loads(report["metadata"]["package.json"])
    if not isinstance(package, dict) or (package.get("packageManager") and not str(package["packageManager"]).startswith("npm@")):
        raise SourceInputError("Source manifest must describe a single npm package.")
    root = json.loads(lock)["packages"][""]
    for field in ("name", "version"):
        if package.get(field) and root.get(field) and package[field] != root[field]:
            raise SourceInputError("Source package identity differs from the pinned lockfile.")
    for field in ("dependencies", "optionalDependencies", "devDependencies", "peerDependencies"):
        if package.get(field, {}) != root.get(field, {}):
            raise SourceInputError("Source manifest and lockfile dependency maps differ.")
    scripts = package.get("scripts") or {}
    if package.get("workspaces") or not isinstance(scripts, dict) or (intent.build_script_policy == "package_script"
                                    and not isinstance(scripts.get(intent.build_script), str)):
        raise SourceInputError("Source layout or approved build script is unsupported.")
    entrypoint = intent.entrypoint if intent.source_root == "." else intent.source_root + "/" + intent.entrypoint
    if intent.build_script_policy == "none" and entrypoint not in report["files"]:
        raise SourceInputError("The entrypoint is absent from the pinned source and no build script was selected. Inspect the package's declared bins and scripts before preparing a build.")
    verified = verify_node_dependency_bundle(
        dependencies, expected_bundle_sha256=intent.dependencies.bundle_sha256,
        expected_bundle_bytes=intent.dependencies.bundle_bytes,
        expected_manifest_sha256=intent.dependencies.manifest_sha256,
        expected_lockfile_sha256=intent.lockfile_sha256,
        expected_source_archive_sha256=intent.source.archive_sha256,
        expected_target_platform=intent.target_platform, lockfile_bytes=lock, check_cancel=check)
    if verified["package_count"] != intent.dependencies.package_count:
        raise SourceInputError("Dependency package count differs from the approved intent.")
    return report | {"dependencies": verified}


def inspect_runtime_artifact(path: Path, *, max_bytes: int = 250_000_000, entrypoint: str,
                             check: Callable[[], None] = lambda: None) -> dict:
    """Validate an untrusted runtime tar without extracting it on the host."""
    if path.is_symlink() or not path.is_file() or not 1 <= path.stat().st_size <= max_bytes:
        raise SourceInputError("Runtime artifact exceeds its size bound.")
    seen = {}
    total = 0
    with path.open("rb") as stream:
        bounded_tar_headers(stream, max_bytes=max_bytes, check=check)
    with tarfile.open(path, "r:") as archive:
        for member in archive:
            check()
            name = member.name.rstrip("/") if member.isdir() else member.name
            if not safe_path(name) or name in seen or len(seen) >= 100_000:
                raise SourceInputError("Runtime artifact contains unsafe or duplicate paths.")
            if member.mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                raise SourceInputError("Runtime artifact contains privileged files.")
            if not (member.isdir() or member.isfile() or member.issym()):
                raise SourceInputError("Runtime artifact contains a special file or hard link.")
            if member.issym():
                target = str(PurePosixPath(name).parent / member.linkname)
                parts = []
                if member.linkname.startswith("/") or "\\" in member.linkname or ":" in member.linkname:
                    raise SourceInputError("Runtime artifact contains an escaping symlink.")
                for part in target.split("/"):
                    if part == "..":
                        if not parts:
                            raise SourceInputError("Runtime artifact contains an escaping symlink.")
                        parts.pop()
                    elif part not in {"", "."}:
                        parts.append(part)
            total += member.size
            if member.size < 0 or total > max_bytes:
                raise SourceInputError("Runtime artifact exceeds its expansion bound.")
            seen[name] = member
    for name in seen:
        # Never allow a member to traverse a symlink directory during ADD.
        parents = list(PurePosixPath(name).parents)[:-1]
        if any(str(parent) in seen and not seen[str(parent)].isdir() for parent in parents):
            raise SourceInputError("Runtime artifact traverses a non-directory member.")
    for name, member in seen.items():
        if not member.issym():
            continue
        resolved = name.split("/")[:-1]
        pending = member.linkname.split("/")
        traversed = 0
        while pending:
            part = pending.pop(0)
            if part in {"", "."}:
                continue
            if part == "..":
                if not resolved:
                    raise SourceInputError("Runtime artifact symlink chain escapes its root.")
                resolved.pop()
                continue
            resolved.append(part)
            candidate = seen.get("/".join(resolved))
            if candidate is not None and candidate.issym():
                traversed += 1
                if traversed > 40:
                    raise SourceInputError("Runtime artifact contains a cyclic symlink chain.")
                resolved.pop()
                pending = candidate.linkname.split("/") + pending
    if entrypoint not in seen or not seen[entrypoint].isfile():
        raise SourceInputError("Approved entrypoint is not a regular runtime artifact file.")
    return {"sha256": digest_file(path, check), "bytes": path.stat().st_size, "file_count": len(seen)}
