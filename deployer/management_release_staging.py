"""Stage signed bundles from an operator-provisioned inbox; never activate them."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from deployer.management_config import ManagementConfig, owned_file
from deployer.management_release_verification import verify_bundle


def stage_bundle(config_path: Path, config: ManagementConfig, bundle_id: str, *, require_existing: bool = False) -> dict:
    if not re.fullmatch(r"[a-f0-9]{64}", bundle_id) or config.release_public_key is None or config.builder_public_key is None:
        raise ValueError("Release bundle unavailable")
    root = config_path.parent
    raw = owned_file(root / "release-inbox" / (bundle_id + ".json"), private=True, limit=2 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != bundle_id:
        raise ValueError("Bundle digest mismatch")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate bundle key")
            result[key] = value
        return result
    try:
        bundle = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(bundle, dict) or set(bundle) != {"manifest", "manifest_signature", "provenance", "provenance_signature", "artifact_base64"}:
            raise ValueError("Invalid bundle")
        artifact = base64.b64decode(bundle["artifact_base64"], validate=True)
        if len(artifact) > 1024 * 1024:
            raise ValueError("Artifact exceeds staging limit")
        verify_bundle(bundle["manifest"], bytes.fromhex(bundle["manifest_signature"]), bundle["provenance"],
                      bytes.fromhex(bundle["provenance_signature"]), release_key=bytes.fromhex(config.release_public_key),
                      builder_key=bytes.fromhex(config.builder_public_key), target_artifact=artifact)
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise ValueError("Release bundle verification failed") from None
    destination = root / "release-staging" / (bundle_id + ".json")
    directory_info = destination.parent.lstat()
    if (not stat.S_ISDIR(directory_info.st_mode) or destination.parent.resolve() != destination.parent
            or (os.name == "posix" and (directory_info.st_uid != os.getuid() or directory_info.st_mode & 0o077))):
        raise ValueError("Unsafe staging directory")
    if require_existing or destination.exists() or destination.is_symlink():
        if owned_file(destination, private=True, limit=2 * 1024 * 1024) != raw:
            raise ValueError("Staged bundle differs")
    else:
        fd, name = tempfile.mkstemp(prefix=".stage-", dir=destination.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(name, destination)
            except FileExistsError:
                if owned_file(destination, private=True, limit=2 * 1024 * 1024) != raw:
                    raise ValueError("Staged bundle differs") from None
            if os.name == "posix":
                directory = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            os.unlink(name)
    return {"bundle_id": bundle_id, "artifact_digest": bundle["manifest"]["artifact_digest"],
            "target_version": bundle["manifest"]["target_version"], "status": "staged_only"}
