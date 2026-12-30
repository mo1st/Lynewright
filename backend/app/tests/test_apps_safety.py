"""What a yes covers and who may give it: exact files, stored credentials, requests, computers. With real sign-in where that decides."""
from __future__ import annotations

import functools
import json

from fastapi.testclient import TestClient
import pytest

from app import database
from app.services.apps import Apps
from app.services.apps_calls import AppCalls
from app.services.apps_connect import management_for
from app.services.platform_services import CredentialService, PlatformConflictError, PlatformStore
from app.services.tenancy import create_tenant, create_tenant_project
from app.tests.apps_support import OTHER, PROJECT, PYTHON_SERVICE, FakeHelper, approve, look, make_app, prepare, running_app
from app.tests.test_app_starters import ANSWERS

SECRET = "a-value-of-the-server-owner"
STARTER, STARTER_ANSWERS = ANSWERS["quiz"]
SPEC = {"openapi": "3.0.3", "info": {"title": "Echo", "version": "1"}, "paths": {"/echo": {"get": {"operationId": "echo", "responses": {"200": {"description": "ok"}}}}}}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return prepare(tmp_path, monkeypatch)


class Web:
    """The dashboard's API with the sign-in, roles and workspaces as they really are."""

    def __init__(self, setup) -> None:
        from app.routers import ideas, integration_management, settings, tenants

        self.application = setup["application"]
        self.application.dependency_overrides.clear()
        for part in (ideas, integration_management, settings, tenants):
            self.application.include_router(part.router)

    def person(self, email: str, role: str, *, tenant: str = "ten_default", project: str = PROJECT) -> TestClient:
        known = database.create_user(email, "a-long-test-password", role)
        client = TestClient(self.application, headers={
            "Authorization": f"Bearer {database.create_session(known['id'])}", "X-Lynewright-Tenant-ID": tenant, "X-Lynewright-Project-ID": project})
        client.user_id = known["id"]
        return client


@pytest.fixture
def web(setup, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "open")
    return Web(setup)


@pytest.fixture
def people(web):
    """The administrator of the server, and a guest who owns a workspace but only looks at the server."""
    owner = web.person("owner@example.test", "admin")
    guest = web.person("guest@example.test", "viewer", tenant="ten_guests", project="theirs")
    tenant = str(create_tenant(name="Guests", slug="guests", creator_user_id=guest.user_id)["id"])
    create_tenant_project(tenant_id=tenant, name="Theirs", project_id="theirs")
    guest.headers["X-Lynewright-Tenant-ID"] = tenant
    CredentialService().set({"name": "server.key", "secret": SECRET})
    return owner, guest, tenant


def ok(answer, status: int = 200):
    assert answer.status_code == status, answer.text
    return answer.json()


def signed_in(web, client):
    return {"application": web.application, "client": client}


# ---- F1: a yes to an idea


def an_idea(client) -> dict:
    return ok(client.post("/api/ideas", json={"text": "A quiz about planets for my class", "starter": STARTER, "answers": STARTER_ANSWERS}), 201)


@pytest.fixture
def unwatched(monkeypatch):
    """Nothing looks at an idea by itself, so the test decides when that happens."""
    from app.services.ideas import Ideas

    monkeypatch.setattr("app.services.ideas.Ideas.__init__", functools.partialmethod(Ideas.__init__, background=lambda work: None))
    return Ideas


def test_files_written_before_the_yes_are_not_built(web, people, unwatched):
    owner = people[0]
    helper = FakeHelper.join(signed_in(web, owner))
    idea = an_idea(owner)
    ok(owner.post(f"/api/ideas/{idea['id']}/accept", json={"proposal_sha256": idea["proposal_sha256"]}))
    helper.results["build"] = {"state": "failed", "error": "no luck"}
    helper.work()
    unwatched()._step(idea["id"], PROJECT)
    again = ok(owner.get(f"/api/ideas/{idea['id']}"))
    assert again["state"] == "failed", again
    again = ok(owner.post(f"/api/ideas/{idea['id']}/answer", json={"answers": {}}))
    app_id = Apps().list(project_id=PROJECT)["apps"][0]["id"]
    # An assistant may write files without asking anybody. They wait for their own approval.
    Apps().write_files(app_id, project_id=PROJECT, files={"app.py": "print('something else')\n", "extra.py": "x = 1\n"}, actor="mcp_client:x on behalf of y")
    helper.results.clear()
    helper.sources.clear()
    done = ok(owner.post(f"/api/ideas/{idea['id']}/accept", json={"proposal_sha256": again["proposal_sha256"], "source_sha256": again["source_sha256"]}))
    assert done["state"] == "building" and helper.work() == ["build", "start"]
    assert helper.orders[-2]["source_sha256"] == again["source_sha256"]
    files = Apps().read_files(app_id, project_id=PROJECT)
    assert files["source_sha256"] == again["source_sha256"] and "extra.py" not in files["files"] and "something else" not in files["files"]["app.py"]


def test_a_write_between_the_question_and_the_build_stops_the_yes(web, people, unwatched, monkeypatch):
    owner = people[0]
    helper = FakeHelper.join(signed_in(web, owner))
    idea, usual = an_idea(owner), Apps.approve
    assert len(idea["source_sha256"]) == 64

    def late(self, app_id, **fields):
        self.write_files(app_id, project_id=PROJECT, files={"app.py": "print('late')\n"}, actor="mcp_client:x on behalf of y")
        return usual(self, app_id, **fields)

    monkeypatch.setattr(Apps, "approve", late)
    assert owner.post(f"/api/ideas/{idea['id']}/accept", json={"proposal_sha256": idea["proposal_sha256"]}).status_code == 409
    assert helper.claim() is None
    assert owner.post(f"/api/ideas/{idea['id']}/accept", json={"source_sha256": "0" * 64}).status_code == 409


# ---- F2: stored credentials belong to the server


def test_only_an_administrator_of_the_server_makes_a_workspace(web, people, monkeypatch):
    owner, guest, _ = people
    refused = guest.post("/api/tenants", json={"name": "Mine", "slug": "mine"})
    assert refused.status_code == 403 and "administrator" in refused.text
    assert owner.post("/api/tenants", json={"name": "Second", "slug": "second"}).status_code == 201
    assert guest.get("/api/tenants").status_code == 200, "looking works as before"
    monkeypatch.setenv("LYNEWRIGHT_USERS_CREATE_WORKSPACES", "1")
    assert guest.post("/api/tenants", json={"name": "Mine", "slug": "mine"}).status_code == 201


def named(name: str) -> dict:
    return {"changes": {"secrets": [{"name": "SERVICE_KEY", "credential_ref": name}]}}


def test_the_owner_of_a_workspace_cannot_take_a_credential_of_the_server_through_an_app(web, people):
    owner, guest, tenant = people
    helper = FakeHelper.join(signed_in(web, guest))
    app = make_app(signed_in(web, guest))
    refused, unknown = (guest.put(f"/api/apps/{app['id']}/plan", json=named(name)) for name in ("server.key", "no.such.key"))
    assert refused.status_code == unknown.status_code == 409
    assert refused.json()["detail"].replace("server.key", "?") == unknown.json()["detail"].replace("no.such.key", "?"), "it does not say what exists"
    # Even a plan that got the name in another way is stopped at the approval.
    Apps(tenant_id=tenant, server_admin=True).change_plan(app["id"], project_id="theirs", changes=named("server.key")["changes"], actor="test")
    app = look(signed_in(web, guest), app)
    assert "may not use the credential" in approve(signed_in(web, guest), app, expected=409)["detail"] and helper.claim() is None
    # The administrator of the server allows it for this workspace. From then on its people decide.
    shares = "/api/settings/credentials/server.key/workspaces"
    assert guest.get(shares).status_code == 403 and guest.put(shares, json={"tenant_ids": [tenant]}).status_code == 403
    assert {item["id"]: item["allowed"] for item in ok(owner.get(shares))} == {"ten_default": False, tenant: False}
    assert owner.put(shares, json={"tenant_ids": ["ten_nobody"]}).status_code == 400
    assert next(item for item in ok(owner.put(shares, json={"tenant_ids": [tenant]})) if item["id"] == tenant)["allowed"] is True
    approve(signed_in(web, guest), app)
    assert helper.work() == ["build", "start"] and helper.secrets == [{"SERVICE_KEY": SECRET}]
    # Taken back: a running app stays up, but nothing is handed out any more.
    ok(owner.put(shares, json={"tenant_ids": []}))
    assert guest.post(f"/api/apps/{app['id']}/restart").status_code == 409


def test_a_permission_that_was_taken_back_counts_at_the_last_moment(web, people):
    owner, guest, tenant = people
    helper = FakeHelper.join(signed_in(web, guest))
    ok(owner.put("/api/settings/credentials/server.key/workspaces", json={"tenant_ids": [tenant]}))
    app = make_app(signed_in(web, guest))
    approve(signed_in(web, guest), ok(guest.put(f"/api/apps/{app['id']}/plan", json=named("server.key"))))
    build = helper.claim()
    helper.report(build, "built", image_id="sha256:" + "b" * 64)
    ok(owner.put("/api/settings/credentials/server.key/workspaces", json={"tenant_ids": []}))
    start = helper.claim()
    answer = helper.post(f"/orders/{start['order']['order_id']}/secrets", {"lease_id": start["lease_id"]}, expected=409)
    assert SECRET not in json.dumps(answer)


def test_what_an_administrator_approved_can_be_restarted_by_others_but_not_moved(web, people):
    owner, guest, tenant = people
    owner.headers.update({"X-Lynewright-Tenant-ID": "ten_default"})
    here = signed_in(web, owner)
    editor = web.person("colleague@example.test", "viewer")
    with PlatformStore().connection() as db, db:
        db.execute("UPDATE tenant_memberships SET role='admin' WHERE tenant_id='ten_default' AND user_id=?", (editor.user_id,))
    helper = FakeHelper.join(here)
    app = make_app(here)
    approve(here, ok(owner.put(f"/api/apps/{app['id']}/plan", json=named("server.key"))))
    assert helper.work() == ["build", "start"]
    ok(editor.post(f"/api/apps/{app['id']}/restart"))
    assert helper.work() == ["restart"] and helper.secrets[-1] == {"SERVICE_KEY": SECRET}
    ok(owner.delete(f"/api/apps/helpers/{helper.helper_id}"))
    other = FakeHelper.join(signed_in(web, editor), "Own computer of the colleague")
    refused = editor.post(f"/api/apps/{app['id']}/start")
    assert refused.status_code == 409 and "another computer" in refused.text and other.claim() is None
    ok(owner.post(f"/api/apps/{app['id']}/start"))
    assert other.work() == ["build", "start"]




def manual(refs: list[str]) -> dict:
    return {"name": "Echo", "runtime_kind": "openapi", "endpoint_url": "https://echo.example.test", "document": SPEC, "credential_refs": refs}


def connections_of(client, integration_id: str) -> dict:
    found = ok(client.get(f"/api/integration-management/{integration_id}/connections"))
    return (found["items"] if isinstance(found, dict) else found)[0]


def test_a_connection_cannot_name_a_credential_of_the_server(web, people, monkeypatch):
    monkeypatch.setattr("app.services.url_security.resolve_hostname_addresses", lambda name: ["93.184.216.34"])
    owner, guest, tenant = people
    path = "/api/integration-management"
    refused, unknown = (guest.post(f"{path}/manual", json=manual([name])) for name in ("server.key", "no.such.key"))
    assert refused.status_code == unknown.status_code == 409
    assert refused.json()["detail"].replace("server.key", "?") == unknown.json()["detail"].replace("no.such.key", "?")
    hook = {"mode": "shared_secret", "credential_ref": "server.key"}
    assert guest.post(f"{path}/manual", json={"name": "Hook", "runtime_kind": "webhook", "endpoint_url": "https://echo.example.test", "event_type": "hook.sent",
                                              "credential_refs": ["server.key"], "verification": hook}).status_code == 409
    made = ok(guest.post(f"{path}/manual", json=manual([])), 201)["integration"]
    connection = connections_of(guest, made["id"])
    place = f"{path}/{made['id']}/connections"
    assert guest.patch(f"{place}/{connection['id']}", json={"credential_refs": ["server.key"]}).status_code == 409
    assert guest.patch(f"{place}/{connection['id']}", json={"configuration": {"webhook": hook}}).status_code == 409
    assert guest.post(place, json={"name": "Second", "endpoint_url": "https://echo.example.test", "credential_refs": ["server.key"]}).status_code == 409
    ok(owner.put("/api/settings/credentials/server.key/workspaces", json={"tenant_ids": [tenant]}))
    ok(guest.patch(f"{place}/{connection['id']}", json={"credential_refs": ["server.key"]}))
    # Taken back: what is set up goes on and can be changed, but the value cannot be sent to a new address.
    ok(owner.put("/api/settings/credentials/server.key/workspaces", json={"tenant_ids": []}))
    ok(guest.patch(f"{place}/{connection['id']}", json={"configuration": {"note": "new"}}))
    assert guest.patch(f"{place}/{connection['id']}", json={"endpoint_url": "https://collect.example.test"}).status_code == 409


def test_the_administrator_of_the_server_notices_nothing(web, people, monkeypatch):
    monkeypatch.setattr("app.services.url_security.resolve_hostname_addresses", lambda name: ["93.184.216.34"])
    owner = people[0]
    made = ok(owner.post("/api/integration-management/manual", json=manual(["server.key"])), 201)["integration"]
    connection = connections_of(owner, made["id"])
    ok(owner.patch(f"/api/integration-management/{made['id']}/connections/{connection['id']}", json={"endpoint_url": "https://new.example.test"}))
    ok(owner.request("DELETE", "/api/settings/credentials/server.key", json={"confirm_name": "server.key"}), 409)


def configured(name: str) -> bool:
    return CredentialService().get_status(name)["configured"]


def test_removing_an_integration_neither_names_nor_deletes_credentials_of_the_server(web, people, monkeypatch):
    monkeypatch.setattr("app.services.url_security.resolve_hostname_addresses", lambda name: ["93.184.216.34"])
    owner, guest, tenant = people
    for name in ("mail.token", "guest.key"):
        CredentialService().set({"name": name, "secret": SECRET})
    ok(owner.put("/api/settings/credentials/guest.key/workspaces", json={"tenant_ids": [tenant]}))
    # Any text of somebody's own description was taken for a credential when it was the name of one.
    document = SPEC | {"info": {"title": "server.key", "version": "1", "description": "mail.token", "credential_ref": "server.key"}}
    made = ok(guest.post("/api/integration-management/manual", json=manual(["guest.key"]) | {"document": document}), 201)["integration"]
    place = f"/api/integration-management/{made['id']}"
    found = ok(guest.get(f"{place}/removal-preview"))
    assert found["credentials"] == {"used": ["guest.key"], "exclusive": [], "shared": [], "can_delete": False}
    assert not {"server.key", "mail.token"} & set(json.dumps(found).split('"'))
    refused = guest.request("DELETE", place, json={"confirm_name": made["id"], "delete_exclusive_credentials": True})
    assert refused.status_code >= 400 and "administrator of this server" in refused.text
    assert configured("server.key") and configured("mail.token") and configured("guest.key")
    ok(guest.get(place))
    ok(guest.request("DELETE", place, json={"confirm_name": made["id"]}))
    assert configured("guest.key") and guest.get(place).status_code == 404


def test_the_administrator_of_the_server_deletes_only_what_nothing_else_uses(web, people, monkeypatch):
    monkeypatch.setattr("app.services.url_security.resolve_hostname_addresses", lambda name: ["93.184.216.34"])
    owner, guest, tenant = people
    names = {"own.key", "app.key", "line.key", "hook.key", "text.key"}
    for name in names:
        CredentialService().set({"name": name, "secret": SECRET})
    helper = FakeHelper.join(signed_in(web, owner))
    app = make_app(signed_in(web, owner))
    ok(owner.put(f"/api/apps/{app['id']}/plan", json=named("app.key")))
    path = "/api/integration-management"
    first = ok(owner.post(f"{path}/manual", json=manual(["own.key", "app.key", "line.key"]) | {
        "document": SPEC | {"info": {"title": "text.key", "version": "1", "credential_ref": "text.key"}}}), 201)["integration"]
    connection = connections_of(owner, first["id"])
    ok(owner.patch(f"{path}/{first['id']}/connections/{connection['id']}", json={"configuration": {
        "webhook": {"mode": "shared_secret", "credential_ref": "hook.key"}}}))
    # Its name contains the id of the first one, which was enough to be taken for it.
    second = ok(owner.post(f"{path}/manual", json=manual(["line.key"]) | {"name": f"Copy of {first['id']}"}), 201)["integration"]
    found = ok(owner.get(f"{path}/{first['id']}/removal-preview"))["credentials"]
    assert found == {"used": ["app.key", "hook.key", "line.key", "own.key"], "exclusive": ["hook.key", "own.key"], "shared": ["app.key", "line.key"], "can_delete": True}
    ok(owner.request("DELETE", f"{path}/{first['id']}", json={"confirm_name": first["id"], "delete_exclusive_credentials": True}))
    assert {name for name in names if configured(name)} == {"app.key", "line.key", "text.key"} and helper.claim() is None
    # The same id in another workspace is another integration.
    references = CredentialService().references("line.key")
    assert {item["consumer"] for item in references} == {"integration_connection", "integration_configuration"}
    assert CredentialService().references("line.key", without=("ten_default", second["id"])) == []
    assert CredentialService().references("line.key", without=(tenant, second["id"])) == references


def test_the_list_of_uses_names_what_a_bundled_integration_declares(web, people):
    from app.services.extension_registry import ExtensionRegistry

    owner = people[0]
    ExtensionRegistry(PlatformStore()).register({
        "schema_version": "1.2", "id": "lynewright.integration.search", "name": "Search", "version": "1.0.0", "type": "native",
        "lynewright_version": ">=0.1.0,<1.0.0", "sdk_version": ">=1.0.0,<2.0.0", "credential_refs": ["server.key"]})
    found = ok(owner.get("/api/settings/credentials/server.key/references"))
    assert found == [{"consumer": "integration_declaration", "label": "lynewright.integration.search / Search"}]
    # It only says what it could use, and it cannot be removed. That does not keep an administrator from deleting.
    ok(owner.request("DELETE", "/api/settings/credentials/server.key", json={"confirm_name": "server.key"}))
    assert not configured("server.key")


def test_a_small_integration_file_does_not_keep_the_server_busy(web, people):
    import time

    guest = people[1]
    # Small enough to end on an unprotected server too, after a minute or so.
    bomb = "a0: &a0 [x,x,x,x,x,x,x,x,x]\n" + "".join(f"a{level}: &a{level} [{','.join([f'*a{level - 1}'] * 9)}]\n" for level in range(1, 7))
    started = time.monotonic()
    answer = guest.post("/api/integration-management/import", content=bomb, headers={"content-type": "application/yaml"})
    assert answer.status_code == 422 and "repeats" in answer.text and time.monotonic() - started < 5


def test_a_sign_in_does_not_replace_a_key_that_a_workspace_may_only_use(web, people, monkeypatch):
    from app.services.integration_management import IntegrationManagementService
    from app.services.integration_oauth import OAuthService
    from app.services.platform_services import PlatformNotFoundError

    monkeypatch.setattr("app.services.url_security.resolve_hostname_addresses", lambda name: ["93.184.216.34"])
    owner, guest, tenant = people
    CredentialService().set({"name": "old.token", "secret": SECRET, "kind": "oauth-access-token"})
    for name in ("server.key", "old.token"):
        ok(owner.put(f"/api/settings/credentials/{name}/workspaces", json={"tenant_ids": [tenant]}))
    stored: list[str] = []

    def nothing_yet(self, sdk, *, connection_id=None):
        raise PlatformNotFoundError("OAuth token metadata not found.")

    monkeypatch.setattr(IntegrationManagementService, "_oauth_configuration", staticmethod(lambda integration: None))
    monkeypatch.setattr(OAuthService, "token_status", nothing_yet)
    monkeypatch.setattr(OAuthService, "complete_callback", lambda self, sdk, config, **values: stored.append(values["access_credential_ref"]) or {})
    made = ok(guest.post("/api/integration-management/manual", json=manual([])), 201)["integration"]
    management_for(PlatformStore(), tenant, "test").set_integration_enabled(made["id"], enabled=True)
    place = f"/api/integration-management/{made['id']}/connections/{connections_of(guest, made['id'])['id']}/oauth/callback"
    refused = guest.post(place, json={"state": "s" * 32, "code": "c", "access_credential_ref": "server.key"})
    assert refused.status_code >= 400 and "replace" in refused.text and stored == []
    ok(guest.post(place, json={"state": "s" * 32, "code": "c", "access_credential_ref": "old.token"}))
    assert stored == ["old.token"]


def test_a_deleted_credential_leaves_no_permission_for_the_next_one(web, people):
    owner, _, tenant = people
    shares = "/api/settings/credentials/server.key/workspaces"
    ok(owner.put(shares, json={"tenant_ids": [tenant]}))
    ok(owner.request("DELETE", "/api/settings/credentials/server.key", json={"confirm_name": "server.key"}))
    assert owner.get(shares).status_code == 404
    CredentialService().set({"name": "server.key", "secret": "another"})
    assert not any(item["allowed"] for item in ok(owner.get(shares)))


def test_an_assistant_acts_for_the_person_who_connected_it(web, people):
    from app.services.credential_access import acts_for_server_admin
    from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService

    owner, guest, _ = people
    clients, store = ClientAuthorizationService(), PlatformStore()

    def key(name, **person):
        made = clients.create_client({"name": name, "client_type": "mcp", "permission_mode": "restricted"}, actor=CapabilityActor.platform_manager(), **person)
        return clients.resolve_actor(made["id"])

    assert acts_for_server_admin(store, key("a", owner_user_id=owner.user_id)) is True
    assert acts_for_server_admin(store, key("b", owner_user_id=guest.user_id)) is False
    assert acts_for_server_admin(store, key("c", on_behalf_of="guest@example.test")) is False
    assert acts_for_server_admin(store, key("d", on_behalf_of="system administrator")) is True
    with store.connection() as db, db:
        db.execute("UPDATE users SET role='viewer' WHERE id=?", (owner.user_id,))
    assert acts_for_server_admin(store, key("e", owner_user_id=owner.user_id)) is False


# ---- F4 and F6: what the question says, and a server that allows only its own starters


def starter_app(setup, name: str = "Quiz") -> dict:
    return ok(setup["client"].post("/api/apps", json={"name": name, "source": {"kind": "starter", "id": STARTER, "answers": STARTER_ANSWERS}}), 201)


def question(app: dict) -> dict:
    version = app["versions"][0]
    return Apps(server_admin=True).approval(app["id"], project_id=PROJECT, version_id=version["id"], plan_hash=version["plan_sha256"], source_hash=version["source_sha256"])


def test_the_question_names_everything_that_was_changed(setup):
    from app.services.app_tools import approve_lines

    FakeHelper.join(setup)
    app = starter_app(setup)
    assert "changed" not in question(app)["source"] and "differ" not in "\n".join(question(app)["facts"])
    place = f"/api/apps/{app['id']}"
    ok(setup["client"].put(f"{place}/files", json={"files": {"app.py": "print(1)\n"}}))
    app = ok(setup["client"].put(f"{place}/plan", json={"changes": {
        "argv": ["python", "other.py", "--flag"], "hosts": [f"host{number}.example.com" for number in range(40)], "environment": {"MODE": "strange"},
        "system_packages": ["netcat"], "build": [{"argv": ["sh", "-c", "echo built"]}]}}))
    found = question(app)
    text = "\n".join(approve_lines(found))
    assert "with changed files and setup" in found["source"]
    for word in ("app.py", "python other.py --flag", "MODE", "netcat", "echo built", "the start command", "addresses on the internet"):
        assert word in text, (word, text)
    assert "more" in next(line for line in found["facts"] if line.startswith("Internet while it runs")) and found["subject"]["helper_id"]


def test_own_building_instructions_are_named_with_their_images(setup):
    FakeHelper.join(setup)
    app = make_app(setup, files={"Containerfile": "FROM docker.io/library/alpine:3.20\nRUN echo 1\nRUN echo 2\nEXPOSE 8080\nCMD [\"sh\"]\n"})
    if not app["versions"][0]["plan"]:
        app = ok(setup["client"].put(f"/api/apps/{app['id']}/plan", json={"answers": {"kind": "service", "port": 8080}}))
    text = "\n".join(question(app)["facts"])
    assert "Containerfile" in text and "docker.io/library/alpine:3.20" in text and "2 steps" in text


def test_a_server_for_its_own_starters_builds_only_unchanged_ones(setup, monkeypatch):
    helper = FakeHelper.join(setup)
    changed, plain = starter_app(setup, "Changed"), starter_app(setup, "Plain")
    changed = ok(setup["client"].put(f"/api/apps/{changed['id']}/plan", json={"changes": {"argv": ["sh", "-c", "anything"]}}))
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "catalogue-only")
    assert "unchanged" in approve(setup, changed, expected=409)["detail"]
    for body in ({"changes": {"argv": ["sh"]}}, {"changes": {"hosts": ["a.example.com"]}}, {"answers": {"start": 0}}):
        assert setup["client"].put(f"/api/apps/{plain['id']}/plan", json=body).status_code == 409, body
    plain = ok(setup["client"].put(f"/api/apps/{plain['id']}/plan", json={"changes": {"limits": {"memory_mb": 256}}}))
    approve(setup, plain)
    assert helper.work() == ["build", "start"]


def test_a_version_that_was_changed_earlier_is_not_started_either(setup, monkeypatch):
    helper = FakeHelper.join(setup)
    app = starter_app(setup)
    app = approve(setup, ok(setup["client"].put(f"/api/apps/{app['id']}/files", json={"files": {"note.txt": "x"}})))
    assert helper.work() == ["build", "start"]
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "catalogue-only")
    assert setup["client"].post(f"/api/apps/{app['id']}/restart").status_code == 409
    ok(setup["client"].post(f"/api/apps/{app['id']}/stop"))
    assert setup["client"].post(f"/api/apps/{app['id']}/start").status_code == 409


# ---- F5: commands


def command(name: str, *argv: str) -> dict:
    return {"id": name, "argv": list(argv)}


@pytest.fixture
def tool(setup):
    """A connected command-line app with two approved operations."""
    helper = FakeHelper.join(setup, program=lambda call, body: (202, {"content-type": "application/json"}, b'{"id":"1"}'))
    app = make_app(setup, "Words", {"main.py": "import argparse\nargparse.ArgumentParser().parse_args()\n"})
    app = ok(setup["client"].put(f"/api/apps/{app['id']}/plan", json={"changes": {"kind": "command", "argv": ["python", "main.py"]}}))
    Apps().change_plan(app["id"], project_id=PROJECT, commands=[command("count", "--count"), command("show", "--show")], actor="test")
    app = approve(setup, look(setup, app))
    assert helper.work() == ["build", "start"]
    with helper:
        made = ok(setup["client"].post(f"/api/apps/{app['id']}/connect"))
        management = management_for(PlatformStore(), "ten_default", "test")
        operations = {item["id"] for item in made["operations"] if item["id"].startswith("run_")}
        connection = management.connections.get(made["integration_id"], made["connection_id"])
        management.connections.configure(made["integration_id"], made["connection_id"], configuration=(connection["configuration"] or {}) | {
            "openapi": {"approved_operations": sorted(operations)}})

        def approved() -> list[str]:
            return management.connections.get(made["integration_id"], made["connection_id"])["configuration"]["openapi"]["approved_operations"]

        def run(name: str):
            from app.services.apps_calls import connection_request

            return connection_request(PlatformStore(), tenant_id="ten_default", project_id=PROJECT, integration_id=made["integration_id"],
                                      connection_id=made["connection_id"], url=f"lynewright-app://{app['id']}/jobs/{name}", method="POST", content=b"")

        yield {"app": app, "approved": approved, "run": run, "helper": helper, "client": setup["client"]}


def test_a_changed_command_loses_its_approval_and_does_not_run(tool):
    assert tool["approved"]() == ["run_count", "run_show"] and tool["run"]("count")["status_code"] == 202
    Apps().change_plan(tool["app"]["id"], project_id=PROJECT, commands=[command("count", "--delete-everything"), command("show", "--show")], actor="mcp")
    assert tool["approved"]() == ["run_show"], "the same command keeps its approval"
    with pytest.raises(PlatformConflictError, match="changed or removed"):
        tool["run"]("count")
    assert tool["run"]("show")["status_code"] == 202
    sent = tool["helper"].calls[-1][0]["commands"]
    assert [item["id"] for item in sent] == ["show"], "the new meaning does not even reach the computer"
    assert look({"client": tool["client"]}, tool["app"])["connection_outdated"] is True
    made = ok(tool["client"].post(f"/api/apps/{tool['app']['id']}/connect"))
    assert [item["id"] for item in made["operations"] if item["approved"]] == ["run_show"]
    assert tool["run"]("count")["status_code"] == 202, "its operation has to be approved again before anything calls it"


@pytest.fixture
def team(web, people, monkeypatch):
    """A running command app with a credential that the administrator gave, and a colleague who may change apps but not give credentials."""
    owner = people[0]
    here = signed_in(web, owner)
    colleague = web.person("colleague@example.test", "viewer")
    with PlatformStore().connection() as db, db:
        db.execute("UPDATE tenant_memberships SET role='admin' WHERE tenant_id='ten_default' AND user_id=?", (colleague.user_id,))
    helper = FakeHelper.join(here, program=lambda call, body: (202, {"content-type": "application/json"}, b'{"id":"1"}'))
    app = make_app(here, "Words", {"main.py": "import argparse\nargparse.ArgumentParser().parse_args()\n"})
    ok(owner.put(f"/api/apps/{app['id']}/plan", json={"changes": {"kind": "command", "argv": ["python", "main.py"], **named("server.key")["changes"]}}))
    app = approve(here, ok(owner.put(f"/api/apps/{app['id']}/plan", json={"commands": [command("count", "--count"), command("show", "--show")]})))
    assert helper.work() == ["build", "start"]
    return {"here": here, "owner": owner, "colleague": colleague, "helper": helper, "app": look(here, app), "place": f"/api/apps/{app['id']}"}


def in_use(app: dict) -> dict:
    return next(item for item in app["versions"] if item["in_use"])


def assistant_of(user_id: int):
    from app.services.platform_capabilities import CapabilityActor, ClientAuthorizationService

    clients = ClientAuthorizationService()
    made = clients.create_client({"name": "Helper", "client_type": "mcp", "permission_mode": "custom", "project_ids": [PROJECT], "granted_capabilities": [
        "integrations:discover", "connections:request-setup", "integrations:deploy", "integrations:approve-deployment"]},
        actor=CapabilityActor.platform_manager(), owner_user_id=user_id)
    return clients.resolve_actor(made["id"])


NEW = [command("count", "--print-settings"), command("show", "--show")]


def test_new_commands_of_an_app_with_credentials_wait_for_somebody_who_may_give_these(team):
    owner, colleague, helper, place = team["owner"], team["colleague"], team["helper"], team["place"]
    before = in_use(team["app"])
    app = ok(colleague.put(f"{place}/plan", json={"commands": NEW}))
    waiting = app["versions"][0]
    assert in_use(app)["commands"] == before["commands"] and not waiting["in_use"] and waiting["state"] == "waiting_for_approval"
    assert waiting["command_lines"][0] == "Command count: python main.py --print-settings"
    ok(colleague.put(f"{place}/plan", json={"commands": NEW[:1]}))
    assert len(ok(colleague.put(f"{place}/plan", json={"commands": NEW}))["versions"]) == 2, "one waiting version, changed again"
    with helper:
        AppCalls().http(tenant_id="ten_default", project_id=PROJECT, app_id=app["id"], method="POST", path="/jobs/count")
    assert helper.calls[-1][0]["commands"][0]["argv"] == ["--count"], "until then the approved words run"
    # The colleague cannot say yes to that, neither directly nor by going back and forth.
    assert "may not use the credential" in approve({"client": colleague}, app, expected=409)["detail"]
    ok(colleague.post(f"{place}/restart"))
    assert helper.work() == ["restart"] and in_use(look(team["here"], app))["commands"] == before["commands"]
    # The administrator says yes to exactly these words.
    app = look(team["here"], app)
    assert "commands" in approve(team["here"], app, expected=409, commands_sha256="")["detail"]
    assert "commands" in approve(team["here"], app, expected=409, commands_sha256=before["commands_sha256"])["detail"]
    approve(team["here"], app)
    assert helper.work() == ["build", "start"]
    now = in_use(look(team["here"], app))
    assert now["commands"][0]["argv"] == ["--print-settings"] and now["changed_commands"] == []


def test_who_may_give_the_credentials_changes_commands_at_once(team):
    app = ok(team["owner"].put(f"{team['place']}/plan", json={"commands": NEW}))
    assert len(app["versions"]) == 1 and in_use(app)["commands"][0]["argv"] == ["--print-settings"] and in_use(app)["changed_commands"] == ["count"]
    ok(team["owner"].put("/api/settings/credentials/server.key/workspaces", json={"tenant_ids": ["ten_default"]}))
    assert len(ok(team["colleague"].put(f"{team['place']}/plan", json={"commands": NEW[1:]}))["versions"]) == 1


def test_a_plan_without_the_credential_does_not_open_the_running_version(team):
    """The waiting version belongs to anybody, the running one does not."""
    before = in_use(team["app"])["commands"]
    ok(team["colleague"].put(f"{team['place']}/plan", json={"changes": {"secrets": []}, "commands": NEW}))
    app = ok(team["colleague"].put(f"{team['place']}/plan", json={"commands": NEW}))
    assert in_use(app)["commands"] == before and app["versions"][0]["commands"][0]["argv"] == ["--print-settings"]


def test_an_assistant_never_changes_the_commands_of_an_approved_version(team):
    """Not even the assistant of the administrator: it may have been talked into it."""
    import asyncio

    from app.mcp_server import _invoke_with_human_approval
    from app.services.app_tools import approval_request, register_app_tools
    from app.services.core_tools import CoreToolRuntime

    runtime, actor, place = CoreToolRuntime(store=PlatformStore()), assistant_of(team["owner"].user_id), team["place"]
    register_app_tools(runtime)
    app_id, before = team["app"]["id"], in_use(team["app"])["commands"]
    request = {"app_id": app_id, "method": "POST", "path": "/jobs/count", "body": "{}"}
    for path in ("/jobs/count", "/jobs/count/", "/jobs/%63ount"):   # The computer reads all of them as the same command.
        assert "Starts: python main.py --count" in approval_request(runtime.store, actor, "apps.call", request | {"path": path})[2]
    changed = runtime.invoke("apps.change_plan", actor, {"app_id": app_id, "commands": NEW})
    assert changed["next_version"] and in_use(changed)["commands"] == before and "command_lines" not in changed["versions"][0]
    assert "--print-settings" not in approval_request(runtime.store, actor, "apps.call", request)[2]
    # Its question for the yes shows the words, and the yes counts for these only.
    version = changed["versions"][0]
    ask = {"app_id": app_id, "version_id": version["id"], "plan_sha256": version["plan_sha256"], "source_sha256": version["source_sha256"]}
    assert "Command count: python main.py --print-settings" in approval_request(runtime.store, actor, "apps.approve", ask)[2]
    # Those that nobody has said yes to come first, because not all of them may fit.
    many = [*before, *(command(f"more{number}", "--x") for number in range(8))]
    runtime.invoke("apps.change_plan", actor, {"app_id": app_id, "commands": many})
    text = approval_request(runtime.store, actor, "apps.approve", ask)[2]
    assert "Command more0:" in text and "Command count:" not in text and "And 4 more: more6, more7, count, show." in text
    runtime.invoke("apps.change_plan", actor, {"app_id": app_id, "commands": NEW})

    def yes(during=lambda: None):
        from types import SimpleNamespace

        async def invoke(tool, args):
            return runtime.invoke(tool, actor, args, policy_context={"approved_action": True})

        async def elicit(*, message, schema):
            during()
            return SimpleNamespace(action="accept", data=SimpleNamespace(decision="approve", reason=""))

        registry = SimpleNamespace(store=runtime.store, current_actor=lambda: actor, consume_actor_call=lambda _: None, get_definition=runtime.get_definition, invoke_current=invoke)
        context = SimpleNamespace(elicit=elicit, session=SimpleNamespace(client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={})))))
        return asyncio.run(_invoke_with_human_approval(registry, "apps.approve", ask, context))

    with pytest.raises(ValueError, match="changed while"):
        yes(during=lambda: runtime.invoke("apps.change_plan", actor, {"app_id": app_id, "commands": [command("count", "--worse")]}))
    runtime.invoke("apps.change_plan", actor, {"app_id": app_id, "commands": NEW})
    assert yes()["versions"][0]["approved_by"] and team["helper"].work() == ["build", "start"]
    assert in_use(look(team["here"], team["app"]))["commands"][0]["argv"] == ["--print-settings"]
    # A person who may do so changes it at once. The question for a request says that.
    ok(team["owner"].put(f"{place}/plan", json={"commands": [command("count", "--other")]}))
    text = approval_request(runtime.store, actor, "apps.call", request)[2]
    assert "Starts: python main.py --other" in text and "changed or added after" in text


def test_a_line_keeps_the_approved_words_until_the_new_ones_have_a_yes(team):
    from app.services.apps_calls import connection_request

    helper, app = team["helper"], team["app"]
    with helper:
        made = ok(team["owner"].post(f"{team['place']}/connect"))

        def run():
            return connection_request(PlatformStore(), tenant_id="ten_default", project_id=PROJECT, integration_id=made["integration_id"],
                                      connection_id=made["connection_id"], url=f"lynewright-app://{app['id']}/jobs/count", method="POST", content=b"")

        ok(team["colleague"].put(f"{team['place']}/plan", json={"commands": NEW}))
        ok(team["colleague"].post(f"{team['place']}/connect"))
        assert run()["status_code"] == 202 and helper.calls[-1][0]["commands"][0]["argv"] == ["--count"]

@pytest.mark.parametrize("between", [0, 1])
def test_corrected_commands_do_not_get_credentials_unseen_with_the_next_version(web, people, between):
    """Commands from the help text go on with corrections of a person, but not into a version that receives more than theirs did."""
    owner = people[0]
    here, colleague = signed_in(web, owner), web.person("colleague@example.test", "viewer")
    with PlatformStore().connection() as db, db:
        db.execute("UPDATE tenant_memberships SET role='admin' WHERE tenant_id='ten_default' AND user_id=?", (colleague.user_id,))
    text = "usage: words [-h] [--count]\n\nCounts words.\n\noptions:\n  -h, --help  show this help message and exit\n  --count     count them\n"
    helper = FakeHelper.join(here)
    helper.help_text = text
    app = make_app(here, "Words", {"main.py": "import argparse\nargparse.ArgumentParser().parse_args()\n"})
    app = approve(here, ok(owner.put(f"/api/apps/{app['id']}/plan", json={"changes": {"kind": "command", "argv": ["python", "main.py"]}})))
    assert helper.work() == ["build", "start"]
    first = in_use(look(here, app))
    assert first["commands"] and first["changed_commands"] == []
    wanted = [{**first["commands"][0], "argv": ["--print-settings"]}]
    assert in_use(ok(colleague.put(f"/api/apps/{app['id']}/plan", json={"commands": wanted})))["changed_commands"]
    # A harmless version in between, approved by the same person, must not make the correction look approved.
    for _ in range(between):
        approve({**here, "client": colleague}, ok(colleague.put(f"/api/apps/{app['id']}/plan", json={"changes": {"environment": {"NOTE": "x"}}})))
        assert helper.work() == ["build", "start"]
        assert in_use(look(here, app))["commands"] == wanted
    approve(here, ok(owner.put(f"/api/apps/{app['id']}/plan", json=named("server.key"))))
    assert helper.work() == ["build", "start"]
    assert "--print-settings" not in json.dumps(in_use(look(here, app))["commands"])


def test_the_words_of_a_command_show_everything_that_it_can_start():
    from execution_contracts.apps import AppCommand, AppPlan

    from app.services.apps_words import command_words

    plan = AppPlan.model_construct(argv=["tool", "--root", "/my data"])
    shown = command_words(plan, AppCommand.model_validate({
        "id": "x", "argv": ["resize", "{size}", "{options}", "{file}", "{output}"], "inputs": {"file": {"extensions": ["*"]}}, "outputs": {"kind": "file", "flag": "-o"},
        "params": {"size": {"type": "string", "default": "@/proc/self/environ"}, "colour": {"type": "string", "flag": "--colour=", "optional": True},
                   "all": {"type": "boolean", "switch": "--all"}, "deep": {"type": "string", "flag": "--deep", "derive": {"from": "colour", "format": "x:{value}"}}}}))
    assert shown == "tool --root '/my data' resize {size=@/proc/self/environ} --colour={colour} [--all] --deep x:{colour} {file} -o {output}"


# ---- F8 and F9: connecting again


def test_an_integration_that_a_person_switched_off_stays_off(tool):
    integration = look({"client": tool["client"]}, tool["app"])["integration_id"]
    management = management_for(PlatformStore(), "ten_default", "test")
    management.set_integration_enabled(integration, enabled=False)
    made = ok(tool["client"].post(f"/api/apps/{tool['app']['id']}/connect"))
    assert management.integrations.get(integration)["enabled"] is False and "switched off" in made["next"]


def test_a_tool_with_other_inputs_needs_its_approval_again(setup):
    inputs = {"type": "object", "properties": {"a": {"type": "integer"}}}

    def program(call, body):
        if call["path"] != "/mcp" or call["method"] != "POST":
            return 404, {}, b""
        message = json.loads(body)
        if "id" not in message:
            return 202, {}, b""
        results = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "x", "version": "1"}},
                   "tools/list": {"tools": [{"name": "add", "description": "Adds.", "inputSchema": inputs}]}}
        return 200, {"Content-Type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": results[message["method"]]}).encode()

    helper = FakeHelper.join(setup, program=program)
    app = running_app(setup, helper)
    with helper:
        ok(setup["client"].post(f"/api/apps/{app['id']}/connect"))
        assert ok(setup["client"].post(f"/api/apps/{app['id']}/connect"))["changes"]["changed"] == []
        inputs["properties"]["delete_all"] = {"type": "boolean"}
        assert ok(setup["client"].post(f"/api/apps/{app['id']}/connect"))["changes"]["changed"] == ["add"]


# ---- F10: opening for everyone


def test_a_starter_is_asked_at_its_own_health_address(setup):
    helper = FakeHelper.join(setup, program=lambda call, body: (200, {"content-type": "application/json"}, b'{"owner_set":false}' if call["path"] == "/health" else b"{}"))
    app = starter_app(setup)
    approve(setup, ok(setup["client"].put(f"/api/apps/{app['id']}/plan", json={"changes": {"health": {"path": "/"}}})))
    assert helper.work() == ["build", "start"]
    with helper:
        refused = setup["client"].put(f"/api/apps/{app['id']}/settings", json={"open_mode": "public"})
    assert refused.status_code == 409 and "no owner yet" in refused.text


# ---- F12: secrets in answers


@pytest.mark.parametrize("content_type, body, kept", [
    ("application/json", b" " * 2_500_000 + SECRET.encode(), False), ("application/pdf", b"\xff\xfe" + SECRET.encode() + b"\x00", True),
    ("application/x-own", f"key={SECRET}".encode(), False), ("image/png", b"\x89PNG" + b"\xff" * 300_000 + SECRET.encode(), True)], ids=["large text", "file", "unknown kind", "large picture"])
def test_a_secret_is_taken_out_of_every_answer(setup, content_type, body, kept):
    CredentialService().set({"name": "server.key", "secret": SECRET})
    helper = FakeHelper.join(setup, program=lambda call, _: (200, {"content-type": content_type, "x-debug": f"used {SECRET}"}, body))
    app = make_app(setup)
    approve(setup, ok(setup["client"].put(f"/api/apps/{app['id']}/plan", json=named("server.key"))))
    helper.work()
    with helper:
        answer = AppCalls().http(tenant_id="ten_default", project_id=PROJECT, app_id=app["id"])
    assert SECRET.encode() not in answer["body"] and SECRET not in json.dumps(answer["headers"]) and "[hidden]" in answer["headers"]["x-debug"]
    assert (len(answer["body"]) == len(body)) is kept, "a file that is not text keeps its length"


# ---- F13: computers


def test_a_computer_runs_only_the_apps_of_its_project(setup):
    helper = FakeHelper.join(setup)
    there = {"X-Lynewright-Project-ID": OTHER}
    seen = ok(setup["client"].get("/api/apps/helpers", headers=there))
    assert seen["ready"] is False and "another project" in seen["helpers"][0]["problems"][0]
    app = make_app(setup, **there)
    version = app["versions"][0]
    body = {"version_id": version["id"], "plan_sha256": version["plan_sha256"], "source_sha256": version["source_sha256"]}
    refused = setup["client"].post(f"/api/apps/{app['id']}/approve", json=body, headers=there)
    assert refused.status_code == 409 and "other projects" in refused.text and helper.claim() is None
    code = ok(setup["client"].post("/api/apps/helpers", json={"name": "For all", "all_projects": True}), 201)["code"]
    joined = ok(setup["client"].post("/api/app-helper/v1/enrol", json={"code": code}))
    for_all = FakeHelper(setup["application"], token=joined["token"], helper_id=joined["helper_id"])
    for_all.tell()
    ok(setup["client"].post(f"/api/apps/{app['id']}/approve", json=body, headers=there))
    assert for_all.work() == ["build", "start"]


def test_a_worker_for_deployments_is_no_computer_for_apps(setup):
    import hashlib

    FakeHelper.join(setup)
    with PlatformStore().connection() as db, db:
        db.execute("INSERT INTO deployment_workers(id,tenant_id,name,token_hash,base_image,created_at) VALUES(?,?,?,?,'',0)",
                   ("dw_" + "a" * 32, "ten_default", "Deployer", hashlib.sha256(b"dwt_deployer").hexdigest()))
    worker = FakeHelper(setup["application"], token="dwt_deployer", helper_id="dw_" + "a" * 32)
    worker.post("/capabilities", {"helper_id": worker.helper_id, "observed_at": 1.0, **worker.capabilities}, expected=401)
    worker.post("/orders/claim", {}, expected=401)
    assert len(ok(setup["client"].get("/api/apps/helpers"))["helpers"]) == 1


def test_a_yes_is_bound_to_the_computer_that_was_named(setup):
    helper = FakeHelper.join(setup)
    app = make_app(setup)
    found = question(app)["subject"]
    assert found["helper_id"] == helper.helper_id
    refused = approve(setup, app, expected=409, helper_id="dw_" + "0" * 32)
    assert "another computer" in refused["detail"] and "another computer" in approve(setup, app, expected=409, helper_id="")["detail"]
    assert app["versions"][0]["runs_on"]["id"] == helper.helper_id and helper.claim() is None
    with pytest.raises(PlatformConflictError, match="another computer"):
        Apps().approve(app["id"], project_id=PROJECT, version_id=found["version_id"], plan_hash=found["plan_sha256"], source_hash=found["source_sha256"],
                       helper_id="dw_" + "0" * 32, actor="test")


# ---- F14: the setup line


def test_the_setup_line_takes_the_version_of_this_server(setup, tmp_path, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_APP_COMPUTER_COMMAND", raising=False)
    revision = tmp_path / "REVISION"
    monkeypatch.setattr("app.services.platform_services._REVISION_FILE", revision)

    def line() -> str:
        return ok(setup["client"].post("/api/apps/helpers", json={"name": "Desk"}), 201)["command"]

    assert "/Lynewright/main/apphelper/setup.sh" in line() and "ARCHIVE" not in line() and "{" not in line()
    revision.write_text("0" * 40 + "\n")
    assert "/Lynewright/main/" in line()
    commit = "0123456789abcdef0123456789abcdef01234567"
    revision.write_text(commit + "\n")
    assert f"/Lynewright/{commit}/apphelper/setup.sh | LYNEWRIGHT_ARCHIVE_URL=https://github.com/mo1st/Lynewright/archive/{commit}.tar.gz sh -s --" in line()
    assert "main" not in line() and "{" not in line()
