from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from app.services.vps_access.guard import AccessDenied, PathGuard
from app.services.vps_access.policy import AccessPolicy, ProjectPolicy, load_policy
from app.services.vps_access.writer_service import protected_policy


def _load(tmp_path: Path, projects: dict, **document) -> AccessPolicy:
    for index, item in enumerate(projects.values()):
        item.setdefault("root", str(tmp_path / f"root-{index}"))
        item.setdefault("writable", False)
        item.setdefault("environment", "staging")
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"projects": projects, **document}), encoding="utf-8")
    return load_policy(str(path))


def test_new_fields_default_to_the_old_meaning(tmp_path: Path) -> None:
    project = _load(tmp_path, {"a": {}}).projects["a"]
    assert (project.writable_paths, project.health_check, project.data_dirs) == ((), (), ())
    assert (project.restart_argv, project.recreate_argv, project.approval) == ({}, {}, "human")


def test_managed_fields_are_loaded(tmp_path: Path) -> None:
    project = _load(tmp_path, {"a": {
        "writable_paths": ["app/**", "conf/*.yml"], "health_check": ["python3", "check.py"], "data_dirs": ["data", "a/b"],
        "managed_services": ["api"], "restart_argv": {"api": ["podman", "restart", "--time=20", "api"]},
        "recreate_argv": {"api": ["podman", "run", "--replace", "--name", "api", "{image}"]}, "approval": "none",
    }}).projects["a"]
    assert project.writable_paths == ("app/**", "conf/*.yml")
    assert project.health_check == ("python3", "check.py")
    assert project.restart_argv["api"][-1] == "api"
    assert project.approval == "none"


def test_production_can_never_skip_approval(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot be turned off"):
        _load(tmp_path, {"a": {"environment": "production", "approval": "none"}})
    for value in ("NONE", "", None, False, "auto"):
        with pytest.raises(ValueError, match="human or none"):
            _load(tmp_path, {"a": {"approval": value}})


@pytest.mark.parametrize("inner", ["", "sub", ".."])
def test_a_project_without_approval_cannot_share_files_with_production(tmp_path: Path, inner: str) -> None:
    live = tmp_path / "live"
    with pytest.raises(ValueError, match="shares files"):
        _load(tmp_path, {"live": {"root": str(live), "environment": "production"},
                         "test": {"root": os.path.normpath(live / inner), "environment": "test", "approval": "none"}})


def test_a_project_without_approval_cannot_share_a_service_with_production(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="shares a service"):
        _load(tmp_path, {"live": {"environment": "production", "managed_services": ["api"]},
                         "test": {"environment": "test", "approval": "none", "managed_services": ["api"]}})


@pytest.mark.parametrize("field, value", [
    ("writable_paths", ["/etc/**"]), ("writable_paths", ["../x"]), ("writable_paths", ["a/../b"]), ("writable_paths", ["a//b"]),
    ("writable_paths", ["a/**b"]), ("writable_paths", ["a[0-9]"]), ("writable_paths", ["C:/x"]), ("writable_paths", ["a\\b"]),
    ("writable_paths", "app/**"), ("writable_paths", ["a\nb"]), ("data_dirs", ["*"]), ("data_dirs", ["/data"]),
    ("health_check", []), ("health_check", "true"), ("health_check", ["--flag"]), ("health_check", ["a", "b\nc"]),
    ("health_check", ["bash", "-c", "x"]), ("health_check", ["/usr/bin/env", "sh", "-ec", "x"]), ("health_check", ["a", 1]),
    ("test_commands", [["sh", "-c", "id"]]), ("test_commands", [["true"]] * 11),
    ("restart_argv", {"other": ["podman", "restart", "other"]}),
    ("restart_argv", {"api": ["podman", "restart", "other"]}),
    ("restart_argv", {"api": ["podman", "rm", "api"]}),
    ("restart_argv", {"api": ["systemctl", "restart", "api"]}),
    ("restart_argv", {"api": ["podman", "restart", "db", "api"]}),
    ("restart_argv", {"api": ["podman", "restart", "--x=$(id)", "api"]}),
    ("restart_argv", [["podman", "restart", "api"]]),
    ("recreate_argv", {"api": ["podman", "create", "{image}"]}),
    ("recreate_argv", {"api": ["docker", "run", "{image}"]}),
    ("recreate_argv", {"api": ["podman", "run", "fixed-image"]}),
    ("managed_services", ["--now"]), ("exec", ["id"]),
])
def test_unsafe_policy_values_are_rejected(tmp_path: Path, field: str, value: object) -> None:
    project = {"managed_services": ["api"], field: value}
    with pytest.raises(ValueError):
        _load(tmp_path, {"a": project})


def _guard(root: Path, *globs: str, deny_globs=(), deny_paths=()) -> PathGuard:
    project = ProjectPolicy("a", str(root), True, (), (), (), writable_paths=tuple(globs))
    return PathGuard(AccessPolicy({"a": project}, tuple(deny_globs), tuple(deny_paths)))


@pytest.mark.parametrize("path, allowed", [
    ("app/a.py", True), ("app/deep/er/a.py", True), ("conf/site.yml", True), ("conf/deep/site.yml", False),
    ("app", False), ("other/a.py", False), ("application/a.py", False), ("App/a.py", False), ("a.py", False),
])
def test_only_named_folders_are_writable(tmp_path: Path, path: str, allowed: bool) -> None:
    guard = _guard(tmp_path, "app/**", "conf/*.yml")
    if allowed:
        assert guard.resolve("a", path, for_write=True).endswith(os.path.normpath(path))
    else:
        with pytest.raises(AccessDenied) as error:
            guard.resolve("a", path, for_write=True)
        assert error.value.code == "not_writable"
    guard.resolve("a", path)  # Reading follows the older rules.


@pytest.mark.parametrize("name", [
    ".env", ".env.local", ".ENV", "prod.env", "server.key", "cert.pem", "app.db", "app.db-wal", "app.sqlite3", "x.sqlite-shm",
    "api.sock", "lw-vps-writer.service", "x.socket", "x.timer", "site.container", ".git/hooks/post-commit", ".git/config",
    ".ssh/authorized_keys", "authorized_keys", ".bashrc", "systemd/user/x.conf", ".npmrc", "api_token.txt", "id_ed25519",
])
def test_deny_rules_win_over_writable_paths(tmp_path: Path, name: str) -> None:
    with pytest.raises(AccessDenied) as error:
        _guard(tmp_path, "**").resolve("a", name, for_write=True)
    assert error.value.code == "denied_name"


def test_policy_deny_rules_win_over_writable_paths(tmp_path: Path) -> None:
    guard = _guard(tmp_path, "**", deny_globs=("*.lock",), deny_paths=(str(tmp_path / "vault"),))
    for path, code in (("a.lock", "denied_name"), ("vault/a.txt", "denied_path")):
        with pytest.raises(AccessDenied) as error:
            guard.resolve("a", path, for_write=True)
        assert error.value.code == code


def _policy(root: Path, *globs: str) -> AccessPolicy:
    return AccessPolicy({"a": ProjectPolicy("a", str(root), True, (), (), (), writable_paths=globs)})


def test_writer_refuses_a_policy_that_reaches_its_own_files(tmp_path: Path) -> None:
    root, state = tmp_path / "project", tmp_path / "state"
    root.mkdir(), state.mkdir()
    accepted = protected_policy(_policy(root, "**"), (str(state), str(tmp_path / "policy.json")))
    assert str(state) in accepted.deny_paths
    for project_root, protected in ((state, state), (tmp_path, state), (state / "inner", state)):
        project_root.mkdir(exist_ok=True)
        with pytest.raises(ValueError, match="protected location"):
            protected_policy(_policy(project_root, "**"), (str(protected),))
    with pytest.raises(ValueError, match="must list writable_paths"):
        protected_policy(_policy(root), (str(state),))
    with pytest.raises(ValueError, match="no readable root"):
        protected_policy(_policy(tmp_path / "missing", "**"), ())


@pytest.mark.skipif(os.name != "posix", reason="POSIX locations")
@pytest.mark.parametrize("root", ["/", "/etc", "/etc/ssh", "/usr/lib", "/run"])
def test_writer_refuses_system_locations(root: str) -> None:
    with pytest.raises(ValueError, match="protected location|no readable root"):
        protected_policy(_policy(Path(root), "**"), ())


def test_audit_head_and_prune_actor() -> None:
    from app.services.vps_access.audit import AuditLog

    log = AuditLog(sqlite3.connect(":memory:"), now=lambda: 5.0)
    assert log.head() == (0, "0" * 64)
    log.record(actor="a", tool="t", project_id="p", target="x", outcome="ok", detail={})
    log.record(actor="a", tool="t", project_id="p", target="x", outcome="ok", detail={})
    assert log.head()[0] == 2
    log.prune(older_than=0, keep_rows=1, actor="writer")
    assert log.db.execute("SELECT actor FROM vps_audit WHERE tool='audit.prune_checkpoint'").fetchone()[0] == "writer"
    assert log.verify_chain()
