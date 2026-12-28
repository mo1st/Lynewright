"""Validate retained npm dependency bundles without extracting them."""
from __future__ import annotations

import base64
import hashlib
import gzip
import json
import re
import stat
import tarfile
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit


MAX_TOTAL_TARBALL_BYTES = 100_000_000
MAX_BUNDLE_BYTES = MAX_TOTAL_TARBALL_BYTES + 1_000_000
MAX_MANIFEST_BYTES = 5_000_000
MAX_PACKAGE_COUNT = 3_000
# The bundle-level compressed-byte cap is enforced separately. Allow one
# tarball to consume that full budget when a locked package is unusually large.
MAX_PACKAGE_TARBALL_BYTES = MAX_TOTAL_TARBALL_BYTES
MAX_PACKAGE_TAR_STREAM_BYTES = 128_000_000
MAX_TOTAL_TAR_STREAM_BYTES = 1_000_000_000
MAX_PACKAGE_EXPANDED_BYTES = 128_000_000
MAX_TOTAL_EXPANDED_BYTES = 1_000_000_000
MAX_PACKAGE_FILES = 10_000


class SourceDependencyBundleError(ValueError):
    """Stable validation failure for an untrusted retained dependency bundle."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SourceDependencyBundleError("bundle_manifest_duplicate_key", "The dependency manifest contains duplicate JSON keys.")
        result[key] = value
    return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _path_is_safe(value: str) -> bool:
    parts = value.split("/")
    return (bool(value) and len(value) <= 1024 and not value.startswith("/") and "\\" not in value
            and ":" not in value
            and all(part not in {"", ".", ".."} for part in parts)
            and all(len(part) <= 255 for part in parts)
            and all(ord(character) >= 32 and ord(character) != 127 for character in value))


def _install_path_is_supported(value: str) -> bool:
    if not _path_is_safe(value):
        return False
    parts = value.split("/")
    cursor = 0
    while cursor < len(parts):
        if parts[cursor] != "node_modules" or cursor + 1 >= len(parts):
            return False
        cursor += 1
        if parts[cursor].startswith("@"):
            if (re.fullmatch(r"@[A-Za-z0-9._~-]+", parts[cursor]) is None
                    or cursor + 1 >= len(parts)
                    or re.fullmatch(r"[A-Za-z0-9._~-]+", parts[cursor + 1]) is None):
                return False
            cursor += 2
        else:
            if re.fullmatch(r"[A-Za-z0-9._~-]+", parts[cursor]) is None:
                return False
            cursor += 1
        if cursor < len(parts) and parts[cursor] != "node_modules":
            return False
    return True


def _registry_url_is_approved(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 2048:
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    decoded = unquote(parts.path)
    segments = decoded.split("/")[1:]
    return (parts.scheme == "https" and (parts.hostname or "").lower() == "registry.npmjs.org"
            and not parts.username and not parts.password and port in {None, 443}
            and not parts.query and not parts.fragment and decoded.startswith("/")
            and "\\" not in decoded and "%" not in decoded
            and all(segment not in {"", ".", ".."} for segment in segments)
            and decoded.endswith(".tgz"))


def _sri_digests(value: Any) -> dict[str, list[bytes]]:
    if not isinstance(value, str) or len(value) > 1024:
        raise SourceDependencyBundleError("bundle_integrity_invalid", "A dependency has an invalid SRI integrity value.")
    result: dict[str, list[bytes]] = {}
    sizes = {"sha256": 32, "sha384": 48, "sha512": 64}
    for token in value.split():
        algorithm, separator, encoded = token.partition("-")
        if not separator or algorithm not in sizes or not encoded or "?" in encoded:
            raise SourceDependencyBundleError("bundle_integrity_invalid", "A dependency uses an unsupported SRI integrity token.")
        try:
            digest = base64.b64decode(encoded + "=" * ((4 - len(encoded) % 4) % 4), validate=True)
        except (ValueError, TypeError) as exc:
            raise SourceDependencyBundleError("bundle_integrity_invalid", "A dependency uses malformed SRI data.") from exc
        if len(digest) != sizes[algorithm]:
            raise SourceDependencyBundleError("bundle_integrity_invalid", "A dependency uses an invalid SRI digest length.")
        result.setdefault(algorithm, []).append(digest)
    if not result:
        raise SourceDependencyBundleError("bundle_integrity_invalid", "A dependency is missing its SRI integrity value.")
    return result


def _inspect_package_tarball(stream: Any, *, total_expanded: int, check_cancel: Callable[[], None] | None) -> int:
    expanded = 0
    count = 0
    root = ""
    seen: set[str] = set()
    try:
        with tarfile.open(fileobj=stream, mode="r|gz") as archive:
            for member in archive:
                if check_cancel is not None:
                    check_cancel()
                raw_name = member.name.rstrip("/") if member.isdir() else member.name
                if not _path_is_safe(raw_name):
                    raise SourceDependencyBundleError("bundle_tarball_path_invalid", "An npm package tarball contains an unsafe path.")
                parts = raw_name.split("/")
                if not root:
                    root = parts[0]
                if parts[0] != root or raw_name in seen:
                    raise SourceDependencyBundleError("bundle_tarball_layout_invalid", "An npm package tarball has duplicate paths or multiple root directories.")
                seen.add(raw_name)
                if member.isdir():
                    if member.size != 0:
                        raise SourceDependencyBundleError("bundle_tarball_member_invalid", "An npm package tarball directory has a nonzero size.")
                    continue
                if not member.isfile() or member.size < 0:
                    raise SourceDependencyBundleError("bundle_tarball_member_unsupported", "An npm package tarball contains a link or special file.")
                if member.mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                    raise SourceDependencyBundleError("bundle_tarball_member_unsupported", "An npm package tarball contains privileged file mode bits.")
                count += 1
                expanded += member.size
                if count > MAX_PACKAGE_FILES or expanded > MAX_PACKAGE_EXPANDED_BYTES:
                    raise SourceDependencyBundleError("bundle_tarball_expansion_limit", "An npm package tarball exceeds its file or expansion limit.")
                body = archive.extractfile(member)
                if body is None:
                    raise SourceDependencyBundleError("bundle_tarball_truncated", "An npm package tarball member could not be read.")
                remaining = member.size
                while remaining:
                    if check_cancel is not None:
                        check_cancel()
                    chunk = body.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise SourceDependencyBundleError("bundle_tarball_truncated", "An npm package tarball contains a truncated member.")
                    remaining -= len(chunk)
                if total_expanded + expanded > MAX_TOTAL_EXPANDED_BYTES:
                    raise SourceDependencyBundleError("bundle_total_expansion_limit", "The npm dependency bundle exceeds its total expansion limit.")
    except SourceDependencyBundleError:
        raise
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise SourceDependencyBundleError("bundle_tarball_invalid", "A dependency is not a valid bounded gzip tarball.") from exc
    if not root or not count:
        raise SourceDependencyBundleError("bundle_tarball_empty", "An npm package tarball is empty.")
    return expanded


def _bounded_gzip_tar_size(stream: Any, *, check_cancel: Callable[[], None] | None) -> int:
    expanded = 0
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as decompressed:
            while chunk := decompressed.read(1024 * 1024):
                if check_cancel is not None:
                    check_cancel()
                expanded += len(chunk)
                if expanded > MAX_PACKAGE_TAR_STREAM_BYTES:
                    raise SourceDependencyBundleError("bundle_tar_stream_limit", "An npm package tar stream exceeds its expansion limit.")
    except SourceDependencyBundleError:
        raise
    except (OSError, EOFError) as exc:
        raise SourceDependencyBundleError("bundle_tarball_invalid", "An npm package tarball is not a valid gzip stream.") from exc
    return expanded


def verify_node_dependency_bundle(
    bundle: bytes | Path,
    *,
    expected_bundle_sha256: str,
    expected_bundle_bytes: int,
    expected_manifest_sha256: str,
    expected_lockfile_sha256: str,
    expected_source_archive_sha256: str,
    expected_target_platform: str = "all",
    lockfile_bytes: bytes | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> dict[str, int | str]:
    """Verify archive identity, manifest references, SRI hashes and safe tar contents.

    The function reads streams only. It never extracts an archive to a
    filesystem path or executes package code.
    """
    if not re.fullmatch(r"[a-f0-9]{64}", expected_bundle_sha256) or not re.fullmatch(r"[a-f0-9]{64}", expected_manifest_sha256):
        raise SourceDependencyBundleError("bundle_identity_invalid", "The dependency bundle identity hashes are invalid.")
    if not re.fullmatch(r"[a-f0-9]{64}", expected_lockfile_sha256) or not re.fullmatch(r"[a-f0-9]{64}", expected_source_archive_sha256):
        raise SourceDependencyBundleError("bundle_identity_invalid", "The pinned source or lockfile identity hash is invalid.")
    if not 1 <= int(expected_bundle_bytes) <= MAX_BUNDLE_BYTES:
        raise SourceDependencyBundleError("bundle_size_unsupported", "The dependency bundle exceeds its stored size limit.")

    if isinstance(bundle, Path):
        if bundle.is_symlink() or not bundle.is_file() or bundle.stat().st_size != int(expected_bundle_bytes):
            raise SourceDependencyBundleError("bundle_file_invalid", "The retained dependency bundle is not a regular file with the expected size.")
        if _sha256(bundle) != expected_bundle_sha256:
            raise SourceDependencyBundleError("bundle_digest_mismatch", "The retained dependency bundle failed its SHA-256 check.")
        stream: Any = bundle.open("rb")
    else:
        if not isinstance(bundle, bytes) or len(bundle) != int(expected_bundle_bytes) or len(bundle) > MAX_BUNDLE_BYTES:
            raise SourceDependencyBundleError("bundle_size_unsupported", "The dependency bundle size does not match its approved identity.")
        if hashlib.sha256(bundle).hexdigest() != expected_bundle_sha256:
            raise SourceDependencyBundleError("bundle_digest_mismatch", "The dependency bundle failed its SHA-256 check.")
        import io
        stream = io.BytesIO(bundle)

    with stream, zipfile.ZipFile(stream, "r") as archive:
        entries = archive.infolist()
        if not 2 <= len(entries) <= MAX_PACKAGE_COUNT + 1:
            raise SourceDependencyBundleError("bundle_entry_count_invalid", "The dependency bundle has an unsupported number of entries.")
        by_name: dict[str, zipfile.ZipInfo] = {}
        for entry in entries:
            if not _path_is_safe(entry.filename) or entry.filename in by_name:
                raise SourceDependencyBundleError("bundle_zip_path_invalid", "The dependency bundle contains unsafe or duplicate paths.")
            mode = entry.external_attr >> 16
            if (entry.is_dir() or (mode & 0o170000) != 0o100000 or entry.flag_bits & 0x1
                    or mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)):
                raise SourceDependencyBundleError("bundle_zip_member_invalid", "The dependency bundle contains a nonregular or encrypted file.")
            if entry.compress_type != zipfile.ZIP_STORED:
                raise SourceDependencyBundleError("bundle_zip_compression_unsupported", "The dependency bundle must use the fixed uncompressed archive format.")
            by_name[entry.filename] = entry
        manifest_entry = by_name.get("manifest.json")
        if manifest_entry is None or manifest_entry.file_size > MAX_MANIFEST_BYTES:
            raise SourceDependencyBundleError("bundle_manifest_missing", "The dependency bundle has no bounded manifest.json.")
        manifest_bytes = archive.read(manifest_entry)
        if hashlib.sha256(manifest_bytes).hexdigest() != expected_manifest_sha256:
            raise SourceDependencyBundleError("bundle_manifest_digest_mismatch", "The dependency manifest failed its SHA-256 check.")
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"), object_pairs_hook=_object_without_duplicates)
        except SourceDependencyBundleError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceDependencyBundleError("bundle_manifest_invalid", "The dependency manifest is not valid UTF-8 JSON.") from exc
        required_manifest_keys = {
            "schema_version", "source_archive_sha256", "lockfile_sha256", "package_count",
            "unique_tarball_count", "tarball_bytes", "dependencies",
        }
        version = manifest.get("schema_version") if isinstance(manifest, dict) else None
        if version == 2:
            required_manifest_keys |= {"target_platform", "excluded_install_paths"}
        if (not isinstance(manifest, dict) or set(manifest) != required_manifest_keys
                or type(version) is not int or version not in {1, 2}):
            raise SourceDependencyBundleError("bundle_manifest_invalid", "The dependency manifest has an unsupported schema or shape.")
        target = manifest.get("target_platform", "all")
        if target != expected_target_platform:
            raise SourceDependencyBundleError("bundle_target_mismatch", "The dependency bundle does not match the requested acquisition target.")
        if version == 2 and lockfile_bytes is None:
            raise SourceDependencyBundleError("bundle_lockfile_required", "Targeted bundles require the pinned lockfile for independent selection verification.")
        if manifest["source_archive_sha256"] != expected_source_archive_sha256 or manifest["lockfile_sha256"] != expected_lockfile_sha256:
            raise SourceDependencyBundleError("bundle_source_identity_mismatch", "The dependency manifest does not match the approved source and lockfile.")
        dependencies = manifest["dependencies"]
        if (not isinstance(dependencies, list) or not 1 <= len(dependencies) <= MAX_PACKAGE_COUNT
                or type(manifest["package_count"]) is not int or manifest["package_count"] != len(dependencies)):
            raise SourceDependencyBundleError("bundle_package_count_invalid", "The dependency manifest package count is invalid.")
        if lockfile_bytes is not None:
            from .npm_lock import NpmLockAdmissionError, select_npm_lockfile
            if hashlib.sha256(lockfile_bytes).hexdigest() != expected_lockfile_sha256:
                raise SourceDependencyBundleError("bundle_lockfile_mismatch", "The supplied lockfile differs from the pinned digest.")
            try:
                selected = select_npm_lockfile(lockfile_bytes, target)
            except NpmLockAdmissionError as exc:
                raise SourceDependencyBundleError("bundle_selection_invalid", str(exc)) from exc
            if version == 2 and manifest["excluded_install_paths"] != selected["excluded_install_paths"]:
                raise SourceDependencyBundleError("bundle_selection_invalid", "The omitted package list does not match the pinned lockfile and target.")
            fields = ("install_path", "resolved", "name", "version", "integrity")
            expected = {item["install_path"]: tuple(item[key] for key in fields) for item in selected["dependencies"]}
            actual = {}
            for item in dependencies:
                if not isinstance(item, dict) or any(key not in item for key in fields) or not isinstance(item["install_path"], str):
                    raise SourceDependencyBundleError("bundle_dependency_invalid", "A dependency manifest entry has an invalid shape.")
                if item["install_path"] in actual:
                    raise SourceDependencyBundleError("bundle_dependency_path_invalid", "A dependency install path is duplicated.")
                actual[item["install_path"]] = tuple(item[key] for key in fields)
            if actual != expected:
                raise SourceDependencyBundleError("bundle_selection_invalid", "The bundle package set differs from the pinned lockfile selection.")

        tarball_refs: dict[str, list[dict[str, Any]]] = {}
        install_paths: set[str] = set()
        for item in dependencies:
            if not isinstance(item, dict) or set(item) != {"install_path", "resolved", "name", "version", "integrity", "sha256", "tarball"}:
                raise SourceDependencyBundleError("bundle_dependency_invalid", "A dependency manifest entry has an invalid shape.")
            install_path = item["install_path"]
            if (not isinstance(install_path, str) or not _install_path_is_supported(install_path)
                    or install_path in install_paths):
                raise SourceDependencyBundleError("bundle_dependency_path_invalid", "A dependency install path is unsafe or duplicated.")
            install_paths.add(install_path)
            name, version = item["name"], item["version"]
            if (not isinstance(name, str) or len(name) > 214 or re.fullmatch(r"(?:@[A-Za-z0-9._~-]+/)?[A-Za-z0-9._~-]+", name) is None
                    or not isinstance(version, str) or len(version) > 128
                    or re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version) is None):
                raise SourceDependencyBundleError("bundle_dependency_identity_invalid", "A dependency package name or version is invalid.")
            resolved = item["resolved"]
            if not _registry_url_is_approved(resolved):
                raise SourceDependencyBundleError("bundle_registry_unsupported", "A dependency tarball is outside the approved npm registry.")
            sha = item["sha256"]
            tarball = item["tarball"]
            if (not isinstance(sha, str) or re.fullmatch(r"[a-f0-9]{64}", sha) is None
                    or tarball != f"tarballs/{sha}.tgz" or tarball not in by_name):
                raise SourceDependencyBundleError("bundle_tarball_reference_invalid", "A dependency tarball reference is missing or has an invalid digest.")
            tarball_refs.setdefault(tarball, []).append(_sri_digests(item["integrity"]))

        tarball_names = {name for name in by_name if name != "manifest.json"}
        if (set(tarball_refs) != tarball_names or type(manifest["unique_tarball_count"]) is not int
                or manifest["unique_tarball_count"] != len(tarball_names)):
            raise SourceDependencyBundleError("bundle_tarball_set_invalid", "The dependency manifest does not cover exactly the retained tarballs.")
        tarball_bytes = sum(by_name[name].file_size for name in tarball_names)
        if (tarball_bytes > MAX_TOTAL_TARBALL_BYTES or type(manifest["tarball_bytes"]) is not int
                or manifest["tarball_bytes"] != tarball_bytes):
            raise SourceDependencyBundleError("bundle_tarball_size_invalid", "The dependency manifest tarball byte count is invalid.")

        total_expanded = 0
        total_tar_stream_bytes = 0
        for name in sorted(tarball_names):
            if check_cancel is not None:
                check_cancel()
            entry = by_name[name]
            if entry.file_size > MAX_PACKAGE_TARBALL_BYTES:
                raise SourceDependencyBundleError("bundle_tarball_size_invalid", "An npm package tarball exceeds its per-package byte limit.")
            hashes = {algorithm: hashlib.new(algorithm) for refs in tarball_refs[name] for algorithm in refs}
            with archive.open(entry, "r") as content:
                while chunk := content.read(1024 * 1024):
                    if check_cancel is not None:
                        check_cancel()
                    for digest in hashes.values():
                        digest.update(chunk)
            for refs in tarball_refs[name]:
                if any(not any(hashes[algorithm].digest() == expected for expected in values)
                       for algorithm, values in refs.items()):
                    raise SourceDependencyBundleError("bundle_sri_mismatch", "An npm tarball does not match its lockfile SRI value.")
            with archive.open(entry, "r") as content:
                tar_stream_bytes = _bounded_gzip_tar_size(content, check_cancel=check_cancel)
            total_tar_stream_bytes += tar_stream_bytes
            if total_tar_stream_bytes > MAX_TOTAL_TAR_STREAM_BYTES:
                raise SourceDependencyBundleError("bundle_total_tar_stream_limit", "The npm dependency bundle exceeds its total tar stream limit.")
            with archive.open(entry, "r") as content:
                expanded = _inspect_package_tarball(content, total_expanded=total_expanded, check_cancel=check_cancel)
            total_expanded += expanded
            if total_expanded > MAX_TOTAL_EXPANDED_BYTES:
                raise SourceDependencyBundleError("bundle_total_expansion_limit", "The npm dependency bundle exceeds its total expansion limit.")
    return {
        "bundle_sha256": expected_bundle_sha256,
        "manifest_sha256": expected_manifest_sha256,
        "package_count": int(manifest["package_count"]),
        "unique_tarball_count": int(manifest["unique_tarball_count"]),
        "tarball_bytes": tarball_bytes,
        "expanded_bytes": total_expanded,
        "target_platform": target,
    }
