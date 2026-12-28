"""Project-scoped immutable file revisions and guarded changes."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import stat
import time
import unicodedata
from pathlib import Path

from app.services.integration_media_transfer import managed_media_root
from app.services.managed_uploads import _begin_durable, _content_type, open_managed_file as _open_artifact
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError

MAX_FILES = 128
MAX_FILE_BYTES = 8_000_000
MAX_REVISION_BYTES = 16_000_000
MAX_HISTORY_BYTES = 64_000_000
MAX_PROJECT_BYTES = 256_000_000
MAX_REVISIONS = 1000
MAX_READ_BYTES = 64_000  # Text returned by one read.
_CHANGE_TTL = 900
_SHA = re.compile(r"^[a-f0-9]{64}$")
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?$", re.I)


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _revision_hash(db, workspace_id, revision):
    files = []
    for row in db.execute("SELECT path,sha256,content_type,size,media_id FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? ORDER BY path", (workspace_id, revision)).fetchall():
        item = {"path": row["path"], "sha256": row["sha256"], "bytes": row["size"], "content_type": row["content_type"], "kind": "reference" if row["media_id"] else "inline"}
        if row["media_id"]:
            item["media_id"] = row["media_id"]
        files.append(item)
    descriptor = {"workspace_id": workspace_id, "revision": revision, "files": files}
    return _hash(json.dumps(descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _path(value: str) -> str:
    try:
        encoded_size = len(value.encode("utf-8")) if isinstance(value, str) else 0
    except UnicodeError as exc:
        raise PlatformValidationError("Workspace path must be valid UTF-8.") from exc
    if not isinstance(value, str) or not value or encoded_size > 240 or value.startswith("/") or any(c in value for c in '\\:<>"|?*'):
        raise PlatformValidationError("Workspace path must be a bounded relative POSIX path.")
    if unicodedata.normalize("NFC", value) != value or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in value):
        raise PlatformValidationError("Workspace path has an ambiguous Unicode form.")
    for part in value.split("/"):
        if part in {"", ".", ".."} or part.endswith((".", " ")) or _RESERVED.fullmatch(part):
            raise PlatformValidationError("Workspace path is invalid or reserved.")
    return value


def _check_paths(paths):
    folded = set()
    prefixes = {}
    for path in paths:
        parts = _path(path).split("/")
        for index in range(1, len(parts) + 1):
            original = "/".join(parts[:index])
            alias = unicodedata.normalize("NFC", original.casefold())
            if alias in prefixes and prefixes[alias] != original:
                raise PlatformValidationError("Workspace paths collide on a target filesystem.")
            prefixes[alias] = original
        current = unicodedata.normalize("NFC", path.casefold())
        if current in folded or any(current.startswith(other + "/") or other.startswith(current + "/") for other in folded):
            raise PlatformValidationError("Workspace paths collide on a target filesystem.")
        folded.add(current)


class ProjectWorkspaces:
    def __init__(self, store, tenant_id, project_id, subject, *, now=time.time):
        if not tenant_id or not project_id or not subject:
            raise PlatformValidationError("Workspace scope is required.")
        self.store, self.tenant_id, self.project_id, self.subject, self.now = store, tenant_id, project_id, subject, now
        with store.connection() as db:
            self.schema(db)

    @staticmethod
    def schema(db):
        view = db.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='project_workspace_file_bodies'").fetchone()
        if view is not None and "f.media_id" in view["sql"] and db.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('project_workspace_revision_hashes','project_workspace_change_file_refs')").fetchone()[0] == 2:
            return
        db.executescript("""
        CREATE TABLE IF NOT EXISTS project_workspaces(
          id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,subject TEXT NOT NULL,
          name TEXT NOT NULL,head INTEGER NOT NULL,created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS project_workspaces_scope ON project_workspaces(tenant_id,project_id,subject);
        CREATE TABLE IF NOT EXISTS project_workspace_revisions(
          workspace_id TEXT NOT NULL,revision INTEGER NOT NULL,parent INTEGER,actor TEXT NOT NULL,
          changes_json TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(workspace_id,revision)
        );
        CREATE TABLE IF NOT EXISTS project_workspace_files(
          workspace_id TEXT NOT NULL,revision INTEGER NOT NULL,path TEXT NOT NULL,
          sha256 TEXT NOT NULL,content_type TEXT NOT NULL,body BLOB NOT NULL,
          PRIMARY KEY(workspace_id,revision,path)
        );
        CREATE TABLE IF NOT EXISTS project_workspace_blobs(
          tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,sha256 TEXT NOT NULL,size INTEGER NOT NULL,body BLOB NOT NULL,
          PRIMARY KEY(tenant_id,project_id,sha256)
        );
        CREATE TABLE IF NOT EXISTS project_workspace_changes(
          id TEXT PRIMARY KEY,workspace_id TEXT NOT NULL,base_revision INTEGER NOT NULL,
          change_hash TEXT NOT NULL,expires_at REAL NOT NULL,created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS project_workspace_change_files(
          change_id TEXT NOT NULL,path TEXT NOT NULL,before_sha256 TEXT,after_sha256 TEXT NOT NULL,
          content_type TEXT NOT NULL,body BLOB NOT NULL,media_id TEXT,PRIMARY KEY(change_id,path)
        );
        -- Side tables keep the two legacy tables positional-insert compatible with the previous release.
        CREATE TABLE IF NOT EXISTS project_workspace_revision_hashes(
          workspace_id TEXT NOT NULL,revision INTEGER NOT NULL,revision_hash TEXT NOT NULL,PRIMARY KEY(workspace_id,revision)
        );
        CREATE TABLE IF NOT EXISTS project_workspace_change_file_refs(
          change_id TEXT NOT NULL,path TEXT NOT NULL,size INTEGER NOT NULL,PRIMARY KEY(change_id,path)
        );
        CREATE TABLE IF NOT EXISTS project_workspace_apply_keys(
          workspace_id TEXT NOT NULL,idempotency_key TEXT NOT NULL,change_id TEXT NOT NULL,change_hash TEXT NOT NULL,
          base_revision INTEGER NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(workspace_id,idempotency_key)
        );
        """)
        # Legacy rows keep their inline body (blob=0); new rows reference a project-scoped content-addressed blob (blob=1).
        if "blob" not in {r[1] for r in db.execute("PRAGMA table_info(project_workspace_files)")}:
            db.execute("ALTER TABLE project_workspace_files ADD COLUMN blob INTEGER NOT NULL DEFAULT 0")
        file_columns = {r[1] for r in db.execute("PRAGMA table_info(project_workspace_files)")}
        if "media_id" not in file_columns:
            db.execute("ALTER TABLE project_workspace_files ADD COLUMN media_id TEXT")
        if "size" not in file_columns:
            db.execute("ALTER TABLE project_workspace_files ADD COLUMN size INTEGER")
        db.execute("BEGIN IMMEDIATE")
        try:
            view = db.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='project_workspace_file_bodies'").fetchone()
            if view is None or "f.media_id" not in view["sql"]:
                db.execute("DROP VIEW IF EXISTS project_workspace_file_bodies")
                db.execute("""CREATE VIEW project_workspace_file_bodies AS
                  SELECT f.workspace_id AS workspace_id,f.revision AS revision,f.path AS path,f.sha256 AS sha256,f.content_type AS content_type,
                         f.media_id AS media_id,
                         CASE WHEN f.media_id IS NOT NULL THEN x'' WHEN f.blob=1 THEN COALESCE(b.body,x'') ELSE f.body END AS body,
                         CASE WHEN f.media_id IS NOT NULL THEN COALESCE(f.size,0) WHEN f.blob=1 THEN COALESCE(b.size,0) ELSE length(f.body) END AS size
                  FROM project_workspace_files f
                  JOIN project_workspaces w ON w.id=f.workspace_id
                  LEFT JOIN project_workspace_blobs b ON f.blob=1 AND b.tenant_id=w.tenant_id AND b.project_id=w.project_id AND b.sha256=f.sha256""")
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise

    @classmethod
    def recover(cls, store, *, now=time.time, limit=500):
        """Reclaim expired unapplied change sets without touching committed revisions."""
        with store.connection() as db:
            cls.schema(db)
        with store.connection() as db, db:
            _begin_durable(db)
            rows = db.execute("SELECT id FROM project_workspace_changes WHERE expires_at<=? ORDER BY expires_at LIMIT ?", (now(), limit)).fetchall()
            for row in rows:
                db.execute("DELETE FROM project_workspace_change_files WHERE change_id=?", (row["id"],))
                db.execute("DELETE FROM project_workspace_change_file_refs WHERE change_id=?", (row["id"],))
                db.execute("DELETE FROM project_workspace_changes WHERE id=?", (row["id"],))
            # Blobs are only inserted in the same transaction as the revision row that references them; this reclaims strays.
            db.execute("DELETE FROM project_workspace_blobs WHERE NOT EXISTS (SELECT 1 FROM project_workspace_files f JOIN project_workspaces w ON w.id=f.workspace_id "
                       "WHERE f.blob=1 AND f.sha256=project_workspace_blobs.sha256 AND w.tenant_id=project_workspace_blobs.tenant_id AND w.project_id=project_workspace_blobs.project_id)")
            return len(rows)

    def _workspace(self, db, workspace_id):
        row = db.execute("SELECT * FROM project_workspaces WHERE id=? AND tenant_id=? AND project_id=? AND subject=?",
                         (workspace_id, self.tenant_id, self.project_id, self.subject)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Workspace not found.")
        return row

    def _actor(self):
        client, _, principal = self.subject.partition("\x1f")
        return f"{client} on behalf of {principal}" if principal else client

    def _revision(self, db, workspace_id, revision):
        if type(revision) is not int or revision < 0:
            raise PlatformValidationError("A pinned workspace revision is required.")
        row = db.execute("SELECT * FROM project_workspace_revisions WHERE workspace_id=? AND revision=?", (workspace_id, revision)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Workspace revision not found.")
        return row

    def _bounded_revision(self, db, workspace_id, revision):
        stats = db.execute("SELECT COUNT(*),COALESCE(SUM(CASE WHEN media_id IS NULL THEN size ELSE 0 END),0),COALESCE(MAX(CASE WHEN media_id IS NULL THEN size ELSE 0 END),0) FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=?", (workspace_id, revision)).fetchone()
        if stats[0] > MAX_FILES or stats[1] > MAX_REVISION_BYTES or stats[2] > MAX_FILE_BYTES:
            raise PlatformConflictError("Workspace revision exceeds safe storage limits.")
        expected = db.execute("SELECT revision_hash FROM project_workspace_revision_hashes WHERE workspace_id=? AND revision=?", (workspace_id, revision)).fetchone()
        expected = expected[0] if expected is not None else None
        if expected is not None and expected != _revision_hash(db, workspace_id, revision):
            raise PlatformConflictError("Workspace revision integrity check failed.")

    def create(self, name):
        if not isinstance(name, str) or not 1 <= len(name) <= 100 or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in name):
            raise PlatformValidationError("A bounded workspace name is required.")
        workspace_id = "pws_" + secrets.token_hex(16)
        with self.store.connection() as db, db:
            _begin_durable(db)
            count = db.execute("SELECT COUNT(*) FROM project_workspaces WHERE tenant_id=? AND project_id=? AND subject=?", (self.tenant_id, self.project_id, self.subject)).fetchone()[0]
            if count >= 32:
                raise PlatformConflictError("Workspace count limit reached.")
            db.execute("INSERT INTO project_workspaces VALUES(?,?,?,?,?,?,?)", (workspace_id, self.tenant_id, self.project_id, self.subject, name, 0, self.now()))
            db.execute("INSERT INTO project_workspace_revisions(workspace_id,revision,parent,actor,changes_json,created_at) VALUES(?,?,?,?,?,?)", (workspace_id, 0, None, self._actor(), "[]", self.now()))
            db.execute("INSERT OR REPLACE INTO project_workspace_revision_hashes(workspace_id,revision,revision_hash) VALUES(?,?,?)", (workspace_id, 0, _revision_hash(db, workspace_id, 0)))
        return {"workspace_id": workspace_id, "revision": 0, "name": name}

    def list(self, limit=50, offset=0):
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise PlatformValidationError("Invalid workspace list bounds.")
        with self.store.connection() as db:
            rows = db.execute("SELECT id,name,head FROM project_workspaces WHERE tenant_id=? AND project_id=? AND subject=? ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?", (self.tenant_id, self.project_id, self.subject, limit, offset)).fetchall()
        return {"workspaces": [{"workspace_id": row["id"], "name": row["name"], "revision": row["head"]} for row in rows]}

    def get(self, workspace_id):
        with self.store.connection() as db:
            row = self._workspace(db, workspace_id)
            return {"workspace_id": row["id"], "name": row["name"], "revision": row["head"]}

    def list_files(self, workspace_id, revision, limit=100, offset=0):
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise PlatformValidationError("Invalid list bounds.")
        with self.store.connection() as db:
            self._workspace(db, workspace_id)
            self._revision(db, workspace_id, revision)
            rows = db.execute("SELECT path,sha256,content_type,size,media_id FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? ORDER BY path LIMIT ? OFFSET ?", (workspace_id, revision, limit, offset)).fetchall()
            files = []
            for row in rows:
                item = {key: row[key] for key in ("path", "sha256", "content_type", "size")}
                item["kind"] = "reference" if row["media_id"] else "inline"
                if row["media_id"]:
                    item["media_id"] = row["media_id"]
                files.append(item)
            return {"workspace_id": workspace_id, "revision": revision, "files": files}

    def read(self, workspace_id, revision, path, offset=None, length=None):
        if any(value is not None and (type(value) is not int or value < least) for value, least in ((offset, 0), (length, 1))):
            raise PlatformValidationError("offset must be 0 or more and length 1 or more.")
        path = _path(path)
        with self.store.connection() as db:
            self._workspace(db, workspace_id)
            self._revision(db, workspace_id, revision)
            self._bounded_revision(db, workspace_id, revision)
            row = db.execute("SELECT sha256,content_type,body,size,media_id FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? AND path=?", (workspace_id, revision, path)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Workspace file not found.")
        if row["media_id"]:
            return {"path": path, "revision": revision, "sha256": row["sha256"], "content_type": row["content_type"], "size": row["size"], "media_id": row["media_id"], "kind": "reference"}
        data = bytes(row["body"])
        if _hash(data) != row["sha256"]:
            raise PlatformConflictError("Workspace file integrity check failed.")
        in_parts = offset is not None or length is not None
        if len(data) > MAX_READ_BYTES and not in_parts:
            raise PlatformValidationError(
                f"File has {len(data):,} bytes and exceeds the bounded text-read limit. "
                f"Read it in parts with offset and length (at most {MAX_READ_BYTES:,} bytes each).")
        try:
            content = data.decode("utf-8")
            if "\x00" in content:
                raise ValueError()
        except (UnicodeError, ValueError) as exc:
            raise PlatformValidationError("File is not readable UTF-8 text.") from exc
        result = {"path": path, "revision": revision, "sha256": row["sha256"], "content_type": row["content_type"]}
        if not in_parts:
            return result | {"content": content}
        from app.services.tool_replies import cut

        start, end = cut(data, offset, min(length or MAX_READ_BYTES, MAX_READ_BYTES), MAX_READ_BYTES)
        return result | {"bytes": len(data), "offset": start, "content": data[start:end].decode("utf-8"),
                         "next_offset": end if end < len(data) else None}

    def search(self, workspace_id, revision, query, limit=50):
        if not isinstance(query, str) or not 1 <= len(query) <= 200 or type(limit) is not int or not 1 <= limit <= 100:
            raise PlatformValidationError("Search query or limit is invalid.")
        with self.store.connection() as db:
            self._workspace(db, workspace_id)
            self._revision(db, workspace_id, revision)
            self._bounded_revision(db, workspace_id, revision)
            rows = db.execute("SELECT path,sha256,body FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? AND media_id IS NULL ORDER BY path", (workspace_id, revision)).fetchall()
        hits = []
        for row in rows:
            data = bytes(row["body"])
            if _hash(data) != row["sha256"]:
                raise PlatformConflictError("Workspace file integrity check failed.")
            try:
                text = data.decode("utf-8")
            except UnicodeError:
                continue
            if "\x00" in text:
                continue
            for number, line in enumerate(io.StringIO(text), 1):
                if query in line:
                    hits.append({"path": row["path"], "line": number, "text": line.rstrip("\r\n")[:500]})
                    if len(hits) >= limit:
                        return {"revision": revision, "matches": hits}
        return {"revision": revision, "matches": hits}

    def history(self, workspace_id, limit=50, offset=0):
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise PlatformValidationError("History bounds are invalid.")
        with self.store.connection() as db:
            self._workspace(db, workspace_id)
            rows = db.execute("SELECT revision,parent,actor,changes_json,created_at FROM project_workspace_revisions WHERE workspace_id=? ORDER BY revision DESC LIMIT ? OFFSET ?", (workspace_id, limit, offset)).fetchall()
        return {"revisions": [{"revision": r["revision"], "parent": r["parent"], "actor": r["actor"], "changes": json.loads(r["changes_json"]), "created_at": r["created_at"]} for r in rows]}

    def _artifact_bytes(self, db, media_id):
        row = self._artifact_record(db, media_id, subject=self.subject)
        root = managed_media_root()
        try:
            fd = _open_artifact(root, row["id"] + ".stored")
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                attributes = getattr(info, "st_file_attributes", None)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != row["size"]
                        or (os.name == "nt" and attributes is None) or (attributes or 0) & 0x400):
                    raise ValueError()
                data = stream.read(MAX_FILE_BYTES + 1)
        except (OSError, ValueError) as exc:
            raise PlatformConflictError("Managed artifact bytes are unavailable.") from exc
        if _hash(data) != row["sha256"]:
            raise PlatformConflictError("Managed artifact integrity check failed.")
        return data, row["content_type"]

    def _artifact_record(self, db, media_id, *, subject=None):
        missing = "Managed artifact not found in this client scope." if subject is not None else "Managed artifact not found in this project scope."
        if not isinstance(media_id, str) or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_upload_sessions'").fetchone():
            raise PlatformNotFoundError(missing)
        subject_clause = " AND u.subject=?" if subject is not None else ""
        params = (media_id, self.tenant_id, self.project_id, subject) if subject is not None else (media_id, self.tenant_id, self.project_id)
        row = db.execute("SELECT u.id,u.sha256,u.size,m.content_type FROM managed_upload_sessions u JOIN platform_media m ON m.id=u.media_id AND m.tenant_id=u.tenant_id AND m.project_id=u.project_id WHERE u.media_id=? AND u.tenant_id=? AND u.project_id=?" + subject_clause + " AND u.state='completed' AND m.deleted_at IS NULL", params).fetchone()
        if row is None:
            raise PlatformNotFoundError(missing)
        if (not re.fullmatch(r"upl_[a-f0-9]{32}", str(row["id"]))
                or not _SHA.fullmatch(str(row["sha256"])) or type(row["size"]) is not int or row["size"] < 0):
            raise PlatformConflictError("Managed artifact identity is invalid.")
        return row

    def _artifact_reference(self, db, media_id):
        row = self._artifact_record(db, media_id)
        try:
            fd = _open_artifact(managed_media_root(), row["id"] + ".stored")
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                attributes = getattr(info, "st_file_attributes", None)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != row["size"]
                        or (os.name == "nt" and attributes is None) or (attributes or 0) & 0x400):
                    raise ValueError()
        except (OSError, ValueError) as exc:
            raise PlatformConflictError("Managed artifact bytes are unavailable.") from exc
        return row

    def _project_usage(self, db):
        legacy = db.execute("SELECT COALESCE(SUM(length(f.body)),0) FROM project_workspace_files f JOIN project_workspaces w ON w.id=f.workspace_id WHERE f.blob=0 AND w.tenant_id=? AND w.project_id=?", (self.tenant_id, self.project_id)).fetchone()[0]
        shared = db.execute("SELECT COALESCE(SUM(size),0) FROM project_workspace_blobs WHERE tenant_id=? AND project_id=?", (self.tenant_id, self.project_id)).fetchone()[0]
        history = legacy + shared
        pending = db.execute("SELECT COALESCE(SUM(length(f.body)),0) FROM project_workspace_change_files f JOIN project_workspace_changes c ON c.id=f.change_id JOIN project_workspaces w ON w.id=c.workspace_id WHERE w.tenant_id=? AND w.project_id=?", (self.tenant_id, self.project_id)).fetchone()[0]
        return history + pending

    def prepare(self, workspace_id, base_revision, changes, *, media_read=False, storage_read=False):
        if type(base_revision) is not int or not isinstance(changes, list) or not 1 <= len(changes) <= 20:
            raise PlatformValidationError("A base revision and 1 to 20 changes are required.")
        with self.store.connection() as db, db:
            _begin_durable(db)
            workspace = self._workspace(db, workspace_id)
            if workspace["head"] != base_revision:
                raise PlatformConflictError("Workspace revision is stale.")
            self._bounded_revision(db, workspace_id, base_revision)
            expired = db.execute("SELECT id FROM project_workspace_changes WHERE workspace_id=? AND expires_at<=?", (workspace_id, self.now())).fetchall()
            for item in expired:
                db.execute("DELETE FROM project_workspace_change_files WHERE change_id=?", (item["id"],))
                db.execute("DELETE FROM project_workspace_change_file_refs WHERE change_id=?", (item["id"],))
                db.execute("DELETE FROM project_workspace_changes WHERE id=?", (item["id"],))
            if db.execute("SELECT COUNT(*) FROM project_workspace_changes WHERE workspace_id=?", (workspace_id,)).fetchone()[0] >= 8:
                raise PlatformConflictError("Too many pending workspace change sets.")
            files = db.execute("SELECT path,sha256,content_type FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=?", (workspace_id, base_revision)).fetchall()
            current = {row["path"]: row["sha256"] for row in files}
            current_types = {row["path"]: row["content_type"] for row in files}
            prepared, seen = [], set()
            for change in changes:
                if not isinstance(change, dict) or set(change) not in ({"path", "before_sha256", "content"}, {"path", "before_sha256", "media_id"}, {"path", "before_sha256", "patch"}, {"path", "before_sha256", "copy"}):
                    raise PlatformValidationError("Each change requires a path, before hash and exactly one content source.")
                path = _path(change["path"])
                if path in seen:
                    raise PlatformValidationError("Duplicate workspace path.")
                seen.add(path)
                before = change["before_sha256"]
                if before is not None and (not isinstance(before, str) or not _SHA.fullmatch(before)):
                    raise PlatformValidationError("Invalid before SHA-256.")
                if current.get(path) != before or (path in current) != (before is not None):
                    raise PlatformConflictError("File precondition does not match the base revision.")
                media_id, reference_size, after = None, None, None
                if "copy" in change:
                    copy = change["copy"]
                    if not storage_read:
                        raise PlatformValidationError("Copying revision content requires storage:read.")
                    if not isinstance(copy, dict) or set(copy) != {"path", "revision", "sha256"} or type(copy["revision"]) is not int or copy["revision"] < 0 or not isinstance(copy["sha256"], str) or not _SHA.fullmatch(copy["sha256"]):
                        raise PlatformValidationError("Copy requires a source path, revision and SHA-256.")
                    source_path = _path(copy["path"])
                    self._revision(db, workspace_id, copy["revision"])
                    self._bounded_revision(db, workspace_id, copy["revision"])
                    source = db.execute("SELECT body,sha256,content_type,media_id,size FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? AND path=?", (workspace_id, copy["revision"], source_path)).fetchone()
                    if source is None or source["sha256"] != copy["sha256"]:
                        raise PlatformConflictError("Copy source is missing or its SHA-256 does not match.")
                    if source["media_id"]:
                        if not media_read:
                            raise PlatformValidationError("Managed artifact references require media:read.")
                        reference = self._artifact_reference(db, source["media_id"])
                        if reference["sha256"] != source["sha256"] or reference["content_type"] != source["content_type"] or reference["size"] != source["size"]:
                            raise PlatformConflictError("Managed artifact changed after preparation.")
                        body, content_type, media_id, reference_size, after = b"", source["content_type"], source["media_id"], source["size"], source["sha256"]
                    else:
                        if _hash(bytes(source["body"])) != copy["sha256"]:
                            raise PlatformConflictError("Copy source is missing or its SHA-256 does not match.")
                        body, content_type = bytes(source["body"]), source["content_type"]
                elif "patch" in change:
                    patch = change["patch"]
                    if before is None or not isinstance(patch, dict) or set(patch) != {"old", "new"} or any(not isinstance(patch[k], str) or "\x00" in patch[k] for k in ("old", "new")) or not patch["old"]:
                        raise PlatformValidationError("Patch requires an existing text file and nonempty exact match.")
                    row = db.execute("SELECT body FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? AND path=?", (workspace_id, base_revision, path)).fetchone()
                    original = bytes(row["body"])
                    if _hash(original) != before:
                        raise PlatformConflictError("Workspace file integrity check failed.")
                    try:
                        text = original.decode("utf-8")
                        if "\x00" in text or text.count(patch["old"]) != 1:
                            raise PlatformConflictError("Patch match must occur exactly once.")
                        body = text.replace(patch["old"], patch["new"], 1).encode("utf-8")
                    except UnicodeError as exc:
                        raise PlatformValidationError("Patch requires UTF-8 text.") from exc
                    content_type = current_types[path]
                    if content_type == "application/json" and _content_type(body) != "application/json":
                        raise PlatformValidationError("Replacement JSON is malformed.")
                elif "content" in change:
                    if not isinstance(change["content"], str) or "\x00" in change["content"]:
                        raise PlatformValidationError("Replacement content must be UTF-8 text.")
                    try:
                        body = change["content"].encode("utf-8")
                    except UnicodeError as exc:
                        raise PlatformValidationError("Replacement content must be UTF-8 text.") from exc
                    content_type = "text/plain"
                    if current_types.get(path) == "application/json":
                        if _content_type(body) != "application/json":
                            raise PlatformValidationError("Replacement JSON is malformed.")
                        content_type = "application/json"
                else:
                    if not media_read:
                        raise PlatformValidationError("Managed artifact references require media:read.")
                    media_id = change["media_id"]
                    try:
                        artifact = self._artifact_record(db, media_id, subject=self.subject)
                    except PlatformNotFoundError:
                        artifact = self._artifact_record(db, media_id)
                        if artifact["size"] <= MAX_FILE_BYTES:
                            raise PlatformNotFoundError("Managed artifact not found in this client scope.") from None
                    if artifact["size"] > MAX_FILE_BYTES:
                        artifact = self._artifact_reference(db, media_id)
                        body, content_type, reference_size, after = b"", artifact["content_type"], artifact["size"], artifact["sha256"]
                    else:
                        body, content_type = self._artifact_bytes(db, media_id)
                if reference_size is None and len(body) > MAX_FILE_BYTES:
                    raise PlatformValidationError("Workspace file exceeds its size limit.")
                after = after if reference_size is not None else _hash(body)
                prepared.append((path, before, after, content_type, body, media_id, reference_size))
                current[path] = after
            if len(current) > MAX_FILES:
                raise PlatformValidationError("Workspace file count exceeds its limit.")
            _check_paths(current)
            sizes = {r["path"]: r["size"] for r in db.execute("SELECT path,size FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=? AND media_id IS NULL", (workspace_id, base_revision)).fetchall()}
            sizes.update({path: len(body) if reference_size is None else 0 for path, _, _, _, body, _, reference_size in prepared})
            if sum(sizes.values()) > MAX_REVISION_BYTES:
                raise PlatformValidationError("Workspace revision exceeds its size limit.")
            if self._project_usage(db) + sum(len(item[4]) for item in prepared) > MAX_PROJECT_BYTES:
                raise PlatformConflictError("Project workspace storage limit reached.")
            changeset_id = "chg_" + secrets.token_hex(16)
            expires = self.now() + _CHANGE_TTL
            preview = []
            for path, before, after, kind, body, media_id, reference_size in sorted(prepared):
                item = {"path": path, "before_sha256": before, "after_sha256": after, "content_type": kind, "size": reference_size if reference_size is not None else len(body), "media_id": media_id}
                if reference_size is not None:
                    item["kind"] = "reference"
                preview.append(item)
            descriptor = {"workspace_id": workspace_id, "base_revision": base_revision, "subject": self.subject, "expires_at": expires, "changes": preview}
            digest = _hash(json.dumps(descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            db.execute("INSERT INTO project_workspace_changes VALUES(?,?,?,?,?,?)", (changeset_id, workspace_id, base_revision, digest, expires, self.now()))
            db.executemany("INSERT INTO project_workspace_change_files(change_id,path,before_sha256,after_sha256,content_type,body,media_id) VALUES(?,?,?,?,?,?,?)", [(changeset_id, path, before, after, kind, body, media_id) for path, before, after, kind, body, media_id, reference_size in prepared])
            db.executemany("INSERT INTO project_workspace_change_file_refs(change_id,path,size) VALUES(?,?,?)", [(changeset_id, path, reference_size) for path, _, _, _, _, _, reference_size in prepared if reference_size is not None])
        return {"change_id": changeset_id, "change_hash": digest, "base_revision": base_revision, "expires_at": expires, "changes": preview}

    def apply(self, workspace_id, change_id, change_hash, expected_revision, idempotency_key, *, media_read=False):
        if (not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 128
                or type(expected_revision) is not int or expected_revision < 0
                or not isinstance(change_id, str) or not re.fullmatch(r"chg_[a-f0-9]{32}", change_id)
                or not isinstance(change_hash, str) or not _SHA.fullmatch(change_hash)):
            raise PlatformValidationError("A valid change identity, revision and idempotency key are required.")
        with self.store.connection() as db, db:
            _begin_durable(db)
            workspace = self._workspace(db, workspace_id)
            prior = db.execute("SELECT change_id,change_hash,base_revision,revision FROM project_workspace_apply_keys WHERE workspace_id=? AND idempotency_key=?", (workspace_id, idempotency_key)).fetchone()
            if prior:
                if (prior["change_id"], prior["change_hash"], prior["base_revision"]) != (change_id, change_hash, expected_revision):
                    raise PlatformConflictError("Idempotency key belongs to another change set.")
                return {"workspace_id": workspace_id, "revision": prior["revision"], "replayed": True}
            change = db.execute("SELECT * FROM project_workspace_changes WHERE id=? AND workspace_id=?", (change_id, workspace_id)).fetchone()
            if change is None or change["change_hash"] != change_hash or change["base_revision"] != expected_revision or change["expires_at"] <= self.now():
                raise PlatformConflictError("Change set is missing, expired or does not match its subject.")
            if type(expected_revision) is not int or workspace["head"] != expected_revision:
                raise PlatformConflictError("Workspace revision is stale.")
            entries = db.execute("SELECT f.path AS path,f.before_sha256 AS before_sha256,f.after_sha256 AS after_sha256,f.content_type AS content_type,f.body AS body,f.media_id AS media_id,r.size AS size "
                                 "FROM project_workspace_change_files f LEFT JOIN project_workspace_change_file_refs r ON r.change_id=f.change_id AND r.path=f.path WHERE f.change_id=? ORDER BY f.path", (change_id,)).fetchall()
            if not entries:
                raise PlatformConflictError("Change set has no entries.")
            preview = []
            for e in entries:
                item = {"path": e["path"], "before_sha256": e["before_sha256"], "after_sha256": e["after_sha256"], "content_type": e["content_type"], "size": e["size"] if e["size"] is not None else len(e["body"]), "media_id": e["media_id"]}
                if e["size"] is not None:
                    item["kind"] = "reference"
                preview.append(item)
            descriptor = {"workspace_id": workspace_id, "base_revision": expected_revision, "subject": self.subject, "expires_at": change["expires_at"], "changes": preview}
            actual_hash = _hash(json.dumps(descriptor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            if actual_hash != change_hash:
                raise PlatformConflictError("Change-set preview no longer matches its hash.")
            for entry in entries:
                if entry["media_id"]:
                    if not media_read:
                        raise PlatformValidationError("Managed artifact references require media:read.")
                    if entry["size"] is not None:
                        artifact = self._artifact_reference(db, entry["media_id"])
                        if artifact["sha256"] != entry["after_sha256"] or artifact["content_type"] != entry["content_type"] or artifact["size"] != entry["size"]:
                            raise PlatformConflictError("Managed artifact changed after preparation.")
                    else:
                        body, kind = self._artifact_bytes(db, entry["media_id"])
                        if _hash(body) != entry["after_sha256"] or kind != entry["content_type"]:
                            raise PlatformConflictError("Managed artifact changed after preparation.")
            new_revision = expected_revision + 1
            if new_revision > MAX_REVISIONS:
                raise PlatformConflictError("Workspace revision count limit reached.")
            # Retained history counts unique stored bytes: legacy inline bodies plus each distinct referenced blob once.
            old_size = db.execute("SELECT COALESCE(SUM(length(body)),0) FROM project_workspace_files WHERE blob=0 AND workspace_id=?", (workspace_id,)).fetchone()[0]
            old_size += db.execute("SELECT COALESCE(SUM(size),0) FROM project_workspace_blobs WHERE tenant_id=? AND project_id=? AND sha256 IN (SELECT sha256 FROM project_workspace_files WHERE blob=1 AND workspace_id=?)", (self.tenant_id, self.project_id, workspace_id)).fetchone()[0]
            self._bounded_revision(db, workspace_id, expected_revision)
            current_rows = db.execute("SELECT path,sha256,body,media_id FROM project_workspace_file_bodies WHERE workspace_id=? AND revision=?", (workspace_id, expected_revision)).fetchall()
            current = {row["path"]: row for row in current_rows}
            if any(not row["media_id"] and _hash(bytes(row["body"])) != row["sha256"] for row in current_rows):
                raise PlatformConflictError("Workspace revision integrity check failed.")
            _check_paths(set(current) | {entry["path"] for entry in entries})
            new_size = sum(len(row["body"]) for row in current_rows)
            for entry in entries:
                old = current.get(entry["path"])
                if ((old["sha256"] if old else None) != entry["before_sha256"]
                        or (entry["size"] is None and _hash(bytes(entry["body"])) != entry["after_sha256"])):
                    raise PlatformConflictError("Change-set content or file precondition changed.")
                new_size += len(entry["body"]) - (len(old["body"]) if old else 0)
            held = {r[0] for r in db.execute("SELECT DISTINCT sha256 FROM project_workspace_files WHERE blob=1 AND workspace_id=?", (workspace_id,))}
            known = {r[0] for r in db.execute("SELECT sha256 FROM project_workspace_blobs WHERE tenant_id=? AND project_id=?", (self.tenant_id, self.project_id))}
            unique = {e["after_sha256"]: bytes(e["body"]) for e in entries if e["size"] is None}
            added_history = sum(len(b) for h, b in unique.items() if h not in held)
            added_project = sum(len(b) for h, b in unique.items() if h not in known)
            if new_size > MAX_REVISION_BYTES or old_size + added_history > MAX_HISTORY_BYTES:
                raise PlatformConflictError("Workspace retained history limit reached.")
            if self._project_usage(db) - sum(len(e["body"]) for e in entries) + added_project > MAX_PROJECT_BYTES:
                raise PlatformConflictError("Project workspace storage limit reached.")
            changes = []
            for e in entries:
                item = {"path": e["path"], "before_sha256": e["before_sha256"], "after_sha256": e["after_sha256"]}
                if e["size"] is not None:
                    item.update(media_id=e["media_id"], bytes=e["size"], content_type=e["content_type"])
                changes.append(item)
            db.execute("INSERT INTO project_workspace_revisions(workspace_id,revision,parent,actor,changes_json,created_at) VALUES(?,?,?,?,?,?)", (workspace_id, new_revision, expected_revision, self._actor(), json.dumps(changes), self.now()))
            # Blob rows are written in the same transaction as the revision, so a crash can never leave a revision without its blob.
            db.execute("INSERT INTO project_workspace_files(workspace_id,revision,path,sha256,content_type,body,blob,media_id,size) SELECT workspace_id,?,path,sha256,content_type,body,blob,media_id,size FROM project_workspace_files WHERE workspace_id=? AND revision=?", (new_revision, workspace_id, expected_revision))
            for h, body in unique.items():
                db.execute("INSERT OR IGNORE INTO project_workspace_blobs VALUES(?,?,?,?,?)", (self.tenant_id, self.project_id, h, len(body), body))
            for e in entries:
                if e["size"] is not None:
                    db.execute("INSERT OR REPLACE INTO project_workspace_files(workspace_id,revision,path,sha256,content_type,body,blob,media_id,size) VALUES(?,?,?,?,?,?,0,?,?)", (workspace_id, new_revision, e["path"], e["after_sha256"], e["content_type"], b"", e["media_id"], e["size"]))
                else:
                    db.execute("INSERT OR REPLACE INTO project_workspace_files(workspace_id,revision,path,sha256,content_type,body,blob,media_id,size) VALUES(?,?,?,?,?,?,1,NULL,NULL)", (workspace_id, new_revision, e["path"], e["after_sha256"], e["content_type"], b""))
            db.execute("INSERT OR REPLACE INTO project_workspace_revision_hashes(workspace_id,revision,revision_hash) VALUES(?,?,?)", (workspace_id, new_revision, _revision_hash(db, workspace_id, new_revision)))
            changed = db.execute("UPDATE project_workspaces SET head=? WHERE id=? AND head=?", (new_revision, workspace_id, expected_revision)).rowcount
            if changed != 1:
                raise PlatformConflictError("Workspace revision changed during commit.")
            db.execute("INSERT INTO project_workspace_apply_keys VALUES(?,?,?,?,?,?)", (workspace_id, idempotency_key, change_id, change_hash, expected_revision, new_revision))
            db.execute("DELETE FROM project_workspace_change_files WHERE change_id=?", (change_id,))
            db.execute("DELETE FROM project_workspace_change_file_refs WHERE change_id=?", (change_id,))
            db.execute("DELETE FROM project_workspace_changes WHERE id=?", (change_id,))
        return {"workspace_id": workspace_id, "revision": new_revision, "replayed": False}
