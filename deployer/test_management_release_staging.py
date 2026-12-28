import base64
import concurrent.futures
import hashlib
import json
import logging
import time

import pytest
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from starlette.testclient import TestClient

from deployer.management_config import token_digest
from deployer.management_journal import canonical
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.management_release_staging import stage_bundle
from deployer.test_management_release_verification import release
from deployer.test_management_service import TOKEN, rpc, Inspector


@pytest.fixture
def staging(tmp_path, release):
    signer, builder, manifest, provenance, args = release
    for name in ("release-inbox", "release-staging"):
        (tmp_path / name).mkdir(mode=0o700)
    config = {"version": 1, "installation_id": "test", "audience": "https://management.example/mcp",
              "release_public_key": signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
              "builder_public_key": builder.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex(),
              "clients": [{"id": "client", "token_sha256": token_digest(TOKEN), "expires_at": int(time.time()) + 300,
                           "services": ["api"], "release_stage": True}],
              "services": [{"id": "api", "unit": "lynewright-api.service", "unit_sha256": "a" * 64}]}
    path = tmp_path / "management.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    bundle = {"manifest": manifest, "manifest_signature": signer.sign(canonical(manifest)).hex(),
              "provenance": provenance, "provenance_signature": builder.sign(canonical(provenance)).hex(),
              "artifact_base64": base64.b64encode(args["target_artifact"]).decode()}
    def put(value):
        raw = json.dumps(value, sort_keys=True).encode()
        bundle_id = hashlib.sha256(raw).hexdigest()
        inbox = tmp_path / "release-inbox" / (bundle_id + ".json")
        inbox.write_bytes(raw)
        inbox.chmod(0o600)
        return bundle_id
    return path, config, bundle, put


def test_authenticated_staging_and_revocation(staging, monkeypatch):
    path, config, bundle, put = staging
    bundle_id = put(bundle)
    identity = ManagementIdentity(path)
    monkeypatch.setitem(__import__("sys").modules, "app", None)
    mcp = create_management_mcp(identity, Inspector(), logging.Logger("test"))
    with TestClient(mcp.streamable_http_app(), base_url="https://management.example") as client:
        assert rpc(client, "management.release_stage", {"service_id": "api", "bundle_id": bundle_id}, token="lwm_" + "z" * 43).status_code == 401
        result = rpc(client, "management.release_stage", {"service_id": "api", "bundle_id": bundle_id}).json()["result"]["structuredContent"]
        assert result["status"] == "staged_only"
        assert (path.parent / "release-staging" / (bundle_id + ".json")).exists()
        config["clients"][0]["release_stage"] = False
        path.write_text(json.dumps(config))
        assert rpc(client, "management.release_stage", {"service_id": "api", "bundle_id": bundle_id}).json()["result"]["isError"]


def test_tampered_or_invalid_bundles_are_not_staged(staging):
    path, _, bundle, put = staging
    identity = ManagementIdentity(path)
    bundle["artifact_base64"] = base64.b64encode(b"tampered").decode()
    bundle_id = put(bundle)
    with pytest.raises(ValueError, match="verification"):
        stage_bundle(path, identity.configuration(), bundle_id)
    assert not (path.parent / "release-staging" / (bundle_id + ".json")).exists()
    with pytest.raises(ValueError):
        stage_bundle(path, identity.configuration(), "../outside")


def test_changed_inbox_and_wrong_signing_key_are_refused(staging):
    path, config, bundle, put = staging
    bundle_id = put(bundle)
    inbox = path.parent / "release-inbox" / (bundle_id + ".json")
    inbox.write_bytes(inbox.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest"):
        stage_bundle(path, ManagementIdentity(path).configuration(), bundle_id)
    bundle_id = put(bundle)
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    config["release_public_key"] = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="verification"):
        stage_bundle(path, ManagementIdentity(path).configuration(), bundle_id)
    assert not (path.parent / "release-staging" / (bundle_id + ".json")).exists()


def test_concurrent_staging_is_idempotent(staging):
    path, _, bundle, put = staging
    bundle_id = put(bundle)
    config = ManagementIdentity(path).configuration()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: stage_bundle(path, config, bundle_id), range(2)))
    assert results[0] == results[1]
    assert len(list((path.parent / "release-staging").iterdir())) == 1
