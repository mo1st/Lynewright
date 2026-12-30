# SPDX-License-Identifier: AGPL-3.0-or-later
"""The options that every container of the helper gets. One place, so no container can miss a rule."""
from __future__ import annotations

import json

from execution_contracts.apps import AppPlan

USER = "10001:10001"
MEGA = 1_048_576


def hardware_address(address: str) -> str:
    """Always the same for an address. With a new one after each start, the gate would look for the old one for half a minute."""
    return "02:57:" + ":".join(f"{int(part):02x}" for part in address.split("."))


def options(*, memory_mb: int, cpu_millis: int, pids: int, temporary_mb: int, network: str = "none", address: str = "",
            file_mb: int = 0, log_mb: int = 0, init: bool = False, dns: bool = False,
            shared_mb: int = 0) -> list[str]:
    """No administrator, no capabilities, a read-only root, fixed limits and, unless named, no network."""
    values = [
        "--pull=never", f"--network={network}:ip={address},mac={hardware_address(address)}" if address else f"--network={network}",
        "--read-only", "--read-only-tmpfs=false", "--image-volume=ignore", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", f"--user={USER}", "--http-proxy=false", "--systemd=false",
        "--no-healthcheck", "--restart=no", "--sdnotify=ignore",
        f"--memory={memory_mb * MEGA}", f"--memory-swap={memory_mb * MEGA}", f"--cpus={cpu_millis / 1000:g}",
        f"--pids-limit={pids}", "--ulimit=core=0:0",
        f"--tmpfs=/tmp:rw,nosuid,nodev,size={temporary_mb * MEGA},mode=1777",
        *([f"--log-driver=k8s-file", f"--log-opt=max-size={log_mb * MEGA}"] if log_mb else ["--log-driver=none"]),
    ]
    if shared_mb:
        # Locks and queues between processes live here. What is written counts as memory of the container.
        values.append(f"--tmpfs=/dev/shm:rw,nosuid,nodev,noexec,size={min(shared_mb, memory_mb) * MEGA},mode=1777")
    if file_mb:
        values.append(f"--ulimit=fsize={file_mb * MEGA}:{file_mb * MEGA}")
    if network != "none" and not dns:
        # Nobody answers there, so a name lookup ends at once instead of waiting for a server it cannot reach.
        values.append("--dns=127.0.0.1")
    if init:
        values.append("--init")
    return values


def program(argv: list[str], image: str) -> list[str]:
    """The image and the words of the program. An empty list keeps what the image says itself."""
    return [f"--entrypoint={json.dumps(argv[:1])}", image, *argv[1:]] if argv else [image]


def environment(values: dict[str, str]) -> list[str]:
    return [f"--env={name}={value}" for name, value in values.items()]


def proxy_environment(address: str, port: int, before: dict[str, str] | None = None) -> dict[str, str]:
    """How common languages learn about the only way out."""
    url = f"http://{address}:{port}"
    local = "localhost,127.0.0.1,::1"
    values = {name: url for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "YARN_HTTP_PROXY", "YARN_HTTPS_PROXY")}
    java = (f"-Dhttp.proxyHost={address} -Dhttp.proxyPort={port} -Dhttps.proxyHost={address} -Dhttps.proxyPort={port} "
            "-Dhttp.nonProxyHosts=localhost|127.*")
    mine = (before or {}).get("JAVA_TOOL_OPTIONS", "")
    return {**values, "NO_PROXY": local, "no_proxy": local, "NODE_USE_ENV_PROXY": "1",
            "JAVA_TOOL_OPTIONS": f"{java} {mine}".strip()}


def run_environment(plan: AppPlan, gate: tuple[str, int] | None = None) -> dict[str, str]:
    values = {"HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8", **plan.environment}
    if plan.kind == "service":
        values["PORT"] = str(plan.port)
    if gate:
        values.update(proxy_environment(*gate, before=plan.environment))
    return values
