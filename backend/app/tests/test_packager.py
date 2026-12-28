"""Built-in packaging never fails because a file is large."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from app.integrations.packager.manifest import PACKAGER_MANIFEST
from app.integrations.packager.provider import INLINE_FILE_LIMIT, Packager
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError


def make_sdk(store, names=None):
    reads, uploads = [], []

    def get(media_id):
        if media_id not in store:
            raise PlatformNotFoundError("Media was not found in this integration's project.")
        return {"id": media_id, "name": (names or {}).get(media_id, media_id + ".bin"), "content_type": "application/octet-stream"}

    def read_managed(media_id, max_bytes):
        reads.append(media_id)
        assert max_bytes <= 20_000_000
        return store[media_id]

    sdk = SimpleNamespace(media=SimpleNamespace(
        get=get, read_managed=read_managed,
        upload_artifact=lambda *, name, content_type, body: uploads.append((name, body)) or {"media_id": "med_pkg"},
    ))
    return sdk, reads, uploads


def ref(media_id, body, **extra):
    return {"artifact_id": media_id, "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), **extra}


def test_manifest_and_budget():
    assert PACKAGER_MANIFEST["requested_capabilities"] == ["media:read", "media:create"]
    assert Packager.execution_timeout_seconds == 120
    assert Packager().invoke_with_lifecycle(lambda: 1) == 1


def test_large_video_is_referenced_small_files_inlined_with_names():
    video = b"v" * (INLINE_FILE_LIMIT + 1)
    store = {"med_script": b'{"a":1}', "med_thumb": b"\x89PNG" * 1000, "med_video": video}
    sdk, reads, uploads = make_sdk(store, names={"med_script": "script.json"})
    result = Packager().invoke(sdk, "package_artifacts", {"artifacts": [
        ref("med_script", store["med_script"]),
        {**ref("med_video", video), "path": "video/output.mp4", "media_id": "med_video", "content_type": "video/mp4"},
        ref("med_thumb", store["med_thumb"], label="Thumbnail", path="video/thumbnail.png"),
    ]})
    assert "med_video" not in reads
    assert [e["stored"] for e in result["manifest"]] == ["inline", "referenced", "inline"]
    assert result["referenced"][0]["media_id"] == "med_video" and result["inline_count"] == 2
    name, body = uploads[0]
    assert name == "production-package.zip" and result["artifacts"][0]["bytes"] == len(body)
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        assert sorted(archive.namelist()) == ["00-script.json", "02-thumbnail.png", "manifest.json"]
        assert json.loads(archive.read("manifest.json"))["artifacts"][2]["label"] == "Thumbnail"


def test_thirteen_megabyte_video_is_inlined_now():
    video = b"m" * 13_000_000
    sdk, reads, _ = make_sdk({"med_mp4": video})
    result = Packager().invoke(sdk, "package_artifacts", {"artifacts": [ref("med_mp4", video)]})
    assert reads == ["med_mp4"] and result["referenced"] == []


def test_inline_total_budget_spills_to_references():
    store = {f"med_{i}": bytes([i]) * 15_000_000 for i in range(5)}
    sdk, _, _ = make_sdk(store)
    result = Packager().invoke(sdk, "package_artifacts", {"artifacts": [ref(k, v) for k, v in store.items()]})
    assert result["inline_count"] == 4 and len(result["referenced"]) == 1


def test_digest_mismatch_and_foreign_media_are_refused():
    sdk, _, _ = make_sdk({"med_a": b"real"})
    with pytest.raises(PlatformValidationError, match="digest"):
        Packager().invoke(sdk, "package_artifacts", {"artifacts": [{**ref("med_a", b"real"), "sha256": "0" * 64}]})
    with pytest.raises(PlatformNotFoundError):
        Packager().invoke(sdk, "package_artifacts", {"artifacts": [ref("med_other", b"x")]})


@pytest.mark.parametrize("payload", [
    {"artifacts": []},
    {"artifacts": [{"sha256": "0" * 64, "bytes": 1}]},
    {"artifacts": [{"artifact_id": "med_a", "bytes": 1}]},
    {"artifacts": [ref("med_a", b"x")], "name": "../evil.zip"},
])
def test_invalid_input_is_refused(payload):
    sdk, _, _ = make_sdk({"med_a": b"x"})
    with pytest.raises(PlatformValidationError):
        Packager().invoke(sdk, "package_artifacts", payload)


def test_compiled_contribution_carries_its_budget():
    from app.services.integration_definition_compiler import IntegrationDefinitionCompiler
    from app.services.integration_lifecycle import IntegrationActivationContext

    result = IntegrationDefinitionCompiler().compile(
        {"id": PACKAGER_MANIFEST["id"], "manifest": PACKAGER_MANIFEST, "source": "bundled"})
    assert result.definition is not None, result.reason
    registered = []

    class Registry:
        def register(self, **kwargs):
            registered.append(kwargs)
            return SimpleNamespace(dispose=lambda: None)

    result.definition.activate(IntegrationActivationContext(
        integration_id=PACKAGER_MANIFEST["id"], configuration={}, contributions=Registry()))
    services = [item for item in registered if (item.get("metadata") or {}).get("operation_schemas")]
    assert services[0]["metadata"]["execution_timeout_seconds"] == 120
