"""The deployment files: privilege split, safe defaults, and refusals of the settings check."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy/vps-writer"
LINUX = sys.platform.startswith("linux")
SERVICES = ("lw-vps-writer.service", "lw-vps-sandbox@.service", "lw-vps-actions@.service")


def _text(name: str) -> str:
    return (DEPLOY / name).read_text(encoding="utf-8")


def _unit(name: str) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for line in _text(name + ".in").splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values.setdefault(key, []).append(value)
    return values


@pytest.mark.parametrize("name", SERVICES)
def test_every_unit_is_confined(name) -> None:
    unit = _unit(name)
    for key, value in {
        "ProtectSystem": "strict", "PrivateNetwork": "yes", "IPAddressDeny": "any", "CapabilityBoundingSet": "", "AmbientCapabilities": "",
        "NoNewPrivileges": "yes", "PrivateTmp": "yes", "PrivateDevices": "yes", "RestrictNamespaces": "yes", "ProtectProc": "invisible",
        "ProtectKernelTunables": "yes", "ProtectControlGroups": "yes", "RestrictSUIDSGID": "yes", "SystemCallArchitectures": "native",
    }.items():
        assert unit[key] == [value], (name, key)
    assert unit["ProtectHome"][0] in {"tmpfs", "yes"}
    assert {"MemoryMax", "TasksMax", "CPUQuota"} <= set(unit)
    assert unit["SystemCallFilter"][0] == "@system-service" and unit["SystemCallFilter"][1].startswith("~@privileged @mount")
    assert " -I -c " in unit["ExecStart"][0] and "sh -c" not in unit["ExecStart"][0]


def test_the_writer_cannot_reach_podman_or_the_user_bus() -> None:
    text = _text("lw-vps-writer.service.in")
    assert "/run/user" not in text and "XDG_RUNTIME_DIR" not in text and "CONTAINER_HOST" not in text and "DBUS" not in text
    assert "-/run/podman" in text and "-/run/docker.sock" in text
    assert _unit("lw-vps-writer.service")["RestrictAddressFamilies"] == ["AF_UNIX"]


def test_only_the_action_unit_gets_the_service_manager_and_no_project_files() -> None:
    unit = _unit("lw-vps-actions@.service")
    assert unit["BindReadOnlyPaths"] == [
        "/run/user/@SERVICE_UID@/bus -/run/user/@SERVICE_UID@/systemd/private -/run/user/@SERVICE_UID@/podman/podman.sock"]
    assert "ReadWritePaths" not in unit and "BindPaths" not in unit
    assert "/run/user" not in _text("lw-vps-sandbox@.service.in")


def test_the_sandbox_is_a_throw_away_account_without_the_other_sockets() -> None:
    unit = _unit("lw-vps-sandbox@.service")
    assert unit["DynamicUser"] == ["yes"] and unit["SupplementaryGroups"] == ["lw-vps-snapshots"]
    for path in ("/run/lw-vps-writer", "/run/lw-vps-actions", "/run/lw-vps-reader", "/srv", "/var/lib/lw-vps-writer"):
        assert "-" + path in unit["InaccessiblePaths"][0].split()
    assert int(unit["RuntimeMaxSec"][0]) >= 900
    # The helper sockets belong to another group than the one the sandbox is in.
    for name in ("lw-vps-sandbox.socket", "lw-vps-actions.socket"):
        assert _unit(name)["SocketGroup"] == ["lw-vps-writer"] and _unit(name)["SocketMode"] == ["0660"] and _unit(name)["Accept"] == ["yes"]


def test_only_the_mcp_account_can_open_the_writer_socket() -> None:
    unit = _unit("lw-vps-writer.socket")
    assert unit["SocketMode"] == ["0600"] and unit["Accept"] == ["no"]
    # A mapped user id has no account name, so SocketUser= would stop the socket from starting.
    assert "SocketUser" not in unit
    assert unit["ExecStartPost"] == ["/usr/bin/chown @MCP_UID@:root /run/lw-vps-writer/writer.sock"]


def test_no_account_or_project_name_is_built_in() -> None:
    for path in DEPLOY.iterdir():
        if path.suffix in {".in", ".py", ".sh", ".yml"}:
            assert not re.search(r"\blynewright\b|/home/[a-z]|100999", path.read_text(encoding="utf-8")), path.name


@pytest.mark.skipif(os.name != "posix", reason="The policies name POSIX folders")
def test_the_template_is_read_only_and_the_example_is_valid() -> None:
    from app.services.vps_access.policy import load_policy

    template = load_policy(str(DEPLOY / "policy.template.json"))
    assert not any(item.writable or item.managed_services or item.approval != "human" for item in template.projects.values())
    example = load_policy(str(DEPLOY / "policy.example.json"))
    assert example.projects["my-site"].approval == "human" and example.projects["my-site-staging"].approval == "none"


def test_compose_overrides_touch_one_service_each() -> None:
    mcp = yaml.safe_load(_text("compose.vps-writer.override.yml"))["services"]
    assert set(mcp) == {"mcp"} and mcp["mcp"] == {
        "environment": {"LYNEWRIGHT_VPS_MODE": "managed", "LYNEWRIGHT_VPS_WRITER_SOCKET": "/run/lw-vps-writer/writer.sock"},
        "volumes": [{"type": "bind", "source": "/run/lw-vps-writer", "target": "/run/lw-vps-writer", "read_only": True}]}
    api = yaml.safe_load(_text("compose.signed-approvals.override.yml"))["services"]
    assert set(api) == {"api"} and set(api["api"]["environment"]) == {"LYNEWRIGHT_VPS_APPROVAL_KEY_FILE"}
    assert api["api"]["volumes"][0]["read_only"] is True


def test_scripts_ask_before_they_change_anything_and_use_unix_line_ends() -> None:
    install = _text("install.sh")
    first_change = install.index("\naction install -d")
    assert install.index("\nconfirm_install") < first_change and install.index("render.py") < first_change
    assert install.rindex("confirm_install") < install.index("systemctl enable")
    assert "--purge-state" in _text("uninstall.sh")
    for path in DEPLOY.iterdir():
        if path.is_file() and path.suffix in {".sh", ".in", ".py"}:
            assert b"\r" not in path.read_bytes(), path.name


# ---- render.py ----------------------------------------------------------------------------------------------------------

def _render_module():
    spec = importlib.util.spec_from_file_location("lw_vps_writer_render", DEPLOY / "render.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_only_the_named_folders_become_writable() -> None:
    folders = _render_module().writable_folders
    assert folders(("app/**", "conf/site/*.yml", "app/deep/x.py")) == ["app", "conf/site"]
    assert folders(("*.md", "app/**")) == [""]
    assert folders(("a*/b/c.txt",)) == [""]


needs_accounts = pytest.mark.skipif(not LINUX or os.geteuid() != 0, reason="Needs Linux accounts and root")


@pytest.fixture
def site(tmp_path):
    import pwd

    module = _render_module()
    account = pwd.getpwnam("daemon")
    # Not tmp_path: a checkout may itself lie in a folder that render.py protects.
    base = Path(tempfile.mkdtemp(prefix="lw-render-", dir="/tmp"))
    folder = base / "site"
    (folder / "conf").mkdir(parents=True)
    os.chown(folder, account.pw_uid, account.pw_gid)
    settings = {"writer_user": "daemon", "service_user": "daemon", "mcp_uid": 4321, "project_folders": {"site": str(folder)},
                "signed_approvals": False, "api_uid": None}
    project = {"root": "/srv/lw-rw/site", "environment": "production", "writable": True, "writable_paths": ["conf/**"]}

    def render(settings_change=None, **project_change):
        policy = tmp_path / "policy.json"
        policy.write_text(json.dumps({"projects": {"site": {**project, **project_change}}}), encoding="utf-8")
        return module.render({**settings, **(settings_change or {})}, str(policy))
    yield folder, module, render
    shutil.rmtree(base)


@needs_accounts
def test_rendered_units_have_no_open_placeholder(site) -> None:
    folder, _module, render = site
    files = render()
    assert not [name for name, text in files.items() if re.search(r"@[A-Z_]+@", text)]
    mounts = files["lw-vps-writer.service.d/projects.conf"]
    assert f"BindReadOnlyPaths={folder}:/srv/lw-rw/site\nBindPaths={folder}/conf:/srv/lw-rw/site/conf\n" in mounts
    assert "chown 4321:root" in files["lw-vps-writer.socket"] and "lw-vps-writer.service.d/signed-approvals.conf" not in files
    assert "Bind" not in render(writable=False)["lw-vps-writer.service.d/projects.conf"]
    signed = render({"signed_approvals": True, "api_uid": 1000})
    assert "LoadCredential=approval.key:" in signed["lw-vps-actions@.service.d/signed-approvals.conf"]


@needs_accounts
@pytest.mark.parametrize("change", [
    {"writer_user": "root"}, {"service_user": "no-such-account"}, {"writer_user": "x;id"}, {"mcp_uid": 0}, {"mcp_uid": "1000"}, {"mcp_uid": True},
    {"project_folders": {}}, {"project_folders": {"site": "/"}}, {"project_folders": {"site": "/etc"}}, {"project_folders": {"site": "/home"}},
    {"project_folders": {"site": "relative"}}, {"project_folders": {"site": "/tmp/../etc"}}, {"project_folders": {"site": "/tmp/a b"}},
    {"project_folders": {"site": "/no/such/folder"}}, {"signed_approvals": "yes"}, {"signed_approvals": True}, {"extra": 1},
])
def test_unsafe_settings_are_refused(site, change) -> None:
    _folder, module, render = site
    with pytest.raises(module.SettingsError):
        render(change)


@needs_accounts
def test_links_foreign_files_and_loose_policies_are_refused(site, tmp_path) -> None:
    folder, module, render = site
    link = tmp_path / "link"
    link.symlink_to(folder)
    with pytest.raises(module.SettingsError, match="symbolic link"):
        render({"project_folders": {"site": str(link)}})
    with pytest.raises(module.SettingsError, match="lists no writable_paths"):
        render(writable_paths=[])
    with pytest.raises(module.SettingsError, match="root must be"):
        render(root="/srv/other")
    with pytest.raises(module.SettingsError, match="must exist"):
        render(writable_paths=["missing/**"])
    with pytest.raises(ValueError, match="cannot be turned off"):
        render(approval="none")
    os.chown(folder, 0, 0)
    with pytest.raises(module.SettingsError, match="does not belong"):
        render()


@pytest.mark.skipif(not LINUX or not shutil.which("shellcheck"), reason="shellcheck is not installed")
def test_shellcheck() -> None:
    subprocess.run(["shellcheck", str(DEPLOY / "install.sh"), str(DEPLOY / "uninstall.sh")], check=True, timeout=60)
