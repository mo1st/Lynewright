import asyncio
import copy

import pytest

from deployer import managed_ingress_data as data
from deployer.test_managed_ingress_activation import setup, commit
from deployer.test_managed_ingress_data import startup


def durable_setup(renew=2, admission=60):
    runtime, intent, request = setup()
    durable = {k: v for k, v in intent.items() if k != 'lease_seconds'}
    durable.update(protocol=data.activation.DURABLE, purpose='private-ingress-durable-admission',
                   mode='durable', renew_seconds=renew, admission_max_seconds=admission)
    return runtime, durable, request


async def _open(runtime, durable, request, monkeypatch, identity):
    async def probe(*_): pass
    monkeypatch.setattr(data.engine, 'probe', probe)
    monkeypatch.setattr(data.engine, 'probe_identity', identity)
    req = request(durable)
    preflight = await runtime.handle(req)
    assert 'k' * 40 not in repr(preflight) and 't' * 40 not in repr(preflight)
    return req, await runtime.handle(commit(req, preflight))


@pytest.mark.parametrize('change', [
    {'renew_seconds': 1}, {'renew_seconds': 11}, {'renew_seconds': True}, {'admission_max_seconds': 59},
    {'admission_max_seconds': 2592001}, {'mode': 'lease'}, {'purpose': 'private-ingress-activation'},
    {'lease_seconds': 20},
])
def test_durable_contract_is_bounded_and_distinct_from_lease(change):
    _, durable, _ = durable_setup()
    assert data.activation.validate(durable, 'test', startup())
    with pytest.raises(ValueError):
        data.activation.validate({**durable, **change}, 'test', startup())
    lease = setup()[1]
    with pytest.raises(ValueError):
        data.activation.validate({**lease, 'protocol': data.activation.DURABLE}, 'test', startup())


def test_lease_policy_digest_changes_and_v1_lease_still_validates():
    _, lease, _ = setup()
    assert data.activation.validate(lease, 'test', startup())
    assert data.activation.POLICY['lease_seconds_max'] == 20


def test_durable_admission_outlives_lease_window_and_renews_identity_without_token(monkeypatch):
    async def run():
        runtime, durable, request = durable_setup(renew=2)
        seen = []
        async def identity(target, key):
            seen.append((target.binding_sha256, key))
        req, opened = await _open(runtime, durable, request, monkeypatch, identity)
        assert opened['status'] == 'open' and opened['last_activation']['mode'] == 'durable'
        await asyncio.sleep(6.5)  # beyond the renewal window without renewal, and beyond any v1-sized lease
        state = runtime.observe()
        assert state['status'] == 'open' and state['last_activation']['renewals'] >= 2
        assert all(key == b'k' * 40 for _, key in seen) and all(b't' * 40 != key for _, key in seen)
        closed = await runtime.handle({'action': 'close', 'boot_id': runtime.boot_id, 'operation_id': '9' * 32,
                                       'expected_revision': state['revision']})
        assert closed['status'] == 'closed' and closed['last_activation']['phase'] == 'closed'
        assert runtime.lease_task is None
    asyncio.run(run())


def test_failed_renewals_fail_closed_after_one_tolerated_miss(monkeypatch):
    async def run():
        runtime, durable, request = durable_setup(renew=2)
        calls = []
        async def identity(target, key):
            calls.append(1)
            raise ValueError('target unavailable')
        await _open(runtime, durable, request, monkeypatch, identity)
        await asyncio.sleep(2.5)
        assert runtime.observe()['status'] == 'open' and runtime.observe()['last_activation']['missed_renewals'] == 1
        await asyncio.wait_for(runtime.lease_task, 10)
        state = runtime.observe()
        assert state['status'] == 'closed' and state['last_activation']['phase'] == 'failed_closed'
        assert state['drain_verified'] and len(calls) >= 2
    asyncio.run(run())


def test_renewal_cannot_swap_target_binding(monkeypatch):
    async def run():
        runtime, durable, request = durable_setup(renew=2)
        async def identity(*_): pass
        await _open(runtime, durable, request, monkeypatch, identity)
        other = copy.deepcopy(durable['target'])
        other['binding_sha256'] = 'f' * 64
        with pytest.raises(ValueError, match='Verified target'):
            runtime.forwarder._renew_verified(data._target(other), 0)
        assert runtime.forwarder._target.binding_sha256 == durable['target']['binding_sha256']
        runtime.lease_task.cancel()
    asyncio.run(run())


def test_admission_maximum_expires_even_when_healthy(monkeypatch):
    async def run():
        runtime, durable, request = durable_setup(renew=2, admission=60)
        async def identity(*_): pass
        await _open(runtime, durable, request, monkeypatch, identity)
        started = runtime.observe()['last_activation']['renewed_at']
        real = data.time.time
        monkeypatch.setattr(data.time, 'time', lambda: real() + 61 if real() > started + 1 else real())
        await asyncio.wait_for(runtime.lease_task, 10)
        assert runtime.observe()['last_activation']['phase'] == 'expired' and runtime.observe()['status'] == 'closed'
    asyncio.run(run())


def test_durable_signature_and_replay_rules_match_lease(monkeypatch):
    async def run():
        runtime, durable, request = durable_setup()
        async def identity(*_): pass
        req, opened = await _open(runtime, durable, request, monkeypatch, identity)
        with pytest.raises(ValueError):
            await runtime.handle(req)  # same operation cannot preflight again
        forged = dict(req, intent={**durable, 'renew_seconds': 3})
        with pytest.raises(ValueError):
            await runtime.handle(forged)
        runtime.lease_task.cancel()
    asyncio.run(run())
