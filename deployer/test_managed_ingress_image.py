import asyncio
import ast
import base64
import hashlib
import json

import httpx
import pytest

from deployer import managed_ingress_data as data
from deployer import managed_ingress_image as image
from deployer import managed_profile_bootstrap as profile
from deployer.management_journal import canonical
from deployer.test_managed_profile_bootstrap import registered_fixture, release


def bundle_for(signer, builder, manifest, provenance, descriptor):
    artifact = canonical(descriptor)
    manifest = dict(manifest)
    provenance = dict(provenance)
    manifest['artifact_digest'] = provenance['artifact_digest'] = 'sha256:' + hashlib.sha256(artifact).hexdigest()
    manifest['provenance_digest'] = 'sha256:' + hashlib.sha256(canonical(provenance)).hexdigest()
    return json.dumps({'manifest': manifest, 'provenance': provenance,
                       'manifest_signature': signer.sign(canonical(manifest)).hex(),
                       'provenance_signature': builder.sign(canonical(provenance)).hex(),
                       'artifact_base64': base64.b64encode(artifact).decode()}).encode()


def test_closed_image_has_no_host_runtime_import_or_control():
    source = (image._HERE / 'managed_ingress_data.py').read_text()
    imports = {alias.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Import) for alias in node.names}
    assert 'uvicorn' in imports and 'subprocess' not in imports and not any(name.startswith('deployer') for name in imports)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=data.Runtime('test', 'a' * 64, {'image_id': 'sha256:' + 'd' * 64, 'network_id': '9' * 64, 'listener_host': '127.0.0.1', 'listener_port': 8765, 'reservation': 'f' * 32, 'policy_sha256': data.activation.policy_digest()}).forwarder), base_url='http://local') as client:
            for path in ('/api/foo', '/mcp', '/health', '/admin', '/'):
                result = await client.get(path, headers={'authorization': 'Bearer secret'})
                assert result.status_code == 503 and result.content == b''
    asyncio.run(run())


def test_signed_ingress_registration_pins_code_image_and_loopback(registered_fixture, release):
    root, existing_bundle, _ = registered_fixture
    (root / 'ingress-activation-approver.pub').write_text('a' * 64)
    (root / 'readiness-approver.pub').write_text('b' * 64)
    profile.register('test', 'lynewright', existing_bundle)
    signer, builder, manifest, provenance, _ = release
    descriptor = image.contract('registry.test/python@sha256:' + 'c' * 64, 'sha256:' + 'b' * 64)
    path = root / 'ingress-input.json'
    path.write_bytes(bundle_for(signer, builder, manifest, provenance, descriptor))
    record = image.register('test', 8765, path)
    assert record['host'] == '127.0.0.1' and record['image_id'] == descriptor['image_id']
    assert image.read_registration('test') == record
    (root / 'ingress-activation-approver.pub').write_text('c' * 64)
    with pytest.raises(ValueError): image.read_registration('test')
    (root / 'ingress-activation-approver.pub').write_text('a' * 64)
    with pytest.raises(FileExistsError): image.register('test', 8765, path)
    descriptor['files_sha256']['managed_ingress_data.py'] = '0' * 64
    path.write_bytes(bundle_for(signer, builder, manifest, provenance, descriptor))
    with pytest.raises(ValueError): image.register('test', 8765, path)


def test_signed_contract_refuses_changed_code_and_bad_signature(registered_fixture, release):
    _, _, _ = registered_fixture
    signer, builder, manifest, provenance, _ = release
    release_key, builder_key = profile._trust_keys()
    descriptor = image.contract('registry.test/python@sha256:' + 'c' * 64, 'sha256:' + 'b' * 64)
    descriptor['files_sha256']['managed_ingress_data.py'] = '0' * 64
    with pytest.raises(ValueError):
        image._verified_bundle(bundle_for(signer, builder, manifest, provenance, descriptor), release_key, builder_key)
    descriptor = image.contract('registry.test/python@sha256:' + 'c' * 64, 'sha256:' + 'b' * 64)
    bundle = json.loads(bundle_for(signer, builder, manifest, provenance, descriptor))
    bundle['manifest_signature'] = '00' * 64
    with pytest.raises(ValueError):
        image._verified_bundle(json.dumps(bundle).encode(), release_key, builder_key)
    with pytest.raises(ValueError): image.contract('python:latest', descriptor['image_id'])


def test_activation_key_must_be_distinct_from_other_approvers(registered_fixture):
    root, _, _ = registered_fixture
    activation = root / 'ingress-activation-approver.pub'
    readiness = root / 'readiness-approver.pub'
    readiness.write_text('b' * 64)
    activation.write_text('b' * 64)
    with pytest.raises(ValueError, match='Independent'):
        image._activation_key()
    release_key, _ = profile._trust_keys()
    activation.write_text(release_key.hex())
    with pytest.raises(ValueError, match='Independent'):
        image._activation_key()
    activation.write_text('not-a-key')
    with pytest.raises(ValueError, match='Independent'):
        image._activation_key()
