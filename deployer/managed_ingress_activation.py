"""Trusted-local, signed one-shot private ingress activation journal."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer import managed_generation_supervisor as generation
from deployer import managed_ingress_activation_contract as contract
from deployer import managed_ingress_forwarding as forwarding
from deployer import managed_ingress_image as image
from deployer import managed_ingress_launcher as launcher
from deployer import managed_profile_bootstrap as profile
from deployer import managed_readiness_provision as readiness
from deployer.management_config import owned_file
from deployer.management_journal import canonical

_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _target_storage_protocol(binding):
    return binding['target'].get('storage_identity_protocol', 'device-inode.v1')
_FIELDS = ('installation', 'generation', 'api_id', 'mcp_id', 'api_ip', 'mcp_ip', 'origin', 'binding_sha256', 'database_identity_sha256', 'stores_sha256')


def _operator(installation, registration):
    raw = profile._root_file(profile.ROOT / (installation + '.ingress-operator.json'), 4096)
    grant = json.loads(raw, object_pairs_hook=profile._unique)
    if (not isinstance(grant, dict) or set(grant) != {'protocol', 'installation', 'runtime_uid', 'actor', 'purpose', 'expires_at', 'enabled'}
            or canonical(grant) != raw or grant['protocol'] != 'lynewright.ingress-operator.v1'
            or grant['installation'] != installation or type(grant['runtime_uid']) is not int
            or grant['runtime_uid'] != registration['runtime_uid'] or grant['enabled'] is not True
            or grant['purpose'] != 'private-ingress-activation' or type(grant['expires_at']) is not int
            or grant['expires_at'] <= time.time() or not isinstance(grant['actor'], str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}', grant['actor'])):
        raise ValueError('Ingress operator authorization unavailable')
    return grant


def _table(db):
    db.execute('CREATE TABLE IF NOT EXISTS ingress_activations (id TEXT PRIMARY KEY, nonce TEXT NOT NULL UNIQUE, installation TEXT NOT NULL, generation TEXT NOT NULL, status TEXT NOT NULL, intent BLOB NOT NULL, digest TEXT NOT NULL, binding BLOB NOT NULL, signature TEXT, evidence BLOB)')


def _row(db, operation_id):
    if not isinstance(operation_id, str) or not re.fullmatch(r'[a-f0-9]{32}', operation_id):
        raise ValueError('Activation unavailable')
    db.row_factory = __import__('sqlite3').Row
    row = db.execute('SELECT * FROM ingress_activations WHERE id=?', (operation_id,)).fetchone()
    if row is None:
        raise ValueError('Activation unavailable')
    return row


def _authorization(installation, generation_id):
    registration, root = generation._identity(installation, generation_id)
    grant = _operator(installation, registration)
    state = readiness._state(installation, generation_id)
    if state[0] != registration or state[1] != root:
        raise ValueError('Activation identity changed')
    admin_id = readiness._admin(state[4], state[2])
    return registration, root, grant, admin_id


def _authorized(installation, generation_id, authorize, binding=None):
    state = _authorization(installation, generation_id)
    if authorize is not None:
        current = authorize(installation, generation_id)
        if (not isinstance(current, dict) or set(current) != {'actor', 'service_configuration_sha256'}
                or current['actor'] != state[2]['actor'] or not re.fullmatch(r'[a-f0-9]{64}', current['service_configuration_sha256'])
                or (binding is not None and current['service_configuration_sha256'] != binding.get('management_service_configuration_sha256'))):
            raise ValueError('Activation authorization unavailable')
        return state, current
    return state, None


def _snapshot(installation, generation_id, *, require_probe, authorize=None):
    registration, root, grant, admin_id = _authorization(installation, generation_id)
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE:
        raise ValueError('Activation source changed')
    facts = launcher._facts(installation, generation_id)
    if facts[0] != registration or facts[1] != root:
        raise ValueError('Ingress identity changed')
    ingress = launcher.observe(installation, generation_id)
    if ingress['status'] != 'running':
        raise ValueError('Ingress unavailable')
    with closing(generation._journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,container_id FROM ingress_containers WHERE installation=? AND generation=?', (installation, generation_id)).fetchone()
    if row is None or row[0] != 'running' or row[2] != ingress['container_id']:
        raise ValueError('Ingress binding unavailable')
    ingress_binding = json.loads(row[1])
    target = forwarding.verified_target(installation, generation_id)
    storage_protocol = generation._storage_protocol(registration)
    if (target.storage_identity_protocol != storage_protocol
            or facts[3].get('storage_identity_protocol', 'device-inode.v1') != storage_protocol):
        raise ValueError('Storage identity protocol changed')
    live = launcher.live(installation, generation_id)
    token_path = root / (installation + '.' + generation_id + '.mcp-token')
    token_identity = readiness._token_identity(token_path, target.storage_identity_protocol)
    token = owned_file(token_path, private=True, limit=4096)
    if readiness._token_identity(token_path, target.storage_identity_protocol) != token_identity:
        raise ValueError('Readiness credential changed')
    if require_probe:
        probe = launcher.probe(installation, generation_id)
        if probe.get('status') != 'verified' or probe.get('binding_sha256') != target.binding_sha256 or probe.get('boot_id') != live['boot_id']:
            raise ValueError('Ingress transport unavailable')
        if launcher.live(installation, generation_id) != live:
            raise ValueError('Ingress state changed')
    public_target = {name: getattr(target, name) for name in _FIELDS}
    if target.storage_identity_protocol == 'lynewright.ext4-storage-object.v2':
        public_target['storage_identity_protocol'] = target.storage_identity_protocol
    binding = {'registration': registration, 'grant': grant, 'admin_id': admin_id, 'ingress': facts[2],
               'generation_binding': facts[3], 'resources': facts[4], 'ingress_binding': ingress_binding,
               'target': public_target, 'credential_identity': token_identity,
               'credential_sha256': hashlib.sha256(token).hexdigest(),
               'sources': {'activation': _SOURCE, 'launcher': launcher._SOURCE, 'supervisor': generation._SOURCE,
                           'image_verifier': image._SOURCE, 'contract': hashlib.sha256(Path(contract.__file__).read_bytes()).hexdigest(),
                           'forwarding': hashlib.sha256(Path(forwarding.__file__).read_bytes()).hexdigest(),
                           'readiness': readiness._SOURCE}}
    if authorize is not None:
        current = authorize(installation, generation_id)
        if current['actor'] != grant['actor']:
            raise ValueError('Activation authorization unavailable')
        binding['management_service_configuration_sha256'] = current['service_configuration_sha256']
    if _authorized(installation, generation_id, authorize, binding)[0] != (registration, root, grant, admin_id):
        raise ValueError('Authorization changed')
    return root, binding, live, token, facts[2]


def _check_row(row, installation, generation_id, allowed):
    intent, binding = json.loads(row['intent']), json.loads(row['binding'])
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    if (row['installation'] != installation or row['generation'] != generation_id or row['status'] not in allowed
            or intent['operation_id'] != row['id'] or intent['nonce'] != row['nonce'] or digest != row['digest']
            or intent['host_binding_sha256'] != hashlib.sha256(canonical(binding)).hexdigest()
            or intent['installation'] != installation or intent['generation'] != generation_id
            or intent['actor'] != binding['grant']['actor'] or intent['target'] != binding['target']
            or intent['audience'] != binding['target']['origin']
            or intent['ingress'] != {'container_id': binding['ingress_binding']['container_id'], 'startup': binding['ingress_binding']['startup']}):
        raise ValueError('Activation record changed')
    return intent, binding


def _verify_signature(intent, signature, ingress):
    contract.verify(intent, signature, ingress['activation_key'], intent['installation'], intent['ingress']['startup'])


def _verify_retained(intent, signature, binding, installation):
    ingress = image.read_registration(installation)
    if ingress != binding['ingress']:
        raise ValueError('Activation authority changed')
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(ingress['activation_key'])).verify(bytes.fromhex(signature), canonical(intent))
    except (InvalidSignature, ValueError, TypeError):
        raise ValueError('Activation signature unavailable') from None


def prepare(installation, generation_id, *, authorize=None):
    _authorized(installation, generation_id, authorize)
    root, binding, live, _, ingress = _snapshot(installation, generation_id, require_probe=True, authorize=authorize)
    _authorized(installation, generation_id, authorize, binding)
    if (live['status'] != 'closed' or live['inflight'] != 0 or live['drain_verified'] is not True
            or (live['last_close'] and live['last_close']['phase'] != 'completed')
            or (live['last_activation'] and live['last_activation']['phase'] in {'draining', 'uncertain'})):
        raise ValueError('Ingress is not safely closed')
    now = int(time.time())
    if binding['grant']['expires_at'] <= now + 1:
        raise ValueError('Operator grant expires too soon')
    intent = {'protocol': 'lynewright.private-ingress-activation.v1', 'purpose': 'private-ingress-activation',
              'installation': installation, 'generation': generation_id, 'audience': binding['target']['origin'],
              'actor': binding['grant']['actor'], 'operation_id': secrets.token_hex(16), 'nonce': secrets.token_hex(32),
              'boot_id': live['boot_id'], 'expected_revision': live['revision'],
              'ingress': {'container_id': binding['ingress_binding']['container_id'], 'startup': binding['ingress_binding']['startup']},
              'target': binding['target'], 'host_binding_sha256': hashlib.sha256(canonical(binding)).hexdigest(),
              'issued_at': now, 'expires_at': min(now + 300, binding['grant']['expires_at']), 'lease_seconds': 20}
    digest = contract.validate(intent, installation, intent['ingress']['startup'])
    with closing(generation._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        for identifier, raw in db.execute("SELECT id,intent FROM ingress_activations WHERE installation=? AND status IN ('pending','approved')", (installation,)).fetchall():
            if json.loads(raw)['expires_at'] <= time.time():
                db.execute("UPDATE ingress_activations SET status='expired' WHERE id=?", (identifier,))
        if db.execute("SELECT 1 FROM ingress_activations WHERE installation=? AND status IN ('pending','approved','dispatching','confirmed','uncertain')", (installation,)).fetchone():
            raise ValueError('Activation already reserved')
        if db.execute('SELECT count(*) FROM ingress_activations WHERE installation=?', (installation,)).fetchone()[0] >= 128:
            raise ValueError('Activation limit reached')
        _authorized(installation, generation_id, authorize, binding)
        db.execute('INSERT INTO ingress_activations VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (intent['operation_id'], intent['nonce'], installation, generation_id, 'pending', canonical(intent), digest, canonical(binding), None, None))
        db.commit()
    return {'id': intent['operation_id'], 'status': 'pending', 'intent': intent, 'digest': digest, 'cutover_authorized': False}


def decide(installation, generation_id, operation_id, signature, *, authorize=None):
    _, root, _, _ = _authorization(installation, generation_id)
    with closing(generation._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        row = _row(db, operation_id)
        intent, binding = _check_row(row, installation, generation_id, {'pending'})
        _verify_signature(intent, signature, image.read_registration(installation))
        _, current, live, _, ingress = _snapshot(installation, generation_id, require_probe=False, authorize=authorize)
        if current != binding or live['boot_id'] != intent['boot_id'] or live['revision'] != intent['expected_revision'] or live['status'] != 'closed':
            raise ValueError('Activation binding changed')
        _verify_signature(intent, signature, ingress)
        _authorized(installation, generation_id, authorize, binding)
        db.execute("UPDATE ingress_activations SET status='approved',signature=? WHERE id=? AND status='pending'", (signature, operation_id))
        db.commit()
    return {'id': operation_id, 'status': 'approved', 'cutover_authorized': False}


def _match(live, intent, digest):
    last = live['last_activation']
    if (live['boot_id'] != intent['boot_id'] or not isinstance(last, dict) or last['id'] != intent['operation_id']
            or last['intent_sha256'] != digest or last['target_sha256'] != intent['target']['binding_sha256']
            or last['generation'] != intent['generation'] or last['phase'] not in {'active', 'expired', 'closed'}
            or type(last['expires_at']) not in (float, int) or not math.isfinite(last['expires_at'])
            or last['expires_at'] > intent['expires_at'] or live['revision'] < intent['expected_revision'] + 1
            or (last['phase'] in {'active', 'expired'} and live['revision'] != intent['expected_revision'] + 1)):
        return None
    if last['phase'] == 'active' and (live['status'] != 'open' or live['active_target'] != {'generation_id': intent['generation'], 'binding_sha256': intent['target']['binding_sha256']}):
        return None
    if last['phase'] in {'expired', 'closed'} and (live['status'] != 'closed' or live['active_target'] is not None or live['drain_verified'] is not True):
        return None
    return {'phase': last['phase'], 'boot_id': live['boot_id'], 'revision': live['revision'], 'lease_expires_at': last['expires_at'], 'intent_sha256': digest}


def apply(installation, generation_id, operation_id, *, authorize=None):
    _, root, _, _ = _authorization(installation, generation_id)
    with closing(generation._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        row = _row(db, operation_id)
        intent, binding = _check_row(row, installation, generation_id, {'approved'})
        _verify_signature(intent, row['signature'], image.read_registration(installation))
        _authorized(installation, generation_id, authorize, binding)
        db.execute("UPDATE ingress_activations SET status='dispatching' WHERE id=? AND status='approved'", (operation_id,))
        db.commit()
        try:
            _, current, live, token, ingress = _snapshot(installation, generation_id, require_probe=True, authorize=authorize)
            _verify_signature(intent, row['signature'], ingress)
            if (current != binding or live['boot_id'] != intent['boot_id'] or live['revision'] != intent['expected_revision']
                    or live['status'] != 'closed' or live['inflight'] != 0 or live['drain_verified'] is not True
                    or (live['last_close'] and live['last_close']['phase'] != 'completed')
                    or (live['last_activation'] and live['last_activation']['phase'] in {'draining', 'uncertain'})):
                raise ValueError('Activation binding changed')
            _, current_digest, private = generation._configuration(root, installation)
            if (current_digest != binding['generation_binding']['config_sha256']
                    or readiness._token_identity(root / (installation + '.' + generation_id + '.mcp-token'), _target_storage_protocol(binding)) != binding['credential_identity']
                    or owned_file(root / (installation + '.' + generation_id + '.mcp-token'), private=True, limit=4096) != token
                    or _authorization(installation, generation_id) != (binding['registration'], root, binding['grant'], binding['admin_id'])):
                raise ValueError('Activation authority changed')
            preflight = launcher._control(installation, generation_id, {
                'action': 'activation_preflight', 'boot_id': intent['boot_id'], 'intent': intent,
                'signature': row['signature'], 'key': private['LYNEWRIGHT_MANAGED_READINESS_KEY'],
                'token': token.decode('ascii')})
            if (set(preflight) != {'status', 'receipt', 'boot_id', 'revision', 'intent_sha256', 'target_sha256'}
                    or preflight['status'] != 'preflight' or not isinstance(preflight['receipt'], str)
                    or not re.fullmatch(r'[a-f0-9]{64}', preflight['receipt'])
                    or preflight['boot_id'] != intent['boot_id'] or preflight['revision'] != intent['expected_revision']
                    or preflight['intent_sha256'] != row['digest']
                    or preflight['target_sha256'] != intent['target']['binding_sha256']):
                raise ValueError('Activation preflight unavailable')
            db.execute('BEGIN IMMEDIATE')
            status = db.execute('SELECT status FROM ingress_activations WHERE id=?', (operation_id,)).fetchone()
            if status is None or status[0] != 'dispatching':
                raise ValueError('Activation outcome changed')
            _, after_preflight, preflight_live, current_token, preflight_ingress = _snapshot(
                installation, generation_id, require_probe=False, authorize=authorize)
            if (after_preflight != binding or preflight_ingress != ingress
                    or preflight_live['boot_id'] != intent['boot_id']
                    or preflight_live['revision'] != intent['expected_revision']
                    or preflight_live['status'] != 'closed' or preflight_live['inflight'] != 0
                    or preflight_live['drain_verified'] is not True):
                raise ValueError('Activation binding changed')
            _, current_digest, current_private = generation._configuration(root, installation)
            token_path = root / (installation + '.' + generation_id + '.mcp-token')
            if (current_digest != binding['generation_binding']['config_sha256']
                    or readiness._token_identity(token_path, _target_storage_protocol(binding)) != binding['credential_identity']
                    or owned_file(token_path, private=True, limit=4096) != current_token or current_token != token
                    or _authorization(installation, generation_id) != (binding['registration'], root, binding['grant'], binding['admin_id'])):
                raise ValueError('Activation authority changed')
            _authorized(installation, generation_id, authorize, binding)
            _verify_signature(intent, row['signature'], image.read_registration(installation))
            result = launcher._control(installation, generation_id, {
                'action': 'activate', 'boot_id': intent['boot_id'], 'intent': intent,
                'signature': row['signature'], 'receipt': preflight['receipt']})
            evidence = _match(result, intent, row['digest'])
            if evidence is None:
                raise ValueError('Activation outcome unverified')
            db.commit()
            _, after, current_live, _, ingress_after = _snapshot(installation, generation_id, require_probe=True, authorize=authorize)
            if after != binding or ingress_after != ingress or evidence is None or _match(current_live, intent, row['digest']) is None:
                raise ValueError('Activation outcome unverified')
            _verify_signature(intent, row['signature'], ingress_after)
            _authorized(installation, generation_id, authorize, binding)
            evidence = _match(current_live, intent, row['digest']) | {'health_verified': True}
            cursor = db.execute("UPDATE ingress_activations SET status='confirmed',evidence=? WHERE id=? AND status='dispatching'", (canonical(evidence), operation_id))
            if cursor.rowcount != 1:
                raise ValueError('Activation outcome changed')
        except BaseException:
            db.execute("UPDATE ingress_activations SET status='uncertain' WHERE id=? AND status='dispatching'", (operation_id,))
            if db.in_transaction:
                db.commit()
            raise
    return {'id': operation_id, 'status': 'confirmed', 'evidence': evidence, 'cutover_authorized': False}


def get(installation, generation_id, operation_id, *, authorize=None):
    _, root, grant, admin = _authorization(installation, generation_id)
    with closing(generation._journal(root)) as db:
        _table(db)
        row = _row(db, operation_id)
        intent, binding = _check_row(row, installation, generation_id, {'pending', 'approved', 'dispatching', 'confirmed', 'uncertain', 'expired', 'finished'})
        _authorized(installation, generation_id, authorize, binding)
        if grant != binding['grant'] or admin != binding['admin_id']:
            raise ValueError('Activation authorization changed')
        if row['status'] in {'approved', 'dispatching', 'confirmed', 'uncertain', 'finished'} or row['signature'] is not None:
            _verify_retained(intent, row['signature'], binding, installation)
        return {'id': operation_id, 'status': row['status'], 'intent': intent, 'digest': row['digest'],
                'evidence': json.loads(row['evidence']) if row['evidence'] else None, 'cutover_authorized': False}


def reconcile(installation, generation_id, operation_id, *, authorize=None):
    _, root, grant, admin = _authorization(installation, generation_id)
    with closing(generation._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        row = _row(db, operation_id)
        intent, binding = _check_row(row, installation, generation_id, {'dispatching', 'uncertain', 'confirmed', 'finished'})
        if grant != binding['grant'] or admin != binding['admin_id']:
            raise ValueError('Activation authorization changed')
        _verify_retained(intent, row['signature'], binding, installation)
        _, observed_binding, live, _, _ = _snapshot(installation, generation_id, require_probe=True, authorize=authorize)
        if observed_binding != binding:
            raise ValueError('Activation binding changed')
        evidence = _match(live, intent, row['digest'])
        observation = 'matched' if evidence is not None else ('boot-changed' if live['boot_id'] != intent['boot_id'] else 'unmatched')
        if evidence is None:
            status = 'finished' if row['status'] == 'finished' else 'uncertain'
            _authorized(installation, generation_id, authorize, binding)
            db.execute('UPDATE ingress_activations SET status=? WHERE id=?', (status, operation_id))
            evidence = json.loads(row['evidence']) if row['evidence'] else None
        else:
            status = 'confirmed' if evidence['phase'] == 'active' else 'finished'
            _authorized(installation, generation_id, authorize, binding)
            evidence = evidence | {'health_verified': True}
            db.execute('UPDATE ingress_activations SET status=?,evidence=? WHERE id=?', (status, canonical(evidence), operation_id))
        db.commit()
        return {'id': operation_id, 'status': status, 'observation': observation, 'evidence': evidence, 'cutover_authorized': False}


def main():
    if not sys.flags.isolated:
        raise SystemExit('Python isolated mode is required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'decide', 'apply', 'get', 'reconcile'))
    parser.add_argument('installation')
    parser.add_argument('generation')
    parser.add_argument('operation_id', nargs='?')
    parser.add_argument('--signature')
    args = parser.parse_args()
    try:
        if args.action == 'prepare' and args.operation_id is None and args.signature is None:
            result = prepare(args.installation, args.generation)
        elif args.action == 'decide' and args.operation_id and args.signature:
            result = decide(args.installation, args.generation, args.operation_id, args.signature)
        elif args.action in {'apply', 'get', 'reconcile'} and args.operation_id and args.signature is None:
            result = {'apply': apply, 'get': get, 'reconcile': reconcile}[args.action](args.installation, args.generation, args.operation_id)
        else:
            raise ValueError('Invalid arguments')
        print(json.dumps(result, sort_keys=True))
    except Exception:
        raise SystemExit('Ingress activation unavailable or unverified') from None


if __name__ == '__main__':
    main()
