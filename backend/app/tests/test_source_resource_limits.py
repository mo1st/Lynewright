"""Admin resource limits: worker defaults, host ceilings and effective admission."""
import time

import pytest
from execution_contracts.mcp_service import TRANSPORT_RECIPE_SHA256
from execution_contracts.network_recipe import BROKER_RECIPE_SHA256

from app.services.platform_services import PlatformConflictError, PlatformStore, PlatformValidationError
from app.services.source_resource_limits import SourceResourceLimits
from app.tests.test_source_build_runtime_services import prepared, running, successful  # noqa: F401 (fixtures)

GIB = 1_073_741_824


def report(identity, **extra):
    base = {'worker_id': identity['id'], 'observed_at': int(time.time()), 'private_mcp_enabled': True,
            'rootless_podman': True, 'cgroup_v2': True, 'network_isolated': True, 'platforms': ['linux/amd64'],
            'transports': ['mcp_http', 'mcp_stdio'], 'transport_recipe_sha256': TRANSPORT_RECIPE_SHA256,
            'max_runtimes': 16, 'max_total_memory_bytes': 5 * GIB, 'max_memory_bytes': 5 * GIB, 'max_cpu_millis': 4000,
            'max_pids': 256, 'default_runtimes': 4, 'default_total_memory_bytes': 2 * GIB, 'default_memory_bytes': GIB,
            'default_cpu_millis': 2000, 'max_companion_image_bytes': 4 * GIB, 'default_companion_image_bytes': GIB,
            'host_memory_bytes': 8 * GIB, 'host_reserved_memory_bytes': 3 * GIB, 'host_cpu_millis': 4000,
            'brokered_http': True, 'companion_services': True, 'broker_recipe_sha256': BROKER_RECIPE_SHA256}
    return base | extra


def limits_service(prepared):
    db = prepared[0]
    return SourceResourceLimits(PlatformStore(lambda: db))


def by_key(view):
    return {item['key']: item for item in view['limits']}


def test_legacy_worker_report_keeps_its_advertised_limits(prepared):
    service = limits_service(prepared)
    worker = service.overview()['workers'][0]
    runtime = by_key(worker)
    # The fixture's legacy report has no defaults: its max_* values stay the limits.
    assert runtime['runtime_memory_bytes']['default'] == GIB
    assert runtime['runtime_memory_bytes']['ceiling'] == GIB
    assert runtime['runtime_memory_bytes']['effective'] == GIB
    assert runtime['companion_image_bytes']['ceiling'] == GIB
    assert runtime['build_memory_bytes']['available'] is False  # no build report in this fixture


def test_settings_raise_runtime_memory_within_host_ceiling(prepared):
    _, _, _, runtimes, identity, intent, _ = prepared
    runtimes.report_capabilities(identity, report(identity))
    successful(prepared)
    with pytest.raises(PlatformConflictError, match='capabilities do not match'):
        runtimes.prepare(intent.build_id, project_id='project-a', client_id='client-a', hosting={'memory_bytes': 2 * GIB})
    service = limits_service(prepared)
    view = service.update(identity['id'], {'runtime_memory_bytes': 2 * GIB}, actor='admin')
    assert by_key(view)['runtime_memory_bytes']['effective'] == 2 * GIB
    runtime = runtimes.prepare(intent.build_id, project_id='project-a', client_id='client-a', hosting={'memory_bytes': 2 * GIB})
    assert runtime['intent']['memory_bytes'] == 2 * GIB


def test_values_outside_bounds_are_refused_and_null_restores_default(prepared):
    _, _, _, runtimes, identity, _, _ = prepared
    runtimes.report_capabilities(identity, report(identity))
    service = limits_service(prepared)
    with pytest.raises(PlatformValidationError, match='ceiling'):
        service.update(identity['id'], {'runtime_memory_bytes': 6 * GIB}, actor='admin')
    with pytest.raises(PlatformValidationError, match='at least'):
        service.update(identity['id'], {'runtime_cpu_millis': 50}, actor='admin')
    with pytest.raises(PlatformValidationError, match='Unknown'):
        service.update(identity['id'], {'gpu_count': 1}, actor='admin')
    with pytest.raises(PlatformValidationError, match='whole number'):
        service.update(identity['id'], {'runtime_count': True}, actor='admin')
    service.update(identity['id'], {'runtime_cpu_millis': 3000}, actor='admin')
    view = service.update(identity['id'], {'runtime_cpu_millis': None}, actor='admin')
    assert by_key(view)['runtime_cpu_millis']['effective'] == 2000
    assert by_key(view)['runtime_cpu_millis']['configured'] is None
    assert view['updated_by'] == 'admin'


def test_lowering_below_current_use_warns_and_blocks_new_runtimes(prepared):
    _, _, _, runtimes, identity, intent, _ = prepared
    runtimes.report_capabilities(identity, report(identity, retained_runtimes=2, reserved_memory_bytes=536_870_912))
    running(prepared)
    service = limits_service(prepared)
    view = service.update(identity['id'], {'runtime_count': 1, 'runtime_total_memory_bytes': 134_217_728}, actor='admin')
    assert len(view['warnings']) == 2
    db = prepared[0]
    from app.services.source_resource_limits import effective_runtime_caps
    from execution_contracts.source_runtime import SourceRuntimeWorkerCapabilities
    row = db.execute("SELECT report_json FROM source_runtime_capabilities").fetchone()
    caps = effective_runtime_caps(db, 'ten_default', SourceRuntimeWorkerCapabilities.model_validate_json(row[0]))
    assert caps.max_runtimes == 1 and caps.max_total_memory_bytes == 134_217_728


def test_companion_image_size_follows_the_setting(prepared):
    _, _, _, runtimes, identity, intent, _ = prepared
    runtimes.report_capabilities(identity, report(identity))
    successful(prepared)
    companion = {'name': 'tts', 'image': 'ghcr.io/acme/tts@sha256:' + 'a' * 64, 'port': 8080,
                 'memory_bytes': 268_435_456, 'max_image_bytes': 3 * GIB}
    hosting = {'egress_profile': 'brokered_http', 'companions': [companion]}
    with pytest.raises(PlatformConflictError, match='image size limit'):
        runtimes.prepare(intent.build_id, project_id='project-a', client_id='client-a', hosting=hosting)
    limits_service(prepared).update(identity['id'], {'companion_image_bytes': 3 * GIB}, actor='admin')
    runtime = runtimes.prepare(intent.build_id, project_id='project-a', client_id='client-a', hosting=hosting)
    assert runtime['intent']['companions'][0]['max_image_bytes'] == 3 * GIB


def test_worker_summary_reports_effective_limits(prepared):
    _, _, _, runtimes, identity, _, _ = prepared
    runtimes.report_capabilities(identity, report(identity))
    limits_service(prepared).update(identity['id'], {'runtime_memory_bytes': 3 * GIB}, actor='admin')
    from app.services.source_runtimes import runtime_worker_summary
    summary = runtime_worker_summary(prepared[0], 'ten_default', identity['id'])
    assert summary['private_mcp_capabilities']['max_memory_bytes'] == 3 * GIB
    assert summary['private_mcp_capabilities']['max_total_memory_bytes'] == 2 * GIB
