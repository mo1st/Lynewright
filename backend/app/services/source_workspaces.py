"""Project-scoped, immutable source investigations and proposed patch revisions."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import secrets
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

from execution_contracts import SourceDerivationEvidence, SourceToolchain, canonical_json, parse_npm_lockfile
from execution_contracts.source_inputs import inspect_source, safe_path

from app.services.integration_drafts import IntegrationDraftStore
from app.services.integration_media_transfer import publish_content_addressed
from app.services.json_edits import MAX_EDITS, replace_once
from app.services.tool_models import MAX_SOURCE_PATCH_BYTES
from app.services.platform_services import (
    MediaService, PlatformConflictError, PlatformNotFoundError, PlatformValidationError,
)

_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_MAX_PATCH_BYTES = MAX_SOURCE_PATCH_BYTES
_MAX_READ_BYTES = 100_000
_MAX_PART_FILE_BYTES = 1_000_000  # Same bound as search.
_MAX_SEARCH_RESULTS = 100


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains a duplicate key.")
        result[key] = value
    return result


def _safe_source_text(value: str) -> str:
    from app.services.integration_file import IntegrationFileService
    return IntegrationFileService.redact_untrusted_text(value)


class SourceWorkspaceService:
    """Inspects retained archives and seals text replacements as derived drafts."""

    def __init__(self, drafts, *, client_id: str, actor: str) -> None:
        self.drafts = drafts
        self.store = drafts.store
        self.tenant_id = drafts.tenant_id
        self.project_id = drafts.project_id
        self.client_id = str(client_id or "")
        self.actor = str(actor or "authorized MCP client")[:200]
        if not self.client_id:
            raise PlatformValidationError("A connected MCP client identity is required for source workspaces.")
        with self.store.connection() as db:
            IntegrationDraftStore.ensure_schema(db)
            self.schema(db)

    @staticmethod
    def schema(db) -> None:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source_workspaces(
          id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
          client_id TEXT NOT NULL, base_draft_id TEXT NOT NULL, current_draft_id TEXT NOT NULL,
          base_archive_sha256 TEXT NOT NULL, current_archive_sha256 TEXT NOT NULL,
          source_root TEXT NOT NULL, worker_id TEXT NOT NULL, toolchain_json TEXT NOT NULL,
          revision INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS source_workspace_scope
          ON source_workspaces(tenant_id,project_id,client_id,updated_at DESC);
        """)

    def _row(self, workspace_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            self.schema(db)
            row = db.execute(
                "SELECT * FROM source_workspaces WHERE id=? AND tenant_id=? AND project_id=? AND client_id=?",
                (workspace_id, self.tenant_id, self.project_id, self.client_id),
            ).fetchone()
        if row is None:
            raise PlatformNotFoundError("Source workspace was not found in this connection's project scope.")
        return dict(row)

    def _source(self, row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], bytes]:
        draft_row = self.drafts._row(row["current_draft_id"])
        if draft_row["status"] in {"enabled", "discarded"}:
            raise PlatformConflictError("This source revision is no longer editable in an isolated workspace.")
        metadata = json.loads(draft_row["source_metadata_json"] or "{}")
        archive = metadata.get("source_archive")
        if (not isinstance(archive, dict) or archive.get("sha256") != row["current_archive_sha256"]
                or not _SHA256.fullmatch(str(archive.get("sha256") or ""))):
            raise PlatformConflictError("The workspace source revision changed; create a new workspace from its current draft.")
        body = self.drafts._source_archive_bytes(archive)
        return dict(draft_row), metadata, body

    @staticmethod
    def _toolchain(builds, worker_id: str, *, target_platform: str = "") -> SourceToolchain:
        caps = builds.capabilities(worker_id)
        if not (caps.source_build_enabled and caps.rootless_podman and caps.cgroup_v2
                and caps.offline_build_network and caps.enforceable_storage_quota):
            raise PlatformConflictError("The selected worker is not currently admitting isolated source execution.")
        from execution_contracts.node_recipe import RECIPE_SHA256, RECIPE_VERSION
        if RECIPE_VERSION not in caps.recipe_versions or RECIPE_SHA256 not in caps.recipe_sha256_digests:
            raise PlatformConflictError("The selected worker does not advertise the reviewed source recipe.")
        toolchain = next((item for item in caps.toolchains
                          if not target_platform or item.target_platform == target_platform), None)
        if toolchain is None:
            raise PlatformConflictError("The selected worker has no compatible pinned Node/npm toolchain.")
        return toolchain

    def create(self, *, draft_id: str, worker_id: str, source_root: str = ".") -> dict[str, Any]:
        from app.services.source_builds import SourceBuilds

        if source_root != "." and not safe_path(source_root):
            raise PlatformValidationError("Source root must be a safe path inside the acquired archive.")
        source_row = self.drafts._row(draft_id)
        if source_row["source_kind"] != "github_repo" or source_row["status"] in {"enabled", "discarded"}:
            raise PlatformConflictError("A source workspace requires an editable pinned GitHub source draft.")
        metadata = json.loads(source_row["source_metadata_json"] or "{}")
        archive = metadata.get("source_archive")
        if not isinstance(archive, dict) or not archive.get("media_id"):
            raise PlatformConflictError("Acquire and retain the pinned source archive before opening a workspace.")
        target = str((metadata.get("dependency_bundle") or {}).get("target_platform") or "")
        if target == "all":
            target = ""
        builds = SourceBuilds(self.store, tenant_id=self.tenant_id)
        toolchain = self._toolchain(builds, worker_id, target_platform=target)
        body = self.drafts._source_archive_bytes(archive)
        self._inspect_archive(body, source_root=source_root)
        now = time.time()
        with self.store.connection() as db, db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT id FROM source_workspaces WHERE tenant_id=? AND project_id=? AND client_id=? "
                "AND base_draft_id=? AND worker_id=? AND source_root=? ORDER BY updated_at DESC LIMIT 1",
                (self.tenant_id, self.project_id, self.client_id, draft_id, worker_id, source_root),
            ).fetchone()
            prior_id = str(prior["id"]) if prior else ""
            if prior_id:
                workspace_id = prior_id
            else:
                workspace_id = "swk_" + secrets.token_hex(12)
                db.execute(
                    "INSERT INTO source_workspaces VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (workspace_id, self.tenant_id, self.project_id, self.client_id, draft_id, draft_id,
                     str(archive["sha256"]), str(archive["sha256"]), source_root, worker_id,
                     canonical_json(toolchain), 0, now, now),
                )
        return self.get(workspace_id)

    def get(self, workspace_id: str) -> dict[str, Any]:
        row = self._row(workspace_id)
        return {
            "workspace_id": row["id"], "project_id": row["project_id"], "base_draft_id": row["base_draft_id"],
            "current_draft_id": row["current_draft_id"], "base_archive_sha256": row["base_archive_sha256"],
            "current_archive_sha256": row["current_archive_sha256"], "source_root": row["source_root"],
            "revision": row["revision"], "worker_id": row["worker_id"],
            "toolchain": json.loads(row["toolchain_json"]), "updated_at": row["updated_at"],
            "next_action": "Inspect files, propose an expected-hash patch, then reacquire dependencies if needed and prepare an approved offline source build.",
        }

    def list(self) -> dict[str, Any]:
        with self.store.connection() as db:
            self.schema(db)
            rows = db.execute(
                "SELECT id FROM source_workspaces WHERE tenant_id=? AND project_id=? AND client_id=? "
                "ORDER BY updated_at DESC LIMIT 50",
                (self.tenant_id, self.project_id, self.client_id),
            ).fetchall()
        return {"project_id": self.project_id, "scope": "current_mcp_client", "items": [self.get(row["id"]) for row in rows]}

    def _files(self, body: bytes, *, source_root: str) -> tuple[str, dict[str, bytes], dict[str, int], dict[str, Any]]:
        report = self._inspect_archive(body, source_root=source_root)
        files: dict[str, bytes] = {}
        modes: dict[str, int] = {}
        prefix = report["root"] + "/"
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                if not member.name.startswith(prefix):
                    raise PlatformValidationError("Source archive contains a file outside its inspected root.")
                path = member.name[len(prefix):]
                stream = archive.extractfile(member)
                if stream is None or path in files:
                    raise PlatformValidationError("Source archive contains a missing or duplicate file.")
                files[path] = stream.read(member.size + 1)
                modes[path] = 0o755 if member.mode & 0o111 else 0o644
        if set(files) != report["files"]:
            raise PlatformValidationError("Source archive files changed during inspection.")
        return report["root"], files, modes, report

    @staticmethod
    def _inspect_archive(body: bytes, *, source_root: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="lyne-source-inspect-") as directory:
            archive_path = Path(directory) / "source.tar.gz"
            archive_path.write_bytes(body)
            try:
                return inspect_source(archive_path, source_root=source_root)
            except ValueError as exc:
                raise PlatformValidationError(f"Source archive is not admissible: {exc}") from exc

    def _current_files(self, workspace_id: str):
        row = self._row(workspace_id)
        draft_row, metadata, body = self._source(row)
        root, files, modes, report = self._files(body, source_root=row["source_root"])
        return row, draft_row, metadata, root, files, modes, report

    def list_files(self, workspace_id: str, *, prefix: str = "", offset: int = 0, limit: int = 100) -> dict[str, Any]:
        if prefix and not safe_path(prefix):
            raise PlatformValidationError("File prefix must stay inside the source workspace.")
        if not 0 <= offset <= 10_000 or not 1 <= limit <= 100:
            raise PlatformValidationError("File listing offset or limit exceeds its bound.")
        row, _draft, _metadata, _root, files, _modes, _report = self._current_files(workspace_id)
        paths = sorted(path for path in files if path.startswith(prefix))
        return {"workspace_id": workspace_id, "revision": row["revision"], "files": paths[offset:offset + limit],
                "offset": offset, "total": len(paths), "next_offset": offset + limit if offset + limit < len(paths) else None}

    def read_file(self, workspace_id: str, *, path: str, offset: int | None = None,
                  length: int | None = None) -> dict[str, Any]:
        if not safe_path(path):
            raise PlatformValidationError("File path must stay inside the source workspace.")
        row, _draft, _metadata, _root, files, _modes, _report = self._current_files(workspace_id)
        body = files.get(path)
        if body is None:
            raise PlatformNotFoundError("Source file was not found in this workspace revision.")
        in_parts = offset is not None or length is not None
        if len(body) > _MAX_PART_FILE_BYTES:
            raise PlatformValidationError("Source file is larger than 1 MB and cannot be read here; use bounded search instead.")
        if len(body) > _MAX_READ_BYTES and not in_parts:
            raise PlatformValidationError(
                f"Source file has {len(body):,} bytes, over the 100 KiB read limit. Read it in parts with offset and length "
                f"(at most {_MAX_READ_BYTES:,} bytes each), or use bounded search.")
        try:
            content = _safe_source_text(body.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise PlatformValidationError("Binary or non-UTF-8 source files cannot be returned through MCP.") from exc
        result = {"workspace_id": workspace_id, "revision": row["revision"], "path": path, "sha256": _digest(body)}
        if not in_parts:
            return result | {"content": content}
        # Cut after hiding secrets, so that a secret on the edge of two parts stays hidden in both.
        from app.services.tool_replies import cut

        data = content.encode("utf-8")
        start, end = cut(data, offset, min(int(length or _MAX_READ_BYTES), _MAX_READ_BYTES), _MAX_READ_BYTES)
        return result | {"bytes": len(data), "offset": start, "content": data[start:end].decode("utf-8"),
                         "next_offset": end if end < len(data) else None}

    def search(self, workspace_id: str, *, query: str, prefix: str = "", limit: int = 100) -> dict[str, Any]:
        term = str(query or "")
        if not term or len(term) > 256 or "\x00" in term:
            raise PlatformValidationError("Search query must contain 1 to 256 non-null characters.")
        if prefix and not safe_path(prefix):
            raise PlatformValidationError("Search prefix must stay inside the source workspace.")
        if not 1 <= limit <= _MAX_SEARCH_RESULTS:
            raise PlatformValidationError("Search result limit must be between 1 and 100.")
        row, _draft, _metadata, _root, files, _modes, _report = self._current_files(workspace_id)
        results = []
        needle = term.casefold()
        truncated = False
        for path in sorted(files):
            if prefix and not path.startswith(prefix):
                continue
            raw = files[path]
            if len(raw) > 1_000_000 or b"\x00" in raw:
                continue
            try:
                lines = raw.decode("utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            for line_number, line in enumerate(lines, 1):
                if needle in line.casefold():
                    if len(results) >= limit:
                        truncated = True
                        break
                    results.append({"path": path, "line": line_number, "text": _safe_source_text(line[:500])})
            if truncated:
                break
        return {"workspace_id": workspace_id, "revision": row["revision"], "matches": results, "truncated": truncated}

    @staticmethod
    def _validate_package(files: dict[str, bytes], source_root: str) -> None:
        prefix = "" if source_root == "." else source_root + "/"
        try:
            package = json.loads(files[prefix + "package.json"].decode("utf-8"), object_pairs_hook=_unique_object)
            lock_bytes = files[prefix + "package-lock.json"]
            lock = json.loads(lock_bytes.decode("utf-8"), object_pairs_hook=_unique_object)
            parse_npm_lockfile(lock_bytes)
        except (KeyError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise PlatformValidationError("Patch must leave a valid npm package.json and npm v3 package-lock.json.") from exc
        if (not isinstance(package, dict) or (package.get("packageManager") and not str(package["packageManager"]).startswith("npm@"))
                or package.get("workspaces") or not isinstance(package.get("scripts") or {}, dict)):
            raise PlatformValidationError("Only a single-package npm project is supported by this source worker.")
        root = lock.get("packages", {}).get("") if isinstance(lock, dict) else None
        if not isinstance(root, dict):
            raise PlatformValidationError("npm lockfile has no root package identity.")
        for field in ("name", "version"):
            if package.get(field) and root.get(field) and package[field] != root[field]:
                raise PlatformValidationError("Package metadata differs from the root entry in package-lock.json.")
        for field in ("dependencies", "optionalDependencies", "devDependencies", "peerDependencies"):
            if package.get(field, {}) != root.get(field, {}):
                raise PlatformValidationError("Package metadata dependency maps differ from package-lock.json; repair both files.")

    @staticmethod
    def _archive(root: str, files: dict[str, bytes], modes: dict[str, int]) -> bytes:
        target = io.BytesIO()
        with gzip.GzipFile(fileobj=target, mode="wb", filename="", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for path in sorted(files):
                    if not safe_path(path):
                        raise PlatformValidationError("Patch contains a path outside the source workspace.")
                    content = files[path]
                    entry = tarfile.TarInfo(root + "/" + path)
                    entry.size = len(content)
                    entry.mode = modes.get(path, 0o644)
                    entry.uid = entry.gid = entry.mtime = 0
                    entry.uname = entry.gname = ""
                    archive.addfile(entry, io.BytesIO(content))
        body = target.getvalue()
        if len(body) > 50_000_000:
            raise PlatformValidationError("Derived source archive exceeds the 50 MB retained artifact limit.")
        return body

    def _persist_artifact(self, body: bytes, *, kind: str, name: str, content_type: str) -> dict[str, Any]:
        digest = _digest(body)
        artifact_key = f"{kind}:{digest}"
        size = len(body)
        from app.services.source_acquisition_jobs import SourceAcquisitionJobStore
        with self.store.connection() as db, db:
            self.schema(db)
            SourceAcquisitionJobStore.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            binding = db.execute(
                "SELECT media_id,sha256,size_bytes,stored_as FROM integration_source_artifacts "
                "WHERE tenant_id=? AND project_id=? AND artifact_key=?",
                (self.tenant_id, self.project_id, artifact_key),
            ).fetchone()
            if binding and (binding["sha256"] != digest or binding["size_bytes"] != size
                            or binding["stored_as"] != f"{kind}-{digest}.stored"):
                raise PlatformConflictError("A retained source artifact binding differs from its content address.")
            if not binding:
                reservation = db.execute(
                    "SELECT reserved_bytes FROM integration_source_artifact_reservations "
                    "WHERE tenant_id=? AND project_id=? AND artifact_key=?",
                    (self.tenant_id, self.project_id, artifact_key),
                ).fetchone()
                if reservation is not None and int(reservation["reserved_bytes"]) != size:
                    raise PlatformConflictError("A source artifact reservation differs from its content address.")
                if reservation is None:
                    SourceAcquisitionJobStore._check_storage_reservation(
                        db, self.tenant_id, self.project_id, additional_reservation_bytes=size,
                    )
                    # An interrupted publisher may have retained bytes; matching completion releases its reservation.
                    db.execute(
                        "INSERT INTO integration_source_artifact_reservations "
                        "(tenant_id,project_id,artifact_key,reserved_bytes,created_at) VALUES(?,?,?,?,?)",
                        (self.tenant_id, self.project_id, artifact_key, size, time.time()),
                    )
        stored_as = publish_content_addressed(
            body, prefix=kind, sha256=digest, expected_bytes=size, label="derived source artifact",
        )
        media_id = ""
        with self.store.connection() as db, db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            binding = db.execute(
                "SELECT media_id,sha256,size_bytes,stored_as FROM integration_source_artifacts "
                "WHERE tenant_id=? AND project_id=? AND artifact_key=?",
                (self.tenant_id, self.project_id, artifact_key),
            ).fetchone()
            if binding:
                if (binding["sha256"] != digest or binding["size_bytes"] != size
                        or binding["stored_as"] != stored_as):
                    raise PlatformConflictError("A retained source artifact binding differs from its content address.")
                media_id = str(binding["media_id"])
            else:
                reservation = db.execute(
                    "SELECT reserved_bytes FROM integration_source_artifact_reservations "
                    "WHERE tenant_id=? AND project_id=? AND artifact_key=?",
                    (self.tenant_id, self.project_id, artifact_key),
                ).fetchone()
                if reservation is None or int(reservation["reserved_bytes"]) != size:
                    raise PlatformConflictError("The source artifact storage reservation expired before publication.")
                media_id = "med_" + secrets.token_hex(12)
                details = {"transfer": kind, "mode": "content_addressed", "bytes": size,
                           "size_bytes": size, "sha256": digest, "stored_as": stored_as,
                           "storage_kind": "managed_file"}
                db.execute(
                    "INSERT INTO platform_media(id,tenant_id,project_id,name,url,content_type,metadata_json) VALUES(?,?,?,?,?,?,?)",
                    (media_id, self.tenant_id, self.project_id, name[:160], f"managed://{media_id}",
                     content_type, json.dumps(details, sort_keys=True, separators=(",", ":"))),
                )
                db.execute(
                    "INSERT INTO integration_source_artifacts(tenant_id,project_id,artifact_key,media_id,sha256,size_bytes,stored_as) VALUES(?,?,?,?,?,?,?)",
                    (self.tenant_id, self.project_id, artifact_key, media_id, digest, size, stored_as),
                )
            db.execute(
                "DELETE FROM integration_source_artifact_reservations "
                "WHERE tenant_id=? AND project_id=? AND artifact_key=?",
                (self.tenant_id, self.project_id, artifact_key),
            )
        return {"media_id": media_id, "sha256": digest, "bytes": size, "stored_as": stored_as}

    @staticmethod
    def _edited(path: str, old: bytes | None, edits: Any) -> str:
        """The complete new text of an existing file; the retained patch evidence always holds complete texts."""
        if old is None:
            raise PlatformValidationError("A new file needs its complete content, not edits.")
        if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
            raise PlatformValidationError(f"edits must be a list of 1 to {MAX_EDITS} replacements.")
        try:
            text = old.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PlatformValidationError(f"Source file {path!r} is not UTF-8 text and cannot be edited.") from exc
        for number, edit in enumerate(edits, start=1):
            if not isinstance(edit, dict) or set(edit) != {"old_text", "new_text"}:
                raise PlatformValidationError(f"Edit {number}: an edit requires only old_text and new_text.")
            try:
                text = replace_once(text, edit["old_text"], edit["new_text"], path)
            except PlatformValidationError as exc:
                raise PlatformValidationError(f"Edit {number}: {exc}") from exc
        return text

    def apply_patch(self, workspace_id: str, *, expected_revision: int, changes: list[dict[str, Any]]) -> dict[str, Any]:
        row, parent_draft, metadata, root, files, modes, _report = self._current_files(workspace_id)
        if type(expected_revision) is not int or expected_revision != row["revision"]:
            raise PlatformConflictError("Patch proposal is stale; inspect the current workspace revision and retry.")
        if not isinstance(changes, list) or not 1 <= len(changes) <= 20:
            raise PlatformValidationError("A patch must contain between 1 and 20 file changes.")
        normalized: list[dict[str, Any]] = []
        changed_files = []
        paths = set()
        total_bytes = 0
        for change in changes:
            if not isinstance(change, dict) or set(change) not in (
                    {"path", "before_sha256", "content"}, {"path", "before_sha256", "edits"}):
                raise PlatformValidationError("Each patch entry requires only path, before_sha256, and either content or edits.")
            path = str(change["path"] or "")
            expected = change["before_sha256"]
            content = change.get("content")
            if not safe_path(path) or any(part in {".git", ".lynewright"} for part in path.split("/")):
                raise PlatformValidationError("Patch path is unsafe or reserved inside the source workspace.")
            if path in paths:
                raise PlatformValidationError("A patch may name a source path only once.")
            paths.add(path)
            if expected is not None and (not isinstance(expected, str) or not _SHA256.fullmatch(expected)):
                raise PlatformValidationError("Existing files require their expected SHA-256; new files require null.")
            old = files.get(path)
            if (expected is None) != (old is None) or (old is not None and _digest(old) != expected):
                raise PlatformConflictError(f"Source file {path!r} changed since the patch was prepared.")
            if "edits" in change:
                content = self._edited(path, old, change["edits"])
            if content is not None and not isinstance(content, str):
                raise PlatformValidationError("Patch content must be UTF-8 text or null to delete an existing file.")
            if isinstance(content, str) and "\x00" in content:
                raise PlatformValidationError("Patch content must be text and cannot contain null bytes.")
            if content is None and old is None:
                raise PlatformValidationError("A patch cannot delete a file that does not exist.")
            try:
                encoded = content.encode("utf-8") if content is not None else None
            except UnicodeEncodeError as exc:
                raise PlatformValidationError("Patch content must be valid UTF-8 text.") from exc
            total_bytes += len(encoded or b"")
            if total_bytes > _MAX_PATCH_BYTES:
                raise PlatformValidationError("Patch content exceeds the 1 MB workspace limit.")
            after = _digest(encoded) if encoded is not None else None
            if expected == after:
                raise PlatformValidationError("Patch content does not change the selected file.")
            normalized.append({"path": path, "before_sha256": expected, "content": content})
            changed_files.append({"path": path, "before_sha256": expected, "after_sha256": after})
            if encoded is None:
                files.pop(path)
                modes.pop(path, None)
            else:
                files[path] = encoded
                modes.setdefault(path, 0o644)
        self._validate_package(files, row["source_root"])
        self._inspect_archive(self._archive(root, files, modes), source_root=row["source_root"])
        patch_body = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        patch_artifact = self._persist_artifact(patch_body, kind="source-patch", name=f"source-patch-{_digest(patch_body)[:12]}.json", content_type="application/json")
        derived_body = self._archive(root, files, modes)
        derived_archive = self._persist_artifact(derived_body, kind="source-archive-derived", name=f"derived-source-{_digest(derived_body)[:12]}.tar.gz", content_type="application/gzip")
        previous_derivation = metadata.get("source_derivation")
        if isinstance(previous_derivation, dict):
            previous = SourceDerivationEvidence.model_validate(previous_derivation)
            old_archive = metadata["source_archive"]
            if (previous.derived_archive_media_id != old_archive.get("media_id")
                    or previous.derived_archive_sha256 != old_archive.get("sha256")
                    or previous.worker_id != row["worker_id"]
                    or previous.toolchain.model_dump(mode="json") != json.loads(row["toolchain_json"])):
                raise PlatformConflictError("The previous source derivation no longer matches this workspace revision.")
            from app.services.source_builds import SourceBuilds
            SourceBuilds(self.store, tenant_id=self.tenant_id)._verify_derivation(previous, self.project_id)
            original = {
                "media_id": previous.original_archive_media_id,
                "sha256": previous.original_archive_sha256,
            }
            parent_derivation_sha256 = _digest(canonical_json(previous).encode())
        else:
            current_archive = metadata["source_archive"]
            original = {"media_id": current_archive["media_id"], "sha256": current_archive["sha256"]}
            parent_derivation_sha256 = None
            old_archive = current_archive
        derivation = {
            "schema_version": 1, "worker_id": row["worker_id"],
            "toolchain": json.loads(row["toolchain_json"]),
            "original_archive_media_id": original["media_id"],
            "original_archive_sha256": original["sha256"], "parent_archive_sha256": old_archive["sha256"],
            "parent_derivation_sha256": parent_derivation_sha256, "patch_media_id": patch_artifact["media_id"],
            "patch_sha256": patch_artifact["sha256"], "derived_archive_media_id": derived_archive["media_id"],
            "derived_archive_sha256": derived_archive["sha256"], "changed_files": changed_files,
        }
        SourceDerivationEvidence.model_validate(derivation)
        child_metadata = dict(metadata)
        # A repair keeps the identity assigned to the workspace's root draft;
        # patched child draft IDs are artifact revisions, not new integrations.
        root_draft_id = str(row["base_draft_id"])
        if re.fullmatch(r"drf_[a-f0-9]{24}", root_draft_id) is None:
            raise PlatformConflictError("The source workspace has no valid root draft identity.")
        child_metadata["source_repair_integration_id"] = (
            "lynewright.source." + root_draft_id.removeprefix("drf_")
        )
        source_archive = dict(old_archive)
        source_archive.update(derived_archive)
        source_archive.update({"file_count": len(files), "expanded_bytes": sum(map(len, files.values())),
                               "execution_status": "not_executed", "derived": True})
        child_metadata["source_archive"] = source_archive
        child_metadata["source_derivation"] = derivation
        child_metadata.pop("dependency_bundle", None)
        child_metadata.pop("node_source_admission", None)
        child_draft_id = "drf_" + secrets.token_hex(12)
        next_revision = row["revision"] + 1
        now = time.time()
        with self.store.connection() as db, db:
            IntegrationDraftStore.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO integration_drafts(id,tenant_id,project_id,source_kind,source_ref,source_message,internal_endpoint_ref,draft_kind,draft_json,validation_errors_json,status,created_by,source_metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?, 'draft',?,?)",
                (child_draft_id, self.tenant_id, self.project_id, parent_draft["source_kind"], parent_draft["source_ref"],
                 f"Derived immutable source revision {next_revision} from {row['current_draft_id']}.",
                 parent_draft["internal_endpoint_ref"], parent_draft["draft_kind"], parent_draft["draft_json"],
                 parent_draft["validation_errors_json"], self.actor,
                 json.dumps(child_metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
            )
            updated = db.execute(
                "UPDATE source_workspaces SET current_draft_id=?,current_archive_sha256=?,revision=?,updated_at=? "
                "WHERE id=? AND tenant_id=? AND project_id=? AND client_id=? AND revision=? AND current_archive_sha256=?",
                (child_draft_id, derived_archive["sha256"], next_revision, now, workspace_id, self.tenant_id,
                 self.project_id, self.client_id, row["revision"], row["current_archive_sha256"]),
            ).rowcount
            if updated != 1:
                raise PlatformConflictError("Workspace revision changed while the patch was being sealed.")
            db.commit()
        return {"workspace": self.get(workspace_id), "draft_id": child_draft_id,
                "source_derivation": derivation,
                "dependencies": {"status": "not_acquired", "next_action": "Reinspect package metadata and reacquire dependencies against the derived source archive before preparing a build."}}
