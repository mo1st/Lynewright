# SPDX-License-Identifier: AGPL-3.0-or-later
"""Installs the app helper for the current user: ``python3 -m apphelper setup --server ADDRESS --code CODE``.

Uses only the standard library, because it runs before anything is installed. It can be run again at any
time: it then updates the program and keeps the settings. Nothing needs administrator rights; where the
system lacks something, it says what and which command helps.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import config
from .podman import limits_missing

HERE = Path(__file__).resolve().parent
PREFIX = "LYNEWRIGHT_APP_HELPER_"
PACKAGES = ("pydantic>=2.10,<3",)
_NAME = re.compile(r"[a-z][a-z0-9-]{2,40}")

UNIT = """[Unit]
Description=Lynewright app helper
Documentation=https://github.com/mo1st/Lynewright
After=network-online.target

[Service]
WorkingDirectory={program}
Environment=PYTHONPATH={program} PYTHONDONTWRITEBYTECODE=1
ExecStart={python} -m apphelper run --settings {settings}
SyslogIdentifier={name}
Restart=always
RestartSec=5
UMask=0077
# Only the helper itself is stopped. The apps are containers of their own and go on.
KillMode=process
TimeoutStopSec=30
# For the helper alone, against a fault or an attack. Apps and builds have limits of their own.
MemoryMax={memory}
MemorySwapMax={swap}
OOMPolicy=continue

[Install]
WantedBy=default.target
"""


class SetupError(Exception):
    pass


class Places:
    def __init__(self, name: str, home: Path | None = None):
        home = home or Path.home()
        self.name = name
        self.folder = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "lynewright" / name
        self.program, self.venv = self.folder / "program", self.folder / "venv"
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        self.settings, self.unit = config / "lynewright" / f"{name}.env", config / "systemd" / "user" / f"{name}.service"
        self.python = self.venv / "bin" / "python"


def ask(*words: str, timeout: float = 60) -> tuple[int, str]:
    """The result of a small command. A command that is missing or silent counts as failed."""
    try:
        done = subprocess.run(words, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, check=False)
        return done.returncode, (done.stdout.strip() or done.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)


def installer(names: dict[str, str]) -> str:
    """The command of this Linux distribution that installs a package."""
    for program, command in (("apt-get", "sudo apt install"), ("dnf", "sudo dnf install"), ("zypper", "sudo zypper install"),
                             ("pacman", "sudo pacman -S"), ("apk", "sudo apk add")):
        if shutil.which(program):
            return f"{command} {names.get(program, names['any'])}"
    return f"install {names['any']} with your package manager"


def missing(user: str, podman: str = "podman") -> list[tuple[str, str]]:
    """What this computer lacks, each with the way to get it."""
    found: list[tuple[str, str]] = []
    if sys.version_info < (3, 12):
        found.append((f"Python 3.12 or newer is needed; this is {platform.python_version()}.", installer({"any": "python3.12", "apt-get": "python3.12 python3.12-venv"})))
    try:
        import ensurepip  # noqa: F401
        import venv  # noqa: F401
    except ImportError:
        found.append(("Python cannot make its own package folder yet.", installer({"any": "python3", "apt-get": "python3-venv"})))
    if not shutil.which(podman):
        found.append(("Podman is missing. It runs the apps, closed off from the rest of the computer.", installer({"any": "podman", "apt-get": "podman uidmap"})))
        return found
    for file in ("/etc/subuid", "/etc/subgid"):
        try:
            text = Path(file).read_text(encoding="utf-8")
        except OSError:
            text = ""
        if not re.search(rf"^({re.escape(user)}|{os.getuid()}):\d+:\d{{5,}}$", text, re.MULTILINE):  # type: ignore[attr-defined]
            found.append((f"Your user has no numbers for closed containers in {file}.",
                          f"sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 {user} && podman system migrate"))
            break
    if not shutil.which("newuidmap"):
        found.append(("The program newuidmap is missing.", installer({"any": "shadow-utils", "apt-get": "uidmap", "pacman": "shadow"})))
    code, text = ask(podman, "info", "--format=json")
    if code:
        found.append((f"Podman does not work for your user yet: {text[-300:]}", "podman info"))
        return found
    info = json.loads(text)
    host = info.get("host", {})
    version = str(info.get("version", {}).get("Version", "0"))
    if tuple(int(part) for part in re.findall(r"\d+", version)[:2]) < (4, 9):
        found.append((f"Podman 4.9 or newer is needed; this is {version}.", "a newer version of your Linux system, for example Ubuntu 24.04 or Debian 13"))
    if not host.get("security", {}).get("rootless"):
        found.append(("Podman runs with administrator rights here.", "run this as an ordinary user, without sudo"))
    if host.get("cgroupVersion") != "v2":
        found.append(("This system uses the old cgroup v1, so limits cannot be enforced.",
                      "add systemd.unified_cgroup_hierarchy=1 to the start options of Linux and restart (WSL: kernelCommandLine in .wslconfig)"))
    elif lacking := limits_missing(host):
        found.append((f"Your user may not limit {', '.join(sorted(lacking))} of containers.",
                      "sudo mkdir -p /etc/systemd/system/user@.service.d && printf '[Service]\\nDelegate=cpu cpuset io memory pids\\n' | "
                      "sudo tee /etc/systemd/system/user@.service.d/delegate.conf && sudo systemctl daemon-reload, then sign out and in again"))
    return found


def check_server(server: str) -> str:
    parts = urlsplit(server.rstrip("/"))
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if not parts.hostname or parts.scheme not in {"https", "http"} or parts.path or parts.query or parts.username or parts.scheme == "http" and not local:
        raise SetupError("The address of Lynewright must look like https://lynewright.example.com. Plain http is only for this computer itself.")
    return server.rstrip("/")


def enrol(server: str, code: str) -> dict[str, str]:
    """Exchanges the one-time code for the sign-in of this computer."""
    request = urllib.request.Request(f"{server}/api/app-helper/v1/enrol", data=json.dumps({"code": code}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "lynewright-app-helper"})

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_arguments, **_more):
            return None
    try:
        with urllib.request.build_opener(Stay).open(request, timeout=30) as answer:
            value = json.loads(answer.read(100_000))
        return {"TOKEN": str(value["token"]), "ID": str(value["helper_id"])}
    except urllib.error.HTTPError as exc:
        try:
            text = str(json.loads(exc.read(10_000)).get("detail", ""))
        except (ValueError, AttributeError):
            text = ""
        raise SetupError(text[:300] or f"Lynewright answered with {exc.code}. Is the address right?") from None
    except (OSError, ValueError, KeyError) as exc:
        raise SetupError(f"Lynewright could not be reached at {server}: {exc}") from None


def read_settings(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            name, equals, value = line.strip().partition("=")
            if equals and not name.startswith("#"):
                values[name] = value
    return values


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Never visible to others, not even for a moment, and never half written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".new-")
    try:
        os.chmod(name, mode)
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as target:
            target.write(text)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def copy_program(places: Places) -> None:
    """Puts the program in its place in one step, so a broken copy never replaces a good one."""
    root = HERE.parent
    contracts = next((place for place in (root / "packages" / "execution-contracts" / "execution_contracts", root / "execution_contracts") if place.is_dir()), None)
    words = next((place for place in (HERE / "app_command_words.py", root / "backend" / "app" / "services" / "app_command_words.py") if place.is_file()), None)
    if contracts is None or words is None:
        raise SetupError("Some files of the program are missing. Download Lynewright again and run the setup from its folder.")
    if HERE == places.program / "apphelper":
        return
    new, old = places.folder / "program.new", places.folder / "program.old"
    for folder in (new, old):
        shutil.rmtree(folder, ignore_errors=True)
    skip = shutil.ignore_patterns("__pycache__", "*.pyc", "tests")
    shutil.copytree(HERE, new / "apphelper", ignore=skip)
    shutil.copytree(contracts, new / "execution_contracts", ignore=skip)
    shutil.copyfile(words, new / "apphelper" / "app_command_words.py")
    if places.program.exists():
        places.program.rename(old)
    new.rename(places.program)
    shutil.rmtree(old, ignore_errors=True)


def packages(places: Places) -> None:
    if ask(str(places.python), "-c", "import pydantic; assert pydantic.VERSION.startswith('2.')")[0] == 0:
        return
    shutil.rmtree(places.venv, ignore_errors=True)
    code, text = ask(sys.executable, "-m", "venv", str(places.venv), timeout=300)
    if code == 0:
        code, text = ask(str(places.python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *PACKAGES, timeout=900)
    if code:
        raise SetupError(f"The packages of the helper could not be installed: {text[-500:]}")


def service_memory(podman: str, megabytes: int) -> dict[str, str]:
    """The limit, and that nothing goes to the swap instead, in the words of systemd. Only when Podman gives every container a place of its own outside of the service; otherwise it would hit the apps."""
    code, manager = ask(podman, "info", "--format={{.Host.CgroupManager}}")
    apart = not code and manager == "systemd"
    return {"memory": f"{megabytes}M", "swap": "0"} if megabytes and apart else {"memory": "infinity", "swap": "infinity"}


def service_works() -> bool:
    return ask("systemctl", "--user", "show-environment")[0] == 0


def helper(places: Places, *words: str, timeout: float = 900) -> tuple[int, str]:
    environment = {**os.environ, "PYTHONPATH": str(places.program), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([str(places.python), "-m", "apphelper", *words, "--settings", str(places.settings)], cwd=places.program, env=environment,
                          capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, check=False)
    return done.returncode, (done.stdout + done.stderr).strip()


def setup(chosen: argparse.Namespace) -> int:
    places = Places(chosen.name)
    user = ask("id", "-un")[1]
    problems = missing(user, chosen.podman)
    if problems:
        print("This computer is not ready yet. Please do this first, then run the same line again:\n")
        for number, (what, how) in enumerate(problems, 1):
            print(f"{number}. {what}\n   {how}\n")
        return 1
    known = read_settings(places.settings)
    changes = {}
    for text in chosen.set:
        name, equals, value = text.partition("=")
        if not equals or not re.fullmatch(r"[A-Z][A-Z_]*", name) or "\n" in value:
            raise SetupError(f"--set needs NAME=value, not {text[:60]}.")
        changes[name if name.startswith("LYNEWRIGHT_") else PREFIX + name] = value
    if chosen.podman != "podman":
        changes[PREFIX + "PODMAN"] = chosen.podman
    if chosen.server:
        changes[PREFIX + "API_URL"] = check_server(chosen.server)
    server = changes.get(PREFIX + "API_URL") or known.get(PREFIX + "API_URL", "")
    if not server or not (chosen.code or known.get(PREFIX + "TOKEN")):
        raise SetupError("Copy the whole line from the dashboard, under Apps > Computers. It contains --server and --code.")
    try:  # Before the code is used, because it works only once.
        settings = config.load({**known, **changes}, need_server=False)
        config.own_folder(settings.root)
    except config.SettingError as exc:
        raise SetupError(str(exc)) from None
    print("Installing the program ...", flush=True)
    places.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    copy_program(places)
    packages(places)
    if chosen.code:
        # The last step that can fail for reasons of this computer is over, so the code is not wasted.
        changes.update({PREFIX + name: value for name, value in enrol(server, chosen.code).items()})
    values = {**known, **changes}
    write_private(places.settings, "# Settings of the Lynewright app helper. This file holds a sign-in; keep it private.\n"
                  "# All names are explained in the README of the helper.\n" + "".join(f"{name}={value}\n" for name, value in values.items()))
    print("Checking that apps are really closed off on this computer. This takes about a minute ...", flush=True)
    code, text = helper(places, "check")
    print(text)
    if code == 2:
        return 2
    if chosen.no_service or not service_works():
        if not chosen.no_service:
            print("\nThis computer has no systemd for your user, so the helper does not start by itself. In WSL you can switch it on: put\n"
                  "  [boot]\n  systemd=true\ninto /etc/wsl.conf and run wsl --shutdown in Windows. Until then start it with:")
        else:
            print("\nStart the helper with:")
        print(f"  cd {places.program} && {places.python} -m apphelper run --settings {places.settings}")
        return 0
    write_private(places.unit, UNIT.format(name=places.name, program=places.program, python=places.python, settings=places.settings,
                                           **service_memory(settings.podman, settings.service_memory_mb)), 0o644)
    for words in (("daemon-reload",), ("enable", f"{places.name}.service"), ("restart", f"{places.name}.service")):
        code, text = ask("systemctl", "--user", *words)
        if code:
            raise SetupError(f"The service could not be started: {text[-300:]}")
    time.sleep(2)
    if ask("systemctl", "--user", "is-active", f"{places.name}.service")[0]:
        raise SetupError(f"The helper started and ended again. See: journalctl --user -t {places.name}")
    print(f"\nThe app helper runs. See its log with: journalctl --user -t {places.name} -f")
    if "yes" not in ask("loginctl", "show-user", user, "--property=Linger")[1]:
        print(f"So that apps also run while you are not signed in, and after a restart of the computer, allow it once:\n  sudo loginctl enable-linger {user}")
    return 0


def uninstall(chosen: argparse.Namespace) -> int:
    places = Places(chosen.name)
    if places.unit.exists():
        ask("systemctl", "--user", "disable", "--now", f"{places.name}.service")
        places.unit.unlink(missing_ok=True)
        ask("systemctl", "--user", "daemon-reload")
    if not chosen.keep_apps and places.settings.is_file() and places.python.exists():
        code, text = helper(places, "remove", *(["--with-data"] if chosen.with_data else []))
        print(text)
        if code:
            print("The program and its settings were kept, so that you can run this again.")
            return code
    shutil.rmtree(places.folder, ignore_errors=True)
    places.settings.unlink(missing_ok=True)
    print("The app helper was removed. Take the computer out of the list in the dashboard too, under Apps > Computers.")
    return 0


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="apphelper", description="Installs or removes the Lynewright app helper for your user.")
    parser.add_argument("action", choices=["setup", "uninstall"])
    parser.add_argument("--server", help="the address of your Lynewright")
    parser.add_argument("--code", help="the code from the dashboard; it works once")
    parser.add_argument("--set", action="append", default=[], metavar="NAME=value", help="a setting from the README; can be repeated")
    parser.add_argument("--podman", default="podman", help="the podman program, when it is not in the usual place")
    parser.add_argument("--no-service", action="store_true", help="do not install the systemd service")
    parser.add_argument("--name", default="lynewright-app-helper", help="another name, for a second helper on the same computer")
    parser.add_argument("--keep-apps", action="store_true", help="with uninstall: leave the containers running")
    parser.add_argument("--with-data", action="store_true", help="with uninstall: also remove the data of the apps")
    chosen = parser.parse_args(arguments)
    try:
        if not _NAME.fullmatch(chosen.name):
            raise SetupError("The name may have small letters, digits and dashes.")
        if platform.system() != "Linux":
            raise SetupError("The app helper runs on Linux. On Windows run this line inside WSL (for example Ubuntu 24.04).")
        if os.geteuid() == 0:  # type: ignore[attr-defined]
            raise SetupError("Please run this as an ordinary user, without sudo. That is what keeps the computer safe.")
        return setup(chosen) if chosen.action == "setup" else uninstall(chosen)
    except SetupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
