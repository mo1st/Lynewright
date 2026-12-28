from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
import zipfile

import pytest

from execution_contracts.source_dependencies import (
    SourceDependencyBundleError,
    verify_node_dependency_bundle,
)


SOURCE_HASH = "a" * 64
LOCK_HASH = "b" * 64


def _npm_tarball(*, unsafe_link: bool = False, payload: bytes | None = None, compresslevel: int = 9) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz", compresslevel=compresslevel) as archive:
        if unsafe_link:
            link = tarfile.TarInfo("package/run")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../outside"
            archive.addfile(link)
        else:
            payload = payload if payload is not None else b'{"name":"tiny","version":"1.0.0"}'
            member = tarfile.TarInfo("package/package.json")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    return output.getvalue()


def _bundle(*, integrity: str | None = None, unsafe_link: bool = False, tarball: bytes | None = None):
    tarball = tarball if tarball is not None else _npm_tarball(unsafe_link=unsafe_link)
    tarball_sha = hashlib.sha256(tarball).hexdigest()
    expected_integrity = "sha512-" + base64.b64encode(hashlib.sha512(tarball).digest()).decode()
    manifest = {
        "schema_version": 1,
        "source_archive_sha256": SOURCE_HASH,
        "lockfile_sha256": LOCK_HASH,
        "package_count": 1,
        "unique_tarball_count": 1,
        "tarball_bytes": len(tarball),
        "dependencies": [{
            "install_path": "node_modules/tiny", "resolved": "https://registry.npmjs.org/tiny/-/tiny-1.0.0.tgz",
            "name": "tiny", "version": "1.0.0", "integrity": integrity or expected_integrity,
            "sha256": tarball_sha, "tarball": f"tarballs/{tarball_sha}.tgz",
        }],
    }
    return _encode(manifest, {f"tarballs/{tarball_sha}.tgz": tarball})


def _encode(manifest, files):
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for filename, data in [("manifest.json", manifest_bytes), *files.items()]:
            info = zipfile.ZipInfo(filename, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    bundle = output.getvalue()
    return bundle, manifest, hashlib.sha256(manifest_bytes).hexdigest()


def _verify(bundle: bytes, manifest: dict, manifest_sha: str, **kwargs):
    return verify_node_dependency_bundle(
        bundle,
        expected_bundle_sha256=hashlib.sha256(bundle).hexdigest(),
        expected_bundle_bytes=len(bundle), expected_manifest_sha256=manifest_sha,
        expected_lockfile_sha256=manifest["lockfile_sha256"], expected_source_archive_sha256=SOURCE_HASH,
        **kwargs,
    )


def _targeted_bundle(*, tamper_exclusions=False):
    bundle, manifest, _digest = _bundle()
    item = manifest["dependencies"][0]
    tiny = {key: item[key] for key in ("version", "resolved", "integrity")}
    lock = json.dumps({"lockfileVersion": 3, "packages": {
        "": {"dependencies": {"tiny": "1.0.0"}, "optionalDependencies": {"mac": "1.0.0"}},
        "node_modules/tiny": tiny,
        "node_modules/mac": {**tiny, "optional": True, "os": ["darwin"]},
    }}).encode()
    manifest.update(schema_version=2, target_platform="linux/amd64", lockfile_sha256=hashlib.sha256(lock).hexdigest(),
                    excluded_install_paths=[] if tamper_exclusions else ["node_modules/mac"])
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        files = {name: archive.read(name) for name in archive.namelist() if name != "manifest.json"}
    return (*_encode(manifest, files), lock)


def test_targeted_bundle_rechecks_pinned_selection_and_target():
    bundle, manifest, digest, lock = _targeted_bundle()
    assert _verify(bundle, manifest, digest, expected_target_platform="linux/amd64", lockfile_bytes=lock)["target_platform"] == "linux/amd64"
    with pytest.raises(SourceDependencyBundleError, match="requested acquisition target"):
        _verify(bundle, manifest, digest, expected_target_platform="linux/arm64", lockfile_bytes=lock)
    with pytest.raises(SourceDependencyBundleError, match="pinned lockfile"):
        _verify(bundle, manifest, digest, expected_target_platform="linux/amd64")


def test_targeted_bundle_cannot_hide_omitted_packages():
    bundle, manifest, digest, lock = _targeted_bundle(tamper_exclusions=True)
    with pytest.raises(SourceDependencyBundleError, match="omitted package list"):
        _verify(bundle, manifest, digest, expected_target_platform="linux/amd64", lockfile_bytes=lock)


def test_targeted_bundle_cannot_replace_locked_package_metadata():
    bundle, manifest, _digest, lock = _targeted_bundle()
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        files = {name: archive.read(name) for name in archive.namelist() if name != "manifest.json"}
    manifest["dependencies"][0]["version"] = "2.0.0"
    bundle, manifest, digest = _encode(manifest, files)
    with pytest.raises(SourceDependencyBundleError, match="package set differs"):
        _verify(bundle, manifest, digest, expected_target_platform="linux/amd64", lockfile_bytes=lock)


def test_valid_large_tarball_above_previous_25mb_limit_is_stream_verified():
    tarball = _npm_tarball(payload=b"x" * 25_000_001, compresslevel=0)
    assert len(tarball) > 25_000_000
    bundle, manifest, digest = _bundle(tarball=tarball)
    assert _verify(bundle, manifest, digest)["expanded_bytes"] == 25_000_001


def test_dependency_bundle_verifies_archive_sri_and_safe_tar_contents():
    bundle, manifest, manifest_sha = _bundle()
    verified = _verify(bundle, manifest, manifest_sha)
    assert verified["package_count"] == 1
    assert verified["unique_tarball_count"] == 1
    assert verified["expanded_bytes"] == len(b'{"name":"tiny","version":"1.0.0"}')


def test_dependency_bundle_rejects_wrong_lockfile_sri():
    bad_integrity = "sha512-" + base64.b64encode(b"x" * 64).decode()
    bundle, manifest, manifest_sha = _bundle(integrity=bad_integrity)
    with pytest.raises(SourceDependencyBundleError, match="SRI"):
        _verify(bundle, manifest, manifest_sha)


def test_dependency_bundle_rejects_tarball_links():
    bundle, manifest, manifest_sha = _bundle(unsafe_link=True)
    with pytest.raises(SourceDependencyBundleError, match="link or special"):
        _verify(bundle, manifest, manifest_sha)


def test_dependency_bundle_rejects_changed_source_binding():
    bundle, _manifest, manifest_sha = _bundle()
    with pytest.raises(SourceDependencyBundleError, match="approved source and lockfile"):
        verify_node_dependency_bundle(
            bundle,
            expected_bundle_sha256=hashlib.sha256(bundle).hexdigest(),
            expected_bundle_bytes=len(bundle), expected_manifest_sha256=manifest_sha,
            expected_lockfile_sha256="c" * 64, expected_source_archive_sha256=SOURCE_HASH,
        )
