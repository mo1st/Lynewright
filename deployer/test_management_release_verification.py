import hashlib

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from deployer.management_journal import canonical
from deployer.management_release_verification import verify_release


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def release():
    signer, builder = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    target, retained = b"target artifact", b"retained artifact"
    provenance = {"protocol": "lynewright.provenance.v1", "artifact_digest": digest(target),
                  "source_digest": digest(b"source"), "builder": "reviewed-builder", "tests_passed": True}
    manifest = {"protocol": "lynewright.release.v1", "artifact_digest": digest(target),
                "expected_version": "v1", "target_version": "v2", "retained_digest": digest(retained),
                "supervisor_min": 1, "supervisor_max": 2, "schema_min": 3, "schema_max": 4,
                "schema_effect": "none", "provenance_digest": digest(canonical(provenance))}
    args = {"release_key": signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
            "builder_key": builder.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
            "target_artifact": target, "retained_artifact": retained, "installed_version": "v1",
            "installed_digest": digest(retained), "supervisor_version": 1, "schema_version": 3}
    return signer, builder, manifest, provenance, args


def check(release):
    signer, builder, manifest, provenance, args = release
    return verify_release(manifest, signer.sign(canonical(manifest)), provenance, builder.sign(canonical(provenance)), **args)


def test_verified_evidence_and_tampering(release):
    signer, builder, manifest, provenance, args = release
    check(release)
    signature = signer.sign(canonical(manifest))
    with pytest.raises(ValueError, match="signature"):
        verify_release(manifest | {"target_version": "v3"}, signature, provenance, builder.sign(canonical(provenance)), **args)
    with pytest.raises(ValueError, match="signature"):
        verify_release(manifest, signature, provenance, signer.sign(canonical(provenance)), **args)
    args["target_artifact"] = b"tampered"
    with pytest.raises(ValueError, match="identity"):
        check(release)


@pytest.mark.parametrize("field,value", [("installed_version", "v0"), ("installed_digest", digest(b"other")),
                                          ("retained_artifact", b"wrong"), ("supervisor_version", 3),
                                          ("schema_version", 5)])
def test_refuses_changed_installed_or_incompatible_state(release, field, value):
    release[-1][field] = value
    with pytest.raises(ValueError):
        check(release)


def test_refuses_migrations_and_unverified_provenance(release):
    release[2]["schema_effect"] = "unknown"
    with pytest.raises(ValueError, match="Unsupported"):
        check(release)
    release[2]["schema_effect"] = "none"
    release[3]["tests_passed"] = False
    with pytest.raises(ValueError, match="Unsupported"):
        check(release)


def test_refuses_inverted_compatibility_ranges(release):
    release[2]["schema_min"] = 5
    with pytest.raises(ValueError, match="range"):
        check(release)
