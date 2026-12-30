# SPDX-License-Identifier: AGPL-3.0-or-later
"""Closed networks and their gates. Every app and every build has its own.

A closed network has no way out and no name service. The gate is the only other member. It is also in the
outside network, but only when the plan lists hosts.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from . import sandbox
from .config import Settings
from .podman import LABEL, Podman, PodmanFailed

GATE_PORT = 3128
INSIDE = Path(__file__).with_name("inside")


@dataclass(frozen=True)
class Closed:
    name: str
    gate: str
    app: str

    @property
    def way_out(self) -> tuple[str, int]:
        return self.gate, GATE_PORT


class Networks:
    def __init__(self, podman: Podman, settings: Settings, folder: Path):
        self.podman, self.settings, self.folder = podman, settings, folder

    def program_file(self, name: str) -> Path:
        """A readable copy of an inside program. Old copies stay for gates that still run with them."""
        text = (INSIDE / name).read_bytes()
        target = self.folder / f"{Path(name).stem}-{hashlib.sha256(text).hexdigest()[:12]}.py"
        if not target.is_file():
            self.folder.mkdir(mode=0o755, parents=True, exist_ok=True)
            fresh = target.with_suffix(".new")
            fresh.write_bytes(text)
            fresh.chmod(0o444)
            fresh.replace(target)
        return target

    def tool(self, name: str, *words: str, memory_mb: int = 128, volumes: list[str] | None = None, network: str = "none",
             address: str = "", role: str = "work", container: str = "", keep_input: bool = False, pids: int = 32,
             temporary_mb: int = 16, cpu_millis: int = 2000, app: str = "") -> list[str]:
        """The words after ``podman`` that run one of our own small programs in a closed container."""
        file = self.program_file(name)
        return ["run", "--rm", *([f"--name={container}"] if container else []), *(["--interactive"] if keep_input else []),
                *self.podman.labels(role, app=app),
                *sandbox.options(memory_mb=memory_mb, cpu_millis=cpu_millis, pids=pids, temporary_mb=temporary_mb, network=network, address=address),
                f"--volume={file}:/lynewright.py:ro,z", *[f"--volume={value}" for value in volumes or []],
                *sandbox.program(["python", "-I", "/lynewright.py", *words], self.settings.gate_image)]

    def outside(self) -> str:
        name = f"{self.settings.name_prefix}-{self.podman.helper[:8]}-out"
        try:
            self.podman.run("network", "exists", name)
        except PodmanFailed as exc:
            if exc.code != 1:
                raise
            try:
                self.podman.run("network", "create", "--opt=isolate=true", *self.podman.labels("outside"), name)
            except PodmanFailed:
                self.podman.run("network", "exists", name)  # Made at the same moment by another thread.
        return name

    def create(self, name: str, role: str, *, app: str = "") -> Closed:
        self.podman.run("network", "create", "--internal", "--disable-dns", *self.podman.labels(role, app=app), name)
        return self.find(name)

    def find(self, name: str) -> Closed:
        facts = json.loads(self.podman.run("network", "inspect", name))[0]
        if (facts.get("labels") or {}).get(LABEL) != self.podman.helper or not facts.get("internal"):
            raise PodmanFailed(f"The network {name} is not a closed network of this helper.", 125)
        network = ipaddress.ip_network(facts["subnets"][0]["subnet"])
        return Closed(name, str(network.network_address + 2), str(network.network_address + 3))

    def start_gate(self, name: str, closed: Closed, *, hosts: list[str], app: str = "", target_port: int = 0,
                   door: Path | None = None) -> None:
        """Starts the gate and waits until it is ready."""
        settings: dict = {"hosts": hosts, "ports": list(self.settings.proxy_ports), "blocked": list(self.settings.blocked_networks)}
        networks = []
        if hosts:
            settings.update(listen=closed.gate, port=GATE_PORT)
            networks.append(f"--network={self.outside()}")
        volumes = [f"--volume={self.program_file('proxy.py')}:/lynewright.py:ro,z"]
        if door is not None:
            shutil.rmtree(door, ignore_errors=True)
            door.mkdir(mode=0o777, parents=True)
            door.chmod(0o777)  # The folder above is only for the owner of the helper.
            settings.update(target=[closed.app, target_port], socket="/door/in")
            volumes.append(f"--volume={door}:/door:rw,z")
        limits = sandbox.options(memory_mb=self.settings.gate_memory_mb, cpu_millis=2000, pids=64, temporary_mb=16,
                                 network=closed.name, address=closed.gate, log_mb=1, dns=True)
        self.podman.run("run", "--detach", f"--name={name}", *self.podman.labels("gate", app=app), *networks, *limits, *volumes,
                        *sandbox.environment({"LYNEWRIGHT_GATE": json.dumps(settings)}),
                        *sandbox.program(["python", "-I", "/lynewright.py"], self.settings.gate_image))
        self.wait_gate(name)

    def wait_gate(self, name: str, seconds: float = 20) -> None:
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if b'"ready"' in self.podman.run("logs", "--tail=50", name):
                return
            facts = self.podman.container(name)
            if facts is None or facts["State"]["Status"] in {"exited", "stopped"}:
                break
            time.sleep(0.2)
        raise PodmanFailed("The gate of the app did not start.", 125)

    def refused(self, name: str) -> list[str]:
        """Hosts that were asked for but are not on the list."""
        found = []
        try:
            for line in self.podman.text("logs", "--tail=500", name).splitlines():
                record = json.loads(line) if line.startswith("{") else {}
                if record.get("refused") and record["refused"] not in found:
                    found.append(record["refused"])
        except (RuntimeError, ValueError):
            pass
        return found

    def remove(self, closed_name: str, *containers: str) -> None:
        for name in containers:
            if name:
                self.podman.remove_container(name)
        if closed_name:
            self.podman.remove_network(closed_name)


__all__ = ["Closed", "Networks", "GATE_PORT"]
