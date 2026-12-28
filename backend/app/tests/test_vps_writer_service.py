from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading

import pytest

from app.services.vps_access import patches as patches_module
from app.services.vps_access import project_files, writer_client
from app.services.vps_access.audit import AuditLog
from app.services.vps_access.wire import WireError
from app.tests.vps_writer_support import ACTOR, LINUX, Stack, sha

pytestmark = pytest.mark.skipif(not LINUX, reason="The writer runs on Linux only")


@pytest.fixture
def start(tmp_path):
    stacks = []

    def build(**options) -> Stack:
        stacks.append(Stack(tmp_path, **options))
        return stacks[-1]
    yield build
    for stack in stacks:
        stack.close()


@pytest.fixture
def stack(start):
    return start()


def test_edit_test_approve_promote_and_roll_back(stack) -> None:
    target = stack.root / "conf/main.py"
    target.chmod(0o640)
    prepared = stack.ok("patch.prepare", {"project": "site", "changes": [
        {"path": "conf/main.py", "expected_sha256": sha("value = 1\n"), "edits": [{"old_text": "= 1", "new_text": "= 2"}]},
        stack.change("conf/new/created.txt", "hello\n"),
    ]})
    assert "-value = 1\n+value = 2\n" in prepared["diff"]
    prepared_id = prepared["prepared_id"]
    tested = stack.ok("patch.test", {"prepared_id": prepared_id})
    assert tested["state"] == "tested_pass" and tested["evidence"]["network_isolated"] is True
    assert "syntax ok" in tested["evidence"]["commands"][0]["output"]
    assert target.read_text() == "value = 1\n" and os.listdir(stack.snapshots) == []

    promoted = stack.promote(prepared_id)
    assert promoted["state"] == "promoted"
    assert target.read_text() == "value = 2\n" and target.stat().st_mode & 0o777 == 0o640
    assert (stack.root / "conf/new/created.txt").read_text() == "hello\n"
    assert (stack.root / "conf/new").stat().st_mode & 0o777 == 0o755
    found = stack.ok("patch.get", {"patch_id": promoted["change_id"]})
    assert found["state"] == "promoted" and found["approved_by"] == "telegram:owner" and found["running"] is None

    change_id = promoted["change_id"]
    subject = stack.ok("approval.subject", {"operation": "patch.rollback", "target": change_id})["subject"]
    assert "-value = 2\n+value = 1\n" in subject["diff"]
    assert {item["change"] for item in subject["files"]} == {"restore", "delete"}
    approval = stack.approval("patch.rollback", change_id)
    assert stack.ok("patch.rollback", {"change_id": change_id, "approval": approval})["state"] == "rolled_back"
    assert target.read_text() == "value = 1\n" and target.stat().st_mode & 0o777 == 0o640
    assert not (stack.root / "conf/new").exists()
    assert not [name for _dir, _dirs, names in os.walk(stack.root) for name in names if name.startswith(".vps-patch-")]

    db = sqlite3.connect(stack.state / "writer.sqlite3")
    assert AuditLog(db).verify_chain()
    outcomes = [row[0] for row in db.execute("SELECT outcome FROM vps_audit WHERE tool='vps.patch.lifecycle' ORDER BY sequence")]
    assert outcomes == ["prepared", "tested_pass", "promoting", "promoted", "rolled_back"]
    assert "value = 2" not in db.execute("SELECT files_json FROM vps_patches").fetchone()[0]


def test_nothing_is_promoted_without_a_passing_test(stack) -> None:
    prepared_id = stack.ok("patch.prepare", {"project": "site", "changes": [stack.change(new="value = (\n")]})["prepared_id"]
    assert stack.refused("approval.subject", {"operation": "patch.promote", "target": prepared_id}) == "refused"
    assert stack.ok("patch.test", {"prepared_id": prepared_id})["state"] == "tested_fail"
    response = stack.raw("approval.subject", {"operation": "patch.promote", "target": prepared_id})
    assert response["message"] == "Patch tests must pass before promotion."


@pytest.mark.parametrize("changed, code", [
    ({"content_hash": "0" * 64}, "approval_content_changed"), ({"content_hash": ""}, "approval_content_changed"),
    ({"scope": "vps.patch.promote:vpsp_" + "0" * 24}, "approval_scope_mismatch"),
    ({"scope": "vps.patch.rollback"}, "approval_scope_mismatch"),
    ({"approved_by": ""}, "approval_required"), ({"decision_id": ""}, "approval_required"),
    ({"decision_id": ["x"]}, "approval_required"), ({"approved_at": "now"}, "approval_required"),
    ({"approved_at": True}, "approval_required"),
    ({"approved_by": "policy:approval-none"}, "approval_required"), ({"decision_id": "policy:x"}, "approval_required"),
    ({"approved_at": 1_000_000 - 901}, "approval_expired"), ({"approved_at": 1_000_000 + 61}, "approval_expired"),
])
def test_an_approval_that_does_not_fit_is_refused(stack, changed, code) -> None:
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id, **changed)
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) == code
    assert (stack.root / "conf/main.py").read_text() == "value = 1\n"


@pytest.mark.parametrize("approval", [None, {}, "yes", [], {"approved_by": "me"}])
def test_production_always_needs_an_approval(stack, approval) -> None:
    prepared_id = stack.tested()
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) == "approval_required"
    assert stack.refused("patch.promote", {"prepared_id": prepared_id}) == "approval_required"


def test_an_approval_works_once_and_only_for_its_own_patch(stack) -> None:
    first = stack.tested()
    second = stack.tested(stack.change("conf/extra.txt", "alpha\ngamma\n"))
    approval = stack.approval("patch.promote", first)
    assert stack.refused("patch.promote", {"prepared_id": second, "approval": approval}) == "approval_scope_mismatch"
    assert stack.ok("patch.promote", {"prepared_id": first, "approval": approval})["state"] == "promoted"
    # The same decision, dressed up for the second patch.
    copied = {**stack.approval("patch.promote", second), "decision_id": approval["decision_id"]}
    assert stack.refused("patch.promote", {"prepared_id": second, "approval": copied}) == "approval_already_used"
    assert stack.refused("patch.promote", {"prepared_id": first, "approval": approval}) == "approval_already_used"
    assert (stack.root / "conf/extra.txt").read_text() == "alpha\nbeta\n"


def test_expired_patch_is_refused(stack) -> None:
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    stack.clock.now += 24 * 3600
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": {**approval, "approved_at": stack.clock.now}}) == (
        "prepared_change_expired")
    assert stack.refused("approval.subject", {"operation": "patch.promote", "target": prepared_id}) == "refused"


def test_stale_base_between_approval_and_write(stack) -> None:
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    (stack.root / "conf/main.py").write_text("someone = 'else'\n")
    result = stack.ok("patch.promote", {"prepared_id": prepared_id, "approval": approval})
    assert result["state"] == "stale"
    assert (stack.root / "conf/main.py").read_text() == "someone = 'else'\n"
    assert stack.refused("approval.subject", {"operation": "patch.promote", "target": prepared_id}) == "refused"


def test_file_changed_after_the_last_check_is_not_overwritten(stack, monkeypatch) -> None:
    prepared_id = stack.tested(stack.change("conf/extra.txt", "new\n"), stack.change())
    approval = stack.approval("patch.promote", prepared_id)
    original = patches_module.replace_file

    def edited_in_between(root, relative, *args, **kwargs):
        if relative == "conf/main.py" and kwargs["expected"] == sha("value = 1\n"):
            (stack.root / relative).write_text("late = 'edit'\n")
        return original(root, relative, *args, **kwargs)

    monkeypatch.setattr(patches_module, "replace_file", edited_in_between)
    result = stack.ok("patch.promote", {"prepared_id": prepared_id, "approval": approval})
    assert result["state"] == "rolled_back" and result["reason"] == "StaleBaseError"
    assert (stack.root / "conf/main.py").read_text() == "late = 'edit'\n"
    assert (stack.root / "conf/extra.txt").read_text() == "alpha\nbeta\n"


@pytest.mark.parametrize("path, code", [
    ("../escape.txt", "outside_root"), ("conf/../../escape.txt", "outside_root"), ("/etc/passwd", "outside_root"),
    ("conf\\..\\..\\x", "outside_root"), ("private.txt", "not_writable"), ("conf", "not_writable"), ("", "outside_root"),
    ("conf/.env", "denied_name"), ("conf/x.sqlite3", "denied_name"), ("conf/a.service", "denied_name"),
    ("conf/a\x00b", "refused"), ("conf/a\nb", "refused"), ("conf/a\u202eb", "refused"),
])
def test_paths_outside_the_writable_folders_are_refused(stack, path, code) -> None:
    change = {"path": path, "expected_sha256": "absent", "new_content": "x\n"}
    assert stack.refused("patch.prepare", {"project": "site", "changes": [change]}) == code


def test_links_that_leave_the_project_are_refused(stack, tmp_path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("victim\n")
    (stack.root / "conf/out").symlink_to(outside)
    (stack.root / "conf/file-link").symlink_to(outside / "victim.txt")
    os.link(outside / "victim.txt", stack.root / "conf/hard.txt")
    for path, code in (("conf/out/victim.txt", "symlink_escape"), ("conf/file-link", "symlink_escape"), ("conf/hard.txt", "hardlink")):
        change = {"path": path, "expected_sha256": sha("victim\n"), "new_content": "x\n"}
        assert stack.refused("patch.prepare", {"project": "site", "changes": [change]}) == code
    (stack.root / "conf/inner").symlink_to(stack.root / "private.txt")
    change = {"path": "conf/inner", "expected_sha256": sha("outside the writable folders\n"), "new_content": "x\n"}
    assert stack.refused("patch.prepare", {"project": "site", "changes": [change]}) == "not_writable"


@pytest.mark.parametrize("swap", ["folder", "file", "hardlink"])
def test_link_swapped_in_after_approval(stack, tmp_path, swap) -> None:
    (stack.root / "conf/sub").mkdir()
    (stack.root / "conf/sub/a.txt").write_text("same\n")
    prepared_id = stack.tested(stack.change("conf/sub/a.txt", "changed\n"))
    approval = stack.approval("patch.promote", prepared_id)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("same\n")  # Same content, so only the link check can stop it.
    target = stack.root / "conf/sub/a.txt"
    target.unlink()
    if swap == "folder":
        (stack.root / "conf/sub").rmdir()
        (stack.root / "conf/sub").symlink_to(outside)
    elif swap == "file":
        target.symlink_to(outside / "a.txt")
    else:
        os.link(outside / "a.txt", target)
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) in {"symlink_escape", "hardlink"}
    assert (outside / "a.txt").read_text() == "same\n"


def test_folder_swapped_between_the_check_and_the_write(stack, tmp_path, monkeypatch) -> None:
    (stack.root / "conf/sub").mkdir()
    (stack.root / "conf/sub/a.txt").write_text("same\n")
    prepared_id = stack.tested(stack.change("conf/sub/a.txt", "changed\n"))
    approval = stack.approval("patch.promote", prepared_id)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("same\n")
    original = patches_module.replace_file
    swapped = []

    def swap_first(*args, **kwargs):
        if not swapped:
            swapped.append(True)
            os.rename(stack.root / "conf/sub", stack.root / "conf/moved")
            (stack.root / "conf/sub").symlink_to(outside)
        return original(*args, **kwargs)

    monkeypatch.setattr(patches_module, "replace_file", swap_first)
    result = stack.ok("patch.promote", {"prepared_id": prepared_id, "approval": approval})
    assert swapped and result["state"] == "rejected"
    assert (outside / "a.txt").read_text() == "same\n" and os.listdir(outside) == ["a.txt"]


def test_folder_swapped_while_its_file_is_written(tmp_path, monkeypatch) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    (root / "sub").mkdir(parents=True), outside.mkdir()
    (root / "sub/a.txt").write_text("old")
    (outside / "a.txt").write_text("old")
    original = project_files.os.replace

    def swap(source, target):
        os.rename(root / "sub", root / "moved")
        (root / "sub").symlink_to(outside)
        return original(source, target)

    monkeypatch.setattr(project_files.os, "replace", swap)
    project_files.replace_file(str(root), "sub/a.txt", b"new", 0o644, expected=sha("old"), maximum=1000)
    assert (outside / "a.txt").read_text() == "old" and (root / "moved/a.txt").read_text() == "new"


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="Changing a file's owner needs root")
def test_files_of_another_account_are_refused(stack) -> None:
    os.chown(stack.root / "conf/main.py", 12345, 12345)
    assert stack.refused("patch.prepare", {"project": "site", "changes": [stack.change()]}) == "refused"


@pytest.mark.parametrize("args", [
    {"project": "site", "changes": [], "command": "id"}, {"project": "site", "changes": [], "argv": ["id"]},
    {"project": "site", "changes": [], "Test_Commands": [["id"]]}, {"project": "site", "changes": [], "shell": True},
])
def test_a_request_that_contains_a_command_is_refused(stack, args) -> None:
    assert stack.refused("patch.prepare", args) == "command_not_allowed"


HOSTILE = ["$(id)", "`id`", "; id", "| id", "&& id", "a\nid", "--help", "-rf", "../../x", "%00", "{image}", "x" * 300, "", 7, None, {}]


@pytest.mark.parametrize("value", HOSTILE)
def test_injection_in_every_text_field_runs_nothing(stack, value) -> None:
    fields = [
        ("patch.prepare", {"project": value, "changes": [stack.change()]}),
        ("patch.prepare", {"project": "site", "changes": [{**stack.change(), "expected_sha256": value}]}),
        ("patch.prepare", {"project": "site", "changes": value}),
        ("patch.test", {"prepared_id": value}), ("patch.get", {"patch_id": value}), ("patch.promote", {"prepared_id": value}),
        ("patch.rollback", {"change_id": value}), ("patch.list", {"limit": str(value)}),
        ("approval.subject", {"operation": value, "target": value}),
        ("service.prepare_action", {"project": "site", "service": value, "action": "restart"}),
        ("service.prepare_action", {"project": "site", "service": "site-api", "action": value}),
        ("service.prepare_action", {"project": "site", "service": "site-web", "action": "update_image", "params": {"image": value}}),
        ("service.prepare_action", {"project": "site", "service": "site-api", "action": "restart", "params": {"argv": value}}),
        ("service.apply_approved_action", {"action_id": value}), ("service.get_action", {"action_id": value}),
    ]
    for operation, args in fields:
        stack.refused(operation, args)
    assert stack.manager.calls == []


def test_an_injection_inside_file_content_is_only_text(stack) -> None:
    prepared_id = stack.tested(stack.change("conf/extra.txt", "$(touch /tmp/never) `id`\n"))
    assert stack.promote(prepared_id)["state"] == "promoted"
    assert (stack.root / "conf/extra.txt").read_text() == "$(touch /tmp/never) `id`\n"


@pytest.mark.parametrize("change, text", [
    ({"edits": [{"old_text": "missing", "new_text": "x"}]}, "exactly once"),
    ({"edits": [{"old_text": "a", "new_text": "x"}]}, "exactly once"),
    ({"edits": []}, "1 to 100"), ({"edits": [{"old_text": "", "new_text": "x"}]}, "non-empty"),
    ({"edits": [{"old_text": "beta", "new_text": "x", "cmd": "id"}]}, "non-empty"),
    ({"edits": [{"old_text": "beta", "new_text": "x"}], "new_content": "y"}, "new_content or edits"),
    ({}, "new_content or edits"), ({"new_content": "alpha\nbeta\n"}, "does not modify"),
    ({"new_content": "key: [REDACTED:key]\n"}, "hidden values"),
    ({"new_content": "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n"}, "private key"),
    ({"new_content": "a\x00b"}, "NUL"), ({"new_content": "x" * (512 * 1024 + 1)}, "512 KiB"), ({"new_content": "x", "mode": "777"}, "unknown field"),
])
def test_changes_that_could_mislead_or_destroy_are_refused(stack, change, text) -> None:
    response = stack.raw("patch.prepare", {"project": "site", "changes": [
        {"path": "conf/extra.txt", "expected_sha256": sha("alpha\nbeta\n"), **change}]})
    assert response["code"] == "refused" and text in response["message"]


def test_a_person_sees_hidden_values_and_control_characters(stack) -> None:
    prepared = stack.ok("patch.prepare", {"project": "site", "changes": [stack.change(
        "conf/extra.txt", "alpha\npassword = 'hunter22'\nnice\u202eevil\x1b[2J\n")]})
    assert "hunter22" not in prepared["diff"] and prepared["hidden_values"] == [{"path": "conf/extra.txt", "line": 2}]
    assert "nice<U+202E>evil<U+001B>[2J" in prepared["diff"]
    stack.ok("patch.test", {"prepared_id": prepared["prepared_id"]})
    subject = stack.ok("approval.subject", {"operation": "patch.promote", "target": prepared["prepared_id"]})["subject"]
    assert subject["hidden_values"] == prepared["hidden_values"]


def _count_writes(stack, monkeypatch, fail_on):
    calls = []
    original = patches_module.replace_file

    def write(root, relative, data, *args, **kwargs):
        calls.append(relative)
        if len(calls) == fail_on:
            raise KeyboardInterrupt  # Stands for the process being killed at this point.
        return original(root, relative, data, *args, **kwargs)
    monkeypatch.setattr(patches_module, "replace_file", write)
    return original


@pytest.mark.parametrize("fail_on, extra", [(1, "alpha\nbeta\n"), (2, "alpha\nbeta\n")])
def test_crash_during_promotion_is_undone_at_the_next_start(stack, monkeypatch, fail_on, extra) -> None:
    prepared_id = stack.tested(stack.change("conf/extra.txt", "new\n"), stack.change())
    approval = stack.approval("patch.promote", prepared_id)
    original = _count_writes(stack, monkeypatch, fail_on)
    with stack.writer.session() as (_db, _audit, patches, _actions), pytest.raises(KeyboardInterrupt):
        patches.promote(prepared_id, approval=approval)
    monkeypatch.setattr(patches_module, "replace_file", original)
    (stack.root / "conf/.vps-patch-dead").write_text("partial")
    (stack.snapshots / prepared_id).mkdir()
    assert stack.ok("patch.get", {"patch_id": prepared_id})["state"] == "approved"

    stack.writer = stack.start_writer()
    assert stack.ok("patch.get", {"patch_id": prepared_id})["state"] == "rolled_back"
    assert (stack.root / "conf/extra.txt").read_text() == extra
    assert (stack.root / "conf/main.py").read_text() == "value = 1\n"
    assert not (stack.root / "conf/.vps-patch-dead").exists() and os.listdir(stack.snapshots) == []


def test_crash_followed_by_an_outside_edit_asks_for_attention(stack, monkeypatch) -> None:
    prepared_id = stack.tested(stack.change("conf/extra.txt", "new\n"), stack.change())
    approval = stack.approval("patch.promote", prepared_id)
    original = _count_writes(stack, monkeypatch, 2)
    with stack.writer.session() as (_db, _audit, patches, _actions), pytest.raises(KeyboardInterrupt):
        patches.promote(prepared_id, approval=approval)
    monkeypatch.setattr(patches_module, "replace_file", original)
    (stack.root / "conf/extra.txt").write_text("edited by hand\n")
    stack.writer = stack.start_writer()
    found = stack.ok("patch.get", {"patch_id": prepared_id})
    assert found["state"] == "needs_attention"
    assert (stack.root / "conf/extra.txt").read_text() == "edited by hand\n"
    # Once the outside edit is gone, the same change can still be rolled back.
    (stack.root / "conf/extra.txt").write_text("new\n")
    approval = stack.approval("patch.rollback", found["change_id"])
    assert stack.ok("patch.rollback", {"change_id": found["change_id"], "approval": approval})["state"] == "rolled_back"
    assert (stack.root / "conf/extra.txt").read_text() == "alpha\nbeta\n"


def test_failed_undo_is_never_reported_as_clean(stack, monkeypatch) -> None:
    prepared_id = stack.tested(stack.change("conf/extra.txt", "new\n"), stack.change())
    original, calls = patches_module.replace_file, []

    def broken_after_the_first(*args, **kwargs):
        calls.append(args[1])
        if len(calls) > 1:
            raise OSError("disk full")
        return original(*args, **kwargs)
    monkeypatch.setattr(patches_module, "replace_file", broken_after_the_first)
    assert stack.promote(prepared_id)["state"] == "needs_attention"


def test_failure_after_the_file_is_in_place_still_puts_the_old_one_back(stack, monkeypatch) -> None:
    prepared_id = stack.tested()
    original, calls = project_files.sync_folder, []

    def failing(folder):
        calls.append(folder)
        if len(calls) == 1:
            raise OSError("cannot sync")
        return original(folder)
    monkeypatch.setattr(project_files, "sync_folder", failing)
    assert stack.promote(prepared_id)["state"] == "rolled_back"
    assert (stack.root / "conf/main.py").read_text() == "value = 1\n"


@pytest.mark.parametrize("check, state", [
    (["python3", "-c", "raise SystemExit(0)"], "promoted"), (["python3", "-c", "raise SystemExit(3)"], "rolled_back"),
    (["/no/such/program"], "rolled_back"),
])
def test_health_check_decides_whether_the_change_stays(start, check, state) -> None:
    stack = start(health_check=check)
    result = stack.promote(stack.tested())
    assert result["state"] == state
    assert (stack.root / "conf/main.py").read_text() == ("value = 2\n" if state == "promoted" else "value = 1\n")


def test_health_check_that_cannot_reach_the_sandbox_rolls_back(start) -> None:
    stack = start(health_check=["python3", "-c", "pass"])
    prepared_id = stack.tested()
    os.unlink(stack.path("sandbox"))
    result = stack.promote(prepared_id)
    assert result["state"] == "rolled_back" and result["health_check"]["error"] == "sandbox_unavailable"
    assert (stack.root / "conf/main.py").read_text() == "value = 1\n"


def test_tests_do_not_count_without_network_isolation(start) -> None:
    stack = start(isolated=False)
    prepared_id = stack.ok("patch.prepare", {"project": "site", "changes": [stack.change()]})["prepared_id"]
    tested = stack.ok("patch.test", {"prepared_id": prepared_id})
    assert tested["state"] == "tested_fail" and tested["evidence"]["error"] == "sandbox_not_isolated"
    assert tested["evidence"]["network_isolated"] is False


def test_staging_policy_can_skip_the_approval(start) -> None:
    stack = start(environment="staging", approval="none")
    prepared_id = stack.tested()
    subject = stack.ok("approval.subject", {"operation": "patch.promote", "target": prepared_id})["subject"]
    assert subject["approval"] == "not_required"
    promoted = stack.ok("patch.promote", {"prepared_id": prepared_id})
    assert promoted["state"] == "promoted"
    assert stack.ok("patch.get", {"patch_id": prepared_id})["approved_by"] == "policy:approval-none"
    assert stack.ok("patch.rollback", {"change_id": promoted["change_id"]})["state"] == "rolled_back"


def test_signed_approvals_need_the_key(start) -> None:
    from app.services.vps_access.approvals import sign_receipt

    key = b"k" * 32
    stack = start(key=key)
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    signed = {name: approval[name] for name in ("scope", "content_hash", "decision_id", "approved_by", "approved_at")}
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) == "signed_approval_required"
    for signature in (sign_receipt(b"x" * 32, **signed), sign_receipt(key, **{**signed, "decision_id": "other"}), "ü"):
        assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": {**approval, "signature": signature}}) == (
            "approval_signature_invalid")
    good = {**approval, "signature": sign_receipt(key, **signed)}
    assert stack.ok("patch.promote", {"prepared_id": prepared_id, "approval": good})["state"] == "promoted"


def test_policy_changed_after_the_test_needs_a_new_test(stack) -> None:
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    stack.document["projects"]["site"]["test_commands"] = [["python3", "-c", "pass"]]
    stack.policy_file.write_text(json.dumps(stack.document))
    from app.services.vps_access.policy import load_policy
    stack.policy = load_policy(str(stack.policy_file))
    stack.writer = stack.start_writer()
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) == "refused"


def test_tests_run_on_a_copy_without_secrets_links_or_data(start, tmp_path) -> None:
    listing = ["python3", "-c", "import os; print(sorted(os.path.relpath(os.path.join(d, f), '.') for d, _, n in os.walk('.') for f in n));"
                                "open('conf/main.py', 'w').write('broken by the test')"]
    stack = start(test_commands=[listing], data_dirs=["uploads"])
    (tmp_path / "far.txt").write_text("far")
    for name in (".env", "conf/app.sqlite3", "conf/api.key", "uploads/x.txt"):
        (stack.root / name).parent.mkdir(exist_ok=True)
        (stack.root / name).write_text("private")
    (stack.root / "link").symlink_to(tmp_path / "far.txt")
    os.link(tmp_path / "far.txt", stack.root / "hard.txt")
    prepared_id = stack.ok("patch.prepare", {"project": "site", "changes": [stack.change()]})["prepared_id"]
    evidence = stack.ok("patch.test", {"prepared_id": prepared_id})["evidence"]
    assert evidence["commands"][0]["output"].strip() == "['conf/extra.txt', 'conf/main.py', 'private.txt']"
    assert evidence["snapshot"]["skipped_hardlinks"] == 1
    assert (stack.root / "conf/main.py").read_text() == "value = 1\n"


def test_large_projects_are_not_copied_without_limit(stack) -> None:
    stack.writer.max_snapshot_bytes = 10
    prepared_id = stack.ok("patch.prepare", {"project": "site", "changes": [stack.change()]})["prepared_id"]
    response = stack.raw("patch.test", {"prepared_id": prepared_id})
    assert response["code"] == "refused" and "data_dirs" in response["message"]
    assert os.listdir(stack.snapshots) == []


def test_only_one_file_change_runs_at_a_time(stack) -> None:
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    with stack.writer._alone(stack.writer._files_lock, prepared_id, "patch.test"):
        assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) == "busy"
        assert stack.ok("patch.get", {"patch_id": prepared_id})["running"] == "patch.test"
    assert stack.ok("patch.promote", {"prepared_id": prepared_id, "approval": approval})["state"] == "promoted"


def test_parallel_use_of_one_approval_promotes_once(stack) -> None:
    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(stack.raw(
        "patch.promote", {"prepared_id": prepared_id, "approval": approval}))) for _ in range(4)]
    [item.start() for item in threads], [item.join() for item in threads]
    assert len([item for item in answers if item["ok"] and item["data"]["state"] == "promoted"]) == 1


def test_list_describes_what_is_allowed(stack) -> None:
    stack.tested()
    found = stack.ok("patch.list", {"project": "site"})
    assert found["patches"][0]["paths"] == ["conf/main.py"]
    assert found["projects"][0]["writable_paths"] == ["conf/**", "docs/*.md"] and found["projects"][0]["human_approval"] is True
    assert stack.refused("patch.list", {"project": "other"}) == "unknown_project"


# ---- socket boundary ----------------------------------------------------------------------------------------------

def test_wrong_account_gets_no_answer(stack) -> None:
    stack.writer.allow_peer_uids = {os.getuid() + 1}
    with pytest.raises(WireError) as error:
        stack.raw("patch.list", {})
    assert error.value.code in {"connection_closed", "writer_unavailable"}


def _send(stack, payload: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(stack.path("writer"))
        try:
            connection.sendall(payload)
            return connection.recv(65536)
        except (BrokenPipeError, ConnectionResetError):
            return b""


def test_oversized_and_malformed_requests(stack) -> None:
    with pytest.raises(WireError) as error:
        stack.raw("patch.prepare", {"project": "site", "changes": [{"path": "conf/a", "new_content": "x" * 3_000_000}]})
    assert error.value.code == "request_too_large"
    assert _send(stack, b"x" * (2 * 1024 * 1024 + 10) + b"\n") in {b"", b'{"v":1,"id":"","ok":false,"code":"request_too_large"}\n'}
    for payload in (b"{}\n", b"[]\n", b"\xff\xfe\n", b"null\n", b"[" * 100_000 + b"\n", b'{"v":2,"id":"a","op":"patch.list","actor":{},"args":{}}\n',
                    b'{"v":1,"id":"a","op":"patch.list","actor":{"client_id":"a"},"args":{}}\n'):
        assert json.loads(_send(stack, payload))["code"] == "invalid_request"
    assert json.loads(_send(stack, json.dumps({"v": 1, "id": "a", "op": "exec", "actor": ACTOR, "args": {}}).encode() + b"\n"))[
        "code"] == "unknown_operation"
    assert stack.ok("patch.list", {})["patches"] == []


def test_rate_limit(stack) -> None:
    codes = [writer_client.request(stack.path("writer"), "patch.list", ACTOR, {})["code"] for _ in range(61)]
    assert codes[:60] == ["ok"] * 60 and codes[60] == "rate_limited"


def test_a_failed_audit_write_hides_the_result_but_stops_new_changes(stack, monkeypatch) -> None:
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk full")

    prepared_id = stack.tested()
    approval = stack.approval("patch.promote", prepared_id)
    monkeypatch.setattr(AuditLog, "record", broken)
    assert stack.refused("patch.promote", {"prepared_id": prepared_id, "approval": approval}) == "audit_failed"
    assert (stack.root / "conf/main.py").read_text() == "value = 1\n"


def test_the_writer_never_starts_a_program(stack, monkeypatch) -> None:
    import subprocess

    prepared_id = stack.tested()
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: pytest.fail("the writer started a program"))
    assert stack.promote(prepared_id)["state"] == "promoted"
