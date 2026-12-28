"""Service actions through the real writer and action unit; only systemctl and podman are replaced."""
from __future__ import annotations

import os
import sqlite3

import pytest

from app.services.vps_access.approvals import sign_receipt
from app.services.vps_access.audit import AuditLog
from app.services.vps_access.guard import AccessDenied
from app.tests.vps_writer_support import LINUX, NEW_IMAGE, OLD_IMAGE, Stack

pytestmark = pytest.mark.skipif(not LINUX, reason="The writer runs on Linux only")
RESTART = ["systemctl", "--user", "restart", "site-api"]
ACTIVE = ["systemctl", "--user", "is-active", "site-api"]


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


def _prepare(stack, service="site-api", action="restart", **params) -> str:
    return stack.ok("service.prepare_action", {"project": "site", "service": service, "action": action,
                                               "params": params})["action_id"]


def _apply(stack, action_id: str, **changed) -> dict:
    return stack.ok("service.apply_approved_action", {
        "action_id": action_id, "approval": stack.approval("service.apply_approved_action", action_id, **changed)})


def test_restart_runs_only_after_the_approval_and_only_from_the_policy(stack) -> None:
    change_id = stack.promote(stack.tested())["change_id"]
    action_id = _prepare(stack)
    subject = stack.ok("approval.subject", {"operation": "service.apply_approved_action", "target": action_id})["subject"]
    assert subject["commands"] == [RESTART] and subject["health_probe_argv"] == ACTIVE
    assert subject["recovery_commands"] == [["systemctl", "--user", "reset-failed", "site-api"], RESTART]
    assert subject["last_change_id"] == change_id and subject["environment"] == "production"
    assert stack.manager.calls == []
    assert stack.refused("service.apply_approved_action", {"action_id": action_id}) == "approval_required"
    assert stack.manager.calls == []

    result = _apply(stack, action_id)
    assert result["state"] == "applied" and result["recovered"] is False
    assert stack.manager.calls == [RESTART, ACTIVE]
    found = stack.ok("service.get_action", {"action_id": action_id})
    assert found["state"] == "applied" and found["approved_by"] == "telegram:owner"
    assert AuditLog(stack.actions_db).verify_chain()


def test_podman_restart_uses_the_declared_command(stack) -> None:
    assert _apply(stack, _prepare(stack, "site-web"))["state"] == "applied"
    assert stack.manager.calls[0] == ["podman", "restart", "site-web"]


def test_unhealthy_restart_gets_one_more_attempt(stack) -> None:
    stack.manager.probe["systemctl"] = ["failed", "active"]
    result = _apply(stack, _prepare(stack))
    assert result["state"] == "applied" and result["recovered"] is True
    assert stack.manager.calls == [RESTART, ACTIVE, ["systemctl", "--user", "reset-failed", "site-api"], RESTART, ACTIVE]


def test_restart_that_never_recovers_is_reported_as_failed(stack) -> None:
    stack.manager.probe["systemctl"] = ["failed"]
    result = _apply(stack, _prepare(stack))
    assert result["state"] == "failed" and result["recovered"] is False
    assert stack.manager.calls.count(RESTART) == 2


def test_a_service_that_crashes_shortly_after_the_start_is_not_healthy(stack) -> None:
    stack.actions.settle_seconds, stack.actions.sleep = 5, lambda _seconds: None
    stack.manager.probe["systemctl"] = ["active", "failed"]
    assert _apply(stack, _prepare(stack))["state"] == "failed"


def test_image_update_and_recovery_to_the_previous_image(stack) -> None:
    action_id = _prepare(stack, "site-web", "update_image", image=NEW_IMAGE)
    assert stack.ok("service.get_action", {"action_id": action_id})["recovery_plan"]["image"] == OLD_IMAGE
    stack.manager.calls.clear()
    stack.manager.probe["podman"] = ["exited", "running"]
    result = _apply(stack, action_id)
    assert result["state"] == "failed" and result["recovered"] is True
    run = ["podman", "run", "--detach", "--replace", "--name", "site-web"]
    assert [call for call in stack.manager.calls if "inspect" not in call] == [
        ["podman", "pull", NEW_IMAGE], [*run, NEW_IMAGE], ["podman", "pull", OLD_IMAGE], [*run, OLD_IMAGE]]


def test_failed_pull_leaves_the_running_service_alone(stack) -> None:
    action_id = _prepare(stack, "site-web", "update_image", image=NEW_IMAGE)
    stack.manager.calls.clear()
    stack.manager.failing.append(["podman", "pull", NEW_IMAGE])
    result = _apply(stack, action_id)
    assert result["state"] == "failed" and result["evidence"]["service_untouched"] is True
    assert stack.manager.calls == [["podman", "pull", NEW_IMAGE]]


def test_image_is_found_through_the_container_record() -> None:
    from app.services.vps_access.service_actions import current_image

    def run(argv):
        if argv[1] == "inspect":
            return {"passed": False, "stdout": ""}  # What Podman answers: a container has no RepoDigests.
        return {"passed": True, "stdout": "sha256:" + "c" * 64 if argv[1] == "container" else OLD_IMAGE + "\n"}
    assert current_image("site-web", run) == OLD_IMAGE
    with pytest.raises(ValueError):
        current_image("site-web", lambda argv: {"passed": argv[1] == "container", "stdout": "--help"})


@pytest.mark.parametrize("args", [
    {"service": "sshd"}, {"service": "site-api", "action": "stop"}, {"service": "site-api", "params": {"image": NEW_IMAGE}},
    {"service": "site-web", "action": "update_image", "params": {"image": "registry.example/team/app:latest"}},
    {"service": "site-web", "action": "update_image", "params": {"image": NEW_IMAGE, "extra": "x"}},
    {"service": "site-api", "action": "update_image", "params": {"image": NEW_IMAGE}},
])
def test_unlisted_services_and_unpinned_images_are_refused(stack, args) -> None:
    stack.refused("service.prepare_action", {"project": "site", "action": "restart", "params": {}, **args})
    assert not [call for call in stack.manager.calls if "inspect" not in call]


def test_approval_is_single_use_bound_and_expires(stack) -> None:
    first, second = _prepare(stack), _prepare(stack, "site-web")
    approval = stack.approval("service.apply_approved_action", first)
    assert stack.refused("service.apply_approved_action", {"action_id": second, "approval": approval}) == "approval_scope_mismatch"
    old = {**approval, "approved_at": stack.clock.now - 901}
    assert stack.refused("service.apply_approved_action", {"action_id": first, "approval": old}) == "approval_expired"
    assert stack.manager.calls == []
    assert stack.ok("service.apply_approved_action", {"action_id": first, "approval": approval})["state"] == "applied"
    stack.refused("service.apply_approved_action", {"action_id": first, "approval": approval})
    assert stack.manager.calls.count(RESTART) == 1


def test_prepared_action_expires(stack) -> None:
    action_id = _prepare(stack)
    approval = stack.approval("service.apply_approved_action", action_id)
    stack.clock.now += 3601
    approval["approved_at"] = stack.clock.now
    assert stack.refused("service.apply_approved_action", {"action_id": action_id, "approval": approval}) == "prepared_change_expired"
    assert stack.manager.calls == []


# ---- the action unit does not trust the writer ----------------------------------------------------------------------

def _direct(stack, change=None, **approval_change):
    """Talk to the action unit as a taken-over writer would."""
    action_id = _prepare(stack)
    subject = stack.ok("approval.subject", {"operation": "service.apply_approved_action", "target": action_id})["subject"]
    approval = stack.approval("service.apply_approved_action", action_id, **approval_change)
    subject = {**subject, **(change or {})}
    execute = stack.writer.executor
    return lambda: execute(subject=subject, approval=approval)


@pytest.mark.parametrize("change", [
    {"commands": [["id"]]}, {"health_probe_argv": ["id"]}, {"recovery_commands": [["id"]]}, {"service": "sshd"},
    {"service": "site-web"}, {"action": "stop"}, {"approval": "not_required"}, {"environment": "test"}, {"project": "other"},
    {"extra": 1}, {"params": {"argv": ["id"]}}, {"prepared_at": float("1e300")}, {"action_id": "../x"}, {"last_change_id": "x"},
])
def test_action_unit_refuses_a_changed_subject(stack, change) -> None:
    with pytest.raises(AccessDenied):
        _direct(stack, change)()
    assert stack.manager.calls == []


def test_action_unit_runs_one_action_once(stack) -> None:
    run = _direct(stack)
    assert run()["success"] is True
    with pytest.raises(AccessDenied) as error:
        run()
    assert error.value.code in {"action_already_used", "approval_already_used"}
    assert stack.manager.calls.count(RESTART) == 1


def test_action_unit_checks_the_signature_itself(start) -> None:
    key = b"s" * 32
    stack = start(key=key)
    with pytest.raises(AccessDenied) as error:
        _direct(stack)()
    assert error.value.code == "signed_approval_required"
    action_id = _prepare(stack)
    approval = stack.approval("service.apply_approved_action", action_id)
    approval["signature"] = sign_receipt(key, **{name: approval[name] for name in (
        "scope", "content_hash", "decision_id", "approved_by", "approved_at")})
    assert stack.ok("service.apply_approved_action", {"action_id": action_id, "approval": approval})["state"] == "applied"


def test_unreachable_action_unit_never_claims_a_result(stack) -> None:
    action_id = _prepare(stack)
    approval = stack.approval("service.apply_approved_action", action_id)
    os.unlink(stack.path("actions"))
    result = stack.ok("service.apply_approved_action", {"action_id": action_id, "approval": approval})
    assert result["state"] == "failed" and result["evidence"]["error"] == "actions_unavailable"


def test_action_that_was_running_at_a_crash_is_not_repeated(stack) -> None:
    action_id = _prepare(stack)
    with sqlite3.connect(stack.state / "writer.sqlite3") as db:
        db.execute("UPDATE vps_service_actions SET state='applying' WHERE action_id=?", (action_id,))
    stack.writer = stack.start_writer()
    found = stack.ok("service.get_action", {"action_id": action_id})
    assert found["state"] == "failed" and found["evidence"] == {"error": "interrupted", "outcome": "unknown"}
    assert stack.manager.calls == []


def test_staging_policy_can_skip_the_approval_for_services(start) -> None:
    stack = start(environment="test", approval="none")
    action_id = _prepare(stack)
    assert stack.ok("service.apply_approved_action", {"action_id": action_id})["state"] == "applied"
