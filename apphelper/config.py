# SPDX-License-Identifier: AGPL-3.0-or-later
"""All settings of the helper. Every limit can be changed; the safety rules cannot."""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

PREFIX = "LYNEWRIGHT_APP_HELPER_"
REGISTRIES = ("docker.io", "ghcr.io", "quay.io", "mcr.microsoft.com", "public.ecr.aws")

# Package mirrors by the ID in /etc/os-release: the tool, then the only hosts it may reach.
PACKAGE_SOURCES = {
    "debian": ("apt", ("deb.debian.org", "security.debian.org")),
    "ubuntu": ("apt", ("archive.ubuntu.com", "security.ubuntu.com", "ports.ubuntu.com")),
    "alpine": ("apk", ("dl-cdn.alpinelinux.org",)),
    "wolfi": ("apk", ("packages.wolfi.dev",)),
    "rhel": ("dnf", ("cdn-ubi.redhat.com",)),
}


MARK = "helper.sqlite3"  # A folder with this file belongs to a helper.


class SettingError(ValueError):
    """A setting is wrong. The text says which one and what is expected."""


@dataclass(frozen=True)
class Settings:
    """Names in the environment: LYNEWRIGHT_APP_HELPER_ and the name in capitals."""

    api_url: str = ""
    token: str = field(default="", repr=False)
    id: str = ""
    data_dir: str = "~/.local/share/lynewright/apps"
    name_prefix: str = "lwapp"
    podman: str = "podman"
    gate_image: str = "docker.io/library/python:3.12-slim"

    # How much of this computer apps may use. 0 means: worked out from the computer.
    max_apps: int = 20
    max_builds: int = 2
    max_calls: int = 32
    max_jobs: int = 4
    max_starts: int = 4
    memory_mb: int = 0
    cpu_millis: int = 0
    disk_reserve_mb: int = 2048
    build_cpu_millis: int = 0
    build_pids: int = 1024
    build_files: int = 500_000
    gate_memory_mb: int = 128
    log_mb: int = 10
    shared_memory_mb: int = 64
    keep_versions: int = 3
    system_layer_days: int = 7

    # Time, in seconds.
    wait_seconds: int = 25
    report_seconds: int = 60
    progress_seconds: int = 10
    wanted_seconds: int = 120
    check_seconds: int = 10
    disk_check_seconds: int = 3
    data_check_seconds: int = 60
    clean_seconds: int = 900
    stable_seconds: int = 600
    settle_seconds: int = 3
    stop_seconds: int = 10
    podman_seconds: int = 60
    pull_seconds: int = 1800
    job_keep_seconds: int = 900
    self_test_retry_seconds: int = 300

    # Memory of the helper itself, for the service that the setup writes. Apps and builds are not in it. 0 means no limit.
    service_memory_mb: int = 2048

    # Opening apps in the browser. Port 0 turns it off.
    open_base: str = "localhost"
    open_bind: str = "127.0.0.1"
    open_port: int = 8090
    open_scheme: str = "http"
    open_public_port: int = 0
    open_per_address: int = 128

    # What the gate lets through besides the names in the plan.
    proxy_ports: tuple[int, ...] = (80, 443)
    blocked_networks: tuple[str, ...] = ()
    test_host: str = "registry-1.docker.io"
    registries: tuple[str, ...] = REGISTRIES
    package_hosts: tuple[str, ...] = ()

    @property
    def root(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def open_address(self) -> str:
        """What the server puts behind ``<slug>.``; empty when nothing can be opened."""
        if not self.open_port:
            return ""
        port = self.open_public_port or self.open_port
        usual = {"http": 80, "https": 443}[self.open_scheme]
        return self.open_base if port == usual else f"{self.open_base}:{port}"


_LEAST = {"gate_memory_mb": 32, "log_mb": 1, "build_pids": 32, "wait_seconds": 0, "open_port": 0, "memory_mb": 0,
          "cpu_millis": 0, "build_cpu_millis": 0, "disk_reserve_mb": 0, "open_public_port": 0, "open_per_address": 0, "settle_seconds": 0,
          "job_keep_seconds": 10, "stop_seconds": 0, "service_memory_mb": 0}
_SHARED = {"keep_versions": "LYNEWRIGHT_APP_KEEP_VERSIONS", "registries": "LYNEWRIGHT_APP_REGISTRIES"}


def load(environment: dict[str, str] | None = None, *, need_server: bool = True) -> Settings:
    values = os.environ if environment is None else environment
    known = {item.name: item for item in fields(Settings)}
    chosen: dict[str, object] = {}
    for name, item in known.items():
        text = values.get(PREFIX + name.upper(), values.get(_SHARED.get(name, ""), "")).strip()
        if not text:
            continue
        label = PREFIX + name.upper()
        if isinstance(item.default, int):
            if not re.fullmatch(r"\d{1,9}", text):
                raise SettingError(f"{label} must be a whole number.")
            if int(text) < _LEAST.get(name, 1):
                raise SettingError(f"{label} must be at least {_LEAST.get(name, 1)}.")
            chosen[name] = int(text)
        elif isinstance(item.default, tuple):
            words = tuple(word for word in re.split(r"[,\s]+", text) if word)
            if name == "proxy_ports":
                if any(not word.isdigit() or not 1 <= int(word) <= 65_535 for word in words):
                    raise SettingError(f"{label} must be port numbers with commas between them.")
                words = tuple(int(word) for word in words)
            chosen[name] = words
        else:
            chosen[name] = text
    unknown = sorted(name for name in values if name.startswith(PREFIX) and name[len(PREFIX):].lower() not in known)
    if unknown:
        raise SettingError(f"{unknown[0]} is not a setting of the app helper.")
    settings = Settings(**chosen)
    check(settings, need_server=need_server)
    return settings


def check(settings: Settings, *, need_server: bool = True) -> None:
    if need_server:
        parts = urlsplit(settings.api_url)
        loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or parts.path not in {"", "/"}
                or parts.scheme not in ({"https", "http"} if loopback else {"https"})):
            raise SettingError(f"{PREFIX}API_URL must be the address of your Lynewright, for example https://lynewright.example.com. "
                               "Plain http works only for this computer itself.")
        if len(settings.token) < 20 or any(ord(char) < 33 or ord(char) > 126 for char in settings.token):
            raise SettingError(f"{PREFIX}TOKEN is missing. The dashboard shows it once when you add a helper.")
        if not re.fullmatch(r"dw_[a-f0-9]{32}", settings.id):
            raise SettingError(f"{PREFIX}ID must be the name that the dashboard gave to this helper (dw_ and 32 letters or digits).")
    if not re.fullmatch(r"[a-z][a-z0-9]{1,15}", settings.name_prefix):
        raise SettingError(f"{PREFIX}NAME_PREFIX must be a short word in small letters.")
    if not settings.root.is_absolute() or re.search(r"[,:\"'\s]", str(settings.root)) and os.name == "posix":
        raise SettingError(f"{PREFIX}DATA_DIR must be a full path without spaces, commas or colons.")
    if 0 < settings.service_memory_mb < 512:
        raise SettingError(f"{PREFIX}SERVICE_MEMORY_MB must be 0 (no limit) or at least 512.")
    if settings.open_scheme not in {"http", "https"}:
        raise SettingError(f"{PREFIX}OPEN_SCHEME must be http or https.")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,200}[a-z0-9])?", settings.open_base):
        raise SettingError(f"{PREFIX}OPEN_BASE must be a name such as localhost or apps.example.com.")
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::\d+)?", name) for name in settings.registries):
        raise SettingError("LYNEWRIGHT_APP_REGISTRIES must be names such as docker.io, with commas between them.")
    for value in settings.blocked_networks:
        try:
            ipaddress.ip_network(value)
        except ValueError as exc:
            raise SettingError(f"{PREFIX}BLOCKED_NETWORKS must be networks such as 203.0.113.0/24.") from exc


def own_folder(root: Path) -> None:
    """The helper cleans up in its folder, so it only takes one that is new, empty or already its own."""
    try:
        if not root.exists() or (root / MARK).is_file():
            return
        others = {item.name for item in root.iterdir()} - {"helper.lock", "lost+found"}
    except OSError as exc:
        raise SettingError(f"{root} cannot be used as the folder of the app helper: {exc.strerror or exc}.") from None
    if others:
        raise SettingError(f"{root} holds other files. The app helper needs a folder of its own, because it cleans up there. "
                           f"Choose an empty or a new one with {PREFIX}DATA_DIR.")


def read_file(path: Path) -> dict[str, str]:
    """NAME=value lines, as systemd reads them."""
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, _, value = line.partition("=")
            values[name.strip()] = value.strip().strip('"')
    return values
