# SPDX-License-Identifier: AGPL-3.0-or-later
"""Proves the rules with real containers before any work is taken. Nothing is assumed from a version number."""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field

from . import sandbox
from .capacity import Tail
from .config import Settings
from .network import GATE_PORT, Networks
from .podman import Podman, PodmanFailed, PodmanUnknown, Stopped, limits_missing

MEMORY_MB, PIDS, TEMPORARY_MB, CPUS = 64, 24, 8, 0.5


@dataclass
class Proof:
    rootless: bool = False
    limits_enforced: bool = False
    network_closed: bool = False
    allow_list_works: bool = False
    init: bool = False
    problems: list[str] = field(default_factory=list)

    @property
    def good(self) -> bool:
        return self.rootless and self.limits_enforced and self.network_closed and self.allow_list_works


def _answer(podman: Podman, words: list[str], timeout: float = 120) -> dict:
    return json.loads(podman.text(*words, timeout=timeout).splitlines()[-1])


def rootless(podman: Podman, proof: Proof) -> None:
    host = podman.info().get("host", {})
    if not host.get("security", {}).get("rootless"):
        proof.problems.append("Podman runs with administrator rights here. Start the helper as an ordinary user.")
    elif host.get("cgroupVersion") != "v2":
        proof.problems.append("This system uses the old cgroup v1, so limits cannot be enforced. Switch to cgroup v2 (systemd.unified_cgroup_hierarchy=1).")
    elif missing := limits_missing(host):
        proof.problems.append(f"Your user may not limit {', '.join(sorted(missing))}. An administrator can allow it with "
                              "Delegate=cpu cpuset io memory pids in /etc/systemd/system/user@.service.d/delegate.conf.")
    else:
        version = tuple(int(part) for part in re.findall(r"\d+", podman.text("version", "--format={{.Client.Version}}"))[:2])
        if version < (4, 9):
            proof.problems.append("Podman 4.9 or newer is needed.")
        else:
            proof.rootless = True


def limits(podman: Podman, networks: Networks, proof: Proof) -> None:
    settings = {"memory_mb": MEMORY_MB, "pids": PIDS, "temporary_mb": TEMPORARY_MB, "cpus": CPUS}
    found = _answer(podman, networks.tool("probe.py", "limits", json.dumps(settings), role="test", memory_mb=MEMORY_MB, pids=PIDS,
                                          temporary_mb=TEMPORARY_MB, cpu_millis=int(CPUS * 1000)))
    checks = {
        "The memory limit does not stop a program.": found["memory_stopped"],
        "The limit for the number of processes does not work.": found["processes_stopped"],
        "The processor limit does not work.": found["processor_limited"],
        "The temporary folder has no size limit.": found["temporary_full"],
        "A program can write outside of its folders.": not found["root_writable"],
        "A program would run as administrator.": found["user"] == 10001 and not found["capabilities"],
        "A program could get new rights.": found["no_new_privileges"],
    }
    wrong = [text for text, good in checks.items() if not good]
    proof.problems.extend(wrong)
    proof.limits_enforced = not wrong


def network(podman: Podman, networks: Networks, settings: Settings, proof: Proof) -> None:
    """Two closed networks, each with a gate: one with a listed host and one without any way out."""
    names = [f"{settings.name_prefix}-t-{secrets.token_hex(3)}" for _ in range(2)]
    try:
        first = networks.create(f"{names[0]}-net", "test")
        second = networks.create(f"{names[1]}-net", "test")
        networks.start_gate(f"{names[0]}-gate", first, hosts=[settings.test_host, "host.containers.internal", "127.0.0.1", "169.254.169.254"])
        # The second gate listens too, so reaching it would show that networks see each other.
        networks.start_gate(f"{names[1]}-gate", second, hosts=[settings.test_host])
        gateway = first.gate.rsplit(".", 1)[0] + ".1"
        test = settings.test_host
        asked = {
            "closed": [["1.1.1.1", 443], ["9.9.9.9", 53], ["169.254.169.254", 80], ["10.0.2.2", 22], ["10.0.2.3", 53], [gateway, 53], [gateway, 22],
                       [second.gate, GATE_PORT]] + [[address, 22] for address in own_addresses()],
            "names": [test], "gate": [first.gate, GATE_PORT],
            "targets": [f"{test}:443", "example.org:443", f"{test}:22", "host.containers.internal:443", "127.0.0.1:443", "169.254.169.254:80", f"{second.gate}:443"],
        }
        found = _answer(podman, networks.tool("probe.py", "network", json.dumps(asked), role="test", network=first.name, address=first.app))
        if found["open"]:
            proof.problems.append(f"A program could reach the network directly ({', '.join(found['open'][:3])}).")
        if found["names"]:
            proof.problems.append("A program could look up names outside of its list.")
        proof.network_closed = not found["open"] and not found["names"]
        gate = found["gate"]
        leaks = [target for target, status in gate.items() if target != f"{test}:443" and status != 403]
        if leaks:
            proof.problems.append(f"The list of allowed hosts did not stop {leaks[0]}.")
        listed = gate.get(f"{test}:443")
        if listed != 200:
            proof.problems.append(f"The listed host {test} could not be reached through the gate. Check the internet connection of this computer, "
                                  "or name another host in LYNEWRIGHT_APP_HELPER_TEST_HOST.")
        proof.allow_list_works = not leaks and listed == 200
    finally:
        for name in names:
            try:
                networks.remove(f"{name}-net", f"{name}-gate")
            except RuntimeError:
                pass


def own_addresses() -> list[str]:
    """Addresses of this computer, without sending anything."""
    import socket
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            found.append(probe.getsockname()[0])
        except OSError:
            pass
    return found


def init(podman: Podman, settings: Settings) -> bool:
    """A small first process that ends children properly; not every system has it."""
    try:
        podman.run("run", "--rm", *podman.labels("test"), *sandbox.options(memory_mb=64, cpu_millis=500, pids=16, temporary_mb=1, init=True),
                   *sandbox.program(["python", "-c", "pass"], settings.gate_image))
        return True
    except RuntimeError:
        return False


def run(podman: Podman, networks: Networks, settings: Settings) -> Proof:
    proof = Proof()
    try:
        rootless(podman, proof)
        if not proof.rootless:
            return proof
        if podman.image(settings.gate_image) is None:
            said = Tail()
            if podman.stream(["pull", "--quiet", settings.gate_image], sink=said.add, timeout=settings.pull_seconds):
                proof.problems.append(f"The image {settings.gate_image} could not be downloaded. {said.text(300).strip()}")
                return proof
        limits(podman, networks, proof)
        network(podman, networks, settings, proof)
        proof.init = init(podman, settings)
    except PodmanUnknown:
        proof.problems.append("Podman does not answer. The computer may be very busy.")
    except (PodmanFailed, Stopped, ValueError, KeyError, OSError) as exc:
        proof.problems.append(f"A test container did not work: {str(exc)[:300]}")
    proof.problems = proof.problems[:16]
    return proof
