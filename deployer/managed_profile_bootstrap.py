"""Register a signed immutable image for a future managed deployment profile.

This administrator-only command does not launch services or authorize cutover.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from deployer.management_config import ManagedReleaseIdentity, owned_file
from deployer.management_journal import canonical
from deployer.management_release_verification import verify_bundle, verify_release

ROOT = Path('/etc/lynewright-managed')
_ID = re.compile(r'[a-z][a-z0-9-]{0,47}')
_HEX = re.compile(r'[a-f0-9]{64}')
SUPERVISOR_CONTRACT_VERSION = 1
_MAX_BUNDLE = 2 * 1024 * 1024
_STORAGE_PROTOCOLS = {'device-inode.v1', 'lynewright.ext4-storage-object.v2'}


def _root_directory(path: Path) -> None:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('Unsafe administrator path')
    for directory in (path, *path.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('Unsafe administrator directory')


def _root_file(path: Path, limit: int) -> bytes:
    _root_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size > limit):
            raise ValueError('Unsafe administrator file')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            value = stream.read(limit + 1)
        if len(value) > limit:
            raise ValueError('Administrator file exceeds limit')
        return value
    finally:
        os.close(fd)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate registry field')
        result[key] = value
    return result


def _runtime_account(name: str) -> int:
    import pwd
    if not isinstance(name, str) or not _ID.fullmatch(name):
        raise ValueError('Invalid dedicated runtime account')
    account = pwd.getpwnam(name)
    if (account.pw_uid < 1000 or account.pw_shell not in {'/usr/sbin/nologin', '/sbin/nologin'}
            or sum(entry.pw_uid == account.pw_uid for entry in pwd.getpwall()) != 1):
        raise ValueError('Dedicated runtime account unverified')
    return account.pw_uid


def _bundle_details(raw: bytes, release_key: bytes, builder_key: bytes) -> dict:
    try:
        bundle = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(bundle, dict) or set(bundle) != {'manifest', 'manifest_signature', 'provenance', 'provenance_signature', 'artifact_base64'}:
            raise ValueError
        artifact = base64.b64decode(bundle['artifact_base64'], validate=True)
        if len(artifact) > 1024 * 1024:
            raise ValueError
        manifest, provenance = bundle['manifest'], bundle['provenance']
        verify_bundle(manifest, bytes.fromhex(bundle['manifest_signature']), provenance,
                      bytes.fromhex(bundle['provenance_signature']), release_key=release_key,
                      builder_key=builder_key, target_artifact=artifact)
        descriptor = json.loads(artifact, object_pairs_hook=_unique)
        if (not isinstance(descriptor, dict) or set(descriptor) != {'protocol', 'image_id'}
                or descriptor['protocol'] != 'lynewright.candidate-oci.v1'
                or not isinstance(descriptor['image_id'], str)
                or not re.fullmatch(r'sha256:[a-f0-9]{64}', descriptor['image_id'])
                or canonical(descriptor) != artifact):
            raise ValueError
        return {'manifest': manifest, 'manifest_signature': bytes.fromhex(bundle['manifest_signature']),
                'provenance': provenance, 'provenance_signature': bytes.fromhex(bundle['provenance_signature']),
                'artifact': artifact,
                'image_id': descriptor['image_id'], 'target_version': manifest['target_version']}
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ValueError('Signed first-party image evidence unavailable') from None


def _verified_bundle(raw: bytes, release_key: bytes, builder_key: bytes) -> tuple[str, str]:
    details = _bundle_details(raw, release_key, builder_key)
    return details['image_id'], details['target_version']


def _release_identity(installation: str, registration: dict, raw: bytes, details: dict,
                      release_key: bytes, builder_key: bytes, kind: str) -> ManagedReleaseIdentity:
    manifest = details['manifest']
    return ManagedReleaseIdentity(protocol='lynewright.managed-release-identity.v1', kind=kind,
        installation_id=installation, base_registration_sha256=hashlib.sha256(canonical(registration)).hexdigest(),
        bundle_id=hashlib.sha256(raw).hexdigest(), artifact_digest=manifest['artifact_digest'],
        image_id=details['image_id'], expected_version=manifest['expected_version'],
        target_version=manifest['target_version'], release_key_sha256=hashlib.sha256(release_key).hexdigest(),
        builder_key_sha256=hashlib.sha256(builder_key).hexdigest(), provenance_digest=manifest['provenance_digest'],
        supervisor_min=manifest['supervisor_min'], supervisor_max=manifest['supervisor_max'],
        schema_min=manifest['schema_min'], schema_max=manifest['schema_max'], schema_effect=manifest['schema_effect'])


def baseline_release_identity(installation: str) -> ManagedReleaseIdentity:
    registration = read_registration(installation)
    release_key, builder_key = _trust_keys()
    raw = _root_file(ROOT / (registration['bundle_sha256'] + '.bundle.json'), _MAX_BUNDLE)
    details = _bundle_details(raw, release_key, builder_key)
    if (hashlib.sha256(raw).hexdigest() != registration['bundle_sha256']
            or details['image_id'] != registration['image_id']
            or details['target_version'] != registration['target_version']):
        raise ValueError('Baseline release identity changed')
    return _release_identity(installation, registration, raw, details, release_key, builder_key, 'baseline')


def _verify_target_release(installation: str, bundle_id: str, staging_root: Path, *,
                           schema_version: int) -> ManagedReleaseIdentity:
    """Reverify a staged target against immutable root registration and trust."""
    if not isinstance(bundle_id, str) or not _HEX.fullmatch(bundle_id):
        raise ValueError('Target release identity unavailable')
    if (not staging_root.is_absolute() or staging_root.resolve() != staging_root
            or not staging_root.is_dir()):
        raise ValueError('Target release staging unavailable')
    registration = read_registration(installation)
    release_key, builder_key = _trust_keys()
    base_raw = _root_file(ROOT / (registration['bundle_sha256'] + '.bundle.json'), _MAX_BUNDLE)
    base = _bundle_details(base_raw, release_key, builder_key)
    if (hashlib.sha256(base_raw).hexdigest() != registration['bundle_sha256']
            or base['image_id'] != registration['image_id']
            or base['target_version'] != registration['target_version']):
        raise ValueError('Baseline release identity changed')
    staged_path = staging_root / 'release-staging' / (bundle_id + '.json')
    raw = owned_file(staged_path, private=True, limit=_MAX_BUNDLE)
    if hashlib.sha256(raw).hexdigest() != bundle_id:
        raise ValueError('Staged target release changed')
    target = _bundle_details(raw, release_key, builder_key)
    manifest = target['manifest']
    if manifest['target_version'] == registration['target_version']:
        raise ValueError('Target release version must differ from baseline')
    verify_release(manifest, target['manifest_signature'], target['provenance'], target['provenance_signature'],
        release_key=release_key, builder_key=builder_key,
        target_artifact=target['artifact'], retained_artifact=base['artifact'],
        installed_version=registration['target_version'], installed_digest=base['manifest']['artifact_digest'],
        supervisor_version=SUPERVISOR_CONTRACT_VERSION, schema_version=schema_version)
    return _release_identity(installation, registration, raw, target, release_key, builder_key, 'target')


def _trust_keys() -> tuple[bytes, bytes]:
    values = []
    for name in ('release.pub', 'builder.pub'):
        value = _root_file(ROOT / name, 65).decode('ascii').strip()
        if not _HEX.fullmatch(value):
            raise ValueError('Invalid administrator trust key')
        values.append(bytes.fromhex(value))
    if values[0] == values[1]:
        raise ValueError('Distinct administrator trust keys required')
    return values[0], values[1]


def _sync_directory(path: Path) -> None:
    directory = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _write_once(path: Path, body: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o644)
    try:
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, 'wb', closefd=False) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)


def register(installation: str, runtime_account: str, signed_bundle: Path, *,
             storage_identity_protocol: str = 'device-inode.v1') -> dict:
    """Create one no-overwrite root-owned record after verifying signed image evidence."""
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        raise ValueError('Administrator required')
    if not isinstance(installation, str) or not _ID.fullmatch(installation):
        raise ValueError('Invalid installation identity')
    if not isinstance(storage_identity_protocol, str) or storage_identity_protocol not in _STORAGE_PROTOCOLS:
        raise ValueError('Unsupported storage identity protocol')
    _root_directory(ROOT)
    runtime_uid = _runtime_account(runtime_account)
    release_key, builder_key = _trust_keys()
    raw = _root_file(signed_bundle, 2 * 1024 * 1024)
    image_id, version = _verified_bundle(raw, release_key, builder_key)
    record = {'protocol': 'lynewright.managed-registration.v1', 'installation_id': installation,
              'runtime_account': runtime_account, 'runtime_uid': runtime_uid, 'image_id': image_id,
              'target_version': version, 'bundle_sha256': hashlib.sha256(raw).hexdigest(),
              'release_key_sha256': hashlib.sha256(release_key).hexdigest(),
              'builder_key_sha256': hashlib.sha256(builder_key).hexdigest(), 'cutover_authorized': False}
    if storage_identity_protocol != 'device-inode.v1':
        record = {**record, 'protocol': 'lynewright.managed-registration.v2',
                  'storage_identity_protocol': storage_identity_protocol}
    bundle_path = ROOT / (record['bundle_sha256'] + '.bundle.json')
    try:
        _write_once(bundle_path, raw)
    except FileExistsError:
        if _root_file(bundle_path, 2 * 1024 * 1024) != raw:
            raise ValueError('Registered bundle differs') from None
    _sync_directory(ROOT)
    _write_once(ROOT / (installation + '.json'), canonical(record))
    _sync_directory(ROOT)
    return record


def read_registration(installation: str) -> dict:
    """Reverify root trust, account and signed image; no live generation is implied."""
    if not isinstance(installation, str) or not _ID.fullmatch(installation):
        raise ValueError('Invalid installation identity')
    raw = _root_file(ROOT / (installation + '.json'), 4096)
    try:
        record = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(record, dict):
            raise ValueError
        legacy_fields = {'protocol', 'installation_id', 'runtime_account', 'runtime_uid', 'image_id', 'target_version',
                         'bundle_sha256', 'release_key_sha256', 'builder_key_sha256', 'cutover_authorized'}
        fields = legacy_fields if record.get('protocol') == 'lynewright.managed-registration.v1' else legacy_fields | {'storage_identity_protocol'}
        protocol = record.get('storage_identity_protocol', 'device-inode.v1')
        if (set(record) != fields or canonical(record) != raw
                or record['protocol'] not in {'lynewright.managed-registration.v1', 'lynewright.managed-registration.v2'}
                or not isinstance(protocol, str) or protocol not in _STORAGE_PROTOCOLS
                or (record['protocol'] == 'lynewright.managed-registration.v2'
                    and protocol != 'lynewright.ext4-storage-object.v2')
                or record['installation_id'] != installation or record['cutover_authorized'] is not False
                or not isinstance(record['bundle_sha256'], str) or not _HEX.fullmatch(record['bundle_sha256'])
                or type(record['runtime_uid']) is not int or _runtime_account(record['runtime_account']) != record['runtime_uid']):
            raise ValueError
        release_key, builder_key = _trust_keys()
        if (hashlib.sha256(release_key).hexdigest() != record['release_key_sha256']
                or hashlib.sha256(builder_key).hexdigest() != record['builder_key_sha256']):
            raise ValueError
        bundle = _root_file(ROOT / (record['bundle_sha256'] + '.bundle.json'), 2 * 1024 * 1024)
        if (hashlib.sha256(bundle).hexdigest() != record['bundle_sha256']
                or _verified_bundle(bundle, release_key, builder_key) != (record['image_id'], record['target_version'])):
            raise ValueError
        return record
    except (KeyError, TypeError, UnicodeError):
        raise ValueError('Managed registration unavailable') from None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('installation')
    parser.add_argument('runtime_account')
    parser.add_argument('signed_bundle', type=Path)
    parser.add_argument('--storage-identity-protocol', choices=sorted(_STORAGE_PROTOCOLS),
                        default='device-inode.v1')
    args = parser.parse_args()
    print(json.dumps(register(args.installation, args.runtime_account, args.signed_bundle,
                              storage_identity_protocol=args.storage_identity_protocol), sort_keys=True))


if __name__ == '__main__':
    main()
