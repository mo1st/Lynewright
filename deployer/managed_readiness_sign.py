"""Human-only offline signer for a private readiness provisioning request."""
import argparse
import getpass
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from deployer import managed_generation_supervisor as supervisor
from deployer import managed_readiness_provision as provision
from deployer import management_readiness_refresh as readiness_refresh
from deployer.management_journal import canonical


def validate(record):
    intent = record['intent']
    if intent.get('protocol') in ('lynewright.readiness-finalization.v1', 'lynewright.readiness-candidate-retirement.v1'):
        from deployer.management_readiness_finalize import validate as validate_finalization
        if record.get('status') != 'pending' or record.get('cutover_authorized') is not False:
            raise ValueError('Invalid readiness finalization request')
        return validate_finalization(record)
    fields = {'protocol', 'id', 'installation_id', 'generation_id', 'audience', 'admin_id', 'image_id', 'config_sha256',
              'supervisor_sha256', 'provisioner_sha256', 'resources', 'processes', 'mcp_ip', 'state_evidence', 'destination',
              'scope', 'grant_purpose', 'max_token_seconds', 'approver_sha256', 'expires_at', 'nonce', 'cutover_authorized'}
    refresh_fields = {'refresh_protocol', 'management_actor', 'management_audience', 'grant_sha256',
        'management_config_sha256', 'source_resume_id', 'source_resume_digest', 'environment_sha256',
        'previous', 'new_client_name', 'refresh_source_sha256', 'policy', 'policy_sha256',
        'source_generation_sha256', 'token_destination'}
    storage_field = {'storage_identity_protocol'}
    now = time.time()
    digest = hashlib.sha256(canonical(intent)).hexdigest()
    audience = urlsplit(intent['audience'])
    is_refresh = intent.get('refresh_protocol') in (readiness_refresh.POLICY['protocol'], readiness_refresh.RENEWAL_POLICY['protocol'])
    policy = readiness_refresh.policy_for(intent) if is_refresh else None
    is_renewal = policy is readiness_refresh.RENEWAL_POLICY
    protocol = intent.get('protocol')
    identity_protocol = intent.get('storage_identity_protocol', 'device-inode.v1')
    is_v2 = protocol == 'lynewright.readiness-provision.v2'
    expected_fields = fields | refresh_fields if is_refresh else fields
    if is_v2:
        expected_fields |= storage_field
    if is_renewal:
        expected_fields = expected_fields | {'ingress_state'}
    if (set(intent) != expected_fields or record.get('id') != intent['id'] or record.get('status') != 'pending'
            or record.get('digest') != digest or record.get('cutover_authorized') is not False
            or protocol not in {'lynewright.readiness-provision.v1', 'lynewright.readiness-provision.v2'}
            or (is_v2 and identity_protocol != 'lynewright.ext4-storage-object.v2')
            or (not is_v2 and 'storage_identity_protocol' in intent)
            or any(not isinstance(intent[key], str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', intent[key]) for key in ('installation_id', 'generation_id'))
            or any(not isinstance(intent[key], str) or not re.fullmatch(r'[a-f0-9]{64}', intent[key]) for key in ('nonce', 'config_sha256', 'approver_sha256'))
            or not re.fullmatch(r'[a-f0-9]{32}', intent['id']) or not re.fullmatch(r'sha256:[a-f0-9]{64}', intent['image_id'])
            or intent['supervisor_sha256'] != supervisor._SOURCE or intent['provisioner_sha256'] != provision._SOURCE
            or intent['scope'] != ['system:read'] or intent['grant_purpose'] != 'private-managed-readiness'
            or intent['max_token_seconds'] != 3600 or intent['cutover_authorized'] is not False
            or type(intent['expires_at']) is not int or not now < intent['expires_at'] <= now + 300
            or type(intent['admin_id']) is not int or intent['admin_id'] <= 0
            or intent['destination'] != intent['installation_id'] + '.' + intent['generation_id'] + '.mcp-token'
            or audience.scheme != 'https' or not audience.hostname or audience.username or audience.password
            or audience.path != '/mcp' or audience.query or audience.fragment
            or not any(ipaddress.IPv4Address(intent['mcp_ip']) in network for network in provision._NETWORKS)):
        raise ValueError('Invalid readiness provisioning request')
    if is_refresh:
        if is_renewal:
            readiness_refresh.validate_renewal_shape(intent)
        previous = intent['previous']
        management_audience = urlsplit(intent['management_audience'])
        if (intent['policy'] != policy
                or intent['policy_sha256'] != hashlib.sha256(canonical(intent['policy'])).hexdigest()
                or intent['refresh_source_sha256'] != readiness_refresh._SOURCE
                or not re.fullmatch(r'[a-f0-9]{64}', intent['source_generation_sha256'])
                or intent['token_destination'] != intent['destination']
                or intent['new_client_name'] != 'lynewright-readiness-' + intent['id']
                or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', intent['management_actor'])
                or any(not re.fullmatch(r'[a-f0-9]{64}', intent[key]) for key in
                       ('grant_sha256', 'management_config_sha256', 'environment_sha256'))
                or (not is_renewal and (not re.fullmatch(r'[a-f0-9]{64}', intent['source_resume_digest'])
                    or not re.fullmatch(r'[a-f0-9]{32}', intent['source_resume_id'])))
                or management_audience.scheme != 'https' or not management_audience.hostname
                or management_audience.path != '/mcp' or management_audience.username or management_audience.password
                or management_audience.query or management_audience.fragment
                or not isinstance(previous, dict) or set(previous) != {'exists', 'identity_sha256', 'token_sha256',
                    'operation_id', 'intent_sha256', 'client_id', 'expires_at', 'access_status'}
                or type(previous['exists']) is not bool
                or (previous['exists'] and (not re.fullmatch(r'[a-f0-9]{64}', previous['identity_sha256'])
                    or not re.fullmatch(r'[a-f0-9]{64}', previous['token_sha256'])
                    or not re.fullmatch(r'[a-f0-9]{32}', previous['operation_id'])
                    or not re.fullmatch(r'[a-f0-9]{64}', previous['intent_sha256'])
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', previous['client_id'])
                    or type(previous['expires_at']) is not int or previous['access_status'] not in (200, 401)))
                or (not previous['exists'] and any(previous[key] is not None for key in
                    ('identity_sha256', 'token_sha256', 'operation_id', 'intent_sha256', 'client_id', 'expires_at', 'access_status')))):
            raise ValueError('Invalid readiness refresh bindings')
    resources, processes, evidence = intent['resources'], intent['processes'], intent['state_evidence']
    if (identity_protocol not in {'device-inode.v1', 'lynewright.ext4-storage-object.v2'}
            or not isinstance(resources, dict) or set(resources) != {'data', 'data_identity', 'packages', 'packages_identity', 'network', 'network_id', 'api', 'mcp'}
            or any(not isinstance(resources[k], str) or not re.fullmatch(r'[a-f0-9]{64}', resources[k]) for k in ('data_identity', 'packages_identity', 'network_id', 'api', 'mcp'))
            or any(not isinstance(resources[k], str) or not re.fullmatch(r'lynewright-[a-z0-9-]{1,80}', resources[k]) for k in ('data', 'packages', 'network'))
            or not isinstance(processes, dict) or set(processes) != {'api', 'mcp'}
            or any(not isinstance(processes[k], dict) or set(processes[k]) != {'running', 'runtime_sha256', 'process_sha256'}
                   or processes[k]['running'] is not True or any(not isinstance(processes[k][f], str) or not re.fullmatch(r'[a-f0-9]{64}', processes[k][f])
                                                                  for f in ('runtime_sha256', 'process_sha256')) for k in ('api', 'mcp'))
            or not isinstance(evidence, dict) or set(evidence) != {'database_identity_sha256', 'stores_sha256'}
            or any(not isinstance(v, str) or not re.fullmatch(r'[a-f0-9]{64}', v) for v in evidence.values())):
        raise ValueError('Invalid readiness provisioning bindings')
    names = [re.fullmatch(r'lynewright-([a-f0-9]{32})-' + suffix, resources[suffix]) for suffix in ('data', 'packages', 'network')]
    if any(item is None for item in names) or len({item.group(1) for item in names}) != 1 or resources['api'] == resources['mcp']:
        raise ValueError('Invalid readiness provisioning resources')
    return intent, digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    parser.add_argument('private_key', type=Path)
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('A human-operated terminal is required')
    raw = args.request.read_bytes()
    if len(raw) > 32768:
        raise SystemExit('Request too large')
    try:
        intent, digest = validate(json.loads(raw))
    except (KeyError, TypeError, ValueError):
        raise SystemExit('Invalid readiness provisioning request') from None
    if intent.get('protocol') == 'lynewright.readiness-candidate-retirement.v1':
        print('Approve revoking only this exact expired unpublished candidate. The existing credential file is preserved. No issuance, publication, restart or traffic activation occurs. The signed retirement resolves only its parent fence.')
    elif intent.get('protocol') == 'lynewright.readiness-finalization.v1':
        print('Approve publication of this exact retained credential and revocation of its exact predecessor. No new credential is issued; its original expiry is unchanged. No traffic is opened.')
    else:
        print('Approve one system:read MCP OAuth credential, valid for at most one hour, for this exact private generation:')
    if intent.get('refresh_protocol') == readiness_refresh.RENEWAL_POLICY['protocol']:
        print('Renewal: approve adopting the exact currently stored token digest for rotation. Prior issuance is a protected local receipt, not an independent signature over token bytes.')
    print(json.dumps(intent, indent=2, sort_keys=True))
    if input('Type approve to sign this exact request: ').strip() != 'approve':
        raise SystemExit('No decision signed')
    encrypted_key = args.private_key.read_bytes()
    for attempt in range(3):
        try:
            validate(json.loads(raw))
        except (KeyError, TypeError, ValueError):
            raise SystemExit('Readiness request expired or became invalid; no decision signed') from None
        try:
            key = serialization.load_pem_private_key(encrypted_key,
                getpass.getpass('Passphrase for ' + args.private_key.name + ' (hidden): ').encode())
            break
        except ValueError:
            if attempt == 2:
                raise SystemExit('Could not unlock the readiness private key after three attempts; no decision signed') from None
            print('Could not unlock the readiness private key. Please try its passphrase again.')
    try:
        validate(json.loads(raw))
    except (KeyError, TypeError, ValueError):
        raise SystemExit('Readiness request expired or became invalid; no decision signed') from None
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit('An encrypted Ed25519 key is required')
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if hashlib.sha256(public).hexdigest() != intent['approver_sha256']:
        raise SystemExit('Readiness approver does not match signing key')
    signature = key.sign(canonical(provision._decision(intent, digest))).hex()
    print(json.dumps({'operation_id': intent['id'], 'signature_hex': signature}))


if __name__ == '__main__':
    main()
