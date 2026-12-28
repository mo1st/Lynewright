"""Freshly approved publication of one retained renewal candidate; never issues tokens."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer import management_readiness_refresh as refresh
from deployer import managed_readiness_provision as legacy
from deployer.management_config import owned_file
from deployer.management_journal import canonical

POLICY = {'protocol': 'lynewright.readiness-finalization.v1', 'candidate_issuance': 'never',
          'candidate_provenance': 'human-adoption-of-exact-retained-bytes',
          'expiry': 'original-candidate-expiry-never-extended', 'scope': ['system:read'],
          'revoke': 'idempotent-exact-previous-credential', 'publish': 'atomic-exact-owner-only-file',
          'reconcile': 'observation-only-no-issue-revoke-or-publication', 'traffic_opened': False}
RETIRE_POLICY = {**POLICY, 'protocol': 'lynewright.readiness-candidate-retirement.v1',
                 'publish': 'never', 'revoke': 'exact-expired-unpublished-candidate-only'}
_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_ID = re.compile(r'[a-f0-9]{32}')
_HEX = re.compile(r'[a-f0-9]{64}')


def validate(record, *, fresh=True):
    intent, parent = record['intent'], record['parent']
    policy = RETIRE_POLICY if intent.get('protocol') == RETIRE_POLICY['protocol'] else POLICY
    fields = {'protocol', 'id', 'parent_id', 'parent_digest', 'actor', 'installation_id', 'generation_id',
              'audience', 'management_audience', 'nonce', 'expires_at', 'approver_sha256', 'grant_sha256',
              'management_config_sha256', 'base_source_sha256', 'finalizer_sha256', 'candidate', 'previous', 'policy'}
    digest = refresh._sha(canonical(intent))
    if (set(intent) != fields or intent['protocol'] != policy['protocol'] or intent['policy'] != policy
            or record['id'] != intent['id'] or record['digest'] != digest
            or any(not isinstance(intent[k], str) or not _ID.fullmatch(intent[k]) for k in ('id', 'parent_id'))
            or any(not isinstance(intent[k], str) or not _HEX.fullmatch(intent[k]) for k in
                   ('parent_digest', 'nonce', 'approver_sha256', 'grant_sha256', 'management_config_sha256',
                    'base_source_sha256', 'finalizer_sha256'))
            or intent['base_source_sha256'] != refresh._SOURCE or intent['finalizer_sha256'] != _SOURCE
            or type(intent['expires_at']) is not int
            or (fresh and not time.time() < intent['expires_at'] <= time.time() + 300)
            or any(not isinstance(intent[k], str) or not refresh.supervisor._ID.fullmatch(intent[k])
                   for k in ('installation_id', 'generation_id', 'actor'))
            or set(parent) != {'intent', 'digest', 'signature_hex'}):
        raise ValueError('Invalid readiness finalization request')
    old = parent['intent']
    if (refresh._sha(canonical(old)) != parent['digest'] or parent['digest'] != intent['parent_digest']
            or old['id'] != intent['parent_id'] or old['refresh_protocol'] != refresh.RENEWAL_POLICY['protocol']
            or old['policy'] != refresh.RENEWAL_POLICY or old['refresh_source_sha256'] != refresh._SOURCE
            or old['scope'] != ['system:read'] or old['max_token_seconds'] != 3600
            or old['management_actor'] != intent['actor'] or old['installation_id'] != intent['installation_id']
            or old['generation_id'] != intent['generation_id'] or old['audience'] != intent['audience']
            or old['management_audience'] != intent['management_audience'] or intent['previous'] != old['previous']
            or old['approver_sha256'] != intent['approver_sha256']
            or (policy is POLICY and (old['grant_sha256'] != intent['grant_sha256']
                or old['management_config_sha256'] != intent['management_config_sha256']))):
        raise ValueError('Finalization parent binding changed')
    refresh.validate_renewal_shape(old)
    for name in ('audience', 'management_audience'):
        url = urlsplit(intent[name])
        if url.scheme != 'https' or not url.hostname or url.path != '/mcp' or url.username or url.password or url.query or url.fragment:
            raise ValueError('Invalid finalization audience')
    candidate = intent['candidate']
    protocol = refresh._credential_protocol(old)
    identity_fields = {'device', 'inode'} if protocol == refresh._V1_STORAGE else {'storage_identity_protocol'}
    if (set(candidate) != {'name', 'token_sha256', 'identity_sha256', 'size', 'client_id', 'expires_at'} | identity_fields
            or candidate['name'] != '.' + old['destination'] + '.' + old['id'] + '.candidate'
            or any(not isinstance(candidate[k], str) or not _HEX.fullmatch(candidate[k]) for k in ('token_sha256', 'identity_sha256'))
            or (protocol == refresh._V1_STORAGE and any(type(candidate[k]) is not int or candidate[k] < 0 for k in identity_fields))
            or candidate.get('storage_identity_protocol', refresh._V1_STORAGE) != protocol
            or type(candidate['size']) is not int
            or not 1 <= candidate['size'] <= 4096 or type(candidate['expires_at']) is not int
            or (policy is POLICY and fresh and not time.time() < candidate['expires_at'] <= time.time() + 3600)
            or (policy is RETIRE_POLICY and candidate['expires_at'] > time.time())
            or not isinstance(candidate['client_id'], str) or not refresh._CLIENT.fullmatch(candidate['client_id'])):
        raise ValueError('Invalid retained candidate')
    public = bytes.fromhex(record['approver_public_key'])
    if refresh._sha(public) != intent['approver_sha256']:
        raise ValueError('Finalization approver changed')
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(bytes.fromhex(parent['signature_hex']),
            canonical(legacy._decision(old, parent['digest'])))
    except (InvalidSignature, ValueError, TypeError):
        raise ValueError('Parent approval invalid') from None
    return intent, digest


class ReadinessFinalizer:
    def __init__(self, base):
        self.base = base

    def access(self, token):
        config, client = self.base.identity.authenticate(token)
        self.base._authorize(config, client)
        root = refresh._state(config.installation_id, config.generation.id)[1]
        return config, client, root

    @staticmethod
    def table(db):
        db.execute('''CREATE TABLE IF NOT EXISTS readiness_candidate_completions
            (id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, actor TEXT NOT NULL, status TEXT NOT NULL,
             intent BLOB NOT NULL, digest TEXT NOT NULL, signature BLOB, evidence BLOB)''')
        db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS active_readiness_candidate_completion ON readiness_candidate_completions(parent_id)
            WHERE status IN ('pending','approved','executing','uncertain','verified')''')

    def row(self, root, actor, operation):
        if not isinstance(operation, str) or not _ID.fullmatch(operation):
            raise ValueError('Finalization unavailable')
        with closing(refresh.supervisor._journal(root, create=False)) as db:
            db.row_factory = refresh.sqlite3.Row
            row = db.execute('SELECT * FROM readiness_candidate_completions WHERE id=? AND actor=?', (operation, actor)).fetchone()
        if row is None:
            raise ValueError('Finalization unavailable')
        return row

    def packet(self, root, row):
        intent = json.loads(row['intent'])
        parent = self.base._row(root, row['parent_id'])
        return {'id': row['id'], 'status': row['status'], 'intent': intent, 'digest': row['digest'],
                'parent': {'intent': json.loads(parent['intent']), 'digest': parent['digest'],
                           'signature_hex': bytes(parent['signature']).hex()},
                'approver_public_key': refresh._approver().hex(), 'cutover_authorized': False}

    def parent(self, token, root, parent_id, *, previous=True, retirement=False):
        parent = self.base._row(root, parent_id)
        if parent['status'] not in ({'uncertain'} if previous else {'uncertain', 'verified'}):
            raise ValueError('Parent is not an eligible uncertain renewal')
        intent = json.loads(parent['intent'])
        protocol = refresh._credential_protocol(intent)
        if intent.get('refresh_protocol') != refresh.RENEWAL_POLICY['protocol']:
            raise ValueError('Only unchanged-generation renewal candidates are supported')
        if retirement:
            # New retirement consent binds current grants; the expired parent's signature is historical evidence only.
            config, client, _ = self.access(token)
            registration, current_root, private, binding, resources, observed, ip, state, env_sha = refresh._state(config.installation_id, config.generation.id)
            if (parent['installation'] != config.installation_id or parent['generation'] != config.generation.id
                    or intent['id'] != parent['id'] or intent['nonce'] != parent['nonce']
                    or parent['digest'] != refresh._sha(canonical(intent))
                    or intent['management_actor'] != client.id or intent['management_audience'] != config.audience
                    or intent['installation_id'] != config.installation_id or intent['generation_id'] != config.generation.id
                    or intent['scope'] != ['system:read'] or intent['grant_purpose'] != 'private-managed-readiness'
                    or intent['destination'] != f'{config.installation_id}.{config.generation.id}.mcp-token'
                    or intent['audience'] != private['LYNEWRIGHT_PUBLIC_URL'] + '/mcp'
                    or intent['approver_sha256'] != refresh._sha(refresh._approver())
                    or intent['refresh_source_sha256'] != refresh._SOURCE
                    or refresh._sha(Path(refresh.__file__).read_bytes()) != refresh._SOURCE
                    or refresh._sha(Path(legacy.__file__).read_bytes()) != legacy._SOURCE
                    or refresh._sha(Path(refresh.supervisor.__file__).read_bytes()) != refresh.supervisor._SOURCE
                    or intent['supervisor_sha256'] != refresh.supervisor._SOURCE or intent['provisioner_sha256'] != legacy._SOURCE
                    or intent['policy'] != refresh.RENEWAL_POLICY
                    or intent['policy_sha256'] != refresh._sha(canonical(refresh.RENEWAL_POLICY))
                    or intent['source_generation_sha256'] != refresh.contract_digest(config)
                    or intent['image_id'] != registration['image_id'] or intent['config_sha256'] != binding['config_sha256']
                    or refresh.supervisor._storage_protocol(registration) != protocol
                    or (getattr(config.generation, 'storage_identity_protocol', None) or refresh._V1_STORAGE) != protocol
                    or intent['resources'] != resources or intent['processes'] != observed or intent['mcp_ip'] != ip
                    or intent['state_evidence'] != state or intent['environment_sha256'] != env_sha
                    or intent['ingress_state'] != refresh._closed_ingress(config) or current_root != root):
                raise ValueError('Historical renewal source or ownership changed')
            Ed25519PublicKey.from_public_bytes(refresh._approver()).verify(parent['signature'], canonical(legacy._decision(intent, parent['digest'])))
            refresh._renewal_anchor(root, config, intent)
            old_previous = refresh._previous(root, config.installation_id, config.generation.id, refresh._approver(), protocol)
            if intent['previous'] != {**old_previous, 'access_status': intent['previous']['access_status']}:
                raise ValueError('Previous readiness credential changed')
            bound = config, client, root, private, resources, root / intent['destination'], old_previous
        else:
            bound = self.base._check(token, parent, check_previous=previous, allow_expired=True)
        evidence = json.loads(parent['evidence'] or '{}')
        candidate = {'name': evidence.get('candidate_name'), 'token_sha256': evidence.get('token_sha256'),
                     'identity_sha256': evidence.get('candidate_identity_sha256'), 'size': evidence.get('candidate_size'),
                     'client_id': evidence.get('client_id'), 'expires_at': evidence.get('expires_at')}
        if protocol == refresh._V1_STORAGE:
            candidate.update(device=evidence.get('candidate_device'), inode=evidence.get('candidate_inode'))
        else:
            candidate['storage_identity_protocol'] = protocol
        return parent, intent, evidence, candidate, bound

    @staticmethod
    def file_matches(path, candidate, *, published=False):
        protocol = candidate.get('storage_identity_protocol', refresh._V1_STORAGE)
        info = path.stat(follow_symlinks=False)
        if info.st_size != candidate['size']:
            return False
        if protocol == refresh._V1_STORAGE:
            if (info.st_dev, info.st_ino) != (candidate['device'], candidate['inode']):
                return False
            # A legacy rename changes ctime and therefore its file identity digest.
            if published:
                return True
        return legacy._token_identity(path, protocol) == candidate['identity_sha256']

    @staticmethod
    def candidate_bytes(root, candidate, *, expired=False):
        path = root / candidate['name']
        raw = owned_file(path, private=True, limit=4096)
        if (refresh._sha(raw) != candidate['token_sha256'] or not ReadinessFinalizer.file_matches(path, candidate)
                or not refresh._TOKEN.fullmatch(raw.decode('ascii'))
                or (candidate['expires_at'] > time.time() if expired else candidate['expires_at'] <= time.time())):
            raise ValueError('Retained credential changed or expired')
        return raw

    @staticmethod
    def published_bytes(root, candidate, target):
        raw = owned_file(target, private=True, limit=4096)
        if ((root / candidate['name']).exists() or candidate['expires_at'] <= time.time()
                or refresh._sha(raw) != candidate['token_sha256']
                or not ReadinessFinalizer.file_matches(target, candidate, published=True)):
            raise ValueError('Published candidate changed or expired')
        return raw

    def prepare(self, token, parent_id, *, retire_expired=False):
        config, client, root = self.access(token)
        with self.base.generation_lock(root, config.installation_id, config.generation.id):
            parent, old, evidence, candidate, _ = self.parent(token, root, parent_id, retirement=retire_expired)
            if evidence.get('phase') not in {'candidate_ready', 'new_credential_authenticated', 'previous_revocation_recorded'}:
                raise ValueError('Use observation-only reconciliation for this phase')
            if not retire_expired and candidate.get('expires_at', 0) < time.time() + 600:
                raise ValueError('Retained candidate has insufficient remaining lifetime')
            raw = self.candidate_bytes(root, candidate, expired=retire_expired)
            if not retire_expired:
                refresh._probe(config.installation_id, config.generation.id, old, raw.decode('ascii'))
            policy = RETIRE_POLICY if retire_expired else POLICY
            intent = {'protocol': policy['protocol'], 'id': secrets.token_hex(16), 'parent_id': parent_id,
                'parent_digest': parent['digest'], 'actor': client.id, 'installation_id': config.installation_id,
                'generation_id': config.generation.id, 'audience': old['audience'], 'management_audience': config.audience,
                'nonce': secrets.token_hex(32), 'expires_at': int(time.time()) + 300,
                'approver_sha256': refresh._sha(refresh._approver()), 'grant_sha256': refresh._sha(canonical(client.model_dump())),
                'management_config_sha256': refresh._sha(owned_file(self.base.identity.path, private=True, limit=65536)),
                'base_source_sha256': refresh._SOURCE, 'finalizer_sha256': _SOURCE,
                'candidate': candidate, 'previous': old['previous'], 'policy': policy}
            packet = {'id': intent['id'], 'status': 'pending', 'intent': intent,
                      'digest': refresh._sha(canonical(intent)), 'approver_public_key': refresh._approver().hex(),
                      'parent': {'intent': old, 'digest': parent['digest'], 'signature_hex': bytes(parent['signature']).hex()},
                      'cutover_authorized': False}
            validate(packet)
            with closing(refresh.supervisor._journal(root)) as db:
                self.table(db)
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT count(*) FROM readiness_candidate_completions').fetchone()[0] >= 32:
                    raise ValueError('Finalization retention limit reached')
                for row in db.execute("SELECT id,intent FROM readiness_candidate_completions WHERE parent_id=? AND status IN ('pending','approved')", (parent_id,)).fetchall():
                    if json.loads(row[1])['expires_at'] <= time.time():
                        db.execute("UPDATE readiness_candidate_completions SET status='expired' WHERE id=? AND status IN ('pending','approved')", (row[0],))
                db.execute('INSERT INTO readiness_candidate_completions(id,parent_id,actor,status,intent,digest) VALUES(?,?,?,?,?,?)',
                           (intent['id'], parent_id, client.id, 'pending', canonical(intent), refresh._sha(canonical(intent))))
                db.commit()
            return packet

    def prepare_retirement(self, token, parent_id):
        return self.prepare(token, parent_id, retire_expired=True)

    def approved(self, token, row, *, fresh=True):
        config, client, root = self.access(token)
        packet = self.packet(root, row)
        intent, _ = validate(packet, fresh=fresh)
        if (intent['actor'] != client.id or intent['installation_id'] != config.installation_id
                or intent['generation_id'] != config.generation.id or intent['management_audience'] != config.audience
                or intent['grant_sha256'] != refresh._sha(canonical(client.model_dump()))
                or intent['management_config_sha256'] != refresh._sha(owned_file(self.base.identity.path, private=True, limit=65536))
                or refresh._sha(Path(__file__).read_bytes()) != _SOURCE):
            raise ValueError('Finalization authorization changed')
        try:
            Ed25519PublicKey.from_public_bytes(refresh._approver()).verify(row['signature'], canonical(legacy._decision(intent, row['digest'])))
        except (InvalidSignature, ValueError, TypeError):
            raise ValueError('Finalization approval invalid') from None
        return config, client, root, intent

    def decide(self, token, operation, choice, signature_hex):
        config, client, root = self.access(token)
        row = self.row(root, client.id, operation)
        packet = self.packet(root, row)
        intent, _ = validate(packet)
        if row['status'] != 'pending' or choice != 'approve' or not re.fullmatch('[a-f0-9]{128}', signature_hex):
            raise ValueError('Finalization decision unavailable')
        Ed25519PublicKey.from_public_bytes(refresh._approver()).verify(bytes.fromhex(signature_hex), canonical(legacy._decision(intent, row['digest'])))
        self.approved(token, {**dict(row), 'signature': bytes.fromhex(signature_hex)})
        with closing(refresh.supervisor._journal(root)) as db:
            changed = db.execute("UPDATE readiness_candidate_completions SET status='approved',signature=? WHERE id=? AND actor=? AND status='pending'",
                                 (bytes.fromhex(signature_hex), operation, client.id)).rowcount
            if changed != 1:
                raise ValueError('Finalization decision changed')
        return {'id': operation, 'status': 'approved', 'candidate_issuance': False}

    def get(self, token, operation):
        _, client, root = self.access(token)
        row = self.row(root, client.id, operation)
        return {'id': row['id'], 'parent_id': row['parent_id'], 'status': row['status'],
                'evidence': json.loads(row['evidence']) if row['evidence'] else None,
                'candidate_issuance': False, 'replay_forbidden': row['status'] in {'executing', 'uncertain', 'verified'}}

    def save(self, root, operation, evidence):
        with closing(refresh.supervisor._journal(root)) as db:
            if db.execute("UPDATE readiness_candidate_completions SET evidence=? WHERE id=? AND status='executing'",
                          (canonical(evidence), operation)).rowcount != 1:
                raise ValueError('Finalization claim changed')

    def finish(self, root, row, evidence):
        with closing(refresh.supervisor._journal(root)) as db:
            db.execute('BEGIN IMMEDIATE')
            parent = legacy._row(db, row['parent_id'])
            if parent['status'] != 'uncertain':
                raise ValueError('Parent completion changed')
            old_evidence = json.loads(parent['evidence'])
            retired = json.loads(row['intent'])['policy'] == RETIRE_POLICY
            if retired:
                old_evidence.update(phase='expired_candidate_retired', finalized_by=row['id'],
                                    candidate_access_rejected=True, candidate_revocation_recorded=True)
            else:
                old_evidence.update(phase='published', old_access_rejected=True, revocation_endpoint_accepted=True,
                                    token_file_identity=evidence['token_file_identity'], finalized_by=row['id'])
            if db.execute("UPDATE readiness_candidate_completions SET status='verified',evidence=? WHERE id=? AND status IN ('executing','uncertain')",
                          (canonical(evidence), row['id'])).rowcount != 1:
                raise ValueError('Finalization claim changed')
            if db.execute("UPDATE readiness_provisions SET status=?,evidence=? WHERE id=? AND status='uncertain'", ('retired' if retired else 'verified', canonical(old_evidence), parent['id'])).rowcount != 1:
                raise ValueError('Parent completion changed')
            db.commit()

    def apply(self, token, operation):
        config, client, root = self.access(token)
        with self.base.generation_lock(root, config.installation_id, config.generation.id):
            row = self.row(root, client.id, operation)
            _, _, _, intent = self.approved(token, row)
            if row['status'] != 'approved':
                raise ValueError('Finalization already claimed')
            retired = intent['policy'] == RETIRE_POLICY
            parent, old, _, candidate, bound = self.parent(token, root, row['parent_id'], retirement=retired)
            protocol = refresh._credential_protocol(old)
            if candidate != intent['candidate']:
                raise ValueError('Retained candidate evidence changed')
            raw = self.candidate_bytes(root, candidate, expired=retired)
            if not retired:
                refresh._probe(config.installation_id, config.generation.id, old, raw.decode('ascii'))
            self.approved(token, row)
            with closing(refresh.supervisor._journal(root)) as db:
                if db.execute("UPDATE readiness_candidate_completions SET status='executing' WHERE id=? AND status='approved'", (operation,)).rowcount != 1:
                    raise ValueError('Finalization already claimed')
            evidence = {'phase': 'candidate_authenticated', 'candidate_issuance': False}
            try:
                self.save(root, operation, evidence)
                _, _, _, _, resources, target, previous = bound
                self.approved(token, row)
                self.parent(token, root, row['parent_id'], retirement=retired)
                if retired:
                    candidate_path = root / candidate['name']
                    self.candidate_bytes(root, candidate, expired=True)
                    self.base._revoke_previous(resources, candidate_path,
                        {'token_sha256': candidate['token_sha256'], 'identity_sha256': candidate['identity_sha256'],
                         'client_id': candidate['client_id']}, protocol)
                    evidence.update(phase='expired_candidate_revocation_recorded', candidate_access_rejected=True,
                                    candidate_revocation_recorded=True)
                    self.save(root, operation, evidence)
                    self.approved(token, row)
                    self.parent(token, root, row['parent_id'], retirement=True)
                    self.candidate_bytes(root, candidate, expired=True)
                    self.finish(root, row, evidence)
                    return {'id': operation, 'parent_id': row['parent_id'], 'status': 'verified',
                            'candidate_retired': True, 'candidate_issuance': False, 'traffic_activated': False}
                self.base._revoke_previous(resources, target, previous, protocol)
                evidence.update(phase='previous_revocation_recorded', old_access_rejected=True, revocation_endpoint_accepted=True)
                self.save(root, operation, evidence)
                self.approved(token, row)
                self.parent(token, root, row['parent_id'])
                self.candidate_bytes(root, candidate)
                self.base._publish(root / candidate['name'], target, previous,
                    {'token_sha256': candidate['token_sha256'], 'candidate_identity_sha256': candidate['identity_sha256']}, protocol)
                evidence.update(phase='published', token_file_identity=legacy._token_identity(target, protocol))
                self.save(root, operation, evidence)
                published = self.published_bytes(root, candidate, target)
                if refresh._probe(config.installation_id, config.generation.id, old, published.decode('ascii')) != old['state_evidence']:
                    raise ValueError('Published readiness unverified')
                self.approved(token, row)
                self.parent(token, root, row['parent_id'], previous=False)
                if self.published_bytes(root, candidate, target) != published or legacy._token_identity(target, protocol) != evidence['token_file_identity']:
                    raise ValueError('Published credential changed during verification')
                self.finish(root, row, evidence)
            except BaseException as error:
                evidence.update(failure_type=type(error).__name__, approval_expired_at_failure=time.time() >= intent['expires_at'])
                with closing(refresh.supervisor._journal(root)) as db:
                    db.execute("UPDATE readiness_candidate_completions SET status='uncertain',evidence=? WHERE id=? AND status='executing'", (canonical(evidence), operation))
                raise
        return {'id': operation, 'parent_id': row['parent_id'], 'status': 'verified', 'candidate_issuance': False, 'traffic_activated': False}

    def reconcile(self, token, operation):
        config, client, root = self.access(token)
        with self.base.generation_lock(root, config.installation_id, config.generation.id):
            row = self.row(root, client.id, operation)
            _, _, _, intent = self.approved(token, row, fresh=False)
            if row['status'] not in {'executing', 'uncertain'}:
                raise ValueError('Finalization is not uncertain')
            parent, old, _, candidate, bound = self.parent(token, root, row['parent_id'], previous=False,
                                                         retirement=intent['policy'] == RETIRE_POLICY)
            if candidate != intent['candidate']:
                raise ValueError('Retained candidate evidence changed')
            target = bound[5]
            evidence = json.loads(row['evidence'] or '{}')
            if intent['policy'] == RETIRE_POLICY:
                self.parent(token, root, row['parent_id'], retirement=True)
                self.candidate_bytes(root, candidate, expired=True)
                if evidence.get('candidate_revocation_recorded') is True and evidence.get('candidate_access_rejected') is True:
                    # A recorded accepted revocation is enough; reconciliation cannot repeat it.
                    self.finish(root, row, evidence)
                    return self.get(token, operation)
                with closing(refresh.supervisor._journal(root)) as db:
                    db.execute("UPDATE readiness_candidate_completions SET status='uncertain' WHERE id=? AND status='executing'", (operation,))
                return {'id': operation, 'status': 'uncertain', 'claim_held': True, 'replay_forbidden': True,
                        'candidate_issuance': False}
            if (evidence.get('revocation_endpoint_accepted') is True and evidence.get('old_access_rejected') is True
                    and candidate['expires_at'] > time.time() and not (root / candidate['name']).exists() and target.is_file()
                    and refresh._sha(owned_file(target, private=True, limit=4096)) == candidate['token_sha256']):
                published = self.published_bytes(root, candidate, target)
                if refresh._probe(config.installation_id, config.generation.id, old, published.decode('ascii')) != old['state_evidence']:
                    raise ValueError('Published readiness unverified')
                evidence.update(phase='published', token_file_identity=legacy._token_identity(target, refresh._credential_protocol(old)))
                if self.published_bytes(root, candidate, target) != published:
                    raise ValueError('Published credential changed during verification')
                self.finish(root, row, evidence)
                return self.get(token, operation)
            with closing(refresh.supervisor._journal(root)) as db:
                db.execute("UPDATE readiness_candidate_completions SET status='uncertain' WHERE id=? AND status='executing'", (operation,))
            return {'id': operation, 'status': 'uncertain', 'claim_held': True, 'replay_forbidden': True,
                    'candidate_present': (root / candidate['name']).is_file(), 'candidate_issuance': False}
