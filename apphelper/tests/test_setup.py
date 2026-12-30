# SPDX-License-Identifier: AGPL-3.0-or-later
"""The installer. The parts that need Linux are skipped elsewhere."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from apphelper import config, setup

LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def places(tmp_path, monkeypatch):
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    return setup.Places("test-helper", tmp_path)


def test_the_program_is_copied_as_a_whole(places):
    setup.copy_program(places)
    assert (places.program / "apphelper" / "app_command_words.py").is_file() and (places.program / "execution_contracts" / "apps.py").is_file()
    assert not (places.program / "apphelper" / "tests").exists()
    (places.program / "apphelper" / "old.py").write_text("")
    setup.copy_program(places)
    assert not (places.program / "apphelper" / "old.py").exists() and not (places.folder / "program.old").exists()
    # The copy works without the rest of Lynewright.
    done = subprocess.run([sys.executable, "-c", "import apphelper.main as m; print(m.config.PREFIX)"], cwd=places.program, capture_output=True, text=True, check=False,
                          env={**os.environ, "PYTHONPATH": str(places.program)})
    assert done.stdout.strip() == config.PREFIX, done.stderr


def test_settings_are_private_and_stay(places):
    setup.write_private(places.settings, "# text\nA=1\nB=x=y\n")
    assert setup.read_settings(places.settings) == {"A": "1", "B": "x=y"} and list(places.settings.parent.iterdir()) == [places.settings]
    if sys.platform != "win32":
        assert places.settings.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("address, good", [("https://lynewright.example.com/", True), ("http://127.0.0.1:8000", True), ("http://lynewright.example.com", False),
                                           ("lynewright.example.com", False), ("https://a:b@example.com", False), ("https://example.com/x", False)])
def test_the_address_of_the_server(address, good):
    if good:
        assert setup.check_server(address) == address.rstrip("/")
    else:
        with pytest.raises(setup.SetupError):
            setup.check_server(address)


def test_the_code_is_exchanged_once():
    codes = {"good"}

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            code = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["code"]
            good = self.path == "/api/app-helper/v1/enrol" and code in codes
            codes.discard(code)
            data = json.dumps({"token": "dwt_x", "helper_id": "dw_y"} if good else {"detail": "This code was used already."}).encode()
            self.send_response(200 if good else 404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_words):
            pass
    server = HTTPServer(("127.0.0.1", 0), Server)
    Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_address[1]}"
    assert setup.enrol(address, "good") == {"TOKEN": "dwt_x", "ID": "dw_y"}
    with pytest.raises(setup.SetupError, match="used already"):
        setup.enrol(address, "good")
    server.shutdown()
    server.server_close()
    with pytest.raises(setup.SetupError, match="could not be reached"):
        setup.enrol(address, "good")


def fake_podman(folder: Path, monkeypatch, *, version: str = "5.4.0", rootless: bool = True, cgroup: str = "v2", controllers=("cpu", "memory", "pids")) -> str:
    info = {"version": {"Version": version}, "host": {"security": {"rootless": rootless}, "cgroupVersion": cgroup, "cgroupControllers": list(controllers)}}
    program = folder / "podman"
    program.write_text(f"#!/bin/sh\ncat <<'END'\n{json.dumps(info)}\nEND\n")
    program.chmod(0o755)
    return str(program)


@LINUX
@pytest.mark.parametrize("facts, words", [
    ({}, ""), ({"version": "4.3.1"}, "4.9 or newer"), ({"rootless": False}, "without sudo"), ({"cgroup": "v1"}, "unified_cgroup_hierarchy"), ({"controllers": ("pids",)}, "Delegate=")])
def test_what_is_missing_comes_with_a_command(tmp_path, monkeypatch, facts, words):
    podman = fake_podman(tmp_path, monkeypatch, **facts)
    monkeypatch.setattr(setup, "limits_missing", lambda host: {"cpu", "memory", "pids"} - set(host["cgroupControllers"]))
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **m: "tester:100000:65536\n" if str(self) in {"/etc/subuid", "/etc/subgid"} else real(self, *a, **m))
    monkeypatch.setattr(setup.shutil, "which", lambda name, **_m: "/usr/bin/x" if name in {podman, "newuidmap", "apt-get"} else None)
    found = setup.missing("tester", podman)
    assert (not found) if not words else any(words in " ".join(item) for item in found)


@LINUX
def test_no_podman_and_no_numbers(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.shutil, "which", lambda name, **_m: "/usr/bin/apt-get" if name == "apt-get" else None)
    assert "sudo apt install podman uidmap" in " ".join(setup.missing("tester")[-1])
    podman = fake_podman(tmp_path, monkeypatch)
    monkeypatch.setattr(setup.shutil, "which", lambda name, **_m: "/usr/bin/x" if name == podman else None)
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **m: "")
    found = " ".join(how for _what, how in setup.missing("tester", podman))
    assert "usermod --add-subuids 100000-165535" in found and "your package manager" in found


@LINUX
@pytest.mark.skipif(not shutil.which("sh"), reason="needs a shell")
def test_the_shell_part_explains_wrong_calls(tmp_path):
    done = subprocess.run(["sh", str(ROOT / "apphelper" / "setup.sh"), "--set", "nonsense", "--name", "UPPER"], capture_output=True, text=True, check=False,
                          env={**os.environ, "HOME": str(tmp_path)})
    assert done.returncode == 2 and "small letters" in done.stderr and "Traceback" not in done.stderr


@pytest.mark.skipif(not shutil.which("sh"), reason="needs a shell")
def test_a_download_that_was_cut_off_runs_nothing(tmp_path):
    """The shell reads the text as it comes. Every tool it could call leaves a file, so the first one is seen."""
    text = (ROOT / "apphelper" / "setup.sh").read_bytes().rstrip(b"\n")
    assert b"\r" not in text
    (tmp_path / "bin").mkdir()
    for name in ("uname", "id", "python3", "curl", "mktemp", "tar"):
        tool = tmp_path / "bin" / name
        tool.write_text("#!/bin/sh\necho x >> called.txt\nexit 1\n", encoding="utf-8", newline="\n")
        tool.chmod(0o755)

    def run(part: bytes) -> bool:
        subprocess.run(["sh", "-c", 'PATH="$PWD/bin:$PATH"; export PATH; exec sh -s'], input=part, cwd=tmp_path, capture_output=True, check=False, timeout=60)
        return (tmp_path / "called.txt").exists()
    ends = {*range(len(text) - 60, len(text)), *range(0, len(text), 97)}
    ends |= {place for place in range(len(text)) if text[place:place + 1] == b"\n" and place % 3 == 0}
    assert not [end for end in sorted(ends) if run(text[:end])]
    assert run(text)


def test_the_example_service_is_the_real_one():
    base = "%h/.local/share/lynewright/lynewright-app-helper"
    text = setup.UNIT.format(name="lynewright-app-helper", program=f"{base}/program", python=f"{base}/venv/bin/python", settings="%h/.config/lynewright/lynewright-app-helper.env",
                             memory=f"{config.Settings().service_memory_mb}M", swap="0")
    assert (ROOT / "apphelper" / "lynewright-app-helper.service.example").read_text(encoding="utf-8").endswith(text)
    assert "KillMode=process" in text and "MemoryMax=2048M" in text


@pytest.mark.parametrize("manager, megabytes, limit", [((0, "systemd"), 2048, "2048M"), ((0, "systemd"), 0, "infinity"), ((0, "cgroupfs"), 2048, "infinity"), ((127, "systemd"), 2048, "infinity")])
def test_the_limit_of_the_service_never_covers_apps(monkeypatch, manager, megabytes, limit):
    monkeypatch.setattr(setup, "ask", lambda *_words, **_more: manager)
    assert setup.service_memory("podman", megabytes) == {"memory": limit, "swap": "infinity" if limit == "infinity" else "0"}


@pytest.mark.parametrize("setting, words", [("DATA_DIR={folder}", "holds other files"), ("DATA_DIR={folder}/photo.png", "cannot be used"), ("SERVICE_MEMORY_MB=100", "at least 512"), ("MAX_APPS=many", "whole number")])
def test_the_code_is_not_used_when_a_setting_is_wrong(tmp_path, monkeypatch, capsys, setting, words):
    folder = tmp_path / "mine"
    folder.mkdir()
    (folder / "photo.png").touch()
    used = []
    monkeypatch.setattr(setup.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(setup.platform, "system", lambda: "Linux")
    monkeypatch.setattr(setup.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(setup, "missing", lambda *_words: [])
    monkeypatch.setattr(setup, "ask", lambda *_words, **_more: (0, "tester"))
    for name in ("copy_program", "packages"):
        monkeypatch.setattr(setup, name, lambda *_words, name=name: used.append(name))
    monkeypatch.setattr(setup, "enrol", lambda *_words: used.append("code"))
    assert setup.main(["setup", "--server", "https://lynewright.example.com", "--code", "good", "--set", setting.format(folder=folder)]) == 2
    assert words in capsys.readouterr().err and not used and [item.name for item in folder.iterdir()] == ["photo.png"]
