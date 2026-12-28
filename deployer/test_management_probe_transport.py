import os
import subprocess
import sys
import threading

import pytest

from deployer import management_candidate_launcher as launcher


@pytest.fixture
def local_python(monkeypatch):
    monkeypatch.setattr(launcher, "PODMAN", sys.executable)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)


def test_probe_handles_partial_writes(local_python, monkeypatch):
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, data[:37]))
    payload = b"x" * 100000
    result = launcher._bounded_probe(["-c", "import sys; print(len(sys.stdin.buffer.read()))"], payload, timeout=10)
    assert result.returncode == 0 and result.stdout.strip() == b"100000"


def test_probe_timeout_is_bounded(local_python):
    with pytest.raises(subprocess.TimeoutExpired):
        launcher._bounded_probe(["-c", "import time; time.sleep(10)"], b"x" * 1000000, timeout=0.2)


def test_probe_rejects_excess_output(local_python):
    with pytest.raises(ValueError, match="transport"):
        launcher._bounded_probe(["-c", "import sys; sys.stdout.write('x'*10000)"], b"", timeout=10)


def test_probe_rejects_reader_error(local_python, monkeypatch):
    read = os.read
    def broken(fd, size):
        if threading.current_thread() is not threading.main_thread():
            raise OSError("read failed")
        return read(fd, size)
    monkeypatch.setattr(os, "read", broken)
    with pytest.raises(ValueError, match="transport"):
        launcher._bounded_probe(["-c", "print('ok')"], b"", timeout=10)
