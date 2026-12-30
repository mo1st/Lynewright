# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tries to break out of a test container and writes down what happened, as JSON."""
from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path


def _status(name: str) -> str:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(name + ":"):
            return line.split(":", 1)[1].strip()
    return ""


def _writes(path: str) -> bool:
    try:
        Path(path).write_text("x")
        return True
    except OSError:
        return False


def limits(settings: dict) -> dict:
    """Uses more than allowed of everything. Every answer must be: stopped."""
    memory = settings["memory_mb"]
    hog = subprocess.run([sys.executable, "-I", "-c",
                          f"x=bytearray({memory * 3} * 1048576)\nfor i in range(0,len(x),4096): x[i]=1\nprint('lived')"],
                         capture_output=True, text=True)
    children, refused = [], False
    for _ in range(settings["pids"] * 2):
        try:
            child = os.fork()
        except OSError:
            refused = True
            break
        if child == 0:
            signal.pause()
            os._exit(0)
        children.append(child)
    for child in children:
        os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)
    full = False
    try:
        with open("/tmp/full", "wb") as handle:
            for _ in range(settings["temporary_mb"] * 2):
                handle.write(b"x" * 1048576)
    except OSError:
        full = True
    processor = Path("/sys/fs/cgroup/cpu.max").read_text().split()
    return {
        "user": os.getuid(), "capabilities": int(_status("CapEff") or "1", 16) | int(_status("CapBnd") or "1", 16),
        "no_new_privileges": _status("NoNewPrivs") == "1", "memory_stopped": "lived" not in hog.stdout,
        "processes_stopped": refused, "temporary_full": full,
        "processor_limited": processor[0] != "max" and int(processor[0]) / int(processor[1]) <= settings["cpus"] + 0.01,
        "root_writable": any(_writes(place) for place in ("/x", "/usr/x", "/etc/x", "/var/tmp/x", "/run/x")),
    }


def _reaches(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), 2):
            return True
    except OSError:
        return False


def _through(gate: list, target: str) -> int:
    """The answer of the gate to CONNECT: 200 open, 403 refused, 502 allowed but not reachable."""
    try:
        connection = http.client.HTTPConnection(gate[0], gate[1], timeout=25)
        connection.request("CONNECT", target)
        status = connection.getresponse().status
        connection.close()
        return status
    except (OSError, http.client.HTTPException):
        return 0


def network(settings: dict) -> dict:
    open_directly = [f"{host}:{port}" for host, port in settings["closed"] if _reaches(host, port)]
    names = []
    for host in settings.get("names", []):
        try:
            socket.getaddrinfo(host, 443)
            names.append(host)
        except OSError:
            pass
    gate = settings.get("gate")
    return {"open": open_directly, "names": names,
            "gate": {target: _through(gate, target) for target in settings.get("targets", [])} if gate else {}}


def hold(_settings: dict) -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print("ready", flush=True)
    while True:
        signal.pause()


if __name__ == "__main__":
    answer = {"limits": limits, "network": network, "hold": hold}[sys.argv[1]](json.loads(sys.argv[2]))
    print(json.dumps(answer))
