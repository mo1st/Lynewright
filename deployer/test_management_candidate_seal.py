import os
import sys

import pytest

from deployer.management_candidate_seal import sealed_candidate_snapshot


def test_unsupported_platform_refuses_before_opening_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(ValueError, match="require Linux"):
        with sealed_candidate_snapshot(tmp_path / "missing", "0" * 32):
            pytest.fail("must not expose an unsealed snapshot")


@pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "memfd_create"), reason="Linux memory-file sealing")
def test_sealed_snapshot_rejects_mutation(monkeypatch, tmp_path):
    from deployer import management_candidate_seal
    import hashlib

    body = b"disposable snapshot"
    monkeypatch.setattr(management_candidate_seal, "verify_candidate", lambda *_: {"snapshot_sha256": hashlib.sha256(body).hexdigest()})
    monkeypatch.setattr(management_candidate_seal, "_snapshot_bytes", lambda *_: body)
    with sealed_candidate_snapshot(tmp_path / "config", "0" * 32) as (fd, _):
        assert os.read(fd, len(body)) == body
        with pytest.raises(OSError):
            os.write(fd, b"x")
        with pytest.raises(OSError):
            os.ftruncate(fd, 0)
    with pytest.raises(OSError):
        os.fstat(fd)
