"""Versioned storage observation is stable across device renumbering, not substitution."""
import copy
from contextlib import closing
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from types import ModuleType
import sqlite3

import pytest

from backend.app import storage_identity as identity


@pytest.fixture
def filesystem(tmp_path, monkeypatch):
    path = tmp_path / 'object'
    path.write_bytes(b'example')
    monkeypatch.setattr(identity.sys, 'platform', 'linux')
    for flag in ('O_NOFOLLOW', 'O_NONBLOCK', 'O_CLOEXEC'):
        if not hasattr(os, flag):
            monkeypatch.setattr(os, flag, 0, raising=False)
    monkeypatch.setattr(os, 'major', lambda _: 8, raising=False)
    monkeypatch.setattr(os, 'minor', lambda _: 16, raising=False)
    monkeypatch.setattr(os, 'fstatvfs', lambda _: SimpleNamespace(f_fsid=0x1020304050607080), raising=False)
    def kernel(path, limit):
        if path.startswith('/proc/self/fdinfo/'):
            return 'pos:\t0\nflags:\t0100000\nmnt_id:\t42\n'
        assert path == '/proc/self/mountinfo'
        return '42 1 8:16 / / rw,relatime - ext4 /dev/example rw\n'
    monkeypatch.setattr(identity, '_kernel_text', kernel)
    return path


def test_device_number_not_in_persistent_identity_but_checked_within_operation(filesystem, monkeypatch):
    first = identity.observe(filesystem)
    actual_fstat, actual_lstat = os.fstat, Path.lstat
    def altered(info):
        names = ('st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_gid', 'st_nlink', 'st_size')
        return SimpleNamespace(**{name: 777 if name == 'st_dev' else getattr(info, name) for name in names})
    monkeypatch.setattr(os, 'fstat', lambda fd: altered(actual_fstat(fd)))
    monkeypatch.setattr(Path, 'lstat', lambda self, *a, **k: altered(actual_lstat(self, *a, **k)))
    assert identity.observe(filesystem) == first
    assert set(first) == {'protocol', 'filesystem', 'filesystem_id', 'inode', 'kind'}
    assert first['protocol'] == identity.PROTOCOL and 'device' not in first
    assert identity.identity_digest(filesystem) == hashlib.sha256(json.dumps(first, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def test_inode_and_filesystem_substitution_change_identity(filesystem, monkeypatch):
    first = identity.identity_digest(filesystem)
    monkeypatch.setattr(os, 'fstatvfs', lambda _: SimpleNamespace(f_fsid=55))
    assert identity.identity_digest(filesystem) != first
    replacement = filesystem.with_name('replacement')
    replacement.write_bytes(b'example')
    assert identity.observe(replacement)['inode'] != identity.observe(filesystem)['inode']


@pytest.mark.parametrize('fsid', [0, -1, 2 ** 64, None, True])
def test_missing_or_invalid_filesystem_id_refuses(filesystem, monkeypatch, fsid):
    monkeypatch.setattr(os, 'fstatvfs', lambda _: SimpleNamespace(f_fsid=fsid))
    with pytest.raises(ValueError):
        identity.observe(filesystem)


@pytest.mark.parametrize('mount', [
    '', '42 1 8:16 / / rw - overlay overlay rw\n',
    '42 1 8:17 / / rw - ext4 /dev/example rw\n',
    '42 1 8:16 / / rw - ext4 /dev/example rw\n' * 2,
])
def test_unverified_or_unsupported_mount_refuses_without_legacy_fallback(filesystem, monkeypatch, mount):
    original = identity._kernel_text
    monkeypatch.setattr(identity, '_kernel_text', lambda p, n: mount if p == '/proc/self/mountinfo' else original(p, n))
    with pytest.raises(ValueError):
        identity.observe(filesystem)


def test_malformed_fdinfo_and_bounded_mount_inventory_refuse(filesystem, monkeypatch):
    monkeypatch.setattr(identity, '_kernel_text', lambda *_: 'mnt_id: 42\nmnt_id: 42\n')
    with pytest.raises(ValueError):
        identity.observe(filesystem)
    monkeypatch.setattr(identity, '_kernel_text', lambda p, _: 'mnt_id: 42\n' if 'fdinfo' in p else 'x\n' * 4097)
    with pytest.raises(ValueError):
        identity.observe(filesystem)


def test_non_linux_has_no_device_identity_fallback(filesystem, monkeypatch):
    monkeypatch.setattr(identity.sys, 'platform', 'win32')
    with pytest.raises(ValueError):
        identity.observe(filesystem)


def test_symlink_and_relative_paths_refuse(filesystem):
    with pytest.raises(ValueError):
        identity.observe(Path('relative'))
    link = filesystem.with_name('link')
    try:
        link.symlink_to(filesystem)
    except OSError:
        pytest.skip('Symlink creation needs host permission')
    with pytest.raises(ValueError):
        identity.observe(link)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX replacement of an open file')
def test_mid_observation_replacement_refuses(filesystem, monkeypatch):
    original = os.fstatvfs
    def replace(fd):
        replacement = filesystem.with_name('replacement')
        replacement.write_bytes(b'other')
        os.replace(replacement, filesystem)
        return original(fd)
    monkeypatch.setattr(os, 'fstatvfs', replace)
    with pytest.raises(ValueError):
        identity.observe(filesystem)


def test_kernel_inventory_read_is_bounded(filesystem, monkeypatch):
    import io
    import builtins
    monkeypatch.setattr(builtins, 'open', lambda *a, **k: io.BytesIO(b'x' * 20))
    # Exercise the retained reader rather than the fixture's synthetic mount table.
    with pytest.raises(ValueError):
        _read_kernel('/unused', 10)


_read_kernel = identity._kernel_text


@pytest.mark.skipif(os.name != 'posix', reason='Native directory descriptor')
def test_legacy_volume_pins_are_not_reinterpreted_as_v2(filesystem, monkeypatch):
    from deployer import managed_generation_supervisor as supervisor
    root = filesystem.parent
    volume = root / 'volumes' / 'example' / '_data'
    volume.mkdir(parents=True)
    labels = {'owner': 'test'}
    info = {'Name': 'example', 'Driver': 'local', 'Options': {}, 'Labels': labels,
            'Mountpoint': str(volume), 'CreatedAt': '2026-11-05T00:00:00Z'}
    monkeypatch.setattr(supervisor, '_json', lambda *_: [copy.deepcopy(info)])
    monkeypatch.setattr(supervisor, '_volume_root', lambda: root / 'volumes')
    monkeypatch.setattr(supervisor, '_private_directory', lambda _: None)
    # The host suite separately covers real ownership checks.
    legacy = supervisor._observe_volume('example', labels)[1]
    observed = supervisor._observe_volume('example', labels, identity_protocol=identity.PROTOCOL)[1]
    assert legacy != observed
    assert supervisor._observe_volume('example', labels, legacy)[1] == legacy
    with pytest.raises(ValueError):
        supervisor._observe_volume('example', labels, legacy, identity_protocol=identity.PROTOCOL)
    with pytest.raises(ValueError):
        supervisor._observe_volume('example', labels, observed)


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux filesystem metadata')
def test_native_ext4_observation_is_read_only(tmp_path):
    path = tmp_path / 'native'
    path.write_bytes(b'unchanged')
    before = path.read_bytes(), path.stat()
    try:
        value = identity.observe(path)
    except ValueError as error:
        if 'ext4' in str(error):
            pytest.skip('Native fixture is not on ext4')
        raise
    assert identity.observe(path) == value
    after = path.stat()
    assert (path.read_bytes(), after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (before[0], before[1].st_ino, before[1].st_mtime_ns, before[1].st_ctime_ns)


@pytest.mark.parametrize('protocol', ['device-inode.v1', identity.PROTOCOL, 'unknown'])
def test_readiness_endpoint_requires_explicit_v2_and_authenticates_version(tmp_path, monkeypatch, protocol):
    from backend.app.managed_readiness import challenge
    database = tmp_path / 'state.sqlite3'
    with closing(sqlite3.connect(database)) as db:
        db.execute('CREATE TABLE t (n INTEGER)')
    media, packages = tmp_path / 'media', tmp_path / 'packages'
    media.mkdir()
    packages.mkdir()
    key, nonce = 'r' * 40, 'a' * 64
    monkeypatch.setenv('LYNEWRIGHT_ENV', 'production')
    monkeypatch.setenv('LYNEWRIGHT_MANAGED_READINESS_KEY', key)
    monkeypatch.setenv('LYNEWRIGHT_STORAGE_IDENTITY_PROTOCOL', protocol)
    app = ModuleType('app')
    app.__path__ = []
    config = ModuleType('app.config')
    config.get_settings = lambda: SimpleNamespace(packages_dir=packages)
    artifacts = ModuleType('app.services.integration_artifacts')
    artifacts._managed_media_root = lambda: media
    storage = ModuleType('app.storage_identity')
    storage.identity_digest = lambda path: {'state.sqlite3': '1', 'media': '2', 'packages': '3'}[path.name] * 64
    for name, module in [('app', app), ('app.config', config), ('app.services.integration_artifacts', artifacts), ('app.storage_identity', storage)]:
        monkeypatch.setitem(sys.modules, name, module)
    request = SimpleNamespace(headers={'x-lynewright-readiness-nonce': nonce,
        'x-lynewright-readiness-mac': hmac.new(key.encode(), ('api:' + nonce).encode(), hashlib.sha256).hexdigest()})
    result = challenge(request, 'api', lambda: closing(sqlite3.connect(database)))
    if protocol == 'unknown':
        assert result.status_code == 503
    else:
        assert result.status_code == 200
        body = json.loads(result.body)
        assert body['protocol'] == ('lynewright.managed-readiness.v2' if protocol == identity.PROTOCOL else 'lynewright.managed-readiness.v1')
        mac = body.pop('response_mac')
        assert hmac.compare_digest(mac, hmac.new(key.encode(), json.dumps(body, sort_keys=True, separators=(',', ':')).encode(), hashlib.sha256).hexdigest())
        if protocol == identity.PROTOCOL:
            assert body['database_identity_sha256'] == '1' * 64
            assert body['media_identity_sha256'] == '2' * 64
            assert body['packages_identity_sha256'] == '3' * 64
