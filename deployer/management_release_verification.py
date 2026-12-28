"""Offline release evidence verification; this module performs no host actions."""
from __future__ import annotations

import hashlib
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from deployer.management_journal import canonical


def verify_bundle(manifest: dict, manifest_signature: bytes, provenance: dict, provenance_signature: bytes,
                  *, release_key: bytes, builder_key: bytes, target_artifact: bytes) -> None:
    """Verify signed release metadata and artifact without authorizing activation."""
    fields = {"protocol", "artifact_digest", "expected_version", "target_version", "retained_digest",
              "supervisor_min", "supervisor_max", "schema_min", "schema_max", "schema_effect", "provenance_digest"}
    prov_fields = {"protocol", "artifact_digest", "source_digest", "builder", "tests_passed"}
    if not isinstance(manifest, dict) or set(manifest) != fields or not isinstance(provenance, dict) or set(provenance) != prov_fields:
        raise ValueError("Invalid release evidence")
    if (manifest["protocol"] != "lynewright.release.v1" or provenance["protocol"] != "lynewright.provenance.v1"
            or manifest["schema_effect"] != "none" or provenance["tests_passed"] is not True):
        raise ValueError("Unsupported release or provenance")
    if any(not isinstance(manifest[k], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", manifest[k]) for k in ("expected_version", "target_version")):
        raise ValueError("Invalid release version")
    if not isinstance(provenance["builder"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", provenance["builder"]):
        raise ValueError("Invalid builder identity")
    for value in (manifest["artifact_digest"], manifest["retained_digest"], manifest["provenance_digest"], provenance["artifact_digest"], provenance["source_digest"]):
        if not isinstance(value, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
            raise ValueError("Invalid digest")
    numbers = (manifest["supervisor_min"], manifest["supervisor_max"], manifest["schema_min"], manifest["schema_max"])
    if any(type(value) is not int or value < 0 for value in numbers):
        raise ValueError("Invalid compatibility evidence")
    if manifest["supervisor_min"] > manifest["supervisor_max"] or manifest["schema_min"] > manifest["schema_max"]:
        raise ValueError("Invalid compatibility range")
    if not isinstance(target_artifact, bytes) or not 0 < len(target_artifact) <= 64 * 1024 * 1024:
        raise ValueError("Invalid artifact size")
    if release_key == builder_key:
        raise ValueError("Release and builder keys must differ")
    try:
        Ed25519PublicKey.from_public_bytes(release_key).verify(manifest_signature, canonical(manifest))
        Ed25519PublicKey.from_public_bytes(builder_key).verify(provenance_signature, canonical(provenance))
    except (ValueError, TypeError, InvalidSignature):
        raise ValueError("Invalid release signature") from None
    digest = lambda value: "sha256:" + hashlib.sha256(value).hexdigest()
    if (digest(target_artifact) != manifest["artifact_digest"] or provenance["artifact_digest"] != manifest["artifact_digest"]
            or digest(canonical(provenance)) != manifest["provenance_digest"]):
        raise ValueError("Release identity mismatch")


def verify_release(manifest: dict, manifest_signature: bytes, provenance: dict, provenance_signature: bytes,
                   *, release_key: bytes, builder_key: bytes, target_artifact: bytes, retained_artifact: bytes,
                   installed_version: str, installed_digest: str, supervisor_version: int, schema_version: int) -> None:
    """Check evidence against observations; this alone never authorizes a transition."""
    verify_bundle(manifest, manifest_signature, provenance, provenance_signature, release_key=release_key,
                  builder_key=builder_key, target_artifact=target_artifact)
    if (not isinstance(retained_artifact, bytes) or not 0 < len(retained_artifact) <= 64 * 1024 * 1024
            or not isinstance(installed_digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", installed_digest)):
        raise ValueError("Invalid installed evidence")
    if ("sha256:" + hashlib.sha256(retained_artifact).hexdigest() != manifest["retained_digest"]
            or installed_digest != manifest["retained_digest"] or installed_version != manifest["expected_version"]):
        raise ValueError("Release identity mismatch")
    if type(supervisor_version) is not int or type(schema_version) is not int or supervisor_version < 0 or schema_version < 0:
        raise ValueError("Invalid compatibility evidence")
    if (not manifest["supervisor_min"] <= supervisor_version <= manifest["supervisor_max"]
            or not manifest["schema_min"] <= schema_version <= manifest["schema_max"]):
        raise ValueError("Release compatibility refused")
