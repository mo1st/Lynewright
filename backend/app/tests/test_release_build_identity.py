"""Release builds must use an actual clean commit as their sole build context."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / 'tools' / 'release' / 'build_image.py'
spec = importlib.util.spec_from_file_location('release_build_image', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()


def test_release_refuses_unrecorded_dirty_and_untracked_trees(tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    git(tmp_path, 'init', '-q')
    with pytest.raises(subprocess.CalledProcessError):
        module.recorded_revision()
    (tmp_path / 'source').write_text('recorded', encoding='utf-8')
    git(tmp_path, 'add', 'source')
    git(tmp_path, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
    assert module.recorded_revision() == git(tmp_path, 'rev-parse', 'HEAD')
    (tmp_path / 'source').write_text('modified', encoding='utf-8')
    with pytest.raises(ValueError, match='clean'):
        module.recorded_revision()
    git(tmp_path, 'restore', 'source')
    (tmp_path / 'extra').write_text('untracked', encoding='utf-8')
    with pytest.raises(ValueError, match='clean'):
        module.recorded_revision()


@pytest.mark.parametrize('path', ['backend/Containerfile', 'frontend/Containerfile.lynewright'])
def test_release_images_record_revision(path):
    content = (SCRIPT.parents[2] / path).read_text(encoding='utf-8')
    assert 'ARG LYNEWRIGHT_REVISION' in content
    assert 'org.opencontainers.image.revision=$LYNEWRIGHT_REVISION' in content
    assert '/lynewright/REVISION' in content


def test_release_build_uses_committed_archive_and_revision(tmp_path, monkeypatch):
    import sys
    import tarfile
    from types import SimpleNamespace
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'core.autocrlf', 'true')
    (tmp_path / 'source').write_bytes(b'recorded\n')
    git(tmp_path, 'add', 'source')
    git(tmp_path, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
    revision = git(tmp_path, 'rev-parse', 'HEAD')
    real_run = module.subprocess.run
    calls = []
    def run(args, **kwargs):
        if args[0] != 'podman':
            return real_run(args, **kwargs)
        calls.append(args)
        with tarfile.open(fileobj=kwargs['stdin'], mode='r:') as archive:
            assert archive.extractfile('source').read() == b'recorded\n'
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(module.subprocess, 'run', run)
    monkeypatch.setattr(sys, 'argv', ['build_image.py', 'backend', '--tag', 'localhost/fixture:test'])
    assert module.main() == 0
    assert f'LYNEWRIGHT_REVISION={revision}' in calls[0]
    assert calls[0][-1] == '-'
