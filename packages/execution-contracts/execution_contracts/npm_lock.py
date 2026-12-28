"""Admission checks for the first offline npm dependency lane.

This module reads lock metadata only. It never runs npm or repository code.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from .models import validate_relative_path


MAX_LOCKFILE_BYTES = 5_000_000
MAX_LOCKED_PACKAGES = 3_000
ACQUISITION_TARGETS = ("all", "linux/amd64", "linux/arm64")
_SRI = re.compile(r"^sha(256|384|512)-([A-Za-z0-9+/]+={0,2})$")
_SEMVER = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_PACKAGE_COMPONENT = re.compile(r"^(?:@[A-Za-z0-9._~-]+/)?[A-Za-z0-9._~-]+$")


class NpmLockAdmissionError(ValueError):
    """A stable, user-presentable reason a lockfile cannot enter the lane."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def select_npm_lockfile(raw: bytes, target_platform: str = "all") -> dict[str, Any]:
    """Select locked data for an explicit target; never install or run npm.

    libc variants are retained because an OS/CPU target does not identify libc.
    Only incompatible optional packages and their nested children are omitted.
    """
    if target_platform not in ACQUISITION_TARGETS:
        raise NpmLockAdmissionError("dependency_target_unsupported", "Acquisition target must be all, linux/amd64, or linux/arm64.")
    report = parse_npm_lockfile(raw)
    excluded: set[str] = set()
    if target_platform != "all":
        target = {"os": "linux", "cpu": "x64" if target_platform == "linux/amd64" else "arm64"}

        def matches(values: list[str], actual: str) -> bool:
            # Match npm-install-checks: 'any' is special only as the sole item.
            if values == ["any"]:
                return True
            negatives = {value[1:] for value in values if value.startswith("!")}
            positives = {value for value in values if not value.startswith("!")}
            return actual not in negatives and (not positives or actual in positives)

        for item in sorted(report["dependencies"], key=lambda item: len(item["install_path"])):
            path = item["install_path"]
            if any(path.startswith(parent + "/node_modules/") for parent in excluded) or any(
                not matches(item["platform_conditions"][label], actual)
                for label, actual in target.items() if label in item["platform_conditions"]
            ):
                excluded.add(path)
        # A required edge from retained data must not silently lose its target.
        packages = json.loads(raw)["packages"]
        for path, detail in packages.items():
            if path in excluded:
                continue
            optional = detail.get("optionalDependencies", {})
            required = set(detail.get("dependencies", {})) - set(optional)
            peer_meta = detail.get("peerDependenciesMeta", {})
            required |= {name for name in detail.get("peerDependencies", {})
                         if not (peer_meta.get(name) or {}).get("optional", False)}
            for name in required:
                if _dependency_install_path(packages, path, name) in excluded:
                    raise NpmLockAdmissionError("dependency_target_required_edge", "Target selection would omit a required dependency; this lock graph needs npm-aware build validation.")
    selected = [item for item in report["dependencies"] if item["install_path"] not in excluded]
    if not selected:
        raise NpmLockAdmissionError("dependency_target_empty", "No locked dependencies remain for this acquisition target.")
    return {**report, "dependencies": selected, "package_count": len(selected),
            "locked_package_count": report["package_count"], "target_platform": target_platform,
            "install_script_package_count": sum(item["has_install_script"] for item in selected),
            "platform_optional_package_count": sum(bool(item["platform_conditions"]) for item in selected),
            "acquisition_platform_policy": "retain_all_locked_optional_variants" if target_platform == "all" else "explicit_os_cpu_selection_retain_libc_variants",
            "excluded_install_paths": sorted(excluded)}


def _registry_tarball(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise NpmLockAdmissionError("dependency_source_unpinned", "A dependency has no bounded tarball URL.")
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError as exc:
        raise NpmLockAdmissionError("dependency_url_invalid", "A dependency tarball URL has an invalid port.") from exc
    if (parts.scheme != "https" or (parts.hostname or "").lower() != "registry.npmjs.org"
            or parts.username or parts.password or port not in {None, 443}
            or parts.query or parts.fragment):
        raise NpmLockAdmissionError(
            "dependency_source_unsupported",
            "Dependencies must use immutable tarballs from https://registry.npmjs.org; git, local, and alternate registries are unsupported.",
        )
    decoded = unquote(parts.path)
    if (not decoded.startswith("/") or "\\" in decoded or "%" in decoded
            or any(segment in {"", ".", ".."} for segment in decoded.split("/")[1:])):
        raise NpmLockAdmissionError("dependency_url_invalid", "A dependency tarball URL contains an unsafe path.")
    return value


def _integrity(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512:
        raise NpmLockAdmissionError("dependency_integrity_missing", "A dependency is missing its integrity hash.")
    valid: list[tuple[int, str]] = []
    for token in value.split():
        match = _SRI.fullmatch(token)
        if not match:
            continue
        algorithm, encoded = match.groups()
        try:
            padded = encoded + "=" * ((4 - len(encoded) % 4) % 4)
            digest = base64.b64decode(padded, validate=True)
        except (ValueError, binascii.Error):
            continue
        if len(digest) == {"256": 32, "384": 48, "512": 64}[algorithm]:
            valid.append((int(algorithm), token))
    if not valid:
        raise NpmLockAdmissionError("dependency_integrity_invalid", "A dependency has no supported SHA-256, SHA-384, or SHA-512 integrity value.")
    return " ".join(token for _bits, token in sorted(set(valid), reverse=True))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise NpmLockAdmissionError("lockfile_duplicate_key", "package-lock.json contains a duplicate JSON key.")
        result[key] = value
    return result


def _dependency_install_path(packages: dict[str, Any], package_path: str, dependency_name: str) -> str | None:
    """Resolve a dependency as Node does through nested node_modules folders."""
    name_parts = dependency_name.split("/")
    parent = package_path.split("/") if package_path else []
    while True:
        candidate_parts = [*parent, "node_modules", *name_parts]
        candidate = "/".join(candidate_parts)
        if candidate in packages:
            return candidate
        if not parent:
            return None
        node_modules_index = max(index for index, part in enumerate(parent) if part == "node_modules")
        parent = parent[:node_modules_index]


def _validate_dependency_closure(packages: dict[str, Any]) -> int:
    """Reject lockfiles whose declared required edges do not resolve to locked packages."""
    reference_count = 0
    for install_path, detail in packages.items():
        if not isinstance(install_path, str) or not isinstance(detail, dict):
            continue
        optional = detail.get("optionalDependencies", {})
        required = detail.get("dependencies", {})
        peers = detail.get("peerDependencies", {})
        peer_meta = detail.get("peerDependenciesMeta", {})
        for label, value in (("dependencies", required), ("optionalDependencies", optional), ("peerDependencies", peers)):
            if not isinstance(value, dict):
                raise NpmLockAdmissionError("lockfile_dependency_map_invalid", f"A lockfile package has an invalid {label} map.")
        if not isinstance(peer_meta, dict):
            raise NpmLockAdmissionError("lockfile_dependency_map_invalid", "A lockfile package has an invalid peerDependenciesMeta map.")

        optional_names = set(optional)
        references = [(name, spec, name in optional_names) for name, spec in required.items()]
        references.extend((name, spec, True) for name, spec in optional.items())
        for name, spec in peers.items():
            meta = peer_meta.get(name, {})
            if meta is not None and not isinstance(meta, dict):
                raise NpmLockAdmissionError("lockfile_dependency_map_invalid", "A lockfile package has invalid peer dependency metadata.")
            if isinstance(meta, dict) and "optional" in meta and type(meta["optional"]) is not bool:
                raise NpmLockAdmissionError("lockfile_dependency_map_invalid", "A peer dependency optional flag must be boolean.")
            references.append((name, spec, bool(isinstance(meta, dict) and meta.get("optional") is True)))

        for name, spec, is_optional in references:
            if not isinstance(name, str) or not _PACKAGE_COMPONENT.fullmatch(name):
                raise NpmLockAdmissionError("dependency_name_invalid", "A lockfile dependency reference has an invalid package name.")
            if not isinstance(spec, str) or not spec or len(spec) > 512:
                raise NpmLockAdmissionError("lockfile_dependency_spec_invalid", "A lockfile dependency reference has an invalid version range.")
            reference_count += 1
            if _dependency_install_path(packages, install_path, name) is None and not is_optional:
                owner = install_path or "the root package"
                raise NpmLockAdmissionError(
                    "dependency_closure_incomplete",
                    f"Required dependency {name!r} declared by {owner!r} is missing from package-lock.json.",
                )
    return reference_count


def parse_npm_lockfile(raw: bytes) -> dict[str, Any]:
    """Validate npm lockfile v3 and return a bounded, hash-bound dependency list."""
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_LOCKFILE_BYTES:
        raise NpmLockAdmissionError("lockfile_size_unsupported", "package-lock.json must be between 1 byte and 5 MB.")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NpmLockAdmissionError("lockfile_invalid", "package-lock.json is not valid UTF-8 JSON.") from exc
    if (not isinstance(value, dict) or type(value.get("lockfileVersion")) is not int
            or value.get("lockfileVersion") != 3):
        raise NpmLockAdmissionError("lockfile_version_unsupported", "Only npm package-lock.json version 3 is supported.")
    packages = value.get("packages")
    if not isinstance(packages, dict) or len(packages) > MAX_LOCKED_PACKAGES + 1:
        raise NpmLockAdmissionError("lockfile_packages_invalid", "The npm lockfile has no package map or exceeds 3,000 entries.")
    root = packages.get("")
    if not isinstance(root, dict):
        raise NpmLockAdmissionError("lockfile_root_invalid", "The npm lockfile must include a valid root package entry.")
    dependency_reference_count = _validate_dependency_closure(packages)
    dependencies: list[dict[str, Any]] = []
    for install_path, detail in sorted(packages.items()):
        if install_path == "":
            if not isinstance(detail, dict):
                raise NpmLockAdmissionError("lockfile_root_invalid", "The npm lockfile root package entry is invalid.")
            continue
        if not isinstance(install_path, str) or not isinstance(detail, dict):
            raise NpmLockAdmissionError("lockfile_package_invalid", "The npm lockfile contains an invalid package entry.")
        try:
            clean_path = validate_relative_path(install_path)
        except ValueError as exc:
            raise NpmLockAdmissionError("lockfile_path_invalid", "The npm lockfile contains an unsafe install path.") from exc
        components = clean_path.split("/")
        cursor = 0
        while cursor < len(components):
            if components[cursor] != "node_modules" or cursor + 1 >= len(components):
                raise NpmLockAdmissionError("lockfile_path_invalid", "The npm lockfile contains an unsupported install path.")
            cursor += 1
            if components[cursor].startswith("@"):
                if (not re.fullmatch(r"@[A-Za-z0-9._~-]+", components[cursor])
                        or cursor + 1 >= len(components)
                        or not re.fullmatch(r"[A-Za-z0-9._~-]+", components[cursor + 1])):
                    raise NpmLockAdmissionError("lockfile_path_invalid", "A scoped npm package path is malformed.")
                cursor += 2
            else:
                if not re.fullmatch(r"[A-Za-z0-9._~-]+", components[cursor]):
                    raise NpmLockAdmissionError("lockfile_path_invalid", "An npm package path is malformed.")
                cursor += 1
            if cursor < len(components) and components[cursor] != "node_modules":
                raise NpmLockAdmissionError("lockfile_path_invalid", "The npm lockfile contains an unsupported install path.")
        if not clean_path.startswith("node_modules/"):
            raise NpmLockAdmissionError("lockfile_path_invalid", "The npm lockfile contains an unsupported install path.")
        if detail.get("link") is True or detail.get("inBundle") is True:
            raise NpmLockAdmissionError("dependency_layout_unsupported", "Workspace links and bundled dependencies are unsupported by this build lane.")
        for flag in ("optional", "hasInstallScript"):
            if flag in detail and not isinstance(detail[flag], bool):
                raise NpmLockAdmissionError("lockfile_package_invalid", f"A locked package has an invalid {flag} flag.")
        # Acquisition retains data for every locked optional platform variant.
        # It does not choose a build target or claim that npm can install it.
        conditions = {}
        for label in ("os", "cpu", "libc"):
            if label not in detail:
                continue
            values = detail[label]
            if (not isinstance(values, list) or not 1 <= len(values) <= 64
                    or any(not isinstance(item, str)
                           or re.fullmatch(r"!?[a-z0-9][a-z0-9_-]{0,31}", item) is None
                           for item in values)
                    or len(values) != len(set(values))):
                raise NpmLockAdmissionError(
                    "dependency_platform_invalid", f"Locked package {clean_path!r} has invalid {label} conditions.")
            conditions[label] = list(values)
        if conditions and detail.get("optional") is not True:
            raise NpmLockAdmissionError(
                "dependency_platform_required_unsupported",
                f"Required platform-specific package {clean_path!r} needs a verified build target; only optional platform variants can currently be acquired.",
            )
        last_package_index = max(index for index, component in enumerate(components) if component == "node_modules") + 1
        inferred_name = components[last_package_index]
        if inferred_name.startswith("@"):
            inferred_name += "/" + components[last_package_index + 1]
        name = detail.get("name") or inferred_name
        version = detail.get("version")
        if not isinstance(name, str) or len(name) > 214 or not _PACKAGE_COMPONENT.fullmatch(name):
            raise NpmLockAdmissionError("dependency_name_invalid", "A locked package has an invalid package name.")
        if not isinstance(version, str) or len(version) > 128 or not _SEMVER.fullmatch(version):
            raise NpmLockAdmissionError("dependency_version_invalid", "A locked package has no exact version.")
        dependencies.append({
            "install_path": clean_path,
            "name": name,
            "version": version,
            "resolved": _registry_tarball(detail.get("resolved")),
            "integrity": _integrity(detail.get("integrity")),
            "optional": detail.get("optional") is True,
            "has_install_script": detail.get("hasInstallScript") is True,
            "platform_conditions": conditions,
        })
    if not dependencies:
        raise NpmLockAdmissionError("lockfile_empty", "The npm lockfile contains no installable dependencies.")
    return {
        "schema_version": 1,
        "lockfile_version": 3,
        "lockfile_sha256": hashlib.sha256(raw).hexdigest(),
        "package_count": len(dependencies),
        "dependency_reference_count": dependency_reference_count,
        "dependency_graph_complete": True,
        "install_script_package_count": sum(item["has_install_script"] for item in dependencies),
        "platform_optional_package_count": sum(bool(item["platform_conditions"]) for item in dependencies),
        "acquisition_platform_policy": "retain_all_locked_optional_variants",
        "dependencies": dependencies,
    }

