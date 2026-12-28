"""Non-secret, canonical contract for one short private ingress admission."""
import hashlib
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_ID = re.compile(r'[a-z][a-z0-9-]{0,47}')
_HEX = re.compile(r'[a-f0-9]{64}')
_OP = re.compile(r'[a-f0-9]{32}')
_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
POLICY = {'routes': ['/api/', '/health', '/mcp', '/.well-known/', '/authorize', '/token', '/register', '/revoke'],
          'ports': {'api': 8000, 'mcp': 8001, 'ingress': 8080}, 'concurrency': 16, 'request_bytes': 1048576,
          'response_bytes': 16777216, 'idle_seconds': 30, 'response_seconds': 120, 'lease_seconds_max': 20,
          'durable_renew_seconds': [2, 10], 'durable_admission_seconds_max': 2592000, 'durable_missed_renewals_max': 1}
LEASE = 'lynewright.private-ingress-activation.v1'
DURABLE = 'lynewright.private-ingress-durable-admission.v2'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def policy_digest():
    return hashlib.sha256(canonical(POLICY)).hexdigest()


def validate_startup(startup):
    if (not isinstance(startup, dict) or set(startup) != {'image_id', 'network_id', 'listener_host', 'listener_port', 'reservation', 'policy_sha256'}
            or not isinstance(startup['image_id'], str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', startup['image_id'])
            or not isinstance(startup['network_id'], str) or not _HEX.fullmatch(startup['network_id'])
            or startup['listener_host'] != '127.0.0.1' or type(startup['listener_port']) is not int
            or not 1024 <= startup['listener_port'] <= 65535 or not isinstance(startup['reservation'], str)
            or not _OP.fullmatch(startup['reservation']) or startup['policy_sha256'] != policy_digest()):
        raise ValueError('Invalid startup binding')


def validate(intent, installation, startup, *, now=None):
    validate_startup(startup)
    now = time.time() if now is None else now
    common = {'protocol', 'purpose', 'installation', 'generation', 'audience', 'actor', 'operation_id', 'nonce',
              'boot_id', 'expected_revision', 'ingress', 'target', 'host_binding_sha256', 'issued_at', 'expires_at'}
    durable = isinstance(intent, dict) and intent.get('protocol') == DURABLE
    fields = common | ({'mode', 'renew_seconds', 'admission_max_seconds'} if durable else {'lease_seconds'})
    if not isinstance(intent, dict) or set(intent) != fields:
        raise ValueError('Invalid activation intent')
    low, high = POLICY['durable_renew_seconds']
    if durable:
        if (intent['purpose'] != 'private-ingress-durable-admission' or intent['mode'] != 'durable'
                or any(type(intent[k]) is not int for k in ('renew_seconds', 'admission_max_seconds'))
                or not low <= intent['renew_seconds'] <= high
                or not 60 <= intent['admission_max_seconds'] <= POLICY['durable_admission_seconds_max']):
            raise ValueError('Invalid durable admission')
    elif (intent['protocol'] != LEASE or intent['purpose'] != 'private-ingress-activation'
            or type(intent['lease_seconds']) is not int or not 1 <= intent['lease_seconds'] <= POLICY['lease_seconds_max']):
        raise ValueError('Invalid activation identity or window')
    if (intent['installation'] != installation or not isinstance(installation, str) or not _ID.fullmatch(installation)
            or not isinstance(intent['generation'], str) or not _ID.fullmatch(intent['generation'])
            or not isinstance(intent['actor'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}', intent['actor'])
            or not isinstance(intent['operation_id'], str) or not _OP.fullmatch(intent['operation_id'])
            or not isinstance(intent['nonce'], str) or not _HEX.fullmatch(intent['nonce'])
            or not isinstance(intent['host_binding_sha256'], str) or not _HEX.fullmatch(intent['host_binding_sha256'])
            or not isinstance(intent['boot_id'], str) or not _OP.fullmatch(intent['boot_id'])
            or any(type(intent[k]) is not int for k in ('expected_revision', 'issued_at', 'expires_at'))
            or intent['expected_revision'] < 1
            or intent['issued_at'] > now or intent['issued_at'] < now - 300 or not now < intent['expires_at'] <= intent['issued_at'] + 300):
        raise ValueError('Invalid activation identity or window')
    ingress = intent['ingress']
    if (not isinstance(ingress, dict) or set(ingress) != {'container_id', 'startup'}
            or not isinstance(ingress['container_id'], str) or not _HEX.fullmatch(ingress['container_id'])
            or ingress['startup'] != startup):
        raise ValueError('Invalid ingress binding')
    target = intent['target']
    keys = {'installation', 'generation', 'api_id', 'mcp_id', 'api_ip', 'mcp_ip', 'origin', 'binding_sha256', 'database_identity_sha256', 'stores_sha256'}
    if (not isinstance(target, dict) or set(target) not in (keys, keys | {'storage_identity_protocol'})
            or ('storage_identity_protocol' in target and target['storage_identity_protocol'] != 'lynewright.ext4-storage-object.v2')
            or target['installation'] != installation
            or target['generation'] != intent['generation'] or target['origin'] != intent['audience']
            or any(not isinstance(target[k], str) or not _HEX.fullmatch(target[k]) for k in ('api_id', 'mcp_id', 'binding_sha256', 'database_identity_sha256', 'stores_sha256'))
            or target['api_id'] == target['mcp_id']):
        raise ValueError('Invalid target binding')
    origin = urlsplit(target['origin'])
    if origin.scheme != 'https' or not origin.hostname or origin.username or origin.password or origin.path or origin.query or origin.fragment:
        raise ValueError('Invalid audience')
    addresses = [ipaddress.IPv4Address(target[k]) for k in ('api_ip', 'mcp_ip')]
    if addresses[0] == addresses[1] or any(not any(address in network for network in _NETWORKS) for address in addresses):
        raise ValueError('Invalid private endpoint')
    return hashlib.sha256(canonical(intent)).hexdigest()


def verify(intent, signature, public_key, installation, startup, *, now=None):
    digest = validate(intent, installation, startup, now=now)
    if not isinstance(signature, str) or not re.fullmatch(r'[a-f0-9]{128}', signature):
        raise ValueError('Invalid human signature')
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(bytes.fromhex(signature), canonical(intent))
    except (ValueError, TypeError, InvalidSignature):
        raise ValueError('Invalid human signature') from None
    return digest
