from types import SimpleNamespace

import pytest

from app.integrations.recoverable_executor.provider import RecoverableExecutor
from app.services.platform_services import PlatformValidationError


def test_executor_capabilities_is_read_only_and_other_operations_keep_their_risk():
    schemas = RecoverableExecutor.operation_schemas
    assert (schemas['capabilities']['read_only'], schemas['capabilities']['risk_class']) == (True, 'READ_ONLY')
    assert {
        name: (schema['read_only'], schema['risk_class'])
        for name, schema in schemas.items() if name != 'capabilities'
    } == {
        'submit': (False, 'PUBLICATION'),
        'status': (True, 'READ_ONLY'),
        'result': (False, 'PUBLICATION'),
        'cancel': (False, 'DESTRUCTIVE'),
    }


@pytest.mark.parametrize('field', ['tenant_id', 'project_id', 'integration_id'])
def test_executor_binding_refuses_each_mismatch_without_disclosing_values(field, monkeypatch):
    sdk = SimpleNamespace(tenant_id='private-tenant', project_id='private-project', integration_id='private-integration')
    scope = vars(sdk).copy()
    scope[field] = 'private-wrong-value'
    adapter = RecoverableExecutor()
    monkeypatch.setattr(adapter, '_request', lambda *args, **kwargs: {'scope': scope})
    with pytest.raises(PlatformValidationError) as failure:
        adapter._capabilities(sdk, 'private-token')
    assert field in str(failure.value)
    assert 'private-' not in str(failure.value)


@pytest.mark.parametrize('scope', [None, {}, {'tenant_id': 't'}, {'tenant_id': 't', 'project_id': 'p', 'integration_id': 'i', 'extra': 'x'}])
def test_executor_binding_refuses_legacy_or_malformed_scope(scope, monkeypatch):
    sdk = SimpleNamespace(tenant_id='t', project_id='p', integration_id='i')
    adapter = RecoverableExecutor()
    monkeypatch.setattr(adapter, '_request', lambda *args, **kwargs: {'scope': scope})
    with pytest.raises(PlatformValidationError, match='valid credential scope'):
        adapter._capabilities(sdk, 'token')


def test_executor_binding_accepts_exact_scope(monkeypatch):
    sdk = SimpleNamespace(tenant_id='t', project_id='p', integration_id='i')
    value = {'scope': vars(sdk).copy(), 'service_status': 'ready'}
    adapter = RecoverableExecutor()
    monkeypatch.setattr(adapter, '_request', lambda *args, **kwargs: value)
    assert adapter._capabilities(sdk, 'token') == value


# --- submit reads the host idempotency key from the SDK's invocation context ---

from app.tests.executor_submit_support import INTENT, FakeHTTP, fake_sdk  # noqa: E402


def _ctx(key):
    return SimpleNamespace(idempotency_key=key)


def test_submit_uses_sdk_context_key_when_kwarg_is_none():
    http = FakeHTTP()
    sdk = fake_sdk(_ctx('host-key-12345'), http)
    result = RecoverableExecutor().invoke(sdk, 'submit', {'intent': dict(INTENT)}, invocation_context=None)
    assert result['job_id'] == 'job-1'
    assert [body['idempotency_key'] for body in http.posts] == ['host-key-12345']


def test_submit_explicit_kwarg_context_still_wins():
    http = FakeHTTP()
    sdk = fake_sdk(_ctx('sdk-key-12345'), http)
    RecoverableExecutor().invoke(sdk, 'submit', {'intent': dict(INTENT)}, invocation_context=_ctx('kwarg-key-123'))
    assert http.posts[0]['idempotency_key'] == 'kwarg-key-123'


@pytest.mark.parametrize('context', [None, _ctx(None), _ctx(''), _ctx('short'), _ctx('x' * 129)])
def test_submit_without_valid_host_key_fails_closed_before_any_http(context):
    http = FakeHTTP()
    with pytest.raises(PlatformValidationError, match='host idempotency key'):
        RecoverableExecutor().invoke(fake_sdk(context, http), 'submit', {'intent': dict(INTENT)}, invocation_context=None)
    assert http.calls == [] and http.posts == []
