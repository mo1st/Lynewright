"""Launch one registered closed ingress container into a managed generation."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import sys

from deployer import managed_generation_supervisor as generation
from deployer import managed_ingress_image as image
from deployer import managed_ingress_activation_contract as activation
from deployer.management_journal import canonical
from deployer.management_config import owned_file
from deployer.managed_container_policy import all_capabilities_dropped, entrypoint_matches, environment_matches, labels_match, tmpfs_matches

_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_COMMAND = ['-I', '/opt/lynewright/managed_ingress_data.py']
_TMP = 'rw,nosuid,nodev,noexec,size=16777216,mode=1777'


def _table(db):
    db.execute('CREATE TABLE IF NOT EXISTS ingress_containers (installation TEXT, generation TEXT, phase TEXT NOT NULL, binding BLOB NOT NULL, container_id TEXT, PRIMARY KEY(installation,generation))')


def _facts(installation, generation_id):
    registration, root = generation._identity(installation, generation_id)
    ingress = image.read_registration(installation)
    if ingress['runtime_uid'] != registration['runtime_uid'] or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE:
        raise ValueError('Ingress runtime identity changed')
    with closing(generation._journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?', (installation, generation_id)).fetchone()
    if row is None or row[0] != 'running':
        raise ValueError('Managed generation unavailable')
    binding, resources = json.loads(row[1]), json.loads(row[2])
    if binding['registration'] != registration or binding['supervisor_sha256'] != generation._SOURCE:
        raise ValueError('Managed generation changed')
    env = generation._guard(installation, generation_id, registration, root, binding['config_sha256'])
    return registration, root, ingress, binding, resources, env


def _image(ingress):
    facts = generation._json(['info', '--format=json'])
    items = generation._json(['image', 'inspect', '--format=json', ingress['image_id']])
    try:
        item = items[0]
        config = item['Config']
        env = config.get('Env') or []
        if (facts['host']['security']['rootless'] is not True or facts['host']['cgroupVersion'] != 'v2'
                or len(items) != 1 or str(item['Id']).removeprefix('sha256:') != ingress['image_id'][7:]
                or config['Labels']['org.opencontainers.image.version'] != ingress['version']
                or config['Entrypoint'] != ['python', *_COMMAND] or config.get('Cmd') not in (None, [])
                or config['User'] != '10001:10001' or config.get('Volumes') not in (None, {})
                or not isinstance(env, list) or any(not isinstance(value, str) or '=' not in value for value in env)
                or len({value.split('=', 1)[0] for value in env}) != len(env)):
            raise ValueError
        if any(value.startswith(('LYNEWRIGHT_INGRESS_INSTALLATION=', 'LYNEWRIGHT_INGRESS_ACTIVATION_KEY=', 'LYNEWRIGHT_INGRESS_STARTUP=')) for value in env):
            raise ValueError
        return env + ['LYNEWRIGHT_INGRESS_INSTALLATION=' + ingress['installation_id'],
                      'LYNEWRIGHT_INGRESS_ACTIVATION_KEY=' + ingress['activation_key']]
    except (KeyError, IndexError, TypeError, ValueError):
        raise ValueError('Ingress image unverified') from None


def _inspect(item, ingress, resources, binding, expected_env):
    try:
        host, config, state = item['HostConfig'], item['Config'], item['State']
        ports = {'8080/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(ingress['port'])}]}
        if (item['Id'] != binding['container_id'] or item['Image'].removeprefix('sha256:') != ingress['image_id'][7:]
                or not entrypoint_matches(config['Entrypoint'], ['python']) or config['Cmd'] != _COMMAND or config['User'] != '10001:10001'
                or not environment_matches(config['Env'], expected_env + ['LYNEWRIGHT_INGRESS_STARTUP=' + canonical(binding['startup']).decode('ascii')], item)
                or not labels_match(item, binding['labels'], lambda: generation._json(['image', 'inspect', '--format=json', ingress['image_id']])[0])
                or host['NetworkMode'] not in {resources['network'], 'bridge'} or set(item['NetworkSettings']['Networks']) != {resources['network']}
                or host.get('PortBindings') != ports or (state.get('Running') is True and item['NetworkSettings'].get('Ports') != ports)
                or (state.get('Running') is False and item['NetworkSettings'].get('Ports') not in (None, {}, ports))
                or host.get('PublishAllPorts') is not False or host.get('Privileged') is not False
                or host.get('ReadonlyRootfs') is not True or host.get('AutoRemove') is not False
                or host.get('PidMode') not in ('', 'private') or host.get('Init') not in (None, False)
                or not all_capabilities_dropped(item, lambda: generation._json(['info', '--format=json']))
                or 'no-new-privileges' not in (host.get('SecurityOpt') or [])
                or (host.get('LogConfig') or {}).get('Type') != 'none'
                or (host.get('RestartPolicy') or {}).get('Name') not in {'', 'no'}
                or host.get('Memory') != 268435456 or host.get('PidsLimit') != 64
                or not (host.get('NanoCpus') == 1000000000 or (host.get('CpuPeriod') == 100000 and host.get('CpuQuota') == 100000))
                or not tmpfs_matches(host.get('Tmpfs'), {'/tmp': _TMP})
                or item['Mounts'] != [] or state.get('Paused') is not False or state.get('Restarting') is not False
                or type(state.get('Running')) is not bool or type(state.get('Pid')) is not int
                or (state['Running'] != (state['Pid'] > 0))):
            raise ValueError
        return {'running': state['Running'], 'runtime_sha256': generation.runtime_digest(item)}
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('Ingress container identity unverified') from None


def known_consumer(item, registration, resources, labels):
    """Verify one immutable journaled ingress; never trusts labels by themselves."""
    installation, generation_id = labels['lynewright.installation'], labels['lynewright.generation']
    fresh, root = generation._identity(installation, generation_id)
    if fresh != registration:
        raise ValueError('Ingress generation changed')
    with closing(generation._journal(root, create=False)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingress_containers'").fetchone():
            return False
        row = db.execute('SELECT phase,binding,container_id FROM ingress_containers WHERE installation=? AND generation=?', (installation, generation_id)).fetchone()
    if row is None or row[2] != item['Id'] or row[0] not in {'created', 'starting', 'started', 'running'}:
        return False
    binding = json.loads(row[1])
    ingress = image.read_registration(installation)
    if (binding['container_id'] != row[2] or binding['ingress'] != ingress or binding['network'] != resources['network']
            or binding['network_id'] != resources['network_id'] or binding['generation_labels'] != labels
            or binding['startup'] != {'image_id': ingress['image_id'], 'network_id': resources['network_id'],
                                      'listener_host': ingress['host'], 'listener_port': ingress['port'],
                                      'reservation': binding['labels']['lynewright.ingress-reservation'], 'policy_sha256': activation.policy_digest()}
            or binding['launcher_sha256'] != _SOURCE or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE):
        raise ValueError('Ingress binding changed')
    _inspect(item, ingress, resources, binding, _image(ingress))
    return True


def launch(installation: str, generation_id: str) -> dict:
    registration, root, ingress, gen_binding, resources, env = _facts(installation, generation_id)
    labels = generation._labels(installation, generation_id, gen_binding['nonce'])
    members = generation._observe(registration, resources, labels, env)
    if not all(member['running'] for member in members.values()):
        raise ValueError('Managed generation unavailable')
    _image(ingress)
    nonce = secrets.token_hex(16)
    binding = {'ingress': ingress, 'network': resources['network'], 'network_id': resources['network_id'],
               'generation_labels': labels, 'launcher_sha256': _SOURCE, 'container_id': None,
               'labels': {'org.opencontainers.image.version': ingress['version'], **labels,
                          'lynewright.role': 'ingress', 'lynewright.service': 'ingress',
                          'lynewright.ingress-reservation': nonce},
               'startup': {'image_id': ingress['image_id'], 'network_id': resources['network_id'], 'listener_host': ingress['host'],
                           'listener_port': ingress['port'], 'reservation': nonce, 'policy_sha256': activation.policy_digest()}}
    with closing(generation._journal(root)) as db:
        _table(db)
        db.execute('BEGIN IMMEDIATE')
        try:
            db.execute('INSERT INTO ingress_containers VALUES(?,?,?,?,?)', (installation, generation_id, 'reserved', canonical(binding), None))
        except sqlite3.IntegrityError:
            raise ValueError('Ingress already reserved') from None
        db.commit()
        try:
            if _facts(installation, generation_id) != (registration, root, ingress, gen_binding, resources, env):
                raise ValueError('Ingress inputs changed')
            _image(ingress)
            if not all(member['running'] for member in generation._observe(registration, resources, labels, env).values()):
                raise ValueError('Managed generation changed')
            before = generation._run(['ps', '--all', '--quiet', '--no-trunc']).decode('ascii').split()
            if len(before) > 128 or len(set(before)) != len(before) or any(not generation._HEX.fullmatch(item) for item in before):
                raise ValueError('Container inventory unavailable')
            db.execute("UPDATE ingress_containers SET phase='creating' WHERE installation=? AND generation=?", (installation, generation_id))
            args = ['create', '--pull=never', '--name=lynewright-ingress-' + nonce, '--network=' + resources['network'],
                    '--publish=127.0.0.1:' + str(ingress['port']) + ':8080/tcp', '--read-only', '--image-volume=ignore',
                    '--cap-drop=ALL', '--security-opt=no-new-privileges', '--init=false', '--memory=268435456', '--cpus=1',
                    '--pids-limit=64', '--restart=no', '--log-driver=none', '--user=10001:10001', '--tmpfs=/tmp:' + _TMP,
                    '--env=LYNEWRIGHT_INGRESS_INSTALLATION=' + installation,
                    '--env=LYNEWRIGHT_INGRESS_ACTIVATION_KEY=' + ingress['activation_key'],
                    '--env=LYNEWRIGHT_INGRESS_STARTUP=' + canonical(binding['startup']).decode('ascii'),
                    *['--label=' + key + '=' + value for key, value in binding['labels'].items()],
                    '--entrypoint=python', ingress['image_id'], *_COMMAND]
            cid = generation._run(args).decode('ascii').strip()
            if not generation._HEX.fullmatch(cid) or cid in before:
                raise ValueError('Ingress container identity unavailable')
            binding['container_id'] = cid
            db.execute("UPDATE ingress_containers SET phase='created',binding=?,container_id=? WHERE installation=? AND generation=?", (canonical(binding), cid, installation, generation_id))
            current = _facts(installation, generation_id)
            if current != (registration, root, ingress, gen_binding, resources, env):
                raise ValueError('Ingress inputs changed')
            if not all(member['running'] for member in generation._observe(registration, resources, labels, env).values()):
                raise ValueError('Managed generation changed')
            inspected = generation._json(['container', 'inspect', '--format=json', cid])
            if len(inspected) != 1 or _inspect(inspected[0], ingress, resources, binding, _image(ingress))['running']:
                raise ValueError('Ingress unexpectedly running')
            db.execute("UPDATE ingress_containers SET phase='starting' WHERE installation=? AND generation=?", (installation, generation_id))
            generation._run(['start', cid])
            db.execute("UPDATE ingress_containers SET phase='started' WHERE installation=? AND generation=?", (installation, generation_id))
            if _facts(installation, generation_id) != (registration, root, ingress, gen_binding, resources, env):
                raise ValueError('Ingress inputs changed')
            generation._observe(registration, resources, labels, env)
            inspected = generation._json(['container', 'inspect', '--format=json', cid])
            if len(inspected) != 1 or not _inspect(inspected[0], ingress, resources, binding, _image(ingress))['running']:
                raise ValueError('Ingress start unverified')
            db.execute("UPDATE ingress_containers SET phase='running' WHERE installation=? AND generation=?", (installation, generation_id))
        except BaseException:
            db.execute("UPDATE ingress_containers SET phase='uncertain' WHERE installation=? AND generation=?", (installation, generation_id))
            raise
    return observe(installation, generation_id)


def observe(installation: str, generation_id: str) -> dict:
    registration, root, ingress, gen_binding, resources, env = _facts(installation, generation_id)
    with closing(generation._journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,container_id FROM ingress_containers WHERE installation=? AND generation=?', (installation, generation_id)).fetchone()
    if row is None:
        raise ValueError('Ingress reservation unavailable')
    status = 'uncertain'
    if row[0] == 'running':
        try:
            generation._observe(registration, resources, generation._labels(installation, generation_id, gen_binding['nonce']), env)
            values = generation._json(['container', 'inspect', '--format=json', row[2]])
            if len(values) == 1 and known_consumer(values[0], registration, resources, generation._labels(installation, generation_id, gen_binding['nonce'])) and _inspect(values[0], ingress, resources, json.loads(row[1]), _image(ingress))['running']:
                status = 'running'
        except (ValueError, KeyError, OSError, TypeError):
            pass
    return {'installation_id': installation, 'generation_id': generation_id, 'status': status,
            'container_id': row[2], 'traffic': 'not-observed', 'replay_forbidden': True, 'cutover_authorized': False}


def verify_generation_member(installation: str, generation_id: str, container: dict) -> dict:
    registration, root, ingress, gen_binding, resources, env = _facts(installation, generation_id)
    labels = generation._labels(installation, generation_id, gen_binding['nonce'])
    if (container.get('Config', {}).get('Labels', {}).get('lynewright.role') != 'ingress'
            or container.get('Config', {}).get('Labels', {}).get('lynewright.service') != 'ingress'
            or not known_consumer(container, registration, resources, labels)):
        raise ValueError('Ingress generation member unverified')
    if container['State'].get('Running') is True:
        live_state = live(installation, generation_id)
        if live_state['status'] != 'closed' or live_state['inflight'] != 0 or live_state['drain_verified'] is not True:
            raise ValueError('Ingress must be closed and drained before generation fencing')
        return {'traffic': 'closed', 'inflight': 0, 'drain_verified': True}
    return {'traffic': 'process-stopped', 'inflight': None, 'drain_verified': None}


def _control(installation, generation_id, request):
    before = observe(installation, generation_id)
    if before['status'] != 'running':
        raise ValueError('Ingress unavailable')
    result = generation._bounded_probe(['exec', '--interactive', before['container_id'], 'python', '-I',
        '/opt/lynewright/managed_ingress_control_client.py'], canonical(request), timeout=40)
    if result.returncode or len(result.stdout) > 8192:
        raise ValueError('Ingress controller unavailable')
    try:
        response = json.loads(result.stdout)
        if not isinstance(response, dict) or 'error' in response or observe(installation, generation_id) != before:
            raise ValueError
        return response
    except (ValueError, TypeError):
        raise ValueError('Ingress controller unavailable') from None


_ACTIVATION_FIELDS = frozenset({'id', 'intent_sha256', 'target_sha256', 'generation', 'phase', 'expires_at'})
_DURABLE_FIELDS = frozenset({'mode', 'renewals', 'missed_renewals', 'renewed_at'})


def live(installation, generation_id):
    result = _control(installation, generation_id, {'action': 'observe'})
    fields = {'status', 'active_target', 'inflight', 'drain_verified', 'boot_id', 'revision', 'last_close', 'last_activation', 'cutover_authorized'}
    last = result.get('last_close')
    active = result.get('last_activation')
    target = result.get('active_target')
    if (set(result) != fields or result['status'] not in {'closed', 'open'}
            or (result['status'] == 'closed' and target is not None)
            or (result['status'] == 'open' and (not isinstance(target, dict) or set(target) != {'generation_id', 'binding_sha256'}
                or not isinstance(target['generation_id'], str) or not generation._ID.fullmatch(target['generation_id'])
                or not isinstance(target['binding_sha256'], str) or not generation._HEX.fullmatch(target['binding_sha256'])))
            or type(result['inflight']) is not int or result['inflight'] < 0 or type(result['drain_verified']) is not bool
            or not isinstance(result['boot_id'], str) or not generation.re.fullmatch(r'[a-f0-9]{32}', result['boot_id'])
            or type(result['revision']) is not int or result['revision'] < 1 or result['cutover_authorized'] is not False
            or (last is not None and (not isinstance(last, dict) or set(last) != {'id', 'expected', 'phase'}
                or not isinstance(last['id'], str) or not generation.re.fullmatch(r'[a-f0-9]{32}', last['id'])
                or type(last['expected']) is not int or last['expected'] < 1 or last['phase'] not in {'draining', 'uncertain', 'completed'}))
            or (active is not None and (not isinstance(active, dict)
                or set(active) not in (_ACTIVATION_FIELDS, _ACTIVATION_FIELDS | _DURABLE_FIELDS)
                or (set(active) > _ACTIVATION_FIELDS and (active['mode'] != 'durable'
                    or any(type(active[k]) is not int or active[k] < 0 for k in ('renewals', 'missed_renewals'))
                    or type(active['renewed_at']) not in (int, float)))
                or (active['phase'] == 'failed_closed' and set(active) == _ACTIVATION_FIELDS)
                or not isinstance(active['id'], str) or not generation.re.fullmatch(r'[a-f0-9]{32}', active['id'])
                or any(not isinstance(active[k], str) or not generation._HEX.fullmatch(active[k]) for k in ('intent_sha256', 'target_sha256'))
                or not isinstance(active['generation'], str) or not generation._ID.fullmatch(active['generation'])
                or active['phase'] not in {'active', 'draining', 'expired', 'closed', 'uncertain', 'failed_closed'}
                or type(active['expires_at']) not in (int, float)))):
        raise ValueError('Ingress live state unverified')
    return result


def close(installation, generation_id, boot_id, operation_id, expected_revision):
    if not isinstance(boot_id, str) or not generation.re.fullmatch(r'[a-f0-9]{32}', boot_id) or not isinstance(operation_id, str) or not generation.re.fullmatch(r'[a-f0-9]{32}', operation_id) or type(expected_revision) is not int or expected_revision < 1:
        raise ValueError('Invalid ingress close')
    result = _control(installation, generation_id, {'action': 'close', 'boot_id': boot_id, 'operation_id': operation_id, 'expected_revision': expected_revision})
    if (set(result) != {'status', 'active_target', 'inflight', 'drain_verified', 'boot_id', 'revision', 'last_close', 'last_activation', 'cutover_authorized'}
            or result.get('active_target') is not None or result.get('boot_id') != boot_id or result.get('revision') != expected_revision + 1
            or result.get('last_close') != {'id': operation_id, 'expected': expected_revision, 'phase': 'completed'}
            or result.get('status') != 'closed' or result.get('inflight') != 0 or result.get('drain_verified') is not True
            or result.get('cutover_authorized') is not False):
        raise ValueError('Ingress close unverified')
    return result


def probe(installation, generation_id):
    from deployer.managed_ingress_forwarding import verified_target
    from deployer.managed_readiness_provision import _token_identity
    target = verified_target(installation, generation_id)
    state = live(installation, generation_id)
    _, root = generation._identity(installation, generation_id)
    _, _, private = generation._configuration(root, installation)
    token_path = root / (installation + '.' + generation_id + '.mcp-token')
    identity = _token_identity(token_path, target.storage_identity_protocol)
    token = owned_file(token_path, private=True, limit=4096)
    if _token_identity(token_path, target.storage_identity_protocol) != identity:
        raise ValueError('Readiness credential changed')
    fields = ('installation', 'generation', 'api_id', 'mcp_id', 'api_ip', 'mcp_ip', 'origin', 'binding_sha256', 'database_identity_sha256', 'stores_sha256')
    public_target = {key: getattr(target, key) for key in fields}
    if target.storage_identity_protocol == 'lynewright.ext4-storage-object.v2':
        public_target['storage_identity_protocol'] = target.storage_identity_protocol
    request = {'action': 'probe', 'boot_id': state['boot_id'], 'target': public_target,
               'key': private['LYNEWRIGHT_MANAGED_READINESS_KEY'], 'token': token.decode('ascii')}
    result = _control(installation, generation_id, request)
    again = verified_target(installation, generation_id)
    after = live(installation, generation_id)
    if (again.binding_sha256 != target.binding_sha256
            or again.storage_identity_protocol != target.storage_identity_protocol
            or _token_identity(token_path, target.storage_identity_protocol) != identity
            or owned_file(token_path, private=True, limit=4096) != token
            or (after['boot_id'], after['revision']) != (state['boot_id'], state['revision'])):
        raise ValueError('Ingress probe binding changed')
    if result == {'status': 'verified', 'binding_sha256': target.binding_sha256, 'boot_id': state['boot_id'], 'activation_authorized': False}:
        return result
    if result == {'status': 'unsupported', 'boot_id': state['boot_id'], 'activation_authorized': False}:
        return result
    raise ValueError('Ingress probe unverified')


def main():
    if not sys.flags.isolated:
        raise SystemExit('Python isolated mode is required')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('launch', 'observe', 'live', 'probe', 'close'))
    parser.add_argument('installation')
    parser.add_argument('generation')
    parser.add_argument('--boot-id')
    parser.add_argument('--operation-id')
    parser.add_argument('--revision', type=int)
    args = parser.parse_args()
    try:
        if args.action == 'close':
            result = close(args.installation, args.generation, args.boot_id, args.operation_id, args.revision)
        elif any(value is not None for value in (args.boot_id, args.operation_id, args.revision)):
            raise ValueError('Invalid arguments')
        else:
            result = {'launch': launch, 'observe': observe, 'live': live, 'probe': probe}[args.action](args.installation, args.generation)
        print(json.dumps(result, sort_keys=True))
    except Exception:
        raise SystemExit('Closed ingress container unavailable or unverified') from None


if __name__ == '__main__':
    main()
