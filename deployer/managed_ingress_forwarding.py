"""Bounded HTTP forwarding for internally verified private generations."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import time
from urllib.parse import urlsplit

import httpx

from deployer import managed_generation_supervisor as supervisor
from deployer.management_journal import canonical
from deployer.management_config import owned_file

_CID = re.compile(r'[a-f0-9]{64}')
_HEADER_TOKEN = re.compile(rb"^[!#$%&'*+.^_`|~0-9a-z-]+$")
_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
_HOP = {b'connection', b'keep-alive', b'proxy-authenticate', b'proxy-authorization', b'proxy-connection',
        b'te', b'trailer', b'transfer-encoding', b'upgrade'}
_MAX_BODY = 1024 * 1024
_MAX_RESPONSE = 16 * 1024 * 1024
_IDLE_TIMEOUT = 30
_RESPONSE_TIMEOUT = 120
_CLEANUP_TIMEOUT = 0.5
_API_PORT = 8000
_MCP_PORT = 8001


def verified_target(installation: str, generation: str) -> VerifiedTarget:
    """Recheck signed readiness and live registered resources; never accepts a URL."""
    ready = supervisor.readiness(installation, generation)
    registration, root = supervisor._identity(installation, generation)
    storage_protocol = supervisor._storage_protocol(registration)
    with closing(supervisor._journal(root, create=False)) as db:
        row = db.execute('SELECT phase,binding,resources FROM generations WHERE installation=? AND generation=?', (installation, generation)).fetchone()
    if row is None or row[0] != 'running' or ready.get('status') != 'ready' or ready.get('cutover_authorized') is not False:
        raise ValueError('Verified target unavailable')
    binding, resources = json.loads(row[1]), json.loads(row[2])
    _, digest, private = supervisor._configuration(root, installation)
    if (binding['registration'] != registration or binding['config_sha256'] != digest
            or binding['supervisor_sha256'] != supervisor._SOURCE
            or binding.get('storage_identity_protocol', 'device-inode.v1') != storage_protocol):
        raise ValueError('Verified target changed')
    env = supervisor._guard(installation, generation, registration, root, digest)
    observed = supervisor._observe(registration, resources, supervisor._labels(installation, generation, binding['nonce']), env)
    if observed != ready['members'] or not all(value['running'] for value in observed.values()):
        raise ValueError('Verified target changed')
    ips = {}
    for role in ('api', 'mcp'):
        if not _CID.fullmatch(resources[role]):
            raise ValueError('Verified target unavailable')
        values = supervisor._json(['container', 'inspect', '--format=json', resources[role]])
        try:
            address = ipaddress.IPv4Address(values[0]['NetworkSettings']['Networks'][resources['network']]['IPAddress'])
            if len(values) != 1 or values[0]['Id'] != resources[role] or not any(address in network for network in _NETWORKS):
                raise ValueError
            ips[role] = str(address)
        except (KeyError, TypeError, ValueError, IndexError):
            raise ValueError('Verified private endpoint unavailable') from None
    if ips['api'] == ips['mcp']:
        raise ValueError('Verified private endpoints overlap')
    again = supervisor.readiness(installation, generation)
    if (again.get('status') != 'ready' or again.get('cutover_authorized') is not False or again.get('members') != observed
            or again.get('database_identity_sha256') != ready.get('database_identity_sha256')
            or again.get('stores_sha256') != ready.get('stores_sha256')):
        raise ValueError('Verified target changed')
    for role in ('api', 'mcp'):
        values = supervisor._json(['container', 'inspect', '--format=json', resources[role]])
        try:
            if len(values) != 1 or values[0]['Id'] != resources[role] or values[0]['NetworkSettings']['Networks'][resources['network']]['IPAddress'] != ips[role]:
                raise ValueError('Verified target changed')
        except (KeyError, TypeError, IndexError):
            raise ValueError('Verified target changed') from None
    data = {'installation': installation, 'generation': generation, 'image_id': registration['image_id'],
            'config_sha256': digest, 'resources': resources, 'members': observed, 'ips': ips,
            'database_identity_sha256': ready['database_identity_sha256'], 'stores_sha256': ready['stores_sha256']}
    if storage_protocol == 'lynewright.ext4-storage-object.v2':
        data['storage_identity_protocol'] = storage_protocol
    return VerifiedTarget(installation, generation, resources['api'], resources['mcp'], ips['api'], ips['mcp'],
                          private['LYNEWRIGHT_PUBLIC_URL'], hashlib.sha256(canonical(data)).hexdigest(),
                          ready['database_identity_sha256'], ready['stores_sha256'], time.monotonic(), _TOKEN,
                          storage_protocol)


async def verify_forwarding_transport(installation: str, generation: str) -> dict:
    """Probe fixed inspected endpoints from the ingress process; never authorizes opening."""
    try:
        target = await asyncio.to_thread(verified_target, installation, generation)
        _, root = supervisor._identity(installation, generation)
        _, _, private = supervisor._configuration(root, installation)
        from deployer.managed_readiness_provision import _token_identity
        token_path = root / (installation + '.' + generation + '.mcp-token')
        token_identity = _token_identity(token_path, target.storage_identity_protocol)
        token = owned_file(token_path, private=True, limit=4096)
        if (not re.fullmatch(rb'[A-Za-z0-9_.~+/-]{16,4096}', token)
                or _token_identity(token_path, target.storage_identity_protocol) != token_identity):
            raise ValueError('credential')
        key = private['LYNEWRIGHT_MANAGED_READINESS_KEY'].encode()
        await engine.probe(target, key, token)
        again = await asyncio.to_thread(verified_target, installation, generation)
        if (again.binding_sha256 != target.binding_sha256
                or again.storage_identity_protocol != target.storage_identity_protocol
                or _token_identity(token_path, target.storage_identity_protocol) != token_identity
                or owned_file(token_path, private=True, limit=4096) != token):
            raise ValueError('target changed')
        return {'status': 'verified', 'installation_id': installation, 'generation_id': generation,
                'binding_sha256': target.binding_sha256, 'activation_authorized': False}
    except (Exception, asyncio.CancelledError) as exc:
        if isinstance(exc, asyncio.CancelledError):
            raise
        return {'status': 'unsupported', 'reason': 'transport-unreachable-or-unverified', 'activation_authorized': False}



from deployer import managed_ingress_engine as engine
from deployer.managed_ingress_engine import Forwarder, VerifiedTarget, _TOKEN, _client
