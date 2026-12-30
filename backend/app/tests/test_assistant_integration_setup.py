from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import mcp_server
from app.services.assistant_tools import register_assistant_tools
from app.services.integration_drafts import IntegrationDraftService
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import PlatformConflictError, PlatformOperationError
from app.tests.test_integration_drafts import FakeHTTP, manager_for


@pytest.fixture
def setup_draft(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_INSTALL_POLICY", "open")
    monkeypatch.setattr("app.services.application_logging.log_event", lambda **_event: None)
    manager, db, store = manager_for()
    service = IntegrationDraftService(manager, project_id="prj_1", actor_id="reviewer", http=FakeHTTP())
    draft = service.create(source_kind="openapi_url", url="https://docs.example.test/openapi.json")
    value = draft["draft_json"]
    value["operations"][0]["enabled"] = True
    draft = service.update(draft["id"], value)
    actor = CapabilityActor(
        client_id="test-assistant", name="Test", client_type="mcp", permission_mode="custom",
        granted_capabilities=frozenset({"connections:request-setup", "integrations:install", "integrations:discover"}),
        tenant_id="ten_default", project_ids=("prj_1",),
    )
    registry = mcp_server.MCPToolRegistry(store)
    register_assistant_tools(registry, include_automation=True)
    monkeypatch.setattr(registry, "current_actor", lambda: actor)
    monkeypatch.setattr(registry, "consume_actor_call", lambda _actor: None)
    monkeypatch.setattr("app.services.assistant_tools._project", lambda _actor, _requested="": ("ten_default", "prj_1"))
    monkeypatch.setattr("app.services.integration_host.management_service", lambda *_args, **_kwargs: manager)
    yield registry, actor, service, draft
    db.close()


def test_setup_requires_human_decision_and_explicit_scope(setup_draft):
    registry, actor, _service, draft = setup_draft
    args = {"draft_id": draft["id"], "operation_id": "health"}
    with pytest.raises(PlatformConflictError, match="human"):
        registry.invoke("integrations.probe_draft", actor, args)
    restricted = replace(actor, granted_capabilities=frozenset({"integrations:discover"}))
    with pytest.raises(PlatformOperationError):
        registry.invoke("integrations.probe_draft", restricted, args)


def test_context_explains_managed_source_installation(setup_draft):
    registry, actor, _, _ = setup_draft
    reader = replace(actor, granted_capabilities=actor.granted_capabilities | {'system:read'})
    guidance = ' '.join(registry.invoke('assistant.context', reader, {})['guidance'])
    assert 'source_builds' in guidance and 'source_runtimes' in guidance
    assert 'worker must advertise readiness' in guidance
    assert 'does not yet build' not in guidance


def test_source_archive_acquisition_requires_setup_scope(setup_draft):
    registry, actor, _service, draft = setup_draft
    restricted = replace(actor, granted_capabilities=frozenset({"integrations:discover"}))
    with pytest.raises(PlatformOperationError, match="not authorized for this capability"):
        registry.invoke("integrations.acquire_source", restricted, {"draft_id": draft["id"]})


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_human_probe_then_separate_enable(setup_draft, monkeypatch, decision):
    registry, _actor, service, draft = setup_draft
    calls = []
    monkeypatch.setattr(IntegrationDraftService, "_probe_openapi", lambda *_args: calls.append(True) or {"value": {"ok": True}, "status_code": 200})
    async def approve(**kwargs):
        assert kwargs["subject"]["draft_id"] == draft["id"]
        return {"status": "approved" if decision == "approve" else "rejected", "decision": decision, "approved_by": "human:test"}
    monkeypatch.setattr(mcp_server, "request_human_approval", approve)
    result = asyncio.run(mcp_server._invoke_with_human_approval(
        registry, "integrations.probe_draft", {"draft_id": draft["id"], "operation_id": "health"}, None,
    ))
    if decision == "reject":
        assert result["status"] == "rejected" and not calls
        assert service.get(draft["id"])["status"] == "draft"
        return
    assert result["status"] == "probed" and len(calls) == 1
    enabled = asyncio.run(mcp_server._invoke_with_human_approval(
        registry, "integrations.enable_draft", {"draft_id": draft["id"]}, None,
    ))
    assert enabled["status"] == "enabled"
    assert service.management.integrations.get(enabled["enabled_integration_id"])["enabled"] is True


def test_edits_during_human_prompt_never_probe(setup_draft, monkeypatch):
    registry, _actor, service, draft = setup_draft
    calls = []
    monkeypatch.setattr(IntegrationDraftService, "_probe_openapi", lambda *_args: calls.append(True))
    async def approve(**_kwargs):
        changed = copy.deepcopy(draft["draft_json"])
        changed["endpoint_url"] = "https://changed.example.test"
        service.update(draft["id"], changed)
        return {"status": "approved", "decision": "approve", "approved_by": "human:test"}
    monkeypatch.setattr(mcp_server, "request_human_approval", approve)
    with pytest.raises(ValueError, match="changed"):
        asyncio.run(mcp_server._invoke_with_human_approval(
            registry, "integrations.probe_draft", {"draft_id": draft["id"], "operation_id": "health"}, None,
        ))
    assert not calls


def test_service_rechecks_snapshot_on_final_read(setup_draft, monkeypatch):
    _registry, _actor, service, draft = setup_draft
    approved = service.approval_snapshot(draft["id"])["fingerprint"]
    changed = copy.deepcopy(draft["draft_json"])
    changed["endpoint_url"] = "https://changed.example.test"
    service.update(draft["id"], changed)
    with pytest.raises(PlatformConflictError, match="changed"):
        service.probe(draft["id"], operation_id="health", expected_fingerprint=approved)


def test_assistant_probe_requires_fixed_document_and_read_method(setup_draft):
    _registry, _actor, service, draft = setup_draft
    value = copy.deepcopy(draft["draft_json"])
    value["openapi"] = {"url": "https://docs.example.test/mutable.json"}
    changed = service.update(draft["id"], value)
    with pytest.raises(PlatformConflictError, match="inline"):
        service.probe(draft["id"], operation_id="health", expected_fingerprint=service.approval_snapshot(draft["id"])["fingerprint"])
    value = copy.deepcopy(draft["draft_json"])
    value["openapi"]["inline"]["paths"]["/health"]["post"] = value["openapi"]["inline"]["paths"]["/health"].pop("get")
    service.update(changed["id"], value)
    with pytest.raises(PlatformOperationError, match="read-only"):
        service.probe(draft["id"], operation_id="health", expected_fingerprint=service.approval_snapshot(draft["id"])["fingerprint"])


def test_form_approval_and_telegram_fallback(setup_draft, monkeypatch):
    from app.services import mcp_human_approval as approvals
    _registry, actor, _service, draft = setup_draft
    class Context:
        session = SimpleNamespace(client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=SimpleNamespace(form={}))))
        async def elicit(self, **_kwargs):
            return SimpleNamespace(action="accept", data=SimpleNamespace(decision="approve", reason=""))
    context = Context()
    kwargs = dict(context=context, actor=actor, tool_name="integrations.probe_draft", project_id="prj_1",
                  subject={"draft_id": draft["id"]}, prompt="Review probe", telegram_summary="Review probe")
    assert asyncio.run(approvals.request_human_approval(**kwargs))["decision"] == "approve"
    context.session = SimpleNamespace(client_params=SimpleNamespace(capabilities=SimpleNamespace(elicitation=None)))
    async def telegram(**values):
        assert values["project_id"] == "prj_1" and values["key"]
        return {"status": "awaiting_telegram_approval"}
    monkeypatch.setattr(approvals, "_telegram_approval", telegram)
    assert asyncio.run(approvals.request_human_approval(**kwargs))["status"] == "awaiting_telegram_approval"


def test_repository_search_cache_and_rate_limit(setup_draft, monkeypatch):
    _registry, _actor, service, _draft = setup_draft
    calls = []
    def github(url):
        calls.append(url)
        return {"items": [{"id": 1, "full_name": "acme/project", "topics": None}], "total_count": 1}
    monkeypatch.setattr(service, "_github_json", github)
    first = service.search_github_repositories("example")
    cached = service.search_github_repositories("example")
    assert first["complete"] and cached["cache_hit"] and len(calls) == 1
    with service.store.connection() as db, db:
        db.execute("UPDATE github_repository_search_cache SET expires_at=0")
    def limited(_url):
        raise PlatformOperationError("GitHub API rate limit reached")
    monkeypatch.setattr(service, "_github_json", limited)
    stale = service.search_github_repositories("example")
    assert stale["stale_cache"] and not stale["complete"]
