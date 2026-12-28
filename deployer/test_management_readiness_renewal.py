"""Renewal adopts the stored digest only under a new human decision; it never resumes services."""
import hashlib
import json

import pytest

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as legacy
from deployer import managed_readiness_sign as signer
from deployer import management_readiness_refresh as refresh
from deployer.management_journal import canonical
from deployer.test_management_readiness_refresh import env, _seed_old_token


@pytest.fixture
def renewal(env, monkeypatch):
    _seed_old_token(env)
    registration, root, private, binding, resources, processes, ip, state, _ = env['snapshot']
    with supervisor._journal(root) as db:
        old = json.loads(db.execute('SELECT intent FROM readiness_provisions WHERE id=?', ('b' * 32,)).fetchone()[0])
        old.update(image_id=registration['image_id'], config_sha256=binding['config_sha256'],
                   resources=resources, processes=processes, mcp_ip=ip, state_evidence=state,
                   grant_purpose='private-managed-readiness', max_token_seconds=3600)
        digest = refresh._intent_digest(old)
        signature = env['key'].sign(canonical(legacy._decision(old, digest)))
        db.execute('UPDATE readiness_provisions SET intent=?,digest=?,signature=? WHERE id=?',
                   (canonical(old), digest, signature, 'b' * 32))
    env['ingress'] = {'container_id': env['config'].generation.members[2].container_id,
                      'running': True, 'boot_id': 'c' * 32, 'revision': 1}
    monkeypatch.setattr(refresh, '_closed_ingress', lambda _: dict(env['ingress']))
    def no_resume(*args):
        pytest.fail('Renewal invoked source-resume history')
    monkeypatch.setattr(refresh, '_source_resume', no_resume)
    return env


def approve(renewal):
    record = renewal['manager'].prepare('management-token')
    signer.validate(record)
    signature = renewal['key'].sign(canonical(legacy._decision(record['intent'], record['digest']))).hex()
    renewal['manager'].decide('management-token', record['id'], 'approve', signature)
    return record


def test_expired_unchanged_generation_renews_without_recovery_permission(renewal, monkeypatch):
    record = approve(renewal)
    assert record['intent']['source_resume_id'] is None and record['intent']['source_resume_digest'] is None
    assert record['policy'] == refresh.RENEWAL_POLICY
    assert record['policy']['prior_token_provenance'] == 'protected-local-receipt-not-token-byte-signature'
    assert record['intent']['previous']['token_sha256'] == hashlib.sha256(('lwo_' + 'o' * 40).encode()).hexdigest()
    monkeypatch.setattr(supervisor, 'readiness', lambda *_: {'status': 'ready', 'mcp_authenticated': True,
                                                          **renewal['snapshot'][7]})
    result = renewal['manager'].apply('management-token', record['id'])
    assert result['status'] == 'verified' and result['old_access_rejected'] is True
    snapshot = renewal['snapshot']
    assert legacy.verify_credential('test', 'source-v1', snapshot[0], snapshot[1], snapshot[2], snapshot[3],
                                    snapshot[4], snapshot[5], snapshot[1] / 'test.source-v1.mcp-token')[0] == snapshot[7]
    assert renewal['manager'].verify('management-token', record['id'])['status'] == 'verified'
    assert 'lwo_' not in repr(record) and 'secret-password' not in repr(record)
    with pytest.raises(ValueError):
        renewal['manager'].apply('management-token', record['id'])
    following = renewal['manager'].prepare('management-token')
    signer.validate(following)
    assert following['intent']['previous']['operation_id'] == record['id']


def use_v2_renewal(renewal, monkeypatch):
    protocol = refresh._V2_STORAGE
    registration, root = renewal['snapshot'][:2]
    renewal['config'].generation.storage_identity_protocol = protocol
    registration['storage_identity_protocol'] = protocol
    legacy_identity = legacy._token_identity

    def token_identity(path, identity_protocol=refresh._V1_STORAGE):
        if identity_protocol == protocol:
            return hashlib.sha256(str(path.stat().st_ino).encode()).hexdigest()
        return legacy_identity(path)

    monkeypatch.setattr(legacy, '_token_identity', token_identity)
    path = root / 'test.source-v1.mcp-token'
    with pytest.raises(ValueError, match='Unowned readiness credential'):
        renewal['manager'].prepare('management-token')
    with supervisor._journal(root) as db:
        old, evidence = map(json.loads, db.execute(
            'SELECT intent,evidence FROM readiness_provisions WHERE id=?', ('b' * 32,)).fetchone())
        old.update(protocol='lynewright.readiness-provision.v2', storage_identity_protocol=protocol)
        evidence.update(token_file_identity=token_identity(path, protocol),
                        token_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        digest = refresh._intent_digest(old)
        signature = renewal['key'].sign(canonical(legacy._decision(old, digest)))
        db.execute('UPDATE readiness_provisions SET intent=?,digest=?,signature=?,evidence=? WHERE id=?',
                   (canonical(old), digest, signature, canonical(evidence), 'b' * 32))


def test_v2_renewal_binds_protocol_and_retains_stable_token_identity(renewal, monkeypatch):
    use_v2_renewal(renewal, monkeypatch)
    protocol = refresh._V2_STORAGE
    root = renewal['root']
    path = root / 'test.source-v1.mcp-token'
    monkeypatch.setattr(supervisor, 'readiness', lambda *_: {'status': 'ready', 'mcp_authenticated': True,
                                                          **renewal['snapshot'][7]})
    record = approve(renewal)
    assert record['intent']['storage_identity_protocol'] == protocol
    assert renewal['manager'].apply('management-token', record['id'])['status'] == 'verified'
    with supervisor._journal(root) as db:
        retained = json.loads(db.execute('SELECT evidence FROM readiness_provisions WHERE id=?',
                                         (record['id'],)).fetchone()[0])
    assert retained['token_file_identity'] == retained['candidate_identity_sha256'] == legacy._token_identity(path, protocol)
    assert 'candidate_device' not in retained and 'candidate_inode' not in retained
    assert renewal['manager'].verify('management-token', record['id'])['status'] == 'verified'
    assert renewal['manager'].prepare('management-token')['intent']['previous']['operation_id'] == record['id']
    ready = supervisor.readiness

    def changed_token(*args):
        path.write_bytes(b'lwo_' + b'x' * 40)
        return ready(*args)

    monkeypatch.setattr(supervisor, 'readiness', changed_token)
    with pytest.raises(ValueError, match='credential changed during verification'):
        renewal['manager'].verify('management-token', record['id'])


def test_uncertain_renewal_never_reissues_during_reconcile(renewal, monkeypatch):
    record = approve(renewal)
    original = supervisor._bounded_probe
    calls = []
    def lose_issuance(args, data, **kwargs):
        if args[-1] == legacy._ISSUE:
            calls.append('issue')
            raise RuntimeError('lost issuance outcome')
        return original(args, data, **kwargs)
    monkeypatch.setattr(supervisor, '_bounded_probe', lose_issuance)
    with pytest.raises(RuntimeError):
        renewal['manager'].apply('management-token', record['id'])
    with pytest.raises(ValueError):
        renewal['manager'].apply('management-token', record['id'])
    result = renewal['manager'].reconcile('management-token', record['id'])
    assert result['status'] == 'uncertain' and result['replay_forbidden'] is True and calls == ['issue']


@pytest.mark.parametrize('changed', ['process', 'image', 'config', 'store', 'resources'])
def test_changed_generation_requires_recovery_instead_of_renewal(renewal, changed):
    snapshot = renewal['snapshot']
    if changed == 'process':
        snapshot[5]['api']['process_sha256'] = '9' * 64
    elif changed == 'image':
        snapshot[0]['image_id'] = 'sha256:' + '9' * 64
    elif changed == 'config':
        snapshot[3]['config_sha256'] = '9' * 64
    elif changed == 'store':
        snapshot[7]['stores_sha256'] = '9' * 64
    else:
        snapshot[4]['data_identity'] = '9' * 64
    with pytest.raises(ValueError, match='generation changed'):
        renewal['manager'].prepare('management-token')


@pytest.mark.parametrize('changed', ['boot_id', 'revision'])
def test_live_ingress_change_invalidates_approved_renewal(renewal, changed):
    record = approve(renewal)
    renewal['ingress'][changed] = 'd' * 32 if changed == 'boot_id' else 2
    with pytest.raises(ValueError, match='ingress changed'):
        renewal['manager'].apply('management-token', record['id'])
    assert (renewal['root'] / 'test.source-v1.mcp-token').read_text() == 'lwo_' + 'o' * 40
    assert not list(renewal['root'].glob('*.candidate'))


def test_renewal_needs_existing_provenance_and_current_grant(env, monkeypatch):
    monkeypatch.setattr(refresh, '_closed_ingress', lambda _: {'container_id': '1' * 64, 'running': False})
    with pytest.raises(ValueError):
        env['manager'].prepare('management-token')
    env['client'].readiness_refresh = False
    with pytest.raises(ValueError, match='unavailable'):
        env['manager'].prepare('management-token')


def test_changed_stored_bytes_are_not_adopted_without_matching_retained_identity(renewal):
    path = renewal['root'] / 'test.source-v1.mcp-token'
    path.write_text('lwo_' + 'x' * 41)
    with pytest.raises(ValueError):
        renewal['manager'].prepare('management-token')


@pytest.mark.parametrize('changed', ['resume', 'policy', 'extra', 'source'])
def test_signer_rejects_mixed_renewal_contracts(renewal, changed):
    record = renewal['manager'].prepare('management-token')
    intent = record['intent']
    if changed == 'resume':
        intent['source_resume_id'] = 'a' * 32
    elif changed == 'policy':
        intent['policy'] = refresh.POLICY
    elif changed == 'source':
        intent['refresh_source_sha256'] = '0' * 64
    else:
        intent['ingress_state']['active_target'] = 'unknown'
    record['digest'] = refresh._intent_digest(intent)
    with pytest.raises(ValueError):
        signer.validate(record)


def test_stored_refresh_digest_mismatch_refuses_before_renewal(renewal):
    with supervisor._journal(renewal['root']) as db:
        evidence = json.loads(db.execute('SELECT evidence FROM readiness_provisions WHERE id=?', ('b' * 32,)).fetchone()[0])
        evidence['token_sha256'] = '0' * 64
        db.execute('UPDATE readiness_provisions SET evidence=? WHERE id=?', (canonical(evidence), 'b' * 32))
    with pytest.raises(ValueError, match='digest changed'):
        renewal['manager'].prepare('management-token')


@pytest.mark.parametrize('running', [True, False])
def test_closed_ingress_proof_is_bounded_to_the_registered_member(env, monkeypatch, running):
    from deployer import managed_ingress_launcher
    member = env['config'].generation.members[2]
    observation = {'members': {member.container_id: {'role': 'ingress', 'running': running}}}
    monkeypatch.setattr(refresh, 'GenerationHost', lambda: type('Host', (), {'observe': lambda *_: observation})())
    state = {'status': 'closed', 'active_target': None, 'inflight': 0, 'drain_verified': True,
             'boot_id': 'a' * 32, 'revision': 1}
    monkeypatch.setattr(managed_ingress_launcher, 'live', lambda *_: state)
    expected = {'container_id': member.container_id, 'running': running}
    if running:
        expected.update(boot_id='a' * 32, revision=1)
    assert refresh._closed_ingress(env['config']) == expected


@pytest.mark.parametrize('field,value', [('status', 'open'), ('inflight', 1), ('drain_verified', False)])
def test_live_open_or_undrained_ingress_refuses(env, monkeypatch, field, value):
    from deployer import managed_ingress_launcher
    member = env['config'].generation.members[2]
    observation = {'members': {member.container_id: {'role': 'ingress', 'running': True}}}
    monkeypatch.setattr(refresh, 'GenerationHost', lambda: type('Host', (), {'observe': lambda *_: observation})())
    state = {'status': 'closed', 'active_target': None, 'inflight': 0, 'drain_verified': True,
             'boot_id': 'a' * 32, 'revision': 1}
    state[field] = value
    monkeypatch.setattr(managed_ingress_launcher, 'live', lambda *_: state)
    with pytest.raises(ValueError, match='closed and drained'):
        refresh._closed_ingress(env['config'])
