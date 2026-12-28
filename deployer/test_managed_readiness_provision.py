import hashlib
import json
import os
import sqlite3
import subprocess
import concurrent.futures
import threading
import time
import copy
import sys
import io
import email.message
import urllib.error
import urllib.request
import urllib.response

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, PrivateFormat, BestAvailableEncryption

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as provision
from deployer import managed_readiness_sign as signer
from deployer.management_journal import canonical
from deployer.test_managed_generation_supervisor import host


@pytest.fixture
def provisioning(host, monkeypatch):
    root, _, private, calls, _, _, _ = host
    supervisor.launch('test', 'g1')
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(provision, '_approver', lambda: key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    monkeypatch.setattr(provision, '_sync_directory', lambda _: None)
    def probe(args, data, **_kwargs):
        calls.append(args)
        request = json.loads(data)
        if args[-1] == supervisor._READINESS_PROBE:
            if request['role'] == 'mcp' and not request.get('identity_only'):
                assert request['token'] == 'lwo_' + 't' * 40
            result = {'role': request['role'], 'nonce': request['nonce'], 'database_identity_sha256': 'd' * 64,
                      'stores_sha256': 'e' * 64, 'mcp_authenticated': request['role'] == 'mcp' and not request.get('identity_only')}
        elif args[-1] == provision._AUTH:
            assert request['email'] == private['LYNEWRIGHT_BOOTSTRAP_EMAIL']
            result = {'admin_id': 7}
        elif args[-1] == provision._ISSUE:
            result = {'access_token': 'lwo_' + 't' * 40, 'expires_in': 3600, 'client_id': 'client-1'}
        else:
            pytest.fail('unexpected probe')
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())
    monkeypatch.setattr(supervisor, '_bounded_probe', probe)
    return host, key


@pytest.fixture
def provisioning_v2(host, monkeypatch):
    root, registration, private, calls, _, _, _ = host
    registration['storage_identity_protocol'] = 'lynewright.ext4-storage-object.v2'
    from backend.app import storage_identity
    monkeypatch.setattr(storage_identity, 'observe', lambda path: {
        'protocol': storage_identity.PROTOCOL, 'filesystem': 'ext4', 'filesystem_id': '1' * 16,
        'inode': abs(hash(str(path))) + 1, 'kind': 'directory' if path.is_dir() else 'file'})
    command = supervisor._command
    started = set()
    def inspect_v2(args, **kwargs):
        result = command(args, **kwargs)
        if args and args[0] == 'start':
            started.add('api' if args[-1].startswith('a') else 'mcp')
        if args[:2] == ['image', 'inspect'] and result.returncode == 0:
            value = json.loads(result.stdout)
            value[0]['Config']['Labels']['org.lynewright.storage-identity-protocol'] = 'lynewright.ext4-storage-object.v2'
            result.stdout = json.dumps(value).encode()
        elif args[:2] == ['container', 'inspect'] and result.returncode == 0:
            value = json.loads(result.stdout)
            for item in value:
                item['Config']['Labels']['org.opencontainers.image.version'] = 'v2'
                item['Config']['Labels']['org.lynewright.storage-identity-protocol'] = 'lynewright.ext4-storage-object.v2'
            result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(supervisor, '_command', inspect_v2)
    def observe(*_args):
        return {role: {'running': role in started, 'runtime_sha256': ('a' if role == 'api' else 'b') * 64,
                       'process_sha256': ('c' if role == 'api' else 'd') * 64} for role in ('api', 'mcp')}
    monkeypatch.setattr(supervisor, '_observe', observe)
    supervisor.launch('test', 'g2')
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(provision, '_approver', lambda: key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    monkeypatch.setattr(provision, '_sync_directory', lambda _: None)
    monkeypatch.setattr(storage_identity, 'identity_digest', lambda path: hashlib.sha256(
        f"{path.stat().st_dev}:{path.stat().st_ino}".encode()).hexdigest())

    def probe(args, data, **_kwargs):
        calls.append(args)
        request = json.loads(data)
        if args[-1] == supervisor._READINESS_PROBE:
            assert request['storage_identity_protocol'] == 'lynewright.ext4-storage-object.v2'
            result = {'role': request['role'], 'nonce': request['nonce'],
                      'database_identity_sha256': 'd' * 64, 'stores_sha256': 'e' * 64,
                      'mcp_authenticated': request['role'] == 'mcp' and not request.get('identity_only')}
        elif args[-1] == provision._AUTH:
            result = {'admin_id': 7}
        elif args[-1] == provision._ISSUE:
            result = {'access_token': 'lwo_' + 't' * 40, 'expires_in': 3600, 'client_id': 'client-1'}
        else:
            pytest.fail('unexpected probe')
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode())

    monkeypatch.setattr(supervisor, '_bounded_probe', probe)
    return host, key


def approve(record, key):
    signature = key.sign(canonical(provision._decision(record['intent'], record['digest']))).hex()
    intent = record['intent']
    return provision.decide(intent['installation_id'], intent['generation_id'], record['id'], signature)


def test_signed_provisioning_and_generation_specific_readback(provisioning):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    signer.validate(record)
    assert record['intent']['scope'] == ['system:read'] and record['intent']['max_token_seconds'] == 3600
    assert record['intent']['destination'] == 'test.g1.mcp-token'
    assert approve(record, key)['status'] == 'approved'
    result = provision.apply('test', 'g1', record['id'])
    assert result['status'] == 'verified' and result['cutover_authorized'] is False
    assert (host[0] / 'test.g1.mcp-token').read_bytes() == b'lwo_' + b't' * 40
    assert provision.get('test', 'g1', record['id'])['status'] == 'verified'
    assert supervisor.readiness('test', 'g1')['status'] == 'ready'
    assert 'lwo_' not in repr(result) and 'p' * 32 not in repr(record) and 's' * 40 not in repr(record)
    database = (host[0] / 'generations.sqlite3').read_bytes()
    assert b'lwo_' + b't' * 40 not in database and b'p' * 32 not in database and b's' * 40 not in database
    assert not any('lwo_' in str(call) or 'p' * 32 in str(call) for call in host[3])
    with pytest.raises(ValueError):
        provision.apply('test', 'g1', record['id'])
    (host[0] / 'test.g1.mcp-token').unlink()
    with pytest.raises(ValueError, match='has not expired'):
        provision.prepare('test', 'g1')


def test_v2_storage_provisioning_binds_protocol_file_identity_and_token_bytes(provisioning_v2):
    host, key = provisioning_v2
    record = provision.prepare('test', 'g2')
    signer.validate(record)
    assert record['intent']['protocol'] == 'lynewright.readiness-provision.v2'
    assert record['intent']['storage_identity_protocol'] == 'lynewright.ext4-storage-object.v2'
    assert approve(record, key)['status'] == 'approved'
    result = provision.apply('test', 'g2', record['id'])
    assert result['status'] == 'verified'
    with sqlite3.connect(host[0] / 'generations.sqlite3') as db:
        evidence = json.loads(db.execute('SELECT evidence FROM readiness_provisions WHERE id=?',
                                         (record['id'],)).fetchone()[0])
    assert evidence['token_sha256'] == hashlib.sha256(b'lwo_' + b't' * 40).hexdigest()
    assert evidence['token_file_identity'] == provision._token_identity(
        host[0] / 'test.g2.mcp-token', 'lynewright.ext4-storage-object.v2')
    assert supervisor.readiness('test', 'g2')['status'] == 'ready'
    token_path = host[0] / 'test.g2.mcp-token'
    token_path.write_bytes(b'lwo_' + b'x' * 40)
    with pytest.raises(ValueError, match='Signed readiness credential'):
        supervisor.readiness('test', 'g2')


def test_tampered_signature_and_changed_state_refuse(provisioning):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    with pytest.raises(ValueError, match='decision'):
        provision.decide('test', 'g1', record['id'], '0' * 128)
    approve(record, key)
    host[5]['a' * 64]['Image'] = 'sha256:' + 'f' * 64
    with pytest.raises(ValueError):
        provision.apply('test', 'g1', record['id'])
    assert not (host[0] / 'test.g1.mcp-token').exists()


@pytest.mark.parametrize('change', ['config', 'process', 'network_address'])
def test_changed_binding_after_approval_refuses_issuance(provisioning, change):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    if change == 'config':
        host[2]['LYNEWRIGHT_PUBLIC_URL'] = 'https://changed.test'
    elif change == 'process':
        host[5]['a' * 64]['State']['StartedAt'] = 'changed'
    else:
        mcp = host[5]['b' * 64]
        next(iter(mcp['NetworkSettings']['Networks'].values()))['IPAddress'] = '10.88.0.4'
    with pytest.raises(ValueError):
        provision.apply('test', 'g1', record['id'])
    assert not any(args[-1] == provision._ISSUE for args in host[3])


@pytest.mark.parametrize('failure', ['during_issue', 'after_issue', 'during_publish'])
def test_uncertain_issuance_never_replays(provisioning, monkeypatch, failure):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    original = supervisor._bounded_probe
    issued = []
    def broken(args, data, **kwargs):
        result = original(args, data, **kwargs)
        if args[-1] == provision._ISSUE:
            issued.append(True)
            if failure == 'during_issue':
                raise subprocess.TimeoutExpired('podman', 60)
            if failure == 'after_issue':
                monkeypatch.setattr(provision, '_check', lambda *_: (_ for _ in ()).throw(ValueError('changed')))
        return result
    monkeypatch.setattr(supervisor, '_bounded_probe', broken)
    if failure == 'during_publish':
        monkeypatch.setattr(provision, '_sync_directory', lambda _: (_ for _ in ()).throw(OSError('fsync')))
    with pytest.raises((ValueError, OSError, subprocess.TimeoutExpired)):
        provision.apply('test', 'g1', record['id'])
    assert provision.get('test', 'g1', record['id'])['status'] == 'uncertain'
    assert len(issued) == 1
    with pytest.raises(ValueError):
        provision.apply('test', 'g1', record['id'])
    assert len(issued) == 1


def test_existing_file_is_never_overwritten(provisioning):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    target = host[0] / 'test.g1.mcp-token'
    target.write_bytes(b'keep')
    with pytest.raises(ValueError):
        provision.apply('test', 'g1', record['id'])
    assert target.read_bytes() == b'keep'


def test_pending_or_uncertain_operation_blocks_another(provisioning):
    _, _key = provisioning
    provision.prepare('test', 'g1')
    with pytest.raises(ValueError, match='pending or uncertain'):
        provision.prepare('test', 'g1')


def test_nonce_is_uniquely_reserved_across_operations(provisioning):
    host, _ = provisioning
    record = provision.prepare('test', 'g1')
    with sqlite3.connect(host[0] / 'generations.sqlite3') as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('INSERT INTO readiness_provisions(id,nonce,installation,generation,status,intent,digest) VALUES(?,?,?,?,?,?,?)',
                       ('0' * 32, record['intent']['nonce'], 'test', 'g2', 'pending', canonical(record['intent']), record['digest']))


def test_expired_approval_and_wrong_generation_are_denied(provisioning, monkeypatch):
    _, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    with pytest.raises(ValueError):
        provision.get('test', 'other', record['id'])
    monkeypatch.setattr(provision.time, 'time', lambda: record['intent']['expires_at'] + 1)
    with pytest.raises(ValueError, match='approval changed'):
        provision.apply('test', 'g1', record['id'])


def test_concurrent_apply_issues_only_once(provisioning):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    barrier = threading.Barrier(2)
    def execute():
        barrier.wait()
        try:
            return provision.apply('test', 'g1', record['id'])['status']
        except (ValueError, sqlite3.OperationalError):
            return 'blocked'
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: execute(), range(2))) == ['blocked', 'verified']
    assert sum(args[-1] == provision._ISSUE for args in host[3]) == 1


def test_concurrent_preparations_reserve_once(provisioning):
    _, _key = provisioning
    barrier = threading.Barrier(2)
    def execute():
        barrier.wait()
        try:
            return provision.prepare('test', 'g1')['status']
        except (ValueError, sqlite3.OperationalError):
            return 'blocked'
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: execute(), range(2))) == ['blocked', 'pending']


def test_revoked_admin_before_effect_refuses_without_issuance(provisioning, monkeypatch):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    original = supervisor._bounded_probe
    def revoked(args, data, **kwargs):
        if args[-1] == provision._AUTH:
            return subprocess.CompletedProcess(args, 1, b'private error')
        return original(args, data, **kwargs)
    monkeypatch.setattr(supervisor, '_bounded_probe', revoked)
    with pytest.raises(ValueError, match='administrator'):
        provision.apply('test', 'g1', record['id'])
    assert not any(args[-1] == provision._ISSUE for args in host[3])


def test_preissuance_crash_retains_uncertain_claim(provisioning, monkeypatch):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    original = provision._check
    count = 0
    def crash(intent):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError('interrupted')
        return original(intent)
    monkeypatch.setattr(provision, '_check', crash)
    with pytest.raises(RuntimeError):
        provision.apply('test', 'g1', record['id'])
    assert provision.get('test', 'g1', record['id'])['status'] == 'uncertain'
    assert not any(args[-1] == provision._ISSUE for args in host[3])


def test_mismatched_mcp_database_refuses_before_approval(provisioning, monkeypatch):
    host, _ = provisioning
    original = supervisor._bounded_probe
    def changed(args, data, **kwargs):
        result = original(args, data, **kwargs)
        request = json.loads(data)
        if args[-1] == supervisor._READINESS_PROBE and request['role'] == 'mcp':
            value = json.loads(result.stdout)
            value['database_identity_sha256'] = 'f' * 64
            result.stdout = json.dumps(value).encode()
        return result
    monkeypatch.setattr(supervisor, '_bounded_probe', changed)
    with pytest.raises(ValueError, match='identity'):
        provision.prepare('test', 'g1')
    assert not any(args[-1] == provision._ISSUE for args in host[3])


def test_postpublication_authority_change_keeps_file_and_uncertain_claim(provisioning, monkeypatch):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    original = provision._check
    calls = 0
    def changed(intent):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise ValueError('authority changed')
        return original(intent)
    monkeypatch.setattr(provision, '_check', changed)
    with pytest.raises(ValueError, match='authority'):
        provision.apply('test', 'g1', record['id'])
    assert (host[0] / 'test.g1.mcp-token').exists()
    assert provision.get('test', 'g1', record['id'])['status'] == 'uncertain'
    with pytest.raises(ValueError):
        provision.apply('test', 'g1', record['id'])


def test_offline_signer_refuses_changed_scope_even_with_recomputed_digest(provisioning):
    _, _key = provisioning
    record = copy.deepcopy(provision.prepare('test', 'g1'))
    record['intent']['scope'] = ['system:read', 'deployments:write']
    record['digest'] = hashlib.sha256(canonical(record['intent'])).hexdigest()
    with pytest.raises(ValueError):
        signer.validate(record)


def test_replaced_token_is_not_accepted(provisioning):
    host, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    provision.apply('test', 'g1', record['id'])
    path = host[0] / 'test.g1.mcp-token'
    path.unlink()
    path.write_bytes(b'lwo_' + b'x' * 40)
    with pytest.raises(ValueError, match='credential'):
        supervisor.readiness('test', 'g1')


def test_unsigned_preexisting_token_is_not_accepted(host):
    supervisor.launch('test', 'g1')
    (host[0] / 'test.g1.mcp-token').write_bytes(b'lwc_' + b'x' * 40)
    with pytest.raises(ValueError, match='Signed readiness credential'):
        supervisor.readiness('test', 'g1')


@pytest.mark.parametrize('change', ['expired', 'approver_rotated'])
def test_readiness_refuses_expired_or_no_longer_trusted_issuance(provisioning, monkeypatch, change):
    _, key = provisioning
    record = provision.prepare('test', 'g1')
    approve(record, key)
    result = provision.apply('test', 'g1', record['id'])
    if change == 'expired':
        monkeypatch.setattr(provision.time, 'time', lambda: result['expires_at'] + 1)
    else:
        monkeypatch.setattr(provision, '_approver', lambda: b'x' * 32)
    with pytest.raises(ValueError, match='credential'):
        supervisor.readiness('test', 'g1')


@pytest.mark.parametrize('wrong_attempts', [0, 1])
def test_human_signer_binds_exact_request(provisioning, tmp_path, monkeypatch, capsys, wrong_attempts):
    _, key = provisioning
    record = provision.prepare('test', 'g1')
    request, secret = tmp_path / 'request.json', tmp_path / 'approver.pem'
    request.write_text(json.dumps(record))
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b'passphrase')))
    monkeypatch.setattr(sys, 'argv', ['managed_readiness_sign', str(request), str(secret)])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: True)
    monkeypatch.setattr('builtins.input', lambda _: 'approve')
    passwords = iter(['incorrect-readiness-passphrase'] * wrong_attempts + ['passphrase'])
    monkeypatch.setattr(signer.getpass, 'getpass', lambda _: next(passwords))
    signer.main()
    output = capsys.readouterr().out
    assert 'system:read' in output and 'one hour' in output
    assert 'incorrect-readiness-passphrase' not in output
    decision = json.loads(output.splitlines()[-1])
    assert provision.decide('test', 'g1', decision['operation_id'], decision['signature_hex'])['status'] == 'approved'


@pytest.mark.parametrize('scenario', ['wrong_passphrases', 'expired_wrong_passphrase', 'expired_correct_passphrase'])
def test_signer_stops_on_failed_unlock_or_expired_retry(provisioning, tmp_path, monkeypatch, capsys, scenario):
    _, key = provisioning
    record = provision.prepare('test', 'g1')
    request, secret = tmp_path / 'request.json', tmp_path / 'approver.pem'
    request.write_text(json.dumps(record))
    secret.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b'passphrase')))
    monkeypatch.setattr(sys, 'argv', ['managed_readiness_sign', str(request), str(secret)])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: True)
    monkeypatch.setattr('builtins.input', lambda _: 'approve')
    attempts = []
    def password(prompt):
        attempts.append(prompt)
        if scenario != 'wrong_passphrases':
            monkeypatch.setattr(signer.time, 'time', lambda: record['intent']['expires_at'] + 1)
        return 'passphrase' if scenario == 'expired_correct_passphrase' else 'incorrect-readiness-passphrase'
    monkeypatch.setattr(signer.getpass, 'getpass', password)
    with pytest.raises(SystemExit, match='no decision signed'):
        signer.main()
    assert len(attempts) == (3 if scenario == 'wrong_passphrases' else 1)
    output = capsys.readouterr().out
    assert 'signature_hex' not in output and 'incorrect-readiness-passphrase' not in output
    assert provision.get('test', 'g1', record['id'])['status'] != 'approved'


def test_readiness_approver_must_differ_from_release_keys(monkeypatch):
    key = bytes.fromhex('1a' * 32)
    monkeypatch.setattr(provision, '_root_file', lambda *_args, **_kwargs: key.hex().encode())
    monkeypatch.setattr(provision, '_trust_keys', lambda: (key, b'2' * 32))
    with pytest.raises(ValueError, match='independent'):
        provision._approver()


def test_fixed_oauth_redirect_handler_refuses_following(monkeypatch):
    monkeypatch.setattr(sys, 'stdin', io.StringIO('{}'))
    namespace = {}
    exec(provision._ISSUE.split('opener=')[0], namespace)
    assert namespace['NoRedirect']().redirect_request(None, None, None, None, None, None) is None
    calls = []
    class FakeHTTP(urllib.request.BaseHandler):
        handler_order = 100
        def http_open(self, request):
            calls.append(request.full_url)
            headers = email.message.Message()
            headers['Location'] = 'https://example.test/mcp-connect?request=fixed'
            response = urllib.response.addinfourl(io.BytesIO(b''), headers, request.full_url, 302)
            response.msg = 'Found'
            return response
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), FakeHTTP(), namespace['NoRedirect']())
    with pytest.raises(urllib.error.HTTPError) as error:
        opener.open('http://127.0.0.1/authorize')
    assert error.value.status == 302 and calls == ['http://127.0.0.1/authorize']
