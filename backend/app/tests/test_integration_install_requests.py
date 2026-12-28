"""Disposable-database coverage for controlled catalogue staging."""
import copy
import time

import pytest

from app.services.catalogue import CatalogueService, CatalogueError
from app.services.integration_install_requests import IntegrationInstallRequests
from app.services.platform_capabilities import CapabilityActor, allowed_capabilities
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError
from app.tests.test_catalogue_installation import _entry, _manager, _service


@pytest.fixture
def staging(tmp_path):
    manager, connections = _manager(tmp_path)
    entry = _entry("container")
    catalogue = _service(entry, {})
    service = IntegrationInstallRequests(manager, project_id="project-a", client_id="client-a", catalogue=catalogue)
    yield service, entry
    for db in connections:
        db.close()


def test_preview_has_no_install_effect(staging):
    service, entry = staging
    result = service.prepare(entry["id"], entry["version"])
    assert result["state"] == "prepared"
    assert result["ready_to_execute"] is False
    with pytest.raises(PlatformNotFoundError):
        service.management.integrations.get(entry["id"])


def test_same_package_stages_independently_in_two_tenants(tmp_path, monkeypatch):
    from pathlib import Path
    from app.services.integration_registry import IntegrationRegistry
    from app.services.integration_connections import ConnectionProfileService
    from app.services.integration_contributions import ContributionRegistry
    from app.services.integration_management import IntegrationManagementService
    from app.services.catalogue_installation import installation_target_key
    from app.tests.test_catalogue_installation import _native_manifest, _package_wheel, _cache_index
    monkeypatch.setenv('LYNEWRIGHT_PACKAGES_DIR', str(tmp_path/'packages'))
    integration_id = 'lynewright.integration.tenant-fixture'
    wheel = _package_wheel(_native_manifest(integration_id))
    entry = _entry('package', wheel, integration_id=integration_id)
    entry['permissions']['capabilities'] = ['system:read']
    entry['source'] = 'https://catalogue.example.test/lynewright_fixture_native-1.0.0-py3-none-any.whl'
    original, opened = _manager(tmp_path)
    _cache_index(original, [entry])
    registry = IntegrationRegistry(original.store, tenant_id='ten_clean', lynewright_version='0.1.0')
    connections = ConnectionProfileService(original.store, tenant_id='ten_clean', registry=registry)
    clean = IntegrationManagementService(registry, connections, ContributionRegistry(registry, connections=connections))
    catalogue = _service(entry, {entry['source']:wheel})
    paths = []
    try:
        for manager in (original, clean):
            service = IntegrationInstallRequests(manager, project_id='project', client_id='client', catalogue=catalogue)
            request = service.prepare(integration_id, '1.0.0')
            result = service.apply(request['request_id'], request['summary_hash'])
            assert result['state'] == 'staged', result
            installed = manager.integrations.get(integration_id)
            assert not installed['enabled'] and not installed['granted_capabilities']
            paths.append(Path(installed['configuration']['catalogue_package']['wheel_directory']))
        assert paths[0] != paths[1]
        assert paths[0] == tmp_path/'packages'/integration_id/'1.0.0'
        assert paths[1] == tmp_path/'packages'/'__tenants__'/'ten_clean'/integration_id/'1.0.0'
        assert all((path/'lynewright_fixture_native-1.0.0-py3-none-any.whl').read_bytes() == wheel for path in paths)
        with original.store.connection() as db:
            keys = {row[0] for row in db.execute('SELECT integration_id FROM integration_install_targets')}
        assert keys == {integration_id, installation_target_key('ten_clean', integration_id)}
    finally:
        for db in opened:
            db.close()


def test_apply_registers_disabled_and_repeated_apply_does_not_dispatch(staging, monkeypatch):
    service, entry = staging
    preview = service.prepare(entry["id"], entry["version"])
    result = service.apply(preview["request_id"], preview["summary_hash"])
    assert result["state"] == "staged", result
    installed = service.management.integrations.get(entry["id"])
    assert not installed["enabled"]
    assert not installed["granted_capabilities"]
    monkeypatch.setattr("app.services.integration_install_requests.CatalogueInstaller.install",
                        lambda *_a, **_kw: pytest.fail("Repeated application dispatched twice"))
    assert service.apply(preview["request_id"], preview["summary_hash"])["state"] == "staged"


def test_preview_scope_is_bound_to_client_and_project(staging):
    service, entry = staging
    preview = service.prepare(entry["id"], entry["version"])
    for project, client in (("project-b", "client-a"), ("project-a", "client-b")):
        other = IntegrationInstallRequests(service.management, project_id=project, client_id=client, catalogue=service.catalogue)
        with pytest.raises(PlatformNotFoundError):
            other.get(preview["request_id"])


def test_wrong_hash_and_expired_preview_do_not_install(staging):
    service, entry = staging
    preview = service.prepare(entry["id"], entry["version"])
    with pytest.raises(PlatformConflictError):
        service.apply(preview["request_id"], "0" * 64)
    with service.store.connection() as db:
        db.execute("UPDATE integration_install_requests SET expires_at=? WHERE id=?", (time.time() - 1, preview["request_id"]))
        db.commit()
    with pytest.raises(PlatformConflictError):
        service.apply(preview["request_id"], preview["summary_hash"])
    assert service.get(preview["request_id"])["state"] == "expired"


def test_catalogue_change_refuses_effect_and_keeps_claim(staging):
    service, entry = staging
    preview = service.prepare(entry["id"], entry["version"])
    old = service.catalogue.installation_snapshot
    service.catalogue.installation_snapshot = lambda *args: {**old(*args), "serial": 10}
    result = service.apply(preview["request_id"], preview["summary_hash"])
    assert result["state"] == "needs_attention"
    with pytest.raises(PlatformNotFoundError):
        service.management.integrations.get(entry["id"])
    with service.store.connection() as db:
        assert db.execute("SELECT 1 FROM integration_install_targets WHERE integration_id=?", (entry["id"],)).fetchone()


def test_interrupted_request_is_not_replayed(staging, monkeypatch):
    service, entry = staging
    preview = service.prepare(entry["id"], entry["version"])
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr("app.services.integration_install_requests.CatalogueInstaller.install", interrupt)
    with pytest.raises(KeyboardInterrupt):
        service.apply(preview["request_id"], preview["summary_hash"])
    assert service.apply(preview["request_id"], preview["summary_hash"])["state"] == "installing"


def test_snapshot_reads_entry_and_attribution_from_one_row(monkeypatch):
    import json
    entry = _entry("container")
    service = CatalogueService()
    rows = []
    def cache():
        rows.append(1)
        return {"serial": 3, "verified_key_id": "trusted", "index_sha256": "a" * 64,
                "index_bytes": json.dumps({"entries": [entry]}).encode()}
    monkeypatch.setattr(service, "_cache_row", cache)
    monkeypatch.setattr("app.services.catalogue.is_signing_key_trusted", lambda key: key == "trusted")
    assert service.installation_snapshot(entry["id"], entry["version"])["serial"] == 3
    assert len(rows) == 1
    monkeypatch.setattr("app.services.catalogue.is_signing_key_trusted", lambda _key: False)
    with pytest.raises(CatalogueError):
        service.installation_snapshot(entry["id"], entry["version"])


def test_legacy_full_access_does_not_inherit_install_permission():
    actor = CapabilityActor("old", "Old", "mcp", "full", frozenset())
    assert "integrations:install" not in allowed_capabilities(actor)
