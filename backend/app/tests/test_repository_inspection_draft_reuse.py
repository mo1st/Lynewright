from __future__ import annotations

import base64
import json

import pytest

from app import mcp_server
from app.services.assistant_tools import register_assistant_tools
from app.services.platform_capabilities import CapabilityActor
from app.tests.test_integration_drafts import manager_for

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
URL = "https://github.com/acme/search"


class GithubFake:
    """Offline GitHub REST fake; the head of the default branch is mutable."""

    head = COMMIT_A

    def __init__(self, *_a, **_k):
        pass

    def validate_public_url(self, url):
        return {}

    def request(self, url, **_kwargs):
        if url.endswith("/repos/acme/search"):
            body = {"default_branch": "main", "name": "search"}
        elif "/git/ref/heads/" in url:
            body = {"object": {"type": "commit", "sha": type(self).head}}
        elif "/git/commits/" in url:
            body = {"sha": url.rsplit("/", 1)[1]}
        elif "/git/trees/" in url:
            body = {"tree": [{"path": "package.json", "type": "blob"}]}
        elif "/contents/" in url:
            body = {"encoding": "base64", "content": base64.b64encode(b'{"name":"search"}').decode()}
        else:
            raise AssertionError(url)
        return {"status_code": 200, "headers": {}, "body": json.dumps(body).encode()}


@pytest.fixture
def inspection(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "open")
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **_event: None)
    manager, db, store = manager_for()
    db.execute("INSERT INTO tenant_projects(project_id,tenant_id,name) VALUES('prj_2','ten_default','Other')")
    GithubFake.head = COMMIT_A
    monkeypatch.setattr("app.services.integration_drafts.HTTPService", GithubFake)
    actor = CapabilityActor(
        client_id="test-assistant", name="Test", client_type="mcp", permission_mode="custom",
        granted_capabilities=frozenset({"connections:request-setup", "integrations:discover"}),
        tenant_id="ten_default", project_ids=("prj_1", "prj_2"),
    )
    registry = mcp_server.MCPToolRegistry(store)
    register_assistant_tools(registry, include_automation=True)
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    monkeypatch.setattr("app.services.assistant_tools._project",
                        lambda _actor, requested="": ("ten_default", requested or "prj_1"))
    monkeypatch.setattr("app.services.integration_host.management_service", lambda *_args, **_k: manager)

    def inspect(url=URL, project="prj_1"):
        return registry.invoke("integrations.inspect_repository", actor, {"url": url, "project_id": project})

    def listed(project="prj_1"):
        return registry.invoke("integrations.list_drafts", actor, {"project_id": project})

    yield registry, inspect, listed
    db.close()


def _rows(listing):
    return listing["items"]


def test_inspect_repository_description_states_it_retains_a_draft(inspection):
    registry, _inspect, _listed = inspection
    definition = registry.get_definition("integrations.inspect_repository")
    assert "draft" in definition.description.lower()
    assert definition.read_only is False


def test_inspect_repository_returns_draft_id_and_adds_one_row(inspection):
    _registry, inspect, listed = inspection
    assert len(_rows(listed())) == 0
    first = inspect()
    assert first["id"].startswith("drf_") and first["status"] == "draft"
    assert first["source_ref"].endswith("/tree/" + COMMIT_A)
    assert len(_rows(listed())) == 1


def test_same_repository_and_commit_reuses_the_draft(inspection):
    _registry, inspect, listed = inspection
    first = inspect()
    second = inspect()
    assert second["id"] == first["id"]
    assert second["reused_existing_draft"] is True and first["reused_existing_draft"] is False
    assert len(_rows(listed())) == 1
    pinned = inspect(URL + "/tree/" + COMMIT_A)
    assert pinned["id"] == first["id"] and len(_rows(listed())) == 1


def test_different_commit_creates_a_new_draft(inspection):
    _registry, inspect, listed = inspection
    first = inspect()
    GithubFake.head = COMMIT_B
    second = inspect()
    assert second["id"] != first["id"]
    assert second["source_ref"].endswith("/tree/" + COMMIT_B)
    assert len(_rows(listed())) == 2


def test_other_project_never_reuses_a_draft(inspection):
    _registry, inspect, listed = inspection
    first = inspect(project="prj_1")
    other = inspect(project="prj_2")
    assert other["id"] != first["id"] and other["project_id"] == "prj_2"
    assert len(_rows(listed("prj_1"))) == 1 and len(_rows(listed("prj_2"))) == 1


def test_edited_draft_is_not_reused(inspection):
    registry, inspect, listed = inspection
    first = inspect()
    from app.services.integration_drafts import IntegrationDraftService
    from app.services.integration_host import management_service
    service = IntegrationDraftService(management_service("ten_default"), project_id="prj_1", actor_id="x")
    value = json.loads(json.dumps(first["draft_json"]))
    value["name"] = "edited"
    service.update(first["id"], value)
    again = inspect()
    assert again["id"] != first["id"]
    assert len(_rows(listed())) == 2
