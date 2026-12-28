import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from deployer import management_full_payload as full
from deployer import management_candidate_launcher as launcher
from deployer.management_service import FullStateCandidateManager


@pytest.fixture
def accounting(tmp_path, monkeypatch):
    root = tmp_path / 'cgroup'
    leaf = root / 'group' / 'service'
    leaf.mkdir(parents=True)
    for path in (leaf, leaf.parent):
        (path / 'memory.max').write_text(str(1024 * 1024 * 1024))
        (path / 'memory.current').write_text(str(128 * 1024 * 1024))
    files = {
        '/proc/self/cgroup': '0::/group/service\n',
        '/proc/self/mountinfo': f'1 2 0:1 / {root} rw - cgroup2 cgroup rw\n',
        '/proc/meminfo': 'MemAvailable: 1048576 kB\n',
        '/proc/1/comm': 'systemd\n',
    }
    for name, contents in files.items():
        dest = tmp_path / name.removeprefix('/')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(contents)
    original = Path
    monkeypatch.setattr(full, 'Path', lambda path: root if str(path) == '/sys/fs/cgroup' else
                        tmp_path / str(path).removeprefix('/') if str(path).startswith('/proc/') else original(path))
    monkeypatch.setattr(original, 'samefile', lambda self, other: True)
    return root, leaf, tmp_path


def test_real_accounting_accepts_missing_hierarchy_root_file(accounting):
    assert full.require_host_memory_capacity() == 896 * 1024 * 1024


@pytest.mark.parametrize('case', ['ancestor_limit', 'low_host', 'malformed', 'missing', 'namespace_mount', 'other_init'])
def test_real_accounting_rejects_unsafe_conditions(accounting, case):
    root, leaf, tmp = accounting
    if case == 'ancestor_limit':
        (leaf.parent / 'memory.max').write_text(str(200 * 1024 * 1024))
    elif case == 'low_host':
        (tmp / 'proc/meminfo').write_text('MemAvailable: 1000 kB\n')
    elif case == 'malformed':
        (leaf / 'memory.current').write_text('-1')
    elif case == 'missing':
        (leaf / 'memory.max').unlink()
    elif case == 'namespace_mount':
        (tmp / 'proc/self/mountinfo').write_text(f'1 2 0:1 /subtree {root} rw - cgroup2 cgroup rw\n')
    else:
        (tmp / 'proc/1/comm').write_text('other')
    with pytest.raises(ValueError, match='capacity unsupported'):
        full.require_host_memory_capacity()


def test_root_accounting_if_present_is_enforced(accounting):
    root, _, _ = accounting
    (root / 'memory.max').write_text(str(200 * 1024 * 1024))
    (root / 'memory.current').write_text(str(128 * 1024 * 1024))
    with pytest.raises(ValueError, match='capacity unsupported'):
        full.require_host_memory_capacity()


def test_namespace_root_uses_its_limit_when_present(accounting):
    root, _, tmp = accounting
    (tmp / 'proc/self/cgroup').write_text('0::/\n')
    (root / 'memory.max').write_text(str(1024 * 1024 * 1024))
    (root / 'memory.current').write_text(str(128 * 1024 * 1024))
    assert full.require_host_memory_capacity() == 896 * 1024 * 1024


def test_different_cgroup_namespace_is_refused(accounting, monkeypatch):
    monkeypatch.setattr(Path, 'samefile', lambda self, other: False)
    with pytest.raises(ValueError, match='capacity unsupported'):
        full.require_host_memory_capacity()


def test_lock_primitive_excludes_another_process(tmp_path):
    lock = tmp_path / 'lock'
    lock.write_bytes(b'0')
    fd = os.open(lock, os.O_RDWR)
    try:
        full._lock_admission(fd)
        script = ("import os,sys; from deployer.management_full_payload import _lock_admission; "
                  "fd=os.open(sys.argv[1],os.O_RDWR); _lock_admission(fd)")
        child = subprocess.run([sys.executable, '-c', script, str(lock)], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        assert child.returncode != 0
    finally:
        os.close(fd)
    child = subprocess.run([sys.executable, '-c', script, str(lock)], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert child.returncode == 0


def test_admission_excludes_prepare_and_launcher_before_allocation(tmp_path, monkeypatch):
    lock = tmp_path / 'lock'
    lock.write_bytes(b'0')
    monkeypatch.setattr(full, '_open_admission', lambda: os.open(lock, os.O_RDWR))
    monkeypatch.setattr(full, 'require_host_memory_capacity', lambda: 1024**3)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def build(*args):
        calls.append(args)
        entered.set()
        assert release.wait(10)
        raise RuntimeError('simulated failure')
    monkeypatch.setattr(full, 'build_full_payload', build)
    manager = FullStateCandidateManager.__new__(FullStateCandidateManager)
    manager.identity = SimpleNamespace(path=tmp_path)
    monkeypatch.setattr(manager, '_services', lambda *args: [])
    monkeypatch.setattr(manager, '_release', lambda *args: ({}, 'image', 'version'))
    errors = []
    def first():
        try:
            manager.prepare(None, SimpleNamespace(id='client'), 'snapshot', 'bundle')
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert entered.wait(10)
        with pytest.raises(ValueError, match='admission'):
            manager.prepare(None, SimpleNamespace(id='client'), 'snapshot', 'bundle')
        with pytest.raises(ValueError, match='admission'):
            manager.apply('token', 'operation')
        with pytest.raises(ValueError, match='admission'):
            launcher.run_full_candidate(tmp_path, 'snapshot', 'bundle', 'client')
        assert len(calls) == 1
    finally:
        release.set()
        thread.join(10)
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    with full.payload_admission():
        pass


def test_payload_refuses_without_admission():
    with pytest.raises(ValueError, match='admission required'):
        full.build_full_payload(Path('.'), '0' * 32, 'actor')


def test_capacity_failure_precedes_payload_allocation(tmp_path, monkeypatch):
    lock = tmp_path / 'lock'
    lock.write_bytes(b'0')
    monkeypatch.setattr(full, '_open_admission', lambda: os.open(lock, os.O_RDWR))
    monkeypatch.setattr(full, 'require_host_memory_capacity', lambda: (_ for _ in ()).throw(ValueError('capacity')))
    monkeypatch.setattr(full, 'build_full_payload', lambda *args: pytest.fail('payload allocated'))
    manager = FullStateCandidateManager.__new__(FullStateCandidateManager)
    with pytest.raises(ValueError, match='capacity'):
        manager.prepare(None, None, 'snapshot', 'bundle')
