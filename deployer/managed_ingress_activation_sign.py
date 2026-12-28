"""Human-operated offline signer for one private ingress activation."""
import argparse
import getpass
import json
from pathlib import Path
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from deployer import managed_ingress_activation_contract as contract


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('Duplicate field')
        value[key] = item
    return value


def describe(intent):
    contract.validate(intent, intent['installation'], intent['ingress']['startup'])
    ingress = intent['ingress']
    if intent['protocol'] == contract.DURABLE:
        days = intent['admission_max_seconds'] / 86400
        return (f"DURABLE TRAFFIC CUTOVER: open {ingress['startup']['listener_host']}:{ingress['startup']['listener_port']} "
                f"for installation {intent['installation']} to target generation {intent['generation']} "
                f"until a signed close, a failed identity check every {intent['renew_seconds']} seconds, "
                f"or at most {days:g} days. The target becomes the live writer; rollback refuses once it accepts writes.\n"
                + json.dumps(intent, sort_keys=True, indent=2))
    return (f"Open {ingress['startup']['listener_host']}:{ingress['startup']['listener_port']} "
            f"for installation {intent['installation']} generation {intent['generation']} "
            f"for at most {intent['lease_seconds']} seconds. "
            'This is not data migration, safe rollback, or release compatibility approval.\n'
            + json.dumps(intent, sort_keys=True, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('intent', type=Path)
    parser.add_argument('private_key', type=Path)
    parser.add_argument('authority_public_key', type=Path)
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('A human-operated terminal is required')
    try:
        raw = args.intent.read_bytes()
        if len(raw) > 16384:
            raise ValueError
        intent = json.loads(raw, object_pairs_hook=_unique)
        print(describe(intent))
        if input('Type approve to sign this exact request: ').strip() != 'approve':
            raise ValueError
        key = serialization.load_pem_private_key(args.private_key.read_bytes(), getpass.getpass('Key passphrase: ').encode())
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError
        public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        if public != args.authority_public_key.read_text().strip():
            raise ValueError
        print(json.dumps({'operation_id': intent['operation_id'], 'signature_hex': key.sign(contract.canonical(intent)).hex()}))
    except (ValueError, TypeError, KeyError, OSError):
        raise SystemExit('Activation signing unavailable') from None


if __name__ == '__main__':
    main()
