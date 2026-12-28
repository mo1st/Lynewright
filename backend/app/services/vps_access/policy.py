from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any


DEFAULT_DENY_GLOBS = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*",
    "*secret*", "*token*", "*credential*", ".git/config", "**/.git/config",
    ".netrc", "*.sqlite3", "docker.sock", "podman.sock",
)
DEFAULT_DENY_PATHS = (
    "/etc", "/root", "/proc", "/sys", "/var/run/docker.sock", "/run/podman",
)
# Never writable through the managed mode, whatever a project declares. The writer also adds its own policy file,
# code, state and sockets at start-up (see writer_service), because those paths are install-time settings.
SENSITIVE_GLOBS = (
    ".env*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.kdbx", "*.ppk", "id_rsa*", "id_dsa*",
    "id_ecdsa*", "id_ed25519*", "authorized_keys*", "known_hosts*", ".ssh", ".gnupg", ".aws", ".kube", ".docker",
    ".netrc", ".pgpass", ".npmrc", ".pypirc", "*.db", "*.db-*", "*.sqlite", "*.sqlite-*", "*.sqlite3",
    "*.sqlite3-*", "*.db3", "*.mdb", "*.sock",
)
WRITE_DENY_GLOBS = SENSITIVE_GLOBS + (
    ".git", "*.service", "*.socket", "*.timer", "*.path", "*.mount", "*.automount", "*.target", "*.slice",
    "*.container", "*.pod", "*.kube", "systemd", ".bashrc", ".bash_profile", ".bash_login", ".profile", ".zshrc",
    ".zprofile", ".zshenv", ".pam_environment", "crontab", ".vps-patch-*",
)
WRITE_DENY_PATHS = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/run", "/sbin", "/sys", "/usr",
    "/var/run", "/var/spool/cron",
)
APPROVAL_MODES = ("human", "none")
MAX_COMMANDS = 10
_PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SERVICE_NAME = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
_PROJECT_KEYS = {
    "root", "writable", "log_services", "managed_services", "test_commands",
    "max_read_bytes", "max_search_results", "log_source", "environment",
    "writable_paths", "health_check", "data_dirs", "restart_argv", "recreate_argv", "approval",
}
_POLICY_KEYS = {"projects", "deny_globs", "deny_paths"}


@dataclass(frozen=True)
class ProjectPolicy:
    project_id: str
    root: str
    writable: bool
    log_services: tuple[str, ...]
    managed_services: tuple[str, ...]
    test_commands: tuple[tuple[str, ...], ...]
    max_read_bytes: int = 262_144
    max_search_results: int = 200
    log_source: str = "journal"
    environment: str = "test"
    # Managed mode. Globs are relative to root: "*" stays inside one folder, "**" crosses folders.
    writable_paths: tuple[str, ...] = ()
    health_check: tuple[str, ...] = ()
    data_dirs: tuple[str, ...] = ()
    restart_argv: dict[str, tuple[str, ...]] = field(default_factory=dict)
    recreate_argv: dict[str, tuple[str, ...]] = field(default_factory=dict)
    approval: str = "human"


@dataclass(frozen=True)
class AccessPolicy:
    projects: dict[str, ProjectPolicy]
    deny_globs: tuple[str, ...] = DEFAULT_DENY_GLOBS
    deny_paths: tuple[str, ...] = DEFAULT_DENY_PATHS


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate policy key: {key}")
        result[key] = value
    return result


def _strings(value: Any, field: str, *, patterns: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item or "\x00" in item for item in value):
        raise ValueError(f"{field} must be an array of non-empty strings.")
    if not patterns and any(not _SERVICE_NAME.fullmatch(item) for item in value):
        raise ValueError(f"{field} contains an invalid service name.")
    return tuple(value)


def _commands(value: Any) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, list):
        raise ValueError("test_commands must be an array of argv arrays.")
    commands: list[tuple[str, ...]] = []
    for command in value:
        if (not isinstance(command, list) or not command
                or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in command)):
            raise ValueError("Each test command must be a non-empty argv array.")
        commands.append(tuple(command))
    return tuple(commands)


_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish", "busybox", "ash", "csh", "tcsh"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_OPTION = re.compile(r"^(?:--?[A-Za-z][A-Za-z0-9-]*(?:=[A-Za-z0-9_.:/-]+)?|[0-9]+)$")
RESTART_PREFIXES = (("systemctl", "--user", "restart"), ("podman", "restart"), ("podman", "container", "restart"))
RECREATE_PREFIXES = (("podman", "run"), ("podman", "container", "run"), ("podman", "compose", "up"))


def _argv(value: Any, field_name: str) -> tuple[str, ...]:
    """One fixed command from the root-owned policy: a plain argv, never a shell line."""
    if (not isinstance(value, list) or not 1 <= len(value) <= 64
            or any(not isinstance(arg, str) or not arg or len(arg) > 4096 or _CONTROL.search(arg) for arg in value)):
        raise ValueError(f"{field_name} must be a non-empty argv array of plain strings.")
    if value[0].startswith("-"):
        raise ValueError(f"{field_name} must start with a program name.")
    shell = next((index for index, arg in enumerate(value) if os.path.basename(arg) in _SHELLS), None)
    if shell is not None and any(arg.startswith("-") and "c" in arg for arg in value[shell + 1:]):
        raise ValueError(f"{field_name} must not run a shell command string.")
    return tuple(value)


def _relative_entry(value: str, field_name: str, *, pattern: bool) -> str:
    parts = value.split("/")
    if (value.startswith("/") or "\\" in value or ":" in value or len(value) > 512 or _CONTROL.search(value)
            or any(part in {"", ".", ".."} for part in parts)):
        raise ValueError(f"{field_name} entries must be plain paths relative to the project root.")
    if pattern:
        if any("**" in part and part != "**" for part in parts) or any(char in value for char in "[]{}!"):
            raise ValueError(f"{field_name} supports only *, ? and a whole ** component.")
    elif any(char in value for char in "*?[]"):
        raise ValueError(f"{field_name} entries must be folder names, not patterns.")
    return value


def _relative_entries(value: Any, field_name: str, *, pattern: bool = False) -> tuple[str, ...]:
    entries = _strings(value, field_name, patterns=True)
    if len(entries) > 200:
        raise ValueError(f"{field_name} has too many entries.")
    return tuple(_relative_entry(item, field_name, pattern=pattern) for item in entries)


def _service_argv(value: Any, field_name: str, managed: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be an object keyed by managed service.")
    result: dict[str, tuple[str, ...]] = {}
    for service, raw in value.items():
        if service not in managed:
            raise ValueError(f"{field_name} names a service that is not in managed_services.")
        argv = _argv(raw, field_name)
        if field_name == "restart_argv":
            prefix = next((item for item in RESTART_PREFIXES if argv[:len(item)] == item), None)
            if (prefix is None or argv[-1] != service or len(argv) <= len(prefix)
                    or any(not _OPTION.fullmatch(arg) for arg in argv[len(prefix):-1])):
                raise ValueError("restart_argv must be a systemctl --user or podman restart that ends with its own service name.")
        else:
            if not any(argv[:len(item)] == item for item in RECREATE_PREFIXES):
                raise ValueError("recreate_argv must start with podman run or podman compose up.")
            if argv.count("{image}") != 1:
                raise ValueError("recreate_argv must contain exactly one {image} argument.")
        result[service] = argv
    return result


def _overlaps(left: str, right: str) -> bool:
    try:
        common = os.path.normcase(os.path.commonpath((left, right)))
    except ValueError:
        return False
    return common in {os.path.normcase(left), os.path.normcase(right)}


def check_unapproved_projects(projects: dict[str, ProjectPolicy]) -> None:
    """A project without human approval must not be a second door into one that needs it."""
    for project in projects.values():
        if project.approval != "none":
            continue
        for other in projects.values():
            if other.approval == "none":
                continue
            if _overlaps(project.root, other.root):
                raise ValueError(
                    f"Project {project.project_id!r} skips approval but shares files with {other.project_id!r}.")
            if set(project.managed_services) & set(other.managed_services):
                raise ValueError(
                    f"Project {project.project_id!r} skips approval but shares a service with {other.project_id!r}.")


def load_policy(path: str) -> AccessPolicy:
    """Load a strict JSON policy and canonicalize its project roots."""
    with open(path, "r", encoding="utf-8") as stream:
        document = json.load(stream, object_pairs_hook=_object)
    def has_placeholder(value: Any) -> bool:
        if isinstance(value, str):
            return "<YOU DECIDE" in value
        if isinstance(value, dict):
            return any(has_placeholder(key) or has_placeholder(item) for key, item in value.items())
        if isinstance(value, list):
            return any(has_placeholder(item) for item in value)
        return False

    if has_placeholder(document):
        raise ValueError("VPS policy still contains an <YOU DECIDE> placeholder.")
    if not isinstance(document, dict) or set(document) - _POLICY_KEYS:
        raise ValueError("VPS policy contains unknown top-level keys.")
    raw_projects = document.get("projects")
    if not isinstance(raw_projects, dict) or not raw_projects:
        raise ValueError("VPS policy projects must be a non-empty object.")

    projects: dict[str, ProjectPolicy] = {}
    for project_id, raw in raw_projects.items():
        if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
            raise ValueError("VPS policy contains an invalid project id.")
        if not isinstance(raw, dict) or set(raw) - _PROJECT_KEYS:
            raise ValueError(f"Project {project_id!r} contains unknown keys.")
        required = {"root", "writable", "environment"}
        if not required <= raw.keys():
            raise ValueError(f"Project {project_id!r} requires root, writable and environment.")
        root = raw["root"]
        if not isinstance(root, str) or not root or "\x00" in root or not os.path.isabs(root):
            raise ValueError(f"Project {project_id!r} root must be an absolute path.")
        writable = raw["writable"]
        if not isinstance(writable, bool):
            raise ValueError(f"Project {project_id!r} writable must be boolean.")
        environment = raw["environment"]
        if not isinstance(environment, str) or environment not in {"production", "staging", "test"}:
            raise ValueError(f"Project {project_id!r} has an invalid environment.")
        max_read_bytes = raw.get("max_read_bytes", 262_144)
        max_search_results = raw.get("max_search_results", 200)
        if type(max_read_bytes) is not int or not 1 <= max_read_bytes <= 10_485_760:
            raise ValueError(f"Project {project_id!r} max_read_bytes is out of range.")
        if type(max_search_results) is not int or not 1 <= max_search_results <= 10_000:
            raise ValueError(f"Project {project_id!r} max_search_results is out of range.")
        log_source = raw.get("log_source", "journal")
        if not isinstance(log_source, str) or log_source not in {"journal", "podman", "spool"}:
            raise ValueError(f"Project {project_id!r} log_source must be journal, podman or spool.")
        managed_services = _strings(raw.get("managed_services", []), "managed_services")
        if any(item.startswith("-") for item in managed_services):
            raise ValueError("managed_services contains an invalid service name.")
        approval = raw.get("approval", "human")
        if approval not in APPROVAL_MODES:
            raise ValueError(f"Project {project_id!r} approval must be human or none.")
        if approval == "none" and environment == "production":
            raise ValueError(f"Project {project_id!r} is production: human approval cannot be turned off.")
        test_commands = _commands(raw.get("test_commands", []))
        if len(test_commands) > MAX_COMMANDS:
            raise ValueError(f"Project {project_id!r} has too many test commands.")
        for command in test_commands:
            _argv(list(command), "test_commands")
        projects[project_id] = ProjectPolicy(
            project_id=project_id,
            root=os.path.realpath(os.path.abspath(root)),
            writable=writable,
            log_services=_strings(raw.get("log_services", []), "log_services"),
            managed_services=managed_services,
            test_commands=test_commands,
            max_read_bytes=max_read_bytes,
            max_search_results=max_search_results,
            log_source=log_source,
            environment=environment,
            writable_paths=_relative_entries(raw.get("writable_paths", []), "writable_paths", pattern=True),
            health_check=_argv(raw["health_check"], "health_check") if "health_check" in raw else (),
            data_dirs=_relative_entries(raw.get("data_dirs", []), "data_dirs"),
            restart_argv=_service_argv(raw.get("restart_argv", {}), "restart_argv", managed_services),
            recreate_argv=_service_argv(raw.get("recreate_argv", {}), "recreate_argv", managed_services),
            approval=approval,
        )
    check_unapproved_projects(projects)

    globs = _strings(document.get("deny_globs", []), "deny_globs", patterns=True)
    raw_paths = _strings(document.get("deny_paths", []), "deny_paths", patterns=True)
    if any(not os.path.isabs(item) for item in raw_paths):
        raise ValueError("deny_paths entries must be absolute paths.")
    deny_paths = tuple(os.path.realpath(os.path.abspath(item)) for item in raw_paths)
    return AccessPolicy(
        projects=projects,
        deny_globs=tuple(dict.fromkeys((*DEFAULT_DENY_GLOBS, *globs))),
        deny_paths=tuple(dict.fromkeys((*DEFAULT_DENY_PATHS, *deny_paths))),
    )
