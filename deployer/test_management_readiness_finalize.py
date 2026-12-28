"""Completion adopts retained bytes under a new signature; it cannot replay issuance."""
import json
import time

import pytest

from deployer import management_readiness_finalize as finalize
from deployer import management_readiness_refresh as refresh
from deployer import managed_readiness_provision as legacy
from deployer import managed_readiness_sign as signer
from deployer import managed_generation_supervisor as supervisor
from deployer.management_journal import canonical
from deployer.test_management_readiness_refresh import env
from deployer.test_management_readiness_renewal import renewal, approve, use_v2_renewal


@pytest.fixture
def retained(renewal, monkeypatch, request):
    if getattr(request, 'param', False):
        use_v2_renewal(renewal, monkeypatch)
    parent = approve(renewal)
    def interrupted(*_):
        raise RuntimeError('Interrupted after authentication')
    monkeypatch.setattr(renewal['manager'], '_before_revoke', interrupted)
    with pytest.raises(RuntimeError):
        renewal['manager'].apply('management-token', parent['id'])
    assert renewal['manager'].get('management-token', parent['id'])['status'] == 'uncertain'
    original = supervisor._bounded_probe
    def no_issue(args, data, **kwargs):
        assert args[-1] != legacy._ISSUE, 'Completion must never issue another token'
        return original(args, data, **kwargs)
    monkeypatch.setattr(supervisor, '_bounded_probe', no_issue)
    return {**renewal, 'parent': parent, 'finalizer': finalize.ReadinessFinalizer(renewal['manager'])}


def approved(retained):
    manager = retained['finalizer']
    record = manager.prepare('management-token', retained['parent']['id'])
    signer.validate(record)
    signature = retained['key'].sign(canonical(legacy._decision(record['intent'], record['digest']))).hex()
    manager.decide('management-token', record['id'], 'approve', signature)
    return record


@pytest.mark.parametrize('retained', [False, True], indirect=True, ids=['v1', 'v2'])
def test_completion_preserves_expiry_and_never_reissues(retained):
    record = approved(retained)
    manager = retained['finalizer']
    expiry = record['intent']['candidate']['expires_at']
    assert manager.apply('management-token', record['id'])['status'] == 'verified'
    assert (retained['root'] / 'test.source-v1.mcp-token').read_text() == 'lwo_' + 'n' * 40
    parent = retained['manager']._row(retained['root'], retained['parent']['id'])
    assert parent['status'] == 'verified'
    assert json.loads(parent['evidence'])['expires_at'] == expiry
    assert json.loads(parent['evidence'])['finalized_by'] == record['id']
    snapshot = retained['snapshot']
    assert legacy.verify_credential('test', 'source-v1', snapshot[0], snapshot[1], snapshot[2], snapshot[3],
                                    snapshot[4], snapshot[5], snapshot[1] / 'test.source-v1.mcp-token')[0] == snapshot[7]
    assert finalize.ReadinessFinalizer(retained['manager']).get('management-token', record['id'])['status'] == 'verified'
    assert 'lwo_' not in repr(record)
    with pytest.raises(ValueError):
        manager.apply('management-token', record['id'])


@pytest.mark.parametrize('change', ['candidate', 'grant', 'config', 'ingress', 'actor', 'expired'])
def test_drift_refuses_before_revocation(retained, monkeypatch, change):
    record = approved(retained)
    if change == 'candidate':
        (retained['root'] / record['intent']['candidate']['name']).write_bytes(b'lwo_' + b'x' * 40)
    elif change == 'grant':
        retained['client'].readiness_refresh = False
    elif change == 'config':
        retained['manager'].identity.path.write_text('{"version":2}')
    elif change == 'ingress':
        retained['ingress']['revision'] += 1
    elif change == 'actor':
        retained['client'].id = 'another'
    else:
        monkeypatch.setattr(finalize.time, 'time', lambda: record['intent']['candidate']['expires_at'] + 1)
    monkeypatch.setattr(retained['manager'], '_revoke_previous', lambda *_: pytest.fail('Revocation before validation'))
    with pytest.raises(ValueError):
        retained['finalizer'].apply('management-token', record['id'])


def test_second_prepare_and_concurrent_apply_refused(retained, monkeypatch):
    record = approved(retained)
    manager = retained['finalizer']
    with pytest.raises(Exception):
        manager.prepare('management-token', retained['parent']['id'])
    revoke = retained['manager']._revoke_previous
    calls = []
    def nested(*args):
        calls.append(True)
        with pytest.raises(ValueError):
            manager.apply('management-token', record['id'])
        return revoke(*args)
    monkeypatch.setattr(retained['manager'], '_revoke_previous', nested)
    manager.apply('management-token', record['id'])
    assert calls == [True]


def test_publication_result_lost_reconciles_without_host_replay(retained, monkeypatch):
    record = approved(retained)
    manager = retained['finalizer']
    finish = manager.finish
    monkeypatch.setattr(manager, 'finish', lambda *_: (_ for _ in ()).throw(RuntimeError('journal unavailable')))
    with pytest.raises(RuntimeError):
        manager.apply('management-token', record['id'])
    assert manager.get('management-token', record['id'])['status'] == 'uncertain'
    monkeypatch.setattr(manager, 'finish', finish)
    monkeypatch.setattr(retained['manager'], '_revoke_previous', lambda *_: pytest.fail('Replay revocation'))
    monkeypatch.setattr(retained['manager'], '_publish', lambda *_: pytest.fail('Replay publication'))
    assert manager.reconcile('management-token', record['id'])['status'] == 'verified'


def test_failed_publication_stays_fenced_and_cannot_reapply(retained, monkeypatch):
    record = approved(retained)
    manager = retained['finalizer']
    monkeypatch.setattr(retained['manager'], '_publish', lambda *_: (_ for _ in ()).throw(RuntimeError('disk failure')))
    with pytest.raises(RuntimeError):
        manager.apply('management-token', record['id'])
    assert manager.reconcile('management-token', record['id'])['claim_held'] is True
    with pytest.raises(ValueError):
        manager.apply('management-token', record['id'])


def test_reconcile_rejects_changed_candidate_evidence(retained, monkeypatch):
    record = approved(retained)
    manager = retained['finalizer']
    monkeypatch.setattr(retained['manager'], '_publish', lambda *_: (_ for _ in ()).throw(RuntimeError('disk failure')))
    with pytest.raises(RuntimeError):
        manager.apply('management-token', record['id'])
    with supervisor._journal(retained['root']) as db:
        row = legacy._row(db, retained['parent']['id'])
        evidence = json.loads(row['evidence'])
        evidence['token_sha256'] = '0' * 64
        db.execute('UPDATE readiness_provisions SET evidence=? WHERE id=?', (canonical(evidence), row['id']))
    with pytest.raises(ValueError):
        manager.reconcile('management-token', record['id'])


def test_old_parent_deadline_does_not_extend_candidate_expiry(retained, monkeypatch):
    # The parent decision window may expire; the retained token lifetime may not.
    now = time.time()
    monkeypatch.setattr(finalize.time, 'time', lambda: now + 400)
    record = approved(retained)
    assert record['intent']['expires_at'] > retained['parent']['intent']['expires_at']
    assert retained['finalizer'].apply('management-token', record['id'])['status'] == 'verified'


def test_signer_rejects_changed_parent_or_candidate(retained):
    record = retained['finalizer'].prepare('management-token', retained['parent']['id'])
    record['parent']['intent']['scope'] = ['system:write']
    with pytest.raises(ValueError):
        signer.validate(record)


def retirement(retained, monkeypatch):
    parent = retained['manager']._row(retained['root'], retained['parent']['id'])
    expiry = json.loads(parent['evidence'])['expires_at']
    monkeypatch.setattr(finalize.time, 'time', lambda: expiry + 1)
    record = retained['finalizer'].prepare_retirement('management-token', retained['parent']['id'])
    signer.validate(record)
    signature = retained['key'].sign(canonical(legacy._decision(record['intent'], record['digest']))).hex()
    retained['finalizer'].decide('management-token', record['id'], 'approve', signature)
    return record


def candidate_revocation(retained, monkeypatch):
    import subprocess
    calls = []
    def probe(args, data, **kwargs):
        assert args[-1] == refresh._MCP_REVOKE
        assert json.loads(data) == {'token': 'lwo_' + 'n' * 40, 'client_id': 'client-new'}
        calls.append(True)
        return subprocess.CompletedProcess(args, 0, json.dumps(
            {'revocation_endpoint_accepted': True, 'old_access_rejected': True}).encode())
    monkeypatch.setattr(supervisor, '_bounded_probe', probe)
    return calls


def test_expired_candidate_retirement_revokes_only_candidate_then_allows_fresh_prepare(retained, monkeypatch):
    record = retirement(retained, monkeypatch)
    probes = supervisor._bounded_probe
    calls = candidate_revocation(retained, monkeypatch)
    manager = retained['finalizer']
    assert manager.apply('management-token', record['id'])['candidate_retired'] is True
    assert calls == [True]
    assert (retained['root'] / 'test.source-v1.mcp-token').read_text() == 'lwo_' + 'o' * 40
    assert (retained['root'] / record['intent']['candidate']['name']).is_file()
    parent = retained['manager']._row(retained['root'], retained['parent']['id'])
    assert parent['status'] == 'retired'
    monkeypatch.setattr(supervisor, '_bounded_probe', probes)
    with supervisor._journal(retained['root']) as db:
        assert db.execute("SELECT count(*) FROM readiness_provisions WHERE status IN ('pending','approved','issuing','publishing','uncertain')").fetchone()[0] == 0
    fresh = retained['manager'].prepare('management-token')
    assert fresh['id'] != retained['parent']['id'] and fresh['status'] == 'pending'


def test_retirement_refuses_live_candidate(retained):
    with pytest.raises(ValueError):
        retained['finalizer'].prepare_retirement('management-token', retained['parent']['id'])


@pytest.mark.parametrize('recorded', [True, False])
def test_retirement_reconcile_never_repeats_revocation(retained, monkeypatch, recorded):
    record = retirement(retained, monkeypatch)
    candidate_revocation(retained, monkeypatch)
    manager = retained['finalizer']
    finish = manager.finish
    if recorded:
        monkeypatch.setattr(manager, 'finish', lambda *_: (_ for _ in ()).throw(RuntimeError('journal unavailable')))
    else:
        monkeypatch.setattr(retained['manager'], '_revoke_previous', lambda *_: (_ for _ in ()).throw(RuntimeError('outcome lost')))
    with pytest.raises(RuntimeError):
        manager.apply('management-token', record['id'])
    monkeypatch.setattr(manager, 'finish', finish)
    monkeypatch.setattr(retained['manager'], '_revoke_previous', lambda *_: pytest.fail('Must not replay'))
    result = manager.reconcile('management-token', record['id'])
    assert result['status'] == ('verified' if recorded else 'uncertain')


def test_retirement_approval_cannot_authorize_publication(retained, monkeypatch):
    record = retirement(retained, monkeypatch)
    with supervisor._journal(retained['root']) as db:
        intent = record['intent']
        intent.update(policy=finalize.POLICY, protocol=finalize.POLICY['protocol'])
        db.execute('UPDATE readiness_candidate_completions SET intent=?,digest=? WHERE id=?',
                   (canonical(intent), refresh._sha(canonical(intent)), record['id']))
    with pytest.raises(ValueError):
        retained['finalizer'].apply('management-token', record['id'])


def test_retirement_new_consent_binds_reenrolled_same_actor_without_reusing_old_grant(retained, monkeypatch):
    retained['manager'].identity.path.write_text('{"version":2}')
    retained['client'].model_dump = lambda: {'id': 'manager', 'readiness_refresh': True, 'expires_at': 9999999999}
    record = retirement(retained, monkeypatch)
    assert record['intent']['grant_sha256'] != retained['parent']['intent']['grant_sha256']
    assert record['intent']['management_config_sha256'] != retained['parent']['intent']['management_config_sha256']
    calls = candidate_revocation(retained, monkeypatch)
    assert retained['finalizer'].apply('management-token', record['id'])['candidate_retired'] is True
    assert calls == [True]


@pytest.mark.parametrize('change', ['actor', 'ingress', 'source'])
def test_retirement_cannot_adopt_wrong_actor_or_changed_application(retained, monkeypatch, change):
    if change == 'actor':
        retained['client'].id = 'someone-else'
    elif change == 'ingress':
        retained['ingress']['revision'] += 1
    else:
        retained['snapshot'][5]['api']['process_sha256'] = '0' * 64
    with pytest.raises(ValueError):
        retirement(retained, monkeypatch)
