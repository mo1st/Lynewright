"""Closed-by-default ingress data plane and owner-only local controller."""
import asyncio
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import sys
import time
from urllib.parse import urlsplit

import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

spec = importlib.util.spec_from_file_location('managed_ingress_engine', Path(__file__).with_name('managed_ingress_engine.py'))
engine = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = engine
spec.loader.exec_module(engine)
spec = importlib.util.spec_from_file_location('managed_ingress_activation_contract', Path(__file__).with_name('managed_ingress_activation_contract.py'))
activation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(activation)
_SOCKET = Path('/tmp/lynewright-ingress/control.sock')
_HEX = re.compile(r'[a-f0-9]{64}')
_OP = re.compile(r'[a-f0-9]{32}')
_ID = re.compile(r'[a-z][a-z0-9-]{0,47}')
_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def _target(value):
    fields = {'installation', 'generation', 'api_id', 'mcp_id', 'api_ip', 'mcp_ip', 'origin', 'binding_sha256', 'database_identity_sha256', 'stores_sha256'}
    if not isinstance(value, dict) or set(value) not in (fields, fields | {'storage_identity_protocol'}):
        raise ValueError('invalid target')
    protocol = value.get('storage_identity_protocol', 'device-inode.v1')
    if protocol not in {'device-inode.v1', 'lynewright.ext4-storage-object.v2'}:
        raise ValueError('invalid storage identity protocol')
    if any(not isinstance(value[k], str) or not _ID.fullmatch(value[k]) for k in ('installation', 'generation')):
        raise ValueError('invalid identity')
    if any(not isinstance(value[k], str) or not _HEX.fullmatch(value[k]) for k in ('api_id', 'mcp_id', 'binding_sha256', 'database_identity_sha256', 'stores_sha256')):
        raise ValueError('invalid binding')
    addresses = [ipaddress.IPv4Address(value[k]) for k in ('api_ip', 'mcp_ip')]
    if addresses[0] == addresses[1] or any(not any(ip in network for network in _NETWORKS) for ip in addresses):
        raise ValueError('invalid address')
    origin = urlsplit(value['origin'])
    if origin.scheme != 'https' or not origin.hostname or origin.username or origin.password or origin.path or origin.query or origin.fragment:
        raise ValueError('invalid origin')
    return engine.VerifiedTarget(**(value | {'storage_identity_protocol': protocol}), verified_at=time.monotonic(), _seal=engine._TOKEN)


def _renewal_window(intent):
    # Exactly one missed renewal is tolerated; the forwarder's 30-second freshness bound still applies.
    return intent['renew_seconds'] * (activation.POLICY['durable_missed_renewals_max'] + 1)


class Runtime:
    def __init__(self, installation, activation_key, startup):
        if (not isinstance(installation, str) or not _ID.fullmatch(installation)
                or not isinstance(activation_key, str) or not _HEX.fullmatch(activation_key)):
            raise ValueError('Ingress activation authority unavailable')
        self.installation = installation
        activation.validate_startup(startup)
        self.startup = startup
        self.activation_key_hex = activation_key
        self.activation_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(activation_key))
        self.forwarder = engine.Forwarder(installation)
        self.boot_id = secrets.token_hex(16)
        self.revision = 1
        self.last_close = None
        self.closes = {}
        self.activations = {}
        self.nonces = set()
        self.preflights = {}
        self.last_activation = None
        self.lease_task = None
        self.lock = asyncio.Lock()

    def observe(self):
        return {**self.forwarder.state(), 'boot_id': self.boot_id, 'revision': self.revision,
                'last_close': self.last_close, 'last_activation': self.last_activation, 'cutover_authorized': False}

    async def expire(self, operation_id, delay):
        await asyncio.sleep(delay)
        async with self.lock:
            if self.last_activation and self.last_activation['id'] == operation_id and self.last_activation['phase'] == 'active':
                self.last_activation['phase'] = 'draining'
                try:
                    await self.forwarder.close()
                    self.last_activation['phase'] = 'expired'
                except BaseException:
                    self.last_activation['phase'] = 'uncertain'
                    raise

    async def renew(self, intent, key, started):
        operation_id, interval = intent['operation_id'], intent['renew_seconds']
        ends = started + intent['admission_max_seconds']
        while True:
            await asyncio.sleep(interval)
            fresh = None
            if time.time() < ends:
                try:
                    candidate = _target(intent['target'])
                    await asyncio.wait_for(engine.probe_identity(candidate, key.encode('ascii')), interval)
                    fresh = _target(intent['target'])
                except asyncio.CancelledError:
                    raise
                except Exception:
                    fresh = None
            async with self.lock:
                current = self.last_activation
                if not current or current['id'] != operation_id or current['phase'] != 'active':
                    return
                remaining = ends - time.time()
                if fresh is not None and remaining > 0:
                    self.forwarder._renew_verified(fresh, time.monotonic() + min(_renewal_window(intent), remaining))
                    current['renewals'] += 1
                    current['renewed_at'] = time.time()
                    continue
                if time.time() < ends:
                    current['missed_renewals'] += 1
                    if time.monotonic() < self.forwarder._admission_deadline:
                        continue
                outcome = 'expired' if time.time() >= ends else 'failed_closed'
                current['phase'] = 'draining'
                try:
                    await self.forwarder.close()
                    current['phase'] = outcome
                except BaseException:
                    current['phase'] = 'uncertain'
                    raise
                return

    async def handle(self, request):
        if request == {'action': 'observe'}:
            return self.observe()
        if not isinstance(request, dict) or request.get('boot_id') != self.boot_id:
            raise ValueError('invalid request')
        if set(request) == {'action', 'boot_id', 'operation_id', 'expected_revision'} and request['action'] == 'close':
            op, expected = request['operation_id'], request['expected_revision']
            if not isinstance(op, str) or not _OP.fullmatch(op) or type(expected) is not int or expected < 1:
                raise ValueError('invalid close')
            async with self.lock:
                if op in self.closes:
                    if self.closes[op] != {'id': op, 'expected': expected, 'phase': 'completed'} or expected + 1 != self.revision:
                        raise ValueError('operation conflict')
                    return self.observe()
                if expected != self.revision or len(self.closes) >= 1024 or (self.last_close and self.last_close['phase'] != 'completed'):
                    raise ValueError('revision conflict')
                self.last_close = {'id': op, 'expected': expected, 'phase': 'draining'}
                self.closes[op] = self.last_close
                self.revision += 1
                try:
                    if self.lease_task:
                        self.lease_task.cancel()
                        self.lease_task = None
                    await self.forwarder.close()
                    if self.last_activation and self.last_activation['phase'] == 'active':
                        self.last_activation['phase'] = 'closed'
                    self.last_close['phase'] = 'completed'
                except BaseException:
                    self.last_close['phase'] = 'uncertain'
                    raise
                return self.observe()
        if set(request) == {'action', 'boot_id', 'intent', 'signature', 'key', 'token'} and request['action'] == 'activation_preflight':
            intent = request['intent']
            digest = activation.verify(intent, request['signature'], self.activation_key_hex, self.installation, self.startup)
            if intent['boot_id'] != self.boot_id:
                raise ValueError('boot changed')
            target = _target(intent['target'])
            key, token = request['key'], request['token']
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', key) or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_.~+/-]{16,4096}', token):
                raise ValueError('invalid credential')
            async with self.lock:
                op, nonce = intent['operation_id'], intent['nonce']
                now = time.monotonic()
                self.preflights = {receipt: item for receipt, item in self.preflights.items()
                                   if item['deadline'] > now or item['committed']}
                if any(item['operation_id'] == op and not item['committed'] for item in self.preflights.values()):
                    raise ValueError('activation preflight already reserved')
                if op in self.activations:
                    raise ValueError('activation already used')
                if (nonce in self.nonces or len(self.activations) >= 1024 or intent['expected_revision'] != self.revision
                        or len(self.preflights) >= 1024 or self.forwarder._target is not None or not self.forwarder.state()['drain_verified']
                        or (self.last_close and self.last_close['phase'] != 'completed')
                        or (self.last_activation and self.last_activation['phase'] in {'draining', 'uncertain'})):
                    raise ValueError('activation unavailable')
                await asyncio.wait_for(engine.probe(target, key.encode('ascii'), token.encode('ascii')), 25)
                activation.verify(intent, request['signature'], self.activation_key_hex, self.installation, self.startup)
                if intent['boot_id'] != self.boot_id or intent['expected_revision'] != self.revision:
                    raise ValueError('activation changed')
                target = _target(intent['target'])
                receipt = secrets.token_hex(32)
                self.preflights[receipt] = {'operation_id': op, 'nonce': nonce, 'digest': digest,
                    'target_sha256': target.binding_sha256, 'boot_id': self.boot_id,
                    'revision': self.revision, 'deadline': time.monotonic() + 5, 'committed': False,
                    'renewal_key': key if intent['protocol'] == activation.DURABLE else None}
                return {'status': 'preflight', 'receipt': receipt, 'boot_id': self.boot_id,
                        'revision': self.revision, 'intent_sha256': digest,
                        'target_sha256': target.binding_sha256}
        if set(request) == {'action', 'boot_id', 'intent', 'signature', 'receipt'} and request['action'] == 'activate':
            intent = request['intent']
            digest = activation.verify(intent, request['signature'], self.activation_key_hex, self.installation, self.startup)
            receipt = request['receipt']
            if not isinstance(receipt, str) or not _HEX.fullmatch(receipt) or intent['boot_id'] != self.boot_id:
                raise ValueError('invalid activation receipt')
            target = _target(intent['target'])
            async with self.lock:
                item = self.preflights.get(receipt)
                if (item is None or (item['deadline'] <= time.monotonic() and not item['committed'])
                        or item['operation_id'] != intent['operation_id']
                        or item['nonce'] != intent['nonce'] or item['digest'] != digest
                        or item['target_sha256'] != target.binding_sha256 or item['boot_id'] != self.boot_id
                        or item['revision'] != intent['expected_revision']):
                    raise ValueError('activation receipt unavailable')
                if item['committed']:
                    if (self.activations.get(intent['operation_id']) == digest and self.last_activation
                            and self.last_activation['id'] == intent['operation_id'] and self.last_activation['phase'] == 'active'
                            and self.forwarder._target is not None and self.forwarder._target.binding_sha256 == target.binding_sha256
                            and self.revision == intent['expected_revision'] + 1
                            and time.monotonic() < self.forwarder._admission_deadline):
                        return self.observe()
                    raise ValueError('activation already used')
                if (intent['operation_id'] in self.activations or item['nonce'] in self.nonces
                        or intent['expected_revision'] != self.revision or self.forwarder._target is not None
                        or not self.forwarder.state()['drain_verified']
                        or (self.last_close and self.last_close['phase'] != 'completed')
                        or (self.last_activation and self.last_activation['phase'] in {'draining', 'uncertain'})):
                    raise ValueError('activation unavailable')
                activation.verify(intent, request['signature'], self.activation_key_hex, self.installation, self.startup)
                durable = intent['protocol'] == activation.DURABLE
                if intent['expires_at'] - time.time() <= 0:
                    raise ValueError('activation expired')
                delay = _renewal_window(intent) if durable else min(intent['lease_seconds'], intent['expires_at'] - time.time())
                target = _target(intent['target'])
                self.forwarder._activate_verified(target)
                self.forwarder._admission_deadline = time.monotonic() + delay
                self.revision += 1
                self.activations[intent['operation_id']] = digest
                self.nonces.add(item['nonce'])
                item['committed'] = True
                started = time.time()
                self.last_activation = {'id': intent['operation_id'], 'intent_sha256': digest, 'target_sha256': target.binding_sha256,
                                        'generation': target.generation, 'phase': 'active',
                                        'expires_at': started + (intent['admission_max_seconds'] if durable else delay)}
                if durable:
                    self.last_activation.update(mode='durable', renewals=0, missed_renewals=0, renewed_at=started)
                    self.lease_task = asyncio.create_task(self.renew(intent, item.pop('renewal_key'), started))
                else:
                    self.lease_task = asyncio.create_task(self.expire(intent['operation_id'], delay))
                return self.observe()
        if set(request) == {'action', 'boot_id', 'target', 'key', 'token'} and request['action'] == 'probe':
            target = _target(request['target'])
            key, token = request['key'], request['token']
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', key) or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_.~+/-]{16,4096}', token):
                raise ValueError('invalid credential')
            try:
                await asyncio.wait_for(engine.probe(target, key.encode('ascii'), token.encode('ascii')), 25)
                return {'status': 'verified', 'binding_sha256': target.binding_sha256, 'boot_id': self.boot_id, 'activation_authorized': False}
            except Exception:
                return {'status': 'unsupported', 'boot_id': self.boot_id, 'activation_authorized': False}
        raise ValueError('unsupported action')

    async def connection(self, reader, writer):
        try:
            peer = writer.get_extra_info('socket')
            _, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
            if uid != os.getuid():
                raise ValueError('peer')
            raw = await asyncio.wait_for(reader.readline(), 3)
            if len(raw) > 16384 or not raw.endswith(b'\n'):
                raise ValueError('request')
            request = json.loads(raw, object_pairs_hook=_unique)
            response = await self.handle(request)
            output = json.dumps(response, sort_keys=True, separators=(',', ':')).encode() + b'\n'
        except Exception:
            output = b'{"error":"controller unavailable"}\n'
        try:
            writer.write(output)
            await asyncio.wait_for(writer.drain(), 3)
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 3)
            except Exception:
                pass


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate field')
        result[key] = value
    return result


async def serve():
    os.mkdir(_SOCKET.parent, 0o700)
    info = _SOCKET.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('controller directory unavailable')
    runtime = Runtime(os.environ.get('LYNEWRIGHT_INGRESS_INSTALLATION'), os.environ.get('LYNEWRIGHT_INGRESS_ACTIVATION_KEY'),
                      json.loads(os.environ.get('LYNEWRIGHT_INGRESS_STARTUP', 'null'), object_pairs_hook=_unique))
    controller = await asyncio.start_unix_server(runtime.connection, path=str(_SOCKET), limit=16385, backlog=16)
    os.chmod(_SOCKET, 0o600, follow_symlinks=False)
    info = _SOCKET.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        controller.close()
        raise ValueError('controller socket unavailable')
    config = uvicorn.Config(runtime.forwarder, host='0.0.0.0', port=8080, http='h11', ws='none', proxy_headers=False,
                            access_log=False, log_config=None, server_header=False, limit_concurrency=64,
                            timeout_keep_alive=5, h11_max_incomplete_event_size=16384)
    server = uvicorn.Server(config)
    async with controller:
        data = asyncio.create_task(server.serve())
        control = asyncio.create_task(controller.serve_forever())
        try:
            done, _ = await asyncio.wait({data, control}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            server.should_exit = True
            control.cancel()
            await asyncio.gather(data, control, return_exceptions=True)


def main():
    asyncio.run(serve())


if __name__ == '__main__':
    main()
