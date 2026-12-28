"""Administrator registration for a signed, closed-only ingress image."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re

from deployer import managed_profile_bootstrap as profile
from deployer.management_journal import canonical
from deployer.management_release_verification import verify_bundle

_HERE = Path(__file__).parent
_FILES = ('managed_ingress_data.py', 'managed_ingress_engine.py', 'managed_ingress_activation_contract.py', 'managed_ingress_control_client.py', 'Containerfile.managed-ingress', 'requirements-managed-ingress.txt')
_DIGEST = re.compile(r'sha256:[a-f0-9]{64}')
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _activation_key():
    value = profile._root_file(profile.ROOT / 'ingress-activation-approver.pub', 65).decode('ascii').strip()
    readiness = profile._root_file(profile.ROOT / 'readiness-approver.pub', 65).decode('ascii').strip()
    if (not re.fullmatch(r'[a-f0-9]{64}', value) or not re.fullmatch(r'[a-f0-9]{64}', readiness)
            or bytes.fromhex(value) in (*profile._trust_keys(), bytes.fromhex(readiness))):
        raise ValueError('Independent ingress activation authority unavailable')
    return value


def _check_sources():
    if hashlib.sha256(profile._root_file(Path(__file__).absolute(), 1024 * 1024)).hexdigest() != _SOURCE:
        raise ValueError('Ingress verifier changed')
    for name in _FILES:
        path = (_HERE / name).absolute()
        if profile._root_file(path, 1024 * 1024) != path.read_bytes():
            raise ValueError('Ingress package changed')


def contract(base_image: str, image_id: str) -> dict:
    if not isinstance(base_image, str) or not re.fullmatch(r'[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}', base_image):
        raise ValueError('Digest-pinned base image required')
    if not isinstance(image_id, str) or not _DIGEST.fullmatch(image_id):
        raise ValueError('Invalid ingress image identity')
    return {'protocol': 'lynewright.closed-ingress-image.v1', 'image_id': image_id, 'base_image': base_image,
            'files_sha256': {name: hashlib.sha256((_HERE / name).read_bytes()).hexdigest() for name in _FILES},
            'command': ['python', '-I', '/opt/lynewright/managed_ingress_data.py'],
            'container_user': '10001:10001', 'container_port': 8080, 'network': 'registered-private-bridge',
            'published_address': '127.0.0.1', 'control': 'container-local-unix-signed-activation',
            'traffic': 'closed-by-default-signed-lease', 'cutover_authorized': False}


def _verified_bundle(raw: bytes, release_key: bytes, builder_key: bytes) -> tuple[dict, str]:
    try:
        bundle = json.loads(raw, object_pairs_hook=profile._unique)
        if not isinstance(bundle, dict) or set(bundle) != {'manifest', 'manifest_signature', 'provenance', 'provenance_signature', 'artifact_base64'}:
            raise ValueError
        artifact = base64.b64decode(bundle['artifact_base64'], validate=True)
        if len(artifact) > 16384:
            raise ValueError
        verify_bundle(bundle['manifest'], bytes.fromhex(bundle['manifest_signature']), bundle['provenance'],
                      bytes.fromhex(bundle['provenance_signature']), release_key=release_key,
                      builder_key=builder_key, target_artifact=artifact)
        descriptor = json.loads(artifact, object_pairs_hook=profile._unique)
        if (not isinstance(descriptor, dict) or descriptor != contract(descriptor['base_image'], descriptor['image_id'])
                or canonical(descriptor) != artifact):
            raise ValueError
        return descriptor, bundle['manifest']['target_version']
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ValueError('Signed ingress image evidence unavailable') from None


def register(installation: str, port: int, signed_bundle: Path) -> dict:
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        raise ValueError('Administrator required')
    if not isinstance(installation, str) or not profile._ID.fullmatch(installation) or type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError('Invalid ingress registration')
    profile._root_directory(profile.ROOT)
    _check_sources()
    registration = profile.read_registration(installation)
    activation_key = _activation_key()
    release_key, builder_key = profile._trust_keys()
    raw = profile._root_file(signed_bundle, 2 * 1024 * 1024)
    descriptor, version = _verified_bundle(raw, release_key, builder_key)
    digest = hashlib.sha256(raw).hexdigest()
    record = {'protocol': 'lynewright.closed-ingress-registration.v1', 'installation_id': installation,
              'runtime_uid': registration['runtime_uid'], 'generation_registration_sha256': hashlib.sha256(canonical(registration)).hexdigest(),
              'bundle_sha256': digest, 'image_id': descriptor['image_id'], 'version': version,
              'host': '127.0.0.1', 'port': port, 'activation_key': activation_key, 'cutover_authorized': False}
    bundle_path = profile.ROOT / (digest + '.ingress-bundle.json')
    try:
        _check_sources()
        profile._write_once(bundle_path, raw)
    except FileExistsError:
        if profile._root_file(bundle_path, 2 * 1024 * 1024) != raw:
            raise ValueError('Registered ingress bundle differs') from None
    profile._sync_directory(profile.ROOT)
    profile._write_once(profile.ROOT / (installation + '.ingress-image.json'), canonical(record))
    profile._sync_directory(profile.ROOT)
    return record


def read_registration(installation: str) -> dict:
    if not isinstance(installation, str) or not profile._ID.fullmatch(installation):
        raise ValueError('Invalid ingress registration')
    try:
        _check_sources()
        raw = profile._root_file(profile.ROOT / (installation + '.ingress-image.json'), 4096)
        record = json.loads(raw, object_pairs_hook=profile._unique)
        fields = {'protocol', 'installation_id', 'runtime_uid', 'generation_registration_sha256', 'bundle_sha256',
                  'image_id', 'version', 'host', 'port', 'activation_key', 'cutover_authorized'}
        if (not isinstance(record, dict) or set(record) != fields or canonical(record) != raw
                or record['protocol'] != 'lynewright.closed-ingress-registration.v1' or record['installation_id'] != installation
                or record['host'] != '127.0.0.1' or type(record['port']) is not int or not 1024 <= record['port'] <= 65535
                or record['cutover_authorized'] is not False or not isinstance(record['bundle_sha256'], str)
                or not re.fullmatch(r'[a-f0-9]{64}', record['bundle_sha256']) or record['activation_key'] != _activation_key()):
            raise ValueError
        registration = profile.read_registration(installation)
        if record['runtime_uid'] != registration['runtime_uid'] or record['generation_registration_sha256'] != hashlib.sha256(canonical(registration)).hexdigest():
            raise ValueError
        bundle = profile._root_file(profile.ROOT / (record['bundle_sha256'] + '.ingress-bundle.json'), 2 * 1024 * 1024)
        if hashlib.sha256(bundle).hexdigest() != record['bundle_sha256']:
            raise ValueError
        descriptor, version = _verified_bundle(bundle, *profile._trust_keys())
        if (descriptor['image_id'], version) != (record['image_id'], record['version']):
            raise ValueError
        return record
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ValueError('Ingress image registration unavailable') from None
