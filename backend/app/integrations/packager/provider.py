"""Package a line's artifacts into one zip without ever failing on size.

Files up to 20 MB (60 MB in total) are copied into the zip after their
SHA-256 is checked. Larger files, such as a video or a big dataset, already live
in Lynewright as managed media; they are listed in ``manifest.json`` by media
id, size and digest instead of being copied.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from typing import Any, Callable

from app.services.platform_services import PlatformNotFoundError, PlatformValidationError


INLINE_FILE_LIMIT = 20_000_000
INLINE_TOTAL_LIMIT = 60_000_000
MAX_ITEMS = 32
_MEDIA_ID = re.compile(r"^med_[A-Za-z0-9_-]{1,120}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")

_ITEM = {
    "type": "object",
    "description": "A stage artifact: artifact_id or media_id, plus sha256 and bytes. Other fields are ignored.",
    "properties": {
        "artifact_id": {"type": "string", "maxLength": 128},
        "media_id": {"type": "string", "maxLength": 128},
        "sha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
        "bytes": {"type": "integer", "minimum": 1, "maximum": 2_000_000_000},
        "label": {"type": "string", "maxLength": 120},
        "path": {"type": "string", "maxLength": 240},
    },
    "required": ["sha256", "bytes"],
}


class Packager:
    operation_schemas = {
        "package_artifacts": {
            "type": "object",
            "properties": {
                "artifacts": {"type": "array", "minItems": 1, "maxItems": MAX_ITEMS, "items": _ITEM},
                "name": {"type": "string", "pattern": r"^[A-Za-z0-9_.-]{1,80}\.zip$", "default": "production-package.zip"},
            },
            "required": ["artifacts"],
            "additionalProperties": False,
            "caller_capability": "media:create",
            "read_only": False,
            "risk_class": "SAFE_OPERATION",
            "description": "Bundle up to 32 line artifacts into one zip with manifest.json. Files up to 20 MB (60 MB total) are copied after a SHA-256 check; larger files such as a video or a big dataset are listed by media id, size and digest. Never fails because a file is large.",
        },
    }

    # Read by the host for providers that implement invoke_with_lifecycle.
    execution_timeout_seconds = 120

    def invoke_with_lifecycle(self, callback: Callable[[], Any], *_args: Any, **_kwargs: Any) -> Any:
        return callback()

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        if operation != "package_artifacts":
            raise PlatformValidationError("Unsupported packaging operation.")
        artifacts = payload.get("artifacts")
        if not isinstance(artifacts, list) or not 1 <= len(artifacts) <= MAX_ITEMS:
            raise PlatformValidationError(f"Packaging needs 1 to {MAX_ITEMS} artifacts.")
        name = str(payload.get("name") or "production-package.zip")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}\.zip", name):
            raise PlatformValidationError("Package name must be a simple .zip file name.")
        items = [_normalise(index, item) for index, item in enumerate(artifacts)]
        files: dict[str, bytes] = {}
        entries: list[dict[str, Any]] = []
        total = 0
        # Smallest first, so the inline budget holds as many files as possible.
        for item in sorted(items, key=lambda value: value["bytes"]):
            record = sdk.media.get(item["media_id"])  # project-scoped; refuses foreign media
            entry = {key: item[key] for key in ("index", "media_id", "sha256", "bytes", "label") if item.get(key) not in (None, "")}
            content_type = str(record.get("content_type") or "")
            if content_type:
                entry["content_type"] = content_type
            if item["bytes"] <= INLINE_FILE_LIMIT and total + item["bytes"] <= INLINE_TOTAL_LIMIT:
                body = sdk.media.read_managed(item["media_id"], max_bytes=item["bytes"])
                if len(body) != item["bytes"] or hashlib.sha256(body).hexdigest() != item["sha256"]:
                    raise PlatformValidationError(f"Artifact {item['index']} bytes do not match their declared size and digest.")
                path = _unique(_file_name(item, record), files)
                files[path] = body
                total += len(body)
                entry.update(stored="inline", path=path)
            else:
                entry.update(stored="referenced",
                             note="Kept as Lynewright managed media; too large to copy into the package.")
            entries.append(entry)
        entries.sort(key=lambda value: value["index"])
        manifest = {"schema_version": 1, "generator": "lynewright.media.package", "artifacts": entries}
        files["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path, body in sorted(files.items()):
                archive.writestr(path, body)
        package = output.getvalue()
        media = sdk.media.upload_artifact(name=name, content_type="application/zip", body=package)
        reference = {"artifact_id": media["media_id"], "media_id": media["media_id"],
                     "sha256": hashlib.sha256(package).hexdigest(), "bytes": len(package)}
        referenced = [entry for entry in entries if entry["stored"] == "referenced"]
        return {
            "artifacts": [reference],
            "items": [{"label": name, "media_id": media["media_id"], "name": name}],
            "files": sorted(files),
            "manifest": entries,
            "inline_count": len(entries) - len(referenced),
            "referenced": referenced,
        }


def _normalise(index: int, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise PlatformValidationError(f"Artifact {index} must be an object.")
    media_id = str(item.get("artifact_id") or item.get("media_id") or "").strip()
    if not _MEDIA_ID.fullmatch(media_id):
        raise PlatformValidationError(f"Artifact {index} needs a managed media id (med_...).")
    sha256 = str(item.get("sha256") or "").lower()
    size = item.get("bytes")
    if not _SHA256.fullmatch(sha256) or isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 2_000_000_000:
        raise PlatformValidationError(f"Artifact {index} needs its sha256 and byte size.")
    return {"index": index, "media_id": media_id, "sha256": sha256, "bytes": size,
            "label": str(item.get("label") or "")[:120], "path": str(item.get("path") or "")}


def _file_name(item: dict[str, Any], record: dict[str, Any]) -> str:
    raw = item.get("path") or record.get("name") or f"artifact-{item['index']}.bin"
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw).rsplit("/", 1)[-1]).strip(".-") or f"artifact-{item['index']}.bin"
    return f"{item['index']:02d}-{name[:100]}"


def _unique(path: str, files: dict[str, bytes]) -> str:
    candidate, counter = path, 2
    while candidate in files or candidate == "manifest.json":
        candidate, counter = f"{path}-{counter}", counter + 1
    return candidate


__all__ = ["Packager", "PlatformNotFoundError"]
