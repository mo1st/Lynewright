import base64
import hashlib
import json
import os
import stat
import sys
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer import managed_profile_bootstrap as profile
from deployer.management_journal import canonical
from deployer.test_management_release_verification import release


@pytest.fixture
def registered_fixture(tmp_path, monkeypatch, release):
    return make_registered_fixture(tmp_path, monkeypatch, release)


def make_registered_fixture(tmp_path, monkeypatch, release, *, image_id='sha256:' + 'a' * 64):
    root = tmp_path / 'registry'
    root.mkdir()
    signer, builder, manifest, provenance, _ = release
    artifact = canonical({'protocol': 'lynewright.candidate-oci.v1', 'image_id': image_id})
    digest = 'sha256:' + hashlib.sha256(artifact).hexdigest()
    manifest['artifact_digest'] = provenance['artifact_digest'] = digest
    manifest['provenance_digest'] = 'sha256:' + hashlib.sha256(canonical(provenance)).hexdigest()
    body = json.dumps({'manifest': manifest, 'provenance': provenance,
                       'manifest_signature': signer.sign(canonical(manifest)).hex(),
                       'provenance_signature': builder.sign(canonical(provenance)).hex(),
                       'artifact_base64': base64.b64encode(artifact).decode()}).encode()
    for name, key in (('release.pub', signer), ('builder.pub', builder)):
        path = root / name
        path.write_text(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())
        path.chmod(0o644)
    bundle = root / 'input.json'
    bundle.write_bytes(body)
    bundle.chmod(0o644)
    monkeypatch.setattr(profile, 'ROOT', root)
    monkeypatch.setattr(profile, '_root_directory', lambda _: None)
    monkeypatch.setattr(profile, '_root_file', lambda path, limit: path.read_bytes() if path.stat().st_size <= limit else (_ for _ in ()).throw(ValueError('limit')))
    monkeypatch.setattr(profile, '_sync_directory', lambda _: None)
    monkeypatch.setattr(os, 'geteuid', lambda: 0, raising=False)
    account = SimpleNamespace(pw_uid=1234, pw_shell='/usr/sbin/nologin')
    monkeypatch.setitem(sys.modules, 'pwd', SimpleNamespace(getpwnam=lambda _: account, getpwall=lambda: [account]))
    return root, bundle, account


def test_registers_and_rechecks_signed_image_without_overwrite(registered_fixture):
    root, bundle, _ = registered_fixture
    record = profile.register('test', 'lynewright', bundle)
    assert record['image_id'] == 'sha256:' + 'a' * 64 and record['cutover_authorized'] is False
    assert profile.read_registration('test') == record
    with pytest.raises(FileExistsError):
        profile.register('test', 'lynewright', bundle)
    assert profile.read_registration('test') == record


def test_baseline_release_identity_keeps_root_registration_immutable(registered_fixture):
    root, bundle, _ = registered_fixture
    registration = profile.register('test', 'lynewright', bundle)
    before = (root / 'test.json').read_bytes()
    identity = profile.baseline_release_identity('test')
    assert identity.kind == 'baseline'
    assert identity.bundle_id == registration['bundle_sha256']
    assert identity.image_id == registration['image_id']
    assert identity.target_version == registration['target_version']
    assert identity.base_registration_sha256 == hashlib.sha256(canonical(registration)).hexdigest()
    assert (root / 'test.json').read_bytes() == before


@pytest.mark.parametrize('change', ['bundle', 'registry', 'trust', 'uid', 'shell'])
def test_changed_registration_inputs_refuse(registered_fixture, change):
    root, bundle, account = registered_fixture
    record = profile.register('test', 'lynewright', bundle)
    if change == 'bundle':
        (root / (record['bundle_sha256'] + '.bundle.json')).write_bytes(b'changed')
    elif change == 'registry':
        path = root / 'test.json'
        body = json.loads(path.read_bytes())
        body['image_id'] = 'sha256:' + 'b' * 64
        path.write_bytes(canonical(body))
    elif change == 'trust':
        (root / 'release.pub').write_text('0' * 64)
    elif change == 'uid':
        account.pw_uid += 1
    else:
        account.pw_shell = '/bin/bash'
    with pytest.raises(ValueError):
        profile.read_registration('test')


def test_forged_signature_and_non_admin_are_refused(registered_fixture, monkeypatch):
    _, bundle, _ = registered_fixture
    raw = json.loads(bundle.read_bytes())
    raw['manifest_signature'] = '00' * 64
    bundle.write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        profile.register('test', 'lynewright', bundle)
    monkeypatch.setattr(os, 'geteuid', lambda: 1000)
    with pytest.raises(ValueError, match='Administrator'):
        profile.register('test', 'lynewright', bundle)


def test_runtime_uid_must_be_unique_and_non_login(registered_fixture, monkeypatch):
    _, bundle, account = registered_fixture
    alias = SimpleNamespace(pw_uid=account.pw_uid, pw_shell='/usr/sbin/nologin')
    monkeypatch.setitem(sys.modules, 'pwd', SimpleNamespace(getpwnam=lambda _: account, getpwall=lambda: [account, alias]))
    with pytest.raises(ValueError, match='account'):
        profile.register('test', 'lynewright', bundle)


@pytest.mark.parametrize('uid,mode', [(1, 0o755), (0, 0o777), (0, 0o775)])
def test_root_owned_directory_check_rejects_writable_or_foreign(uid, mode):
    class FakePath:
        parents = ()
        def is_absolute(self): return True
        def resolve(self): return self
        def lstat(self): return SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=uid)
    with pytest.raises(ValueError, match='directory'):
        profile._root_directory(FakePath())


def test_absent_registration_is_refused(registered_fixture):
    with pytest.raises(OSError):
        profile.read_registration('missing')


@pytest.mark.parametrize('uid,mode,links', [(1, 0o644, 1), (0, 0o666, 1), (0, 0o644, 2)])
def test_root_file_rejects_foreign_writable_or_linked(tmp_path, monkeypatch, uid, mode, links):
    path = tmp_path / 'key'
    path.write_bytes(b'key')
    monkeypatch.setattr(profile, '_root_directory', lambda _: None)
    monkeypatch.setattr(os, 'fstat', lambda _: SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=uid, st_nlink=links, st_size=3))
    with pytest.raises(ValueError, match='file'):
        profile._root_file(path, 10)


@pytest.mark.skipif(sys.platform != 'linux' or os.environ.get('LYNEWRIGHT_MANAGED_BOOTSTRAP_TEST') != '1',
                    reason='opt-in Linux root-owned filesystem check')
def test_linux_root_owned_registry_file(monkeypatch):
    if os.geteuid() != 0:
        pytest.skip('requires disposable root-owned installation')
    path = profile.ROOT / 'release.pub'
    value = profile._root_file(path, 65)
    assert len(value.strip()) == 64
