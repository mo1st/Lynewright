"""The life of an app: from its files over the approval to a running version, and back."""
from __future__ import annotations

import time

import pytest

from app.services import apps_sources
from app.services.apps_store import data_folder, dump
from app.services.platform_services import PlatformStore
from app.tests.apps_support import OTHER, PROJECT, PYTHON_SERVICE, FakeHelper, another_tenant, approve, look, make_app, prepare, running_app


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return prepare(tmp_path, monkeypatch)


def sql(statement: str, *values):
    with PlatformStore().connection() as db, db:
        return [dict(row) for row in db.execute(statement, values).fetchall()]


def test_from_files_to_running_and_back(setup):
    helper = FakeHelper.join(setup)
    app = make_app(setup)
    version = app["versions"][0]
    assert app["state"] == "waiting_for_approval" and version["can_approve"], version
    assert app["slug"] == "hello-page" and version["plan"]["language"] == "python" and version["explain"]
    assert helper.claim() is None                       # Nothing happens before a person agrees.

    app = approve(setup, app)
    assert app["state"] == "queued" and app["helper"]["connected"]
    assert helper.work() == ["build", "start"]
    app = look(setup, app)
    assert app["state"] == "running" and app["current_version"]["number"] == 1 and app["next_version"] is None
    assert app["memory_mb"] == 64 and app["versions"][0]["approved_by"] == "user:7"
    kinds = [event["kind"] for event in app["events"]]
    assert kinds[::-1][:2] == ["created", "approved"] and "running" in kinds

    stop = setup["client"].post(f"/api/apps/{app['id']}/stop")
    assert stop.status_code == 200 and stop.json()["desired"] == "stopped"
    assert helper.work() == ["stop"] and look(setup, app)["state"] == "stopped"
    assert setup["client"].post(f"/api/apps/{app['id']}/start").json()["state"] == "starting"
    assert helper.work() == ["start"]                   # The finished build is used again.
    assert setup["client"].post(f"/api/apps/{app['id']}/restart").status_code == 200
    assert helper.work() == ["restart"] and look(setup, app)["state"] == "running"


def test_changed_files_or_plan_need_a_new_approval(setup):
    helper = FakeHelper.join(setup)
    app = make_app(setup)
    first = app["versions"][0]
    changed = setup["client"].put(f"/api/apps/{app['id']}/files", json={"files": {"app.py": PYTHON_SERVICE["app.py"] + "# more\n"}}).json()
    assert changed["versions"][0]["source_sha256"] != first["source_sha256"] and changed["versions"][0]["id"] == first["id"]
    refused = approve(setup, app, expected=409)         # The hashes that were looked at first.
    assert "changed since you looked" in refused["detail"]

    limits = setup["client"].put(f"/api/apps/{app['id']}/plan", json={"changes": {"limits": {"memory_mb": 300}, "hosts": ["api.example.com"]}}).json()
    plan = limits["versions"][0]["plan"]
    assert plan["limits"]["memory_mb"] == 300 and plan["limits"]["pids"] == first["plan"]["limits"]["pids"] and plan["hosts"] == ["api.example.com"]
    approve(setup, changed, expected=409)
    assert helper.claim() is None
    approve(setup, limits)
    assert helper.work() == ["build", "start"]
    assert helper.orders[0]["plan"]["limits"]["memory_mb"] == 300


def test_a_file_that_was_exchanged_on_the_disk_is_noticed(setup):
    FakeHelper.join(setup)
    app = make_app(setup)
    path = apps_sources.source_path(app["versions"][0]["source_sha256"])
    path.write_bytes(path.read_bytes() + b"x")
    assert "damaged" in approve(setup, app, expected=409)["detail"]


def test_the_new_version_replaces_the_old_one_only_when_it_works(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    write = {"files": {"app.py": PYTHON_SERVICE["app.py"] + "# two\n"}}
    second = setup["client"].put(f"/api/apps/{app['id']}/files", json=write).json()
    assert second["state"] == "running" and second["next_version"] == {**second["next_version"], "number": 2, "state": "waiting_for_approval"}
    helper.results["start"] = {"state": "failed", "error_code": "not_healthy", "error": "It did not answer."}
    approve(setup, second)
    helper.work()
    after = look(setup, app)
    assert after["state"] == "running" and after["current_version"]["number"] == 1
    assert after["versions"][0]["state"] == "failed" and after["versions"][0]["error"] == "It did not answer."
    assert "kept_previous" in [event["kind"] for event in after["events"]]

    helper.results.clear()
    third = setup["client"].put(f"/api/apps/{app['id']}/files", json={"files": {"app.py": PYTHON_SERVICE["app.py"] + "# three\n"}}).json()
    approve(setup, third)
    helper.work()
    after = look(setup, app)
    assert after["current_version"]["number"] == 3 and {item["number"]: item["state"] for item in after["versions"]}[1] == "stopped"

    first = next(item for item in after["versions"] if item["number"] == 1)
    assert first["can_start"]
    back = setup["client"].post(f"/api/apps/{app['id']}/rollback", json={"version_id": first["id"]})
    assert back.status_code == 200, back.text
    assert helper.work() == ["start"] and look(setup, app)["current_version"]["number"] == 1
    assert setup["client"].post(f"/api/apps/{app['id']}/rollback", json={"version_id": "apv_" + "0" * 24}).status_code == 404


def test_only_the_last_versions_are_kept_and_their_files_go_away(setup, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_APP_KEEP_VERSIONS", "2")
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    for number in range(2, 5):
        app = setup["client"].put(f"/api/apps/{app['id']}/files", json={"files": {"app.py": f"{PYTHON_SERVICE['app.py']}# {number}\n"}}).json()
        approve(setup, app)
        helper.work()
        app = look(setup, app)
    assert [item["number"] for item in app["versions"]] == [4, 3]
    assert len(list((data_folder() / "sources").glob("*.tar.gz"))) == 2
    entry = helper.post("/wanted", {})["apps"][0]
    assert entry["desired"] == "running" and entry["version_id"] == app["current_version"]["id"] and len(entry["keep_images"]) == 2


def test_stop_before_the_build_ended(setup):
    helper = FakeHelper.join(setup)
    app = approve(setup, make_app(setup))
    taken = helper.claim()
    setup["client"].post(f"/api/apps/{app['id']}/stop")
    assert helper.post(f"/orders/{taken['order']['order_id']}/lease", {"lease_id": taken["lease_id"]}) == {"active": False, "lease_until": 0}
    assert helper.report(taken, "built", image_id="sha256:" + "a" * 64) == 0
    assert look(setup, app)["state"] == "stopped"
    assert setup["client"].post(f"/api/apps/{app['id']}/start").json()["state"] == "queued"
    assert helper.work() == ["build", "start"]


def test_lost_lease_is_given_out_again_but_not_for_ever(setup, monkeypatch):
    helper = FakeHelper.join(setup)
    app = approve(setup, make_app(setup))
    taken = helper.claim()
    assert helper.claim() is None
    sql("UPDATE app_orders SET lease_until=?", time.time() - 1)
    again = helper.claim()
    assert again["order"]["order_id"] == taken["order"]["order_id"] and again["lease_id"] != taken["lease_id"]
    assert helper.report(taken, "built", image_id="sha256:" + "a" * 64) == 0          # The old lease is worth nothing.
    source = helper.client.get(f"/api/app-helper/v1/orders/{taken['order']['order_id']}/source", headers={**helper.headers, "X-App-Lease": taken["lease_id"]})
    assert source.status_code == 409
    for _ in range(2):
        sql("UPDATE app_orders SET lease_until=? WHERE state='taken'", time.time() - 1)
        helper.claim()
    app = look(setup, app)
    assert app["state"] == "failed" and app["versions"][0]["error_code"] == "helper_lost"


def test_delete_removes_everything(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    answer = setup["client"].request("DELETE", f"/api/apps/{app['id']}", json={"remove_data": True})
    assert answer.json() == {"id": app["id"], "deleted": True, "remove_data": True, "waiting_for_helper": True}
    assert setup["client"].get(f"/api/apps/{app['id']}").status_code == 404
    assert setup["client"].get("/api/apps").json()["apps"] == [] and not list((data_folder() / "sources").glob("*.tar.gz"))
    assert helper.work() == ["remove"] and helper.orders[-1]["remove_data"] is True
    for table in ("apps", "app_versions", "app_orders", "app_events", "app_calls"):
        assert sql(f"SELECT * FROM {table}") == []

    draft = make_app(setup)
    assert setup["client"].delete(f"/api/apps/{draft['id']}").json()["waiting_for_helper"] is False
    assert sql("SELECT * FROM apps") == []


def test_equal_files_are_stored_once_and_quotas_hold(setup, monkeypatch):
    first, second = make_app(setup, "One"), make_app(setup, "One")
    assert second["slug"] == "one-2" if first["slug"] == "one" else second["slug"] != first["slug"]
    assert len(list((data_folder() / "sources").glob("*.tar.gz"))) == 1
    setup["client"].delete(f"/api/apps/{first['id']}")
    assert len(list((data_folder() / "sources").glob("*.tar.gz"))) == 1
    monkeypatch.setenv("LYNEWRIGHT_APPS_PER_PROJECT", "1")
    full = setup["client"].post("/api/apps", json={"name": "Two", "source": {"kind": "files", "files": PYTHON_SERVICE}})
    assert full.status_code == 409 and "already has 1 apps" in full.json()["detail"]
    assert setup["client"].post("/api/apps", json={"name": "Two", "source": {"kind": "files", "files": PYTHON_SERVICE}},
                                headers={"X-Lynewright-Project-ID": OTHER}).status_code == 201


@pytest.mark.parametrize("files", [{}, {"../a.py": "x"}, {"/etc/x": "y"}, {"a.py": 5}, {"a" * 2000: "x"}, {"a.py": "x" * 5_000_000}, {"C:\\x.py": "x"}])
def test_files_that_are_not_allowed(setup, files):
    answer = setup["client"].post("/api/apps", json={"name": "Bad", "source": {"kind": "files", "files": files}})
    assert answer.status_code == 422, answer.text
    assert setup["client"].get("/api/apps").json()["apps"] == []


def test_other_projects_and_tenants_see_nothing(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    version = app["versions"][0]
    elsewhere = {"X-Lynewright-Project-ID": OTHER}
    bodies = {"plan": {"changes": {"hosts": []}}, "files": {"files": {"a.py": "x"}}}
    checks = [("GET", "", None), ("GET", "/files", None), ("GET", "/logs", None), ("POST", "/start", None), ("POST", "/stop", None), ("POST", "/restart", None),
              ("POST", "/open", None), ("POST", "/connect", None), ("DELETE", "", None), ("POST", "/rollback", {"version_id": version["id"]}),
              ("PUT", "/settings", {"name": "x"}), *(("PUT", f"/{key}", value) for key, value in bodies.items()),
              ("POST", "/approve", {"version_id": version["id"], "plan_sha256": version["plan_sha256"], "source_sha256": version["source_sha256"]})]
    for method, path, body in checks:
        answer = setup["client"].request(method, f"/api/apps/{app['id']}{path}", json=body, headers=elsewhere)
        assert answer.status_code == 404, (method, path, answer.text)
    assert setup["client"].get("/api/apps", headers=elsewhere).json()["apps"] == []

    tenant, project = another_tenant()
    setup["who"]["tenant_id"] = tenant
    theirs = {"X-Lynewright-Project-ID": project}
    assert setup["client"].get(f"/api/apps/{app['id']}", headers=theirs).status_code == 404
    assert setup["client"].get("/api/apps/helpers", headers=theirs).json()["helpers"] == []
    assert setup["client"].delete(f"/api/apps/helpers/{helper.helper_id}", headers=theirs).status_code == 404
    foreign = FakeHelper.join({**setup, "client": _with(setup, theirs)}, "Theirs")
    assert foreign.claim() is None and foreign.post("/wanted", {})["apps"] == []
    assert foreign.report(None, "failed", app_id=app["id"], version_id=version["id"]) == 0
    setup["who"]["tenant_id"] = "ten_default"
    assert look(setup, app)["state"] == "running"


def _with(setup, headers):
    from fastapi.testclient import TestClient

    return TestClient(setup["application"], headers=headers)


def test_members_read_and_only_administrators_change(setup):
    app = make_app(setup)
    setup["who"]["role"] = "viewer"
    assert setup["client"].get(f"/api/apps/{app['id']}").status_code == 200 and setup["client"].get("/api/apps/helpers").status_code == 200
    for method, path, body in (("POST", "/api/apps/helpers", {"name": "x"}), ("POST", f"/api/apps/{app['id']}/start", None), ("DELETE", f"/api/apps/{app['id']}", None),
                               ("PUT", f"/api/apps/{app['id']}/files", {"files": {"a": "b"}}), ("POST", f"/api/apps/{app['id']}/connect", None)):
        assert setup["client"].request(method, path, json=body).status_code == 403, path


def test_limits_choose_the_computer_or_say_why_not(setup, monkeypatch):
    app = make_app(setup)
    none = approve(setup, app, expected=409)["detail"]
    assert "Connect a computer that can run apps" in none
    small = FakeHelper.join(setup, "Small", memory_mb=400)
    weak = FakeHelper.join(setup, "Weak", rootless=False, problems=["Podman runs as an administrator"])
    why = approve(setup, app, expected=409)["detail"]
    assert "Small: " in why and "MB" in why and "Podman runs as an administrator" in why
    assert setup["client"].get("/api/apps/helpers").json()["ready"] is True          # Small could run something smaller.
    monkeypatch.setenv("LYNEWRIGHT_APPS_PROJECT_MEMORY_MB", "256")
    big = FakeHelper.join(setup, "Big")
    assert "may use 256 MB" in approve(setup, app, expected=409)["detail"]
    monkeypatch.delenv("LYNEWRIGHT_APPS_PROJECT_MEMORY_MB")
    monkeypatch.setenv("LYNEWRIGHT_APP_MAX_MEMORY_MB", "256")
    assert "at most 256 MB" in approve(setup, app, expected=409)["detail"]
    monkeypatch.delenv("LYNEWRIGHT_APP_MAX_MEMORY_MB")
    assert approve(setup, app)["helper"]["name"] == "Big"
    assert small.claim() is None and weak.claim() is None and big.claim() is not None


def test_catalogue_only_and_the_off_switch(setup, monkeypatch):
    app = make_app(setup)
    FakeHelper.join(setup)
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "catalogue-only")
    assert "own starters" in approve(setup, app, expected=409)["detail"]
    assert setup["client"].post("/api/apps", json={"name": "No", "source": {"kind": "files", "files": PYTHON_SERVICE}}).status_code == 409
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "confirm")
    monkeypatch.setenv("LYNEWRIGHT_APPS_ENABLED", "0")
    assert approve(setup, app, expected=409)["detail"].startswith("Apps are switched off")
    assert setup["client"].get("/api/apps").json()["enabled"] is False


def test_a_starter_becomes_an_app_also_with_catalogue_only(setup, monkeypatch):
    from app.services import ideas_starters

    asked = []
    monkeypatch.setattr(ideas_starters, "starter_files", lambda starter, answers: asked.append((starter, answers)) or PYTHON_SERVICE)
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "catalogue-only")
    helper = FakeHelper.join(setup)
    made = setup["client"].post("/api/apps", json={"name": "Page", "source": {"kind": "starter", "id": "website", "answers": {"title": "Hi"}}})
    assert made.status_code == 201, made.text
    assert asked == [("website", {"title": "Hi"})] and made.json()["source"] == {"kind": "starter", "ref": "website"}
    approve(setup, made.json())
    assert helper.work() == ["build", "start"]
    changed = setup["client"].put(f"/api/apps/{made.json()['id']}/files", json={"files": {"app.py": "x"}})
    assert changed.status_code == 409 and "unchanged apps" in changed.json()["detail"]


def test_every_real_starter_for_an_app_gets_a_plan_that_can_be_approved(setup):
    from app.services import ideas_starters
    from app.tests.test_app_starters import ANSWERS

    FakeHelper.join(setup)
    chosen = [(starter, answers) for starter, answers in ANSWERS.values() if ideas_starters.starter_kind(starter) == "app"]
    assert {starter for starter, _ in chosen} == {item["id"] for item in ideas_starters.starters() if item["kind"] == "app"}
    for starter, answers in chosen:
        made = setup["client"].post("/api/apps", json={"name": starter, "source": {"kind": "starter", "id": starter, "answers": answers}})
        assert made.status_code == 201, (starter, made.text)
        version = made.json()["versions"][0]
        assert version["can_approve"], (starter, version["questions"], version["problems"])


def test_the_functions_of_a_library_become_commands(setup):
    app = make_app(setup, "Sums", {"sums/__init__.py": "", "sums/add.py": 'def add(first: int, second: int = 2) -> int:\n    """Adds two numbers."""\n    return first + second\n',
                                   "pyproject.toml": '[project]\nname = "sums"\nversion = "1"\n'})
    question = next(item for item in app["versions"][0]["questions"] if item["id"] == "functions")
    value = question["choices"][0]["value"]
    wrong = setup["client"].put(f"/api/apps/{app['id']}/plan", json={"answers": {"functions": ["sums.add:none"]}})
    assert wrong.status_code == 422 and "not found" in wrong.json()["detail"]
    answer = setup["client"].put(f"/api/apps/{app['id']}/plan", json={"answers": {"functions": [value]}})
    assert answer.status_code == 200, answer.text
    version = answer.json()["versions"][0]
    assert version["can_approve"] and version["plan"]["kind"] == "command" and [item["id"] for item in version["commands"]] == ["add"]
    helper = FakeHelper.join(setup)
    approve(setup, answer.json())
    assert helper.work() == ["build", "start"]
    assert [item["id"] for item in look(setup, app)["versions"][0]["commands"]] == ["add"]       # The build does not replace them.
    changed = setup["client"].put(f"/api/apps/{app['id']}/files", json={"files": {"README.md": "Sums"}}).json()
    assert changed["next_version"] and [item["id"] for item in changed["versions"][0]["commands"]] == ["add"]


def test_an_archived_project_stops_its_apps(setup):
    from app.services.platform_services import ProjectService

    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    ProjectService(tenant_id="ten_default").delete(OTHER, confirm_project_id=OTHER)
    assert helper.work() == [] and look(setup, app)["desired"] == "running"
    ProjectService(tenant_id="ten_default").update(PROJECT, {"status": "archived"})
    assert helper.work() == ["stop"]


def test_removing_the_computer_keeps_the_app_and_another_one_builds_it(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    assert setup["client"].delete(f"/api/apps/helpers/{helper.helper_id}").json()["removed"] is True
    helper.post("/wanted", {}, expected=401)
    lost = look(setup, app)
    assert lost["state"] == "failed" and "was removed" in lost["state_text"]
    other = FakeHelper.join(setup, "Next")
    assert setup["client"].post(f"/api/apps/{app['id']}/start").status_code == 200
    assert other.work() == ["build", "start"] and look(setup, app)["state"] == "running"


def test_the_ordinary_worker_revocation_reaches_apps_too(setup, monkeypatch):
    from app.services.integration_deployments import IntegrationDeployments

    monkeypatch.setenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "1")
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    IntegrationDeployments().revoke_worker(helper.helper_id)
    assert look(setup, app)["versions"][0]["error_code"] == "helper_removed"


def test_a_code_works_once_and_not_for_ever(setup):
    made = setup["client"].post("/api/apps/helpers", json={"name": "Desk"})
    assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
    value = made.json()
    assert value["code"] in value["command"] and "dwt_" not in made.text
    first = setup["client"].post("/api/app-helper/v1/enrol", json={"code": value["code"]})
    assert first.status_code == 200 and set(first.json()) == {"token", "helper_id"}
    assert setup["client"].post("/api/app-helper/v1/enrol", json={"code": value["code"]}).status_code == 404
    late = setup["client"].post("/api/apps/helpers", json={"name": "Desk"}).json()
    sql("UPDATE app_helper_codes SET expires_at=1")
    assert setup["client"].post("/api/app-helper/v1/enrol", json={"code": late["code"]}).status_code == 404
    stored = dump(sql("SELECT * FROM app_helper_codes") + sql("SELECT * FROM deployment_workers"))
    assert value["code"] not in stored and first.json()["token"] not in stored


def test_helper_that_lost_the_secrets_or_the_image(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    version = app["current_version"]["id"]
    ids = {"app_id": app["id"], "version_id": version}
    assert helper.report(None, "waiting_to_restart", error_code="secrets_needed", **ids) == 1
    assert helper.report(None, "waiting_to_restart", error_code="secrets_needed", **ids) == 1
    assert helper.work() == ["start"]                                           # Asked twice, started once.
    assert helper.report(None, "failed", error_code="image_missing", error="Gone.", **ids) == 1
    setup["client"].post(f"/api/apps/{app['id']}/start")
    assert helper.work() == ["build", "start"] and look(setup, app)["state"] == "running"


def test_silent_helper_is_shown_and_a_new_report_repairs_it(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    sql("UPDATE app_helpers SET seen_at=?", time.time() - 1000)
    silent = look(setup, app)
    assert silent["state"] == "unhealthy" and "does not answer" in silent["state_text"] and not silent["can_open"]
    assert "has not answered since" in setup["client"].get("/api/apps/helpers").json()["message"]
    assert setup["client"].post(f"/api/apps/{app['id']}/open").status_code == 409
    helper.tell()
    assert look(setup, app)["state"] == "running"


def test_tickets_work_once_for_their_own_app(setup):
    helper = FakeHelper.join(setup)
    app, second = running_app(setup, helper), running_app(setup, helper, "Second")
    answer = setup["client"].post(f"/api/apps/{app['id']}/open").json()
    address, ticket = answer["url"].split("?lynewright_ticket=")
    assert address == "http://hello-page.apps.localhost:8090/" and answer["expires_at"] > time.time()
    assert ticket not in dump(sql("SELECT * FROM app_tickets"))
    check = lambda slug, value: helper.post("/tickets/check", {"slug": slug, "ticket": value})
    refused = {"allowed": False, "session_seconds": 0, "app_id": ""}
    assert check(second["slug"], ticket) == refused and check(app["slug"], "") == refused
    assert check(app["slug"], ticket) == {"allowed": True, "session_seconds": 28800, "app_id": app["id"], "person": "user:7"}
    assert check(app["slug"], ticket) == refused
    old = setup["client"].post(f"/api/apps/{app['id']}/open").json()["url"].split("=")[1]
    sql("UPDATE app_tickets SET expires_at=1")
    assert check(app["slug"], old) == refused
    with helper:
        assert setup["client"].put(f"/api/apps/{app['id']}/settings", json={"open_mode": "public"}).status_code == 200
    assert check(app["slug"], "")["allowed"] and "ticket" not in setup["client"].post(f"/api/apps/{app['id']}/open").json()["url"]
    setup["client"].put(f"/api/apps/{app['id']}/settings", json={"open_mode": "closed"})
    assert check(app["slug"], "") == refused and setup["client"].post(f"/api/apps/{app['id']}/open").status_code == 409


def test_the_computer_learns_who_may_not_open_apps_any_more(setup):
    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    assert helper.post("/wanted", {})["apps"][0]["open_mode"] == "private" and helper.post("/wanted", {})["gone"] == []
    setup["client"].put(f"/api/apps/{app['id']}/settings", json={"open_mode": "closed"})
    assert helper.post("/wanted", {})["apps"][0]["open_mode"] == "closed"
    for number in (7, 8, 9):
        sql(f"INSERT INTO users(id,email,password_hash) VALUES({number},'person{number}@example.com','x')")
        sql(f"INSERT INTO tenant_memberships(tenant_id,user_id,role) VALUES('ten_default',{number},'viewer')")
    people = ["user:7", "user:8", "user:9", "user:10", "user:administrator", "mcp_client:a on behalf of b"]
    assert helper.post("/wanted", {"visitors": people})["gone"] == ["user:10"]
    sql("UPDATE tenant_memberships SET is_active=0 WHERE user_id=7")
    sql("UPDATE users SET is_active=0 WHERE id=8")
    assert helper.post("/wanted", {"visitors": people})["gone"] == ["user:7", "user:8", "user:10"]


def test_a_link_of_an_assistant_lasts_for_a_shorter_time(setup):
    from app.services.apps import Apps

    helper = FakeHelper.join(setup)
    app = running_app(setup, helper)
    ticket = Apps(tenant_id="ten_default").open(app["id"], project_id=PROJECT, actor="mcp_client:a on behalf of b")["url"].split("=")[1]
    answer = helper.post("/tickets/check", {"slug": app["slug"], "ticket": ticket})
    assert (answer["session_seconds"], answer["person"]) == (3600, "mcp_client:a on behalf of b")


def test_an_app_without_an_owner_does_not_open_for_everyone(setup):
    says = {"status": 200, "body": b'{"status":"ok","owner_set":false}'}
    helper = FakeHelper.join(setup, program=lambda call, body: (says["status"], {"content-type": "application/json"}, says["body"]))
    waiting = make_app(setup)
    change = lambda app, mode: setup["client"].put(f"/api/apps/{app['id']}/settings", json={"open_mode": mode, "about": "New words"})
    refused = change(waiting, "public")
    assert refused.status_code == 409 and "not started yet" in refused.text
    approve(setup, waiting)
    assert helper.work() == ["build", "start"]
    with helper:
        refused = change(waiting, "public")
        assert refused.status_code == 409 and "no owner yet" in refused.text and "owner page" in refused.text
        seen = look(setup, waiting)
        assert (seen["open_mode"], seen["about"]) == ("private", "Says hello."), "nothing of a refused change is kept"
        assert change(waiting, "closed").status_code == 200, "closing is always possible"
        says["status"] = 503
        assert change(waiting, "public").status_code == 409
        says.update(status=200, body=b'{"owner_set":true}')
        assert change(waiting, "public").json()["open_mode"] == "public"
        assert {call["path"] for call, _ in helper.calls} == {seen["versions"][0]["plan"]["health"]["path"] or "/health"}
        asked = len(helper.calls)
        assert change(waiting, "public").status_code == 200 and len(helper.calls) == asked
        change(waiting, "private")
        says.update(status=404, body=b"<h1>Nothing here</h1>")
        assert change(waiting, "public").status_code == 200, "an app without an owner page says nothing about it"


def test_the_ai_for_ideas_can_be_chosen(setup):
    from app.services.ideas_ai import SLOTS
    from app.services.model_slots import active_model_slots

    offered = {item["slot_id"]: item for item in active_model_slots(None)}
    assert set(SLOTS) <= set(offered) and offered["idea_builder"]["integration_id"] == "lynewright.core"


def test_a_starter_says_how_programs_talk_to_it(setup):
    from app.tests.test_app_starters import ANSWERS

    answers = next(answers for used, answers in ANSWERS.values() if used == "small-api")
    made = setup["client"].post("/api/apps", json={"name": "Data", "source": {"kind": "starter", "id": "small-api", "answers": answers}})
    assert made.status_code == 201, made.text
    speaks = lambda app: (app["versions"][0]["plan"]["speaks"], app["versions"][0]["plan"]["speaks_path"])
    assert speaks(made.json()) == ("openapi", "/openapi.json") and made.json()["speaks"] == "openapi"
    changed = setup["client"].put(f"/api/apps/{made.json()['id']}/files", json={"files": {"note.txt": "hello"}})
    assert changed.status_code == 200 and speaks(changed.json()) == ("openapi", "/openapi.json")


def test_a_question_is_answered_and_the_plan_worked_out_again(setup):
    app = make_app(setup, files={"one/app.py": "print('one')\n", "one/requirements.txt": "", "two/index.js": "console.log(2)\n", "two/package.json": "{\"name\":\"two\",\"scripts\":{\"start\":\"node index.js\"}}"})
    version = app["versions"][0]
    answered = setup["client"].put(f"/api/apps/{app['id']}/plan", json={"answers": {"root": "one", "kind": "background"}})
    assert answered.status_code == 200, (answered.text, version)
    plan = answered.json()["versions"][0]["plan"]
    assert plan["root"] == "one" and plan["kind"] == "background"
    assert setup["client"].put(f"/api/apps/{app['id']}/plan", json={"answers": {"sudo": True}}).status_code == 422
    for bad in ({"environment": {"API_TOKEN": "x"}}, {"nothing": 1}, {"hosts": ["http://x"]}, {"argv": []}):
        assert setup["client"].put(f"/api/apps/{app['id']}/plan", json={"changes": bad}).status_code == 422, bad


def test_github_source_uses_the_exact_commit(setup, monkeypatch):
    calls = []

    def fetch(url, ref, http=None):
        calls.append((url, ref))
        archive = apps_sources.from_files(PYTHON_SERVICE)
        return apps_sources.Archive(archive.path, archive.sha256, archive.size, commit="c" * 40, warnings=["A link was left out."]), "https://github.com/example/project"

    monkeypatch.setattr(apps_sources, "from_github", fetch)
    made = setup["client"].post("/api/apps", json={"name": "Repo", "source": {"kind": "github", "url": "https://github.com/example/project", "ref": "v1"}})
    assert made.status_code == 201, made.text
    version = made.json()["versions"][0]
    assert calls == [("https://github.com/example/project", "v1")] and version["source_commit"] == "c" * 40 and "A link was left out." in version["warnings"]
    assert made.json()["source"]["ref"] == "https://github.com/example/project"
    assert setup["client"].post("/api/apps", json={"name": "Bad", "source": {"kind": "github", "url": "x", "files": {}}}).status_code == 422
    assert PROJECT == "apps-one"
