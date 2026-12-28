from __future__ import annotations

import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.vps_access.service_actions import ServiceActions


OLD_IMAGE = "registry.example/team/app@sha256:" + "b" * 64
NEW_IMAGE = "registry.example/team/app@sha256:" + "a" * 64


class Policy:
    project_id = "demo"
    writable = True
    managed_services = ("api",)
    test_commands = ()
    recreate_argv = {"api": ["podman", "run", "--replace", "{image}"]}


class Guard:
    def __init__(self, root):
        self.policy = Policy()
        self.policy.root = str(root)

    def project(self, project_id):
        if project_id != "demo":
            raise ValueError("unknown project")
        return self.policy


class Audit:
    def __init__(self):
        self.rows = []

    def record(self, *, actor, tool, project_id, target, outcome, detail):
        self.rows.append({
            "actor": actor, "tool": tool, "project_id": project_id,
            "target": target, "outcome": outcome, "detail": detail,
        })


class Runner:
    def __init__(self, *, fail_new_health=False):
        self.calls = []
        self.fail_new_health = fail_new_health
        self.failed_once = False

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[:3] == ["podman", "inspect", "--format"]:
            if "{{range .RepoDigests}}" in argv[3]:
                return SimpleNamespace(returncode=0, stdout=OLD_IMAGE + "\n", stderr="")
            if "{{.State.Status}}" in argv[3]:
                if self.fail_new_health and not self.failed_once:
                    self.failed_once = True
                    return SimpleNamespace(returncode=0, stdout="exited\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="running\n", stderr="")
        if argv[:3] == ["systemctl", "--user", "is-active"]:
            return SimpleNamespace(returncode=0, stdout="active\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def fake_redactor(monkeypatch):
    module = types.ModuleType("app.services.vps_access.redaction")
    module.redact_text = lambda value: (value, 0)
    monkeypatch.setitem(sys.modules, module.__name__, module)


def make_service(tmp_path, monkeypatch, runner=None):
    fake_redactor(monkeypatch)
    db = sqlite3.connect(":memory:")
    audit = Audit()
    guard = Guard(tmp_path)
    runner = runner or Runner()
    return ServiceActions(db, guard, audit, runner=runner, now=lambda: 10.0), guard, audit, runner


def valid_approval(action_id):
    return {
        "approved_by": "reviewer",
        "decision_id": "decision-1",
        "approved_at": 11.0,
        "scope": f"vps.service.apply_approved_action:{action_id}",
    }


def test_image_tag_and_non_allowlisted_service_are_refused(tmp_path, monkeypatch):
    service, _, audit, _ = make_service(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="pinned"):
        service.prepare_action("operator", "demo", "api", "update_image", {
            "image": "registry.example/team/app:latest",
        })
    with pytest.raises(PermissionError, match="allowlisted"):
        service.prepare_action("operator", "demo", "worker", "restart", {})
    assert [row["outcome"] for row in audit.rows] == ["denied", "denied"]


def test_restart_uses_exact_argv_and_is_single_use(tmp_path, monkeypatch):
    service, _, audit, runner = make_service(tmp_path, monkeypatch)
    prepared = service.prepare_action("operator", "demo", "api", "restart", {})
    assert prepared["argv"] == {
        "commands": [["systemctl", "--user", "restart", "api"]],
        "health_probe_argv": ["systemctl", "--user", "is-active", "api"],
    }
    with pytest.raises(ValueError, match="approval_required"):
        service.apply_approved_action(prepared["action_id"], approval={})
    with pytest.raises(ValueError, match="scope_mismatch"):
        service.apply_approved_action(prepared["action_id"], approval={**valid_approval(prepared["action_id"]), "scope": "wrong"})
    result = service.apply_approved_action(prepared["action_id"], approval=valid_approval(prepared["action_id"]))
    assert result["state"] == "applied"
    assert runner.calls == [
        ["systemctl", "--user", "restart", "api"],
        ["systemctl", "--user", "is-active", "api"],
    ]
    with pytest.raises(ValueError, match="single-use"):
        service.apply_approved_action(prepared["action_id"], approval=valid_approval(prepared["action_id"]))
    assert audit.rows[-1]["outcome"] == "denied"


def test_pinned_image_records_exact_commands_and_previous_digest(tmp_path, monkeypatch):
    service, _, _, runner = make_service(tmp_path, monkeypatch)
    prepared = service.prepare_action("operator", "demo", "api", "update_image", {"image": NEW_IMAGE})
    assert prepared["recovery_plan"]["image"] == OLD_IMAGE
    assert prepared["argv"]["commands"] == [
        ["podman", "pull", NEW_IMAGE],
        ["podman", "run", "--replace", NEW_IMAGE],
    ]
    result = service.apply_approved_action(prepared["action_id"], approval=valid_approval(prepared["action_id"]))
    assert result["state"] == "applied"
    assert runner.calls == [
        ["podman", "inspect", "--format", "{{range .RepoDigests}}{{println .}}{{end}}", "api"],
        ["podman", "pull", NEW_IMAGE],
        ["podman", "run", "--replace", NEW_IMAGE],
        ["podman", "inspect", "--format", "{{.State.Status}}", "api"],
    ]


def test_failed_image_health_probe_recreates_previous_digest(tmp_path, monkeypatch):
    runner = Runner(fail_new_health=True)
    service, _, _, runner = make_service(tmp_path, monkeypatch, runner)
    prepared = service.prepare_action("operator", "demo", "api", "update_image", {"image": NEW_IMAGE})
    result = service.apply_approved_action(prepared["action_id"], approval=valid_approval(prepared["action_id"]))
    assert result["state"] == "failed"
    assert result["recovered"] is True
    assert runner.calls[-3:] == [
        ["podman", "pull", OLD_IMAGE],
        ["podman", "run", "--replace", OLD_IMAGE],
        ["podman", "inspect", "--format", "{{.State.Status}}", "api"],
    ]
