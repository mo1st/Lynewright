#!/usr/bin/env python3
"""Check the settings and the policy together, then write the final units and drop-ins into a new folder.

This changes nothing on the system. install.sh shows the result and asks before it copies anything.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "backend"))

from app.services.vps_access.policy import (  # noqa: E402
    AccessPolicy, WRITE_DENY_PATHS, check_unapproved_projects, load_policy,
)

MOUNT_ROOT = "/srv/lw-rw"
UNITS = ("lw-vps-writer.socket", "lw-vps-writer.service", "lw-vps-sandbox.socket", "lw-vps-sandbox@.service",
         "lw-vps-actions.socket", "lw-vps-actions@.service")
SETTINGS = {"writer_user", "service_user", "mcp_uid", "project_folders", "signed_approvals", "api_uid"}
OWN_PATHS = ("/etc/lw-vps-writer", "/etc/lw-vps-approval", "/etc/lw-vps-reader", "/opt/lw-vps-writer", "/opt/lw-vps-reader",
             "/var/lib/lw-vps-writer", "/var/lib/lw-vps-actions", "/var/lib/lw-vps-reader", "/var/spool/lw-vps-snapshots",
             "/var/spool/lw-vps-export", "/srv/lw-rw", "/srv/lw-ro")
PRIVATE_HOME_FOLDERS = (".ssh", ".gnupg", ".config", ".local", ".cache")


class SettingsError(ValueError):
    pass


def account(name: object, field: str) -> tuple[str, int, str]:
    import pwd

    if not isinstance(name, str) or not name or not all(char.isalnum() or char in "_-." for char in name):
        raise SettingsError(f"{field} must be an account name.")
    try:
        entry = pwd.getpwnam(name)
    except KeyError as exc:
        raise SettingsError(f"{field}: account {name} does not exist.") from exc
    if entry.pw_uid == 0:
        raise SettingsError(f"{field} must not be root.")
    return entry.pw_name, entry.pw_uid, os.path.realpath(entry.pw_dir)


def uid(value: object, field: str) -> int:
    if type(value) is not int or not 0 < value < 2**32 - 1:
        raise SettingsError(f"{field} must be the numeric host user id of that process, and not root.")
    return value


def _inside(root: str, path: str) -> bool:
    return os.path.commonpath((root, path)) == root


def host_folder(value: object, project_id: str, home: str, owner: int, *, writable: bool) -> str:
    if (not isinstance(value, str) or not os.path.isabs(value) or os.path.normpath(value) != value
            or any(not (char.isalnum() or char in "/_.-") for char in value)):
        raise SettingsError(f"project_folders.{project_id} must be a plain absolute path (letters, digits, / _ . -).")
    if os.path.realpath(value) != value:
        raise SettingsError(f"project_folders.{project_id} contains a symbolic link. Give the real path.")
    if not os.path.isdir(value):
        raise SettingsError(f"project_folders.{project_id} is not an existing folder.")
    if not writable:
        return value
    protected = [os.path.realpath(item) for item in (*OWN_PATHS, *WRITE_DENY_PATHS)]
    protected += [home + "/" + name for name in PRIVATE_HOME_FOLDERS]
    if any(_inside(value, item) or _inside(item, value) for item in protected) or value in {"/home", home}:
        raise SettingsError(f"project_folders.{project_id} reaches a system, home or Lynewright folder.")
    if os.stat(value).st_uid != owner:
        raise SettingsError(f"project_folders.{project_id} does not belong to writer_user.")
    return value


def writable_folders(patterns: tuple[str, ...]) -> list[str]:
    """The folders that must be mounted writable: the part of each pattern before its first wildcard or file name."""
    folders = set()
    for pattern in patterns:
        fixed = []
        for part in pattern.split("/")[:-1]:
            if "*" in part or "?" in part:
                break
            fixed.append(part)
        folders.add("/".join(fixed))
    return sorted(item for item in folders if not any(
        other != item and (other == "" or item.startswith(other + "/")) for other in folders))


def project_mounts(policy: AccessPolicy, folders: dict[str, str]) -> list[str]:
    lines = []
    for project in policy.projects.values():
        if not project.writable:
            continue
        source, target = folders[project.project_id], f"{MOUNT_ROOT}/{project.project_id}"
        lines.append(f"BindReadOnlyPaths={source}:{target}")
        for name in writable_folders(project.writable_paths):
            folder = source + ("/" + name if name else "")
            if os.path.realpath(folder) != folder or not os.path.isdir(folder):
                raise SettingsError(f"Project {project.project_id}: writable folder {name} must exist and must not be a link.")
            if any(char.isspace() or char in ":%\\\"'" for char in folder):
                raise SettingsError(f"Project {project.project_id}: writable folder {name} has a character systemd cannot mount.")
            lines.append(f"BindPaths={folder}:{target}" + ("/" + name if name else ""))
    return lines


def render(settings: object, policy_path: str) -> dict[str, str]:
    if not isinstance(settings, dict) or set(settings) != SETTINGS:
        raise SettingsError(f"The settings file must have exactly these keys: {', '.join(sorted(SETTINGS))}.")
    writer, writer_uid, home = account(settings["writer_user"], "writer_user")
    service, service_uid, _home = account(settings["service_user"], "service_user")
    mcp_uid = uid(settings["mcp_uid"], "mcp_uid")
    if type(settings["signed_approvals"]) is not bool:
        raise SettingsError("signed_approvals must be true or false.")
    policy = load_policy(policy_path)
    folders = settings["project_folders"]
    if not isinstance(folders, dict) or set(folders) != set(policy.projects):
        raise SettingsError("project_folders must name exactly the projects of the policy file.")
    real = {}
    for project in policy.projects.values():
        if project.root != f"{MOUNT_ROOT}/{project.project_id}":
            raise SettingsError(f"Project {project.project_id}: root must be {MOUNT_ROOT}/{project.project_id}.")
        if project.writable and not project.writable_paths:
            raise SettingsError(f"Project {project.project_id} is writable but lists no writable_paths.")
        real[project.project_id] = host_folder(folders[project.project_id], project.project_id, home, writer_uid,
                                               writable=project.writable)
    # The policy only knows the mounted paths, so compare the real folders here as well.
    check_unapproved_projects({key: replace(policy.projects[key], root=path) for key, path in real.items()})

    values = {"@WRITER_USER@": writer, "@WRITER_UID@": str(writer_uid), "@SERVICE_USER@": service,
              "@SERVICE_UID@": str(service_uid), "@MCP_UID@": str(mcp_uid)}
    files = {}
    for name in UNITS:
        text = (HERE / (name + ".in")).read_text(encoding="utf-8").replace("\r\n", "\n")
        for key, value in values.items():
            text = text.replace(key, value)
        files[name] = text
    files["lw-vps-writer.service.d/projects.conf"] = "\n".join(
        ["# Generated by deploy/vps-writer/render.py", "[Service]", *project_mounts(policy, real)]) + "\n"
    if settings["signed_approvals"]:
        uid(settings["api_uid"], "api_uid")
        signed = ("[Service]\nEnvironment=LW_VPS_SIGNED_APPROVALS=1\n"
                  "LoadCredential=approval.key:/etc/lw-vps-writer/approval.key\n")
        files["lw-vps-writer.service.d/signed-approvals.conf"] = signed
        files["lw-vps-actions@.service.d/signed-approvals.conf"] = signed
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", required=True)
    parser.add_argument("--policy", required=True)
    parser.add_argument("--out", required=True, help="a folder that does not exist yet")
    args = parser.parse_args(argv)
    try:
        settings = json.loads(Path(args.settings).read_text(encoding="utf-8"))
        files = render(settings, args.policy)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.mkdir(mode=0o755)
    for name, text in files.items():
        path = out / name
        path.parent.mkdir(mode=0o755, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    print(json.dumps({"writer_user": settings["writer_user"], "signed_approvals": settings["signed_approvals"],
                      "api_uid": settings["api_uid"], "files": sorted(files)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
