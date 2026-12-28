from __future__ import annotations

import fnmatch
import hashlib
import sqlite3
import sys
import types
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from app.services.vps_access.patches import PatchService


class AccessDenied(Exception):
    code = "denied_file"


class Policy:
    def __init__(self, root, *, writable=True, test_commands=(("test",),), health_check=None):
        self.project_id = "demo"
        self.root = str(root)
        self.writable = writable
        self.managed_services = ()
        self.test_commands = test_commands
        self.health_check = health_check


class Guard:
    def __init__(self, root, **policy_args):
        self._project = Policy(root, **policy_args)
        self.policy = SimpleNamespace(deny_globs=(".env", "*.key"), data_dirs=("data",))
        self.denied = set()

    def project(self, project_id):
        if project_id != "demo":
            raise AccessDenied("unknown")
        return self._project

    def resolve(self, project_id, rel_path, *, for_write=False):
        if rel_path in self.denied:
            raise AccessDenied(rel_path)
        posix, windows = PurePosixPath(rel_path), PureWindowsPath(rel_path)
        if not rel_path or "\x00" in rel_path or posix.is_absolute() or windows.is_absolute() or ".." in posix.parts:
            raise AccessDenied(rel_path)
        root = Path(self.project(project_id).root).resolve()
        target = (root / Path(*posix.parts)).resolve(strict=False)
        if not target.is_relative_to(root):
            raise AccessDenied(rel_path)
        if for_write and target.exists() and target.is_file() and target.stat().st_nlink > 1:
            raise AccessDenied(rel_path)
        return str(target)


class Audit:
    def __init__(self):
        self.rows = []

    def record(self, *, actor, tool, project_id, target, outcome, detail):
        self.rows.append({
            "actor": actor, "tool": tool, "project_id": project_id,
            "target": target, "outcome": outcome, "detail": detail,
        })


class Runner:
    def __init__(self, *, test_code=0, health_code=0, output="ok"):
        self.test_code, self.health_code, self.output = test_code, health_code, output
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv == ["test"]:
            assert not (Path(kwargs["cwd"]) / "data").exists()
            return SimpleNamespace(returncode=self.test_code, stdout=self.output, stderr="")
        if argv == ["health"]:
            return SimpleNamespace(returncode=self.health_code, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def fake_redactor(monkeypatch):
    module = types.ModuleType("app.services.vps_access.redaction")

    def redact_text(value):
        count = value.count("secret=")
        return value.replace("secret=", "masked="), count

    module.redact_text = redact_text
    monkeypatch.setitem(sys.modules, module.__name__, module)


def make_service(tmp_path, monkeypatch, *, runner=None, health_check=None):
    fake_redactor(monkeypatch)
    root = tmp_path / "project"
    root.mkdir()
    (root / "data").mkdir()
    (root / "data" / "private.txt").write_text("do not copy", encoding="utf-8")
    runner = runner or Runner()
    audit = Audit()
    guard = Guard(root, health_check=health_check)
    db = sqlite3.connect(":memory:")
    service = PatchService(db, guard, audit, runner=runner, workdir_root=tmp_path / "isolated", now=lambda: 10.0)
    return service, guard, audit, runner, db, root


def patch_change(path, old, new):
    return {
        "path": path,
        "expected_sha256": hashlib.sha256(old).hexdigest() if old is not None else "absent",
        "new_content": new,
    }


def approval(scope):
    return {"approved_by": "reviewer", "decision_id": "decision-1", "approved_at": 11.0, "scope": scope}


def test_prepare_test_promote_and_rollback_preserves_bytes_and_mode(tmp_path, monkeypatch):
    service, guard, audit, runner, _, root = make_service(tmp_path, monkeypatch)
    target = root / "app.txt"
    target.write_bytes(b"old\n")
    target.chmod(0o640)

    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"old\n", "new\n")])
    assert prepared["state"] == "prepared"
    assert prepared["files"][0]["base_sha256"] == hashlib.sha256(b"old\n").hexdigest()
    assert "old" in prepared["diff"]
    tested = service.test(prepared["prepared_id"])
    assert tested["state"] == "tested_pass"
    assert runner.calls[0][1]["cwd"] == str(tmp_path / "isolated" / prepared["prepared_id"])
    assert runner.calls[0][1]["env"] == {
        "PATH": runner.calls[0][1]["env"]["PATH"],
        "HOME": runner.calls[0][1]["cwd"],
        "LANG": runner.calls[0][1]["env"]["LANG"],
    }
    assert not (tmp_path / "isolated" / prepared["prepared_id"]).exists()

    promoted = service.promote(prepared["prepared_id"], approval=approval(
        f"vps.patch.promote:{prepared['prepared_id']}"))
    assert promoted["state"] == "promoted"
    assert target.read_bytes() == b"new\n"
    if sys.platform.startswith("linux"):
        assert target.stat().st_mode & 0o777 == 0o640

    restored = service.rollback(promoted["change_id"], approval=approval(
        f"vps.patch.rollback:{promoted['change_id']}"))
    assert restored["state"] == "rolled_back"
    assert target.read_bytes() == b"old\n"
    if sys.platform.startswith("linux"):
        assert target.stat().st_mode & 0o777 == 0o640
    assert [row["outcome"] for row in audit.rows if row["outcome"] in {
        "prepared", "tested_pass", "promoted", "rolled_back"
    }] == ["prepared", "tested_pass", "promoted", "rolled_back"]


def test_stale_base_before_prepare_and_between_test_and_promote(tmp_path, monkeypatch):
    service, _, _, _, _, root = make_service(tmp_path, monkeypatch)
    target = root / "app.txt"
    target.write_text("base", encoding="utf-8")

    stale = service.prepare("operator", "demo", [{
        "path": "app.txt", "expected_sha256": "0" * 64, "new_content": "bad",
    }])
    assert stale["state"] == "stale" and stale["error"] == "stale_base"

    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"base", "proposed")])
    assert service.test(prepared["prepared_id"])["state"] == "tested_pass"
    target.write_text("external edit", encoding="utf-8")
    result = service.promote(prepared["prepared_id"], approval=approval(
        f"vps.patch.promote:{prepared['prepared_id']}"))
    assert result == {"prepared_id": prepared["prepared_id"], "state": "stale", "error": "stale_base"}
    assert target.read_text(encoding="utf-8") == "external edit"


def test_failing_test_blocks_promotion(tmp_path, monkeypatch):
    service, _, _, _, _, root = make_service(tmp_path, monkeypatch, runner=Runner(test_code=1))
    target = root / "app.txt"
    target.write_text("old", encoding="utf-8")
    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"old", "new")])
    assert service.test(prepared["prepared_id"])["state"] == "tested_fail"
    with pytest.raises(ValueError, match="tests must pass"):
        service.promote(prepared["prepared_id"], approval=approval(
            f"vps.patch.promote:{prepared['prepared_id']}"))
    assert target.read_text(encoding="utf-8") == "old"


def test_missing_and_wrong_scope_approval_do_not_apply_patch(tmp_path, monkeypatch):
    service, _, _, _, _, root = make_service(tmp_path, monkeypatch)
    target = root / "app.txt"
    target.write_text("old", encoding="utf-8")
    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"old", "new")])
    service.test(prepared["prepared_id"])
    with pytest.raises(ValueError, match="approval_required"):
        service.promote(prepared["prepared_id"], approval={})
    with pytest.raises(ValueError, match="scope_mismatch"):
        service.promote(prepared["prepared_id"], approval=approval("wrong"))
    assert target.read_text(encoding="utf-8") == "old"
    assert service.promote(prepared["prepared_id"], approval=approval(
        f"vps.patch.promote:{prepared['prepared_id']}"))["state"] == "promoted"


def test_mid_promotion_replace_failure_restores_first_file(tmp_path, monkeypatch):
    service, _, _, _, _, root = make_service(tmp_path, monkeypatch)
    first, second = root / "a.txt", root / "b.txt"
    first.write_text("old-a", encoding="utf-8")
    second.write_text("old-b", encoding="utf-8")
    prepared = service.prepare("operator", "demo", [
        patch_change("a.txt", b"old-a", "new-a"),
        patch_change("b.txt", b"old-b", "new-b"),
    ])
    service.test(prepared["prepared_id"])
    import app.services.vps_access.patches as module
    original = module.os.replace
    calls = 0

    def fail_second(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated replace failure")
        return original(source, destination)

    monkeypatch.setattr(module.os, "replace", fail_second)
    result = service.promote(prepared["prepared_id"], approval=approval(
        f"vps.patch.promote:{prepared['prepared_id']}"))
    assert result["state"] == "rolled_back"
    assert first.read_text(encoding="utf-8") == "old-a"
    assert second.read_text(encoding="utf-8") == "old-b"


def test_health_check_failure_automatically_rolls_back(tmp_path, monkeypatch):
    service, _, _, _, _, root = make_service(
        tmp_path, monkeypatch, runner=Runner(health_code=1), health_check=("health",))
    target = root / "app.txt"
    target.write_text("old", encoding="utf-8")
    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"old", "new")])
    service.test(prepared["prepared_id"])
    result = service.promote(prepared["prepared_id"], approval=approval(
        f"vps.patch.promote:{prepared['prepared_id']}"))
    assert result["state"] == "rolled_back" and result["error"] == "health_check_failed"
    assert target.read_text(encoding="utf-8") == "old"


def test_guard_denial_is_audited_and_display_diff_is_redacted(tmp_path, monkeypatch):
    service, guard, audit, _, _, root = make_service(tmp_path, monkeypatch)
    target = root / "app.txt"
    target.write_text("secret=before\n", encoding="utf-8")
    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"secret=before\n", "secret=after\n")])
    assert "secret=after" not in prepared["diff"]
    assert "secret=after" not in repr(audit.rows)
    guard.denied.add("blocked.txt")
    with pytest.raises(AccessDenied):
        service.prepare("operator", "demo", [{
            "path": "blocked.txt", "expected_sha256": "absent", "new_content": "x",
        }])
    assert audit.rows[-1]["outcome"] == "denied"


def test_absent_file_is_created_and_removed_by_rollback(tmp_path, monkeypatch):
    service, _, _, _, _, root = make_service(tmp_path, monkeypatch)
    target = root / "nested" / "new.txt"
    prepared = service.prepare("operator", "demo", [patch_change("nested/new.txt", None, "new file\n")])
    assert prepared["state"] == "prepared"
    assert service.test(prepared["prepared_id"])["state"] == "tested_pass"
    promoted = service.promote(prepared["prepared_id"], approval=approval(
        f"vps.patch.promote:{prepared['prepared_id']}"))
    assert target.read_text(encoding="utf-8") == "new file\n"
    service.rollback(promoted["change_id"], approval=approval(
        f"vps.patch.rollback:{promoted['change_id']}"))
    assert not target.exists()
    assert not target.parent.exists()


def test_test_command_output_is_redacted_and_capped(tmp_path, monkeypatch):
    secret = "secret=token-value"
    service, _, audit, _, _, root = make_service(
        tmp_path, monkeypatch, runner=Runner(output=secret + "x" * 70000))
    target = root / "app.txt"
    target.write_text("old", encoding="utf-8")
    prepared = service.prepare("operator", "demo", [patch_change("app.txt", b"old", "new")])
    tested = service.test(prepared["prepared_id"])
    output = tested["evidence"]["commands"][0]["output"]
    assert secret not in output
    assert len(output.encode("utf-8")) <= 64 * 1024
    assert tested["evidence"]["commands"][0]["output_truncated"] is True
    assert secret not in repr(audit.rows)
