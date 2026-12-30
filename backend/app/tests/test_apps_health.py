"""The health watch and the diagnostics know about apps and the computers that run them."""
from __future__ import annotations

import time

import pytest

from app.services import health_checks as checks
from app.services.operator_diagnostics import default_component_registry
from app.services.platform_services import PlatformStore
from app.tests.apps_support import FakeHelper, prepare, running_app
from app.tests.test_health_checks import _ctx, _readable


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return prepare(tmp_path, monkeypatch)


def one(check, **limits):
    [found] = check(_ctx(**limits))
    _readable(found)
    return found


def report(helper, app, state, **fields):
    assert helper.report(None, state, **fields, app_id=app["id"], version_id=app["current_version"]["id"]) == 1


def test_a_computer_that_is_silent_not_able_or_full(setup, monkeypatch):
    helper = FakeHelper.join(setup)
    assert checks.check_app_computers(_ctx()) == []                 # Nothing depends on it yet.
    running_app(setup, helper)
    assert one(checks.check_app_computers).status == "ok"
    helper.tell(disk_free_mb=900)
    assert "nearly full" in one(checks.check_app_computers).summary
    helper.tell(limits_enforced=False, problems=["Memory limits do not work."])
    assert "Memory limits do not work." in one(checks.check_app_computers).summary
    later = _ctx(time.time() + 3600)
    [silent] = checks.check_app_computers(later)
    assert silent.status == "bad" and "not answered" in silent.summary
    assert checks.check_apps(later) == []                            # Told once, with the computer.
    monkeypatch.setenv("LYNEWRIGHT_APPS_ENABLED", "0")
    assert checks.check_app_computers(later) == []


def test_an_app_that_is_down_or_keeps_failing(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    assert one(checks.check_apps).status == "ok"
    for _ in range(4):
        report(helper, app, "waiting_to_restart", error="Out of memory.")
        report(helper, app, "running")
    found = one(checks.check_apps)
    assert found.status == "warning" and "4 times" in found.summary and found.refs == {"app_id": app["id"]}
    report(helper, app, "failed", error="Out of memory.")
    assert one(checks.check_apps).status == "bad" and "Out of memory." in one(checks.check_apps).summary
    states = default_component_registry(PlatformStore(), tenant_id="ten_default", project_id="apps-one").get("apps").health_check()
    assert states == {"status": "degraded", "computers": 1, "ready_computers": 1, "apps_by_state": {"failed": 1}}
    setup["client"].post(f"/api/apps/{app['id']}/stop")
    assert checks.check_apps(_ctx()) == []                           # A person wanted it stopped.
