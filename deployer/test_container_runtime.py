import hashlib
import json
import os
from pathlib import Path

import pytest

from deployer import container_runtime as runtime


def test_default_without_pin(tmp_path):
    assert runtime.podman_path(tmp_path / "absent.json") == runtime.DEFAULT


@pytest.mark.skipif(os.name != "posix", reason="root ownership is a POSIX contract")
def test_unprivileged_pin_is_refused(tmp_path):
    binary = tmp_path / "podman"
    binary.write_bytes(b"#!/bin/sh\n")
    binary.chmod(0o755)
    pin = tmp_path / "pin.json"
    pin.write_text(json.dumps({"protocol": runtime.PROTOCOL, "podman": str(binary),
                               "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}))
    if os.getuid() != 0:
        with pytest.raises(ValueError, match="ownership"):
            runtime.podman_path(pin)


def test_pin_shape_and_digest_are_strict(tmp_path, monkeypatch):
    binary = tmp_path / "podman"
    binary.write_bytes(b"podman-6")
    posix = os.name == "posix"
    monkeypatch.setattr(runtime.os, "name", "posix")
    monkeypatch.setattr(runtime, "_root_owned", lambda path, executable: None)
    good = {"protocol": runtime.PROTOCOL, "podman": binary.resolve().as_posix() if posix else "/opt/podman",
            "sha256": hashlib.sha256(b"podman-6").hexdigest()}
    pin = tmp_path / "pin.json"
    for bad in ({**good, "extra": 1}, {**good, "protocol": "other"}, {**good, "podman": "relative/podman"},
                {**good, "sha256": "x"}, {**good, "podman": "/opt/pod man"}):
        pin.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            runtime.podman_path(pin)
    if posix:
        pin.write_text(json.dumps(good))
        assert runtime.podman_path(pin) == str(binary.resolve())
        binary.write_bytes(b"changed")
        with pytest.raises(ValueError, match="changed"):
            runtime.podman_path(pin)
