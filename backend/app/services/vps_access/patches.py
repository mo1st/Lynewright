"""Expected-hash VPS patch preparation, isolated testing, promotion, and rollback."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from pathlib import PurePosixPath
from typing import Any, Callable

from app.services.vps_access.approvals import ApprovalRefused, seal
from app.services.vps_access.policy import SENSITIVE_GLOBS
from app.services.vps_access.project_files import (
    StaleBaseError, UnsyncedWriteError, check_owner, digest, folder_of, read_file, remove_file, remove_leftovers, replace_file,
)
from app.services.vps_access.review_text import contains_private_key, review_diff, visible

MAX_FILES = 20
MAX_BYTES = 512 * 1024
MAX_OUTPUT = 64 * 1024
MAX_EDITS = 100
MAX_OPEN_PATCHES = 100
PATCH_TTL_SECONDS = 24 * 3600
KEEP_UNUSED_SECONDS = 7 * 86400
_MARKER = "[REDACTED:"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _redact(value: str) -> str:
    from app.services.vps_access.redaction import redact_text
    return redact_text(value)[0]


def _clip(value: str) -> str:
    return value.encode("utf-8")[:MAX_OUTPUT].decode("utf-8", errors="ignore")


def _row(db, query: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
    cursor = db.execute(query, params)
    value = cursor.fetchone()
    if value is None:
        return None
    return dict(value) if hasattr(value, "keys") else dict(zip((col[0] for col in cursor.description), value))


def _relative(root: str, absolute: str) -> str:
    value = os.path.relpath(absolute, root)
    if value == os.pardir or value.startswith(os.pardir + os.sep) or os.path.isabs(value):
        raise ValueError("Patch path is outside the project.")
    return value.replace(os.sep, "/")


def _approval_error(approval: Any, scope: str) -> str:
    if not isinstance(approval, dict):
        return "approval_required"
    if any(not str(approval.get(key) or "").strip() for key in ("approved_by", "decision_id", "approved_at")):
        return "approval_required"
    return "" if approval.get("scope") == scope else "approval_scope_mismatch"


def _apply_edits(current: str, edits: Any) -> str:
    """Apply exact, unambiguous text replacements in order."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise ValueError("edits must contain 1 to 100 replacements.")
    for edit in edits:
        if (not isinstance(edit, dict) or set(edit) != {"old_text", "new_text"}
                or not all(isinstance(value, str) for value in edit.values()) or not edit["old_text"]):
            raise ValueError("Each edit requires a non-empty old_text and a new_text.")
        if current.count(edit["old_text"]) != 1:
            raise ValueError("Each old_text must occur exactly once in the current file.")
        current = current.replace(edit["old_text"], edit["new_text"])
    return current


class PatchService:
    """``runner`` runs commands in this process (tests, local use). The writer passes ``sandbox`` instead, so it
    never starts a program itself, and ``gate``, so an approval must match the exact content that was shown."""

    def __init__(self, db, guard, audit, *, runner, workdir_root: str, now: Callable[[], float] = time.time,
                 sandbox: Callable[..., dict[str, Any]] | None = None, gate: Any = None,
                 snapshot_root: str | None = None, max_snapshot_bytes: int = 512 * 1024**2,
                 max_snapshot_files: int = 50_000) -> None:
        self.db, self.guard, self.audit = db, guard, audit
        self.runner, self.workdir_root, self.now = runner, os.path.abspath(os.fspath(workdir_root)), now
        self.sandbox, self.gate = sandbox, gate
        self.snapshot_root = os.path.abspath(os.fspath(snapshot_root)) if snapshot_root else self.workdir_root
        self.max_snapshot_bytes, self.max_snapshot_files = max_snapshot_bytes, max_snapshot_files
        self.ensure_schema(db)

    @staticmethod
    def ensure_schema(db) -> None:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS vps_patches (
                prepared_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, actor TEXT NOT NULL,
                files_json TEXT NOT NULL, diff_text TEXT NOT NULL, base_hashes_json TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('prepared','tested_pass','tested_fail','approved',
                    'promoted','rolled_back','rejected','stale','needs_attention')),
                test_evidence_json TEXT NOT NULL DEFAULT '{}', approval_json TEXT NOT NULL DEFAULT '{}',
                backup_ref TEXT NOT NULL DEFAULT '', change_id TEXT NOT NULL DEFAULT '',
                review_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_vps_patches_change ON vps_patches(change_id);
        """)

    def _audit(self, actor: str, project: str, target: str, outcome: str, detail: dict[str, Any]) -> None:
        detail = {"diff_sha256": None, "approver": "", "evidence": {}, **detail}
        self.audit.record(actor=str(actor or "unknown"), tool="vps.patch.lifecycle",
                          project_id=str(project or ""), target=str(target or ""),
                          outcome=outcome, detail=detail)

    def _load(self, prepared_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"vpsp_[0-9a-f]{24}", str(prepared_id or "")):
            raise ValueError("Unknown prepared patch.")
        row = _row(self.db, "SELECT * FROM vps_patches WHERE prepared_id=?", (prepared_id,))
        if row is None:
            raise ValueError("Unknown prepared patch.")
        return row

    def _root(self, project: str) -> str:
        return os.path.realpath(os.fspath(self.guard.project(project).root))

    def _set_state(self, prepared_id: str, state: str, *, drop_content: bool = False) -> None:
        with self.db:
            self.db.execute("UPDATE vps_patches SET state=?,updated_at=? WHERE prepared_id=?",
                            (state, self.now(), prepared_id))
            if drop_content:
                row = _row(self.db, "SELECT files_json FROM vps_patches WHERE prepared_id=?", (prepared_id,))
                kept = [{key: value for key, value in item.items() if key != "new_content"}
                        for item in json.loads(row["files_json"])]
                self.db.execute("UPDATE vps_patches SET files_json=? WHERE prepared_id=?", (_json(kept), prepared_id))

    def _make_room(self) -> None:
        with self.db:
            self.db.execute("""DELETE FROM vps_patches WHERE updated_at < ? AND state IN
                ('prepared','tested_pass','tested_fail','rejected','stale')""", (self.now() - KEEP_UNUSED_SECONDS,))
        (waiting,) = self.db.execute("""SELECT COUNT(*) FROM vps_patches WHERE state IN
            ('prepared','tested_pass','tested_fail') AND created_at >= ?""", (self.now() - PATCH_TTL_SECONDS,)).fetchone()
        if waiting >= MAX_OPEN_PATCHES:
            raise ValueError("Too many prepared patches are waiting. Promote some or let them expire.")

    def prepare(self, actor: str, project: str, changes: list[dict[str, Any]]) -> dict[str, Any]:
        project_id = str(project or "")
        prepared_id = "vpsp_" + secrets.token_hex(12)
        try:
            policy = self.guard.project(project_id)
            if not getattr(policy, "writable", False):
                raise PermissionError("Project is not writable.")
            if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_FILES:
                raise ValueError("A patch must contain 1 to 20 files.")
            self._make_room()
            root = os.path.realpath(os.fspath(policy.root))
            files, bases, diffs, hashes, seen, stale = [], {}, [], [], set(), False
            review: dict[str, Any] = {"hidden": [], "files": []}
            for change in changes:
                if not isinstance(change, dict) or not all(key in change for key in ("path", "expected_sha256")) or (
                        ("new_content" in change) == ("edits" in change)):
                    raise ValueError("Each change requires path, expected_sha256, and new_content or edits.")
                if set(change) - {"path", "expected_sha256", "new_content", "edits"}:
                    raise ValueError("A change contains an unknown field.")
                if not isinstance(change["path"], str) or not isinstance(change.get("new_content", ""), str):
                    raise ValueError("Patch paths and new_content must be strings.")
                if "\n" in change["path"] or "\t" in change["path"] or visible(change["path"]) != change["path"]:
                    raise ValueError("Patch paths must not contain control or invisible characters.")
                expected = change["expected_sha256"]
                if not isinstance(expected, str) or (expected != "absent" and not re.fullmatch(r"[0-9a-f]{64}", expected)):
                    raise ValueError("expected_sha256 must be a lowercase SHA-256 or 'absent'.")
                absolute = os.path.realpath(os.fspath(self.guard.resolve(project_id, change["path"], for_write=True)))
                relative = _relative(root, absolute)
                if relative in seen:
                    raise ValueError("A patch may only change each resolved file once.")
                seen.add(relative)
                old, info = read_file(root, relative, MAX_BYTES)
                check_owner(info)
                actual = digest(old)
                bases[relative] = actual
                if actual != expected:
                    stale = True
                    hashes.append({"path": relative, "base_sha256": actual, "new_sha256": None})
                    continue
                try:
                    old_text = (old or b"").decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError("Patch targets must contain UTF-8 text.") from exc
                new_text = _apply_edits(old_text, change["edits"]) if "edits" in change else change["new_content"]
                try:
                    new = new_text.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ValueError("New content must be valid UTF-8 text.") from exc
                if len(new) > MAX_BYTES:
                    raise ValueError("Each new file is limited to 512 KiB.")
                if "\x00" in new_text:
                    raise ValueError("New content must be text without NUL characters.")
                if new == old:
                    raise ValueError("A change does not modify its file.")
                if new_text.count(_MARKER) > old_text.count(_MARKER):
                    # vps.files.read hides secrets; writing its text back would destroy the real values.
                    raise ValueError("New content contains a [REDACTED] marker. Use edits so hidden values stay untouched.")
                if contains_private_key(new_text) or contains_private_key(old_text):
                    raise ValueError("Files that hold a private key cannot be patched.")
                text, hidden = review_diff(relative, old_text, new_text)
                diffs.append(text)
                review["hidden"].extend({"path": relative, "line": line} for line in hidden[:200])
                review["files"].append({"path": relative, "change": "create" if old is None else "modify",
                                        "old_bytes": len(old or b""), "new_bytes": len(new)})
                files.append({"path": relative, "expected_sha256": expected,
                              "new_content": new_text, "new_sha256": _hash(new)})
                hashes.append({"path": relative, "base_sha256": actual, "new_sha256": _hash(new)})
            diff = "".join(diffs)
            state = "stale" if stale else "prepared"
            with self.db:
                self.db.execute("""INSERT INTO vps_patches
                    (prepared_id,project_id,actor,files_json,diff_text,base_hashes_json,state,review_json,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (prepared_id, project_id, str(actor), "[]" if stale else _json(files), diff, _json(bases),
                     state, _json(review), self.now(), self.now()))
            self._audit(actor, project_id, prepared_id, state,
                        {"error": "stale_base", "diff_sha256": _hash(diff.encode())} if stale else {"diff_sha256": _hash(diff.encode()), "files": hashes})
            result = {"prepared_id": prepared_id, "state": state, "files": hashes, "diff": diff}
            if review["hidden"]:
                result["hidden_values"] = review["hidden"]
            if stale:
                result["error"] = "stale_base"
            return result
        except Exception as exc:
            self._audit(actor, project_id, prepared_id, "denied",
                        {"error": str(getattr(exc, "code", "") or type(exc).__name__)})
            raise

    def _files(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        return json.loads(row["files_json"])

    def _base_matches(self, row: dict[str, Any]) -> bool:
        root = os.path.realpath(os.fspath(self.guard.project(row["project_id"]).root))
        for item in self._files(row):
            path = os.path.realpath(os.fspath(self.guard.resolve(row["project_id"], item["path"], for_write=True)))
            if _relative(root, path) != item["path"]:
                return False
            if digest(read_file(root, item["path"], MAX_BYTES)[0]) != item["expected_sha256"]:
                return False
        return True

    def _denied(self, project: str, relative: str, patterns: tuple[str, ...], data_dirs: tuple[str, ...]) -> bool:
        parts = PurePosixPath(relative).parts
        lower = [part.lower() for part in parts]
        if any(part in {".git", "node_modules", "__pycache__"} for part in lower):
            return True
        path = PurePosixPath(relative).as_posix().lower()
        for raw in patterns:
            pattern = str(raw).replace("\\", "/").lower()
            if fnmatch.fnmatchcase(path, pattern) or any(
                fnmatch.fnmatchcase("/".join(parts[index:]).lower(), pattern) for index in range(len(parts))
            ) or any(fnmatch.fnmatchcase(part, pattern) for part in lower):
                return True
        root = os.fspath(self.guard.project(project).root)
        for raw in data_dirs:
            item = str(raw).replace("\\", "/").strip("/")
            if os.path.isabs(str(raw)):
                item = os.path.relpath(str(raw), root).replace("\\", "/")
            item = item.lower()
            if item and (path == item or path.startswith(item + "/")):
                return True
        return False

    def _copy_project(self, project: str, snapshot: str) -> dict[str, int]:
        """Copy readable project files. Links, secrets, data folders and hard-linked files are left out."""
        policy = self.guard.project(project)
        root = os.path.realpath(os.fspath(policy.root))
        try:
            if any(os.path.commonpath((root, item)) == root for item in (self.workdir_root, self.snapshot_root)):
                raise ValueError("workdir_root must be outside the project root.")
        except ValueError:
            if os.path.splitdrive(root)[0] == os.path.splitdrive(self.workdir_root)[0]:
                raise
        access = getattr(self.guard, "policy", None)
        patterns = tuple(getattr(access, "deny_globs", ()) or ()) + SENSITIVE_GLOBS
        denied_path = getattr(self.guard, "_denied_path", lambda _path: False)
        data_dirs = tuple(getattr(policy, "data_dirs", ()) or getattr(access, "data_dirs", ()) or ())
        copied = {"files": 0, "bytes": 0, "skipped_hardlinks": 0}
        os.makedirs(snapshot, exist_ok=False)
        for current, dirs, names in os.walk(root, topdown=True, followlinks=False):
            parent = os.path.relpath(current, root)
            parent = "" if parent == "." else parent.replace("\\", "/")
            dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(current, name))
                       and not denied_path(os.path.join(current, name))
                       and not self._denied(project, "/".join(filter(None, (parent, name))), patterns, data_dirs)]
            destination_dir = snapshot if not parent else os.path.join(snapshot, *PurePosixPath(parent).parts)
            os.makedirs(destination_dir, exist_ok=True)
            for name in names:
                source = os.path.join(current, name)
                rel = "/".join(filter(None, (parent, name)))
                if os.path.islink(source) or denied_path(source) or self._denied(project, rel, patterns, data_dirs):
                    continue
                try:
                    descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                except OSError:
                    continue
                with os.fdopen(descriptor, "rb") as reader:
                    info = os.fstat(reader.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if info.st_nlink > 1:  # Same rule as the reader: the other name may be a protected file.
                        copied["skipped_hardlinks"] += 1
                        continue
                    copied["files"] += 1
                    copied["bytes"] += info.st_size
                    if copied["files"] > self.max_snapshot_files or copied["bytes"] > self.max_snapshot_bytes:
                        raise ValueError("The project is too large to copy for tests. List its data folders in data_dirs.")
                    target = os.path.join(snapshot, *PurePosixPath(rel).parts)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "xb") as output:
                        shutil.copyfileobj(reader, output)
                self._share(target, executable=bool(info.st_mode & 0o100))
        return copied

    @staticmethod
    def _share(path: str, *, executable: bool = False) -> None:
        """Let the test account's group read the copy; the snapshot folder itself decides which group that is."""
        os.chmod(path, 0o750 if executable else 0o640)

    def _command_evidence(self, project: str, kind: str, snapshot: str) -> dict[str, Any]:
        """Run the policy's commands for ``kind`` ("test" or "health_check") on a private copy of the project."""
        policy = self.guard.project(project)
        if kind == "test":
            commands = [list(item) for item in (getattr(policy, "test_commands", ()) or ())]
        else:
            health = getattr(policy, "health_check", None) or getattr(policy, "health_check_argv", None)
            commands = [list(health)] if health else []
        if not commands:
            return {"commands": [], "network_isolated": False, "isolation_note": "No command ran.",
                    "error": "no_test_commands" if kind == "test" else "no_health_check", "passed": False}
        if any(not argv or not all(isinstance(arg, str) and arg for arg in argv) for argv in commands):
            return {"commands": [{"argv": argv, "passed": False, "error": "invalid_policy_command"} for argv in commands[:1]],
                    "network_isolated": False, "isolation_note": "No command ran.", "passed": False}
        if self.sandbox is not None:
            try:
                evidence = self.sandbox(project=project, kind=kind, snapshot=os.path.basename(snapshot))
                results = evidence["commands"]
                ran = [item["argv"] for item in results]
                evidence["passed"] = (ran == commands and all(item.get("passed") is True for item in results)
                                      and evidence.get("network_isolated") is True)
                if ran != commands[:len(ran)]:
                    evidence["error"] = "sandbox_policy_mismatch"
                return evidence
            except Exception as exc:
                return {"commands": [], "network_isolated": False, "isolation_note": "No result came from the test sandbox.",
                        "error": str(getattr(exc, "code", "") or "sandbox_unavailable"), "passed": False}
        evidence = {"commands": [], "network_isolated": False,
                    "isolation_note": "Commands use a copied project with Linux resource limits; network access is not isolated."}
        env = {"PATH": os.environ.get("PATH", ""), "HOME": snapshot, "LANG": os.environ.get("LANG", "C.UTF-8")}
        for argv in commands:
            item = self._run(argv, snapshot, env)
            evidence["commands"].append(item)
            if not item["passed"]:
                break
        evidence["passed"] = len(evidence["commands"]) == len(commands) and all(
            item["passed"] for item in evidence["commands"])
        return evidence

    @staticmethod
    def _discard(snapshot: str) -> None:
        if os.path.islink(snapshot):
            os.unlink(snapshot)
        elif os.path.lexists(snapshot):
            shutil.rmtree(snapshot, ignore_errors=True)

    @staticmethod
    def _limits() -> Callable[[], None] | None:
        if not sys.platform.startswith("linux"):
            return None
        import resource
        def set_limits() -> None:
            for kind, size in ((resource.RLIMIT_CPU, 300),
                               (resource.RLIMIT_AS, int(1.5 * 1024**3)),
                               (resource.RLIMIT_NPROC, 256),
                               (resource.RLIMIT_FSIZE, 256 * 1024**2)):
                resource.setrlimit(kind, (size, size))
        return set_limits

    def _run(self, argv: list[str], cwd: str, env: dict[str, str]) -> dict[str, Any]:
        kwargs = {"cwd": cwd, "env": env, "timeout": 300, "capture_output": True, "text": True, "check": False}
        limits = self._limits()
        if limits:
            kwargs["preexec_fn"] = limits
        try:
            result = self.runner(argv, **kwargs)
            output = _redact(str(result.stdout or "") + str(result.stderr or ""))
            return {"argv": argv, "returncode": int(result.returncode), "output": _clip(output),
                    "output_truncated": len(output.encode()) > MAX_OUTPUT, "passed": int(result.returncode) == 0}
        except subprocess.TimeoutExpired as exc:
            output = _redact(str(exc.stdout or "") + str(exc.stderr or ""))
            return {"argv": argv, "returncode": None, "output": _clip(output),
                    "output_truncated": len(output.encode()) > MAX_OUTPUT, "passed": False, "error": "timeout"}
        except Exception as exc:
            return {"argv": argv, "returncode": None, "output": _clip(_redact(str(exc))),
                    "passed": False, "error": type(exc).__name__}

    def test(self, prepared_id: str) -> dict[str, Any]:
        try:
            row = self._load(prepared_id)
        except Exception:
            self._audit("unknown", "", prepared_id, "denied", {"error": "unknown_prepared_patch"})
            raise
        actor, project = row["actor"], row["project_id"]
        snapshot = os.path.join(self.snapshot_root, prepared_id)
        try:
            if row["state"] not in {"prepared", "tested_pass", "tested_fail"}:
                raise ValueError("Only a prepared patch can be tested.")
            if self.now() >= row["created_at"] + PATCH_TTL_SECONDS:
                raise ValueError("The prepared patch expired. Prepare it again.")
            if not self._base_matches(row):
                return self._stale(row)
            os.makedirs(self.snapshot_root, exist_ok=True)
            self._discard(snapshot)
            copied = self._copy_project(project, snapshot)
            for item in self._files(row):
                target = os.path.join(snapshot, *PurePosixPath(item["path"]).parts)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                mode = os.stat(target).st_mode if os.path.exists(target) else 0
                with open(target, "wb") as output:
                    output.write(item["new_content"].encode("utf-8"))
                self._share(target, executable=bool(mode & 0o100))
            evidence = {**self._command_evidence(project, "test", snapshot), "snapshot": copied}
            state = "tested_pass" if evidence.pop("passed") else "tested_fail"
            with self.db:
                self.db.execute("UPDATE vps_patches SET state=?,test_evidence_json=?,updated_at=? WHERE prepared_id=?",
                                (state, _json(evidence), self.now(), prepared_id))
            self._audit(actor, project, prepared_id, state,
                        {"diff_sha256": _hash(row["diff_text"].encode()), "evidence": evidence})
            return {"prepared_id": prepared_id, "state": state, "evidence": evidence}
        except Exception as exc:
            self._audit(actor, project, prepared_id, "failed",
                        {"diff_sha256": _hash(row["diff_text"].encode()), "error": type(exc).__name__})
            raise
        finally:
            self._discard(snapshot)

    def _stale(self, row: dict[str, Any]) -> dict[str, Any]:
        with self.db:  # Only an idle patch can turn stale; a running promotion decides its own state.
            self.db.execute("""UPDATE vps_patches SET state='stale',files_json='[]',updated_at=? WHERE prepared_id=?
                AND state IN ('prepared','tested_pass','tested_fail')""", (self.now(), row["prepared_id"]))
        self._audit(row["actor"], row["project_id"], row["prepared_id"], "stale", {
            "error": "stale_base", "diff_sha256": _hash(row["diff_text"].encode())})
        return {"prepared_id": row["prepared_id"], "state": "stale", "error": "stale_base"}

    def _approval_mode(self, project: str) -> str:
        return "not_required" if getattr(self.guard.project(project), "approval", "human") == "none" else "human"

    def _shown_tests(self, evidence: dict[str, Any]) -> dict[str, Any]:
        return {
            "network_isolated": evidence.get("network_isolated") is True,
            "commands": [{"argv": item.get("argv"), "returncode": item.get("returncode"),
                          "output_end": visible(str(item.get("output") or ""))[-600:]}
                         for item in evidence.get("commands", [])],
            "evidence_sha256": _hash(_json(evidence).encode("utf-8")),
        }

    def _promote_subject(self, row: dict[str, Any]) -> dict[str, Any]:
        policy = self.guard.project(row["project_id"])
        review = json.loads(row["review_json"])
        kinds = {item["path"]: item for item in review.get("files", [])}
        health = list(getattr(policy, "health_check", None) or ())
        return seal({
            "kind": "vps.patch.promote", "prepared_id": row["prepared_id"], "project": row["project_id"],
            "environment": str(getattr(policy, "environment", "")), "approval": self._approval_mode(row["project_id"]),
            "files": [{**kinds.get(item["path"], {"path": item["path"]}), "before_sha256": item["expected_sha256"],
                       "after_sha256": item["new_sha256"]} for item in self._files(row)],
            "diff": row["diff_text"], "hidden_values": review.get("hidden", []),
            "tests": self._shown_tests(json.loads(row["test_evidence_json"])),
            "health_check": health or None,
            "if_it_fails": ("The health check failing restores the old files." if health
                            else "No health check is configured. Use vps.patch.rollback to restore the old files."),
            "prepared_by": row["actor"], "prepared_at": row["created_at"],
            "expires_at": row["created_at"] + PATCH_TTL_SECONDS,
        })

    def _promotable(self, row: dict[str, Any]) -> None:
        if row["state"] != "tested_pass":
            raise ValueError("Patch tests must pass before promotion.")
        tested = [item.get("argv") for item in json.loads(row["test_evidence_json"]).get("commands", [])]
        if tested != [list(item) for item in self.guard.project(row["project_id"]).test_commands]:
            raise ValueError("The policy's tests changed after this patch was tested. Test it again.")
        for item in self._files(row):
            if _hash(item["new_content"].encode("utf-8")) != item["new_sha256"]:
                raise ValueError("The stored patch does not match its own hash.")

    def promote_subject(self, prepared_id: str) -> tuple[str, dict[str, Any]]:
        """What a person must see before promotion. Refuses anything that could not be promoted right now."""
        row = self._load(prepared_id)
        self._promotable(row)
        if self.now() >= row["created_at"] + PATCH_TTL_SECONDS:
            raise ValueError("The prepared patch expired. Prepare it again.")
        if not self._base_matches(row):
            self._stale(row)
            raise StaleBaseError("A file changed since this patch was prepared. Read it and prepare again.")
        return "vps.patch.promote:" + prepared_id, self._promote_subject(row)

    def _by_change(self, change_id: str) -> dict[str, Any] | None:
        if not re.fullmatch(r"vpsc_[0-9a-f]{24}", str(change_id or "")):
            return None
        return _row(self.db, "SELECT * FROM vps_patches WHERE change_id=?", (change_id,))

    def _manifest(self, row: dict[str, Any]) -> dict[str, Any]:
        with open(os.path.join(self.workdir_root, row["backup_ref"], "manifest.json"), encoding="utf-8") as source:
            manifest = json.load(source)
        if manifest.get("change_id") != row["change_id"] or manifest.get("prepared_id") != row["prepared_id"]:
            raise ValueError("The backup does not belong to this change.")
        return manifest

    def _rollback_subject(self, row: dict[str, Any]) -> dict[str, Any]:
        root, manifest = self._root(row["project_id"]), self._manifest(row)
        files, diffs = [], []
        for entry in manifest["files"]:
            current = read_file(root, entry["path"], MAX_BYTES)[0]
            found = digest(current)
            if found not in {entry["new_sha256"], entry["old_sha256"]}:
                raise StaleBaseError("A promoted file changed after promotion. Prepare a new patch instead.")
            old = self._backup_bytes(manifest, entry)
            files.append({"path": entry["path"], "before_sha256": found, "after_sha256": entry["old_sha256"],
                          "change": "keep" if found == entry["old_sha256"] else "restore" if entry["existed"] else "delete"})
            if found != entry["old_sha256"]:
                diffs.append(review_diff(entry["path"], (current or b"").decode("utf-8", "replace"),
                                         (old or b"").decode("utf-8", "replace"))[0])
        policy = self.guard.project(row["project_id"])
        return seal({
            "kind": "vps.patch.rollback", "change_id": row["change_id"], "prepared_id": row["prepared_id"],
            "project": row["project_id"], "environment": str(getattr(policy, "environment", "")),
            "approval": self._approval_mode(row["project_id"]), "files": files, "diff": "".join(diffs),
            "prepared_by": row["actor"], "prepared_at": row["updated_at"], "expires_at": None,
        })

    def rollback_subject(self, change_id: str) -> tuple[str, dict[str, Any]]:
        row = self._by_change(change_id)
        if row is None:
            raise ValueError("Unknown patch change.")
        if row["state"] not in {"promoted", "needs_attention"}:
            raise ValueError("Only promoted patches can be rolled back.")
        return "vps.patch.rollback:" + change_id, self._rollback_subject(row)

    def _target(self, project: str, root: str, relative: str) -> str:
        path = os.path.realpath(os.fspath(self.guard.resolve(project, relative, for_write=True)))
        expected = os.path.realpath(os.path.join(root, *PurePosixPath(relative).parts))
        if path != expected:
            raise ValueError("Patch path changed during promotion.")
        return path

    def _backup(self, row: dict[str, Any], change_id: str) -> tuple[str, dict[str, Any]]:
        root = os.path.realpath(os.fspath(self.guard.project(row["project_id"]).root))
        backup_dir = os.path.join(self.workdir_root, "backups", change_id)
        os.makedirs(backup_dir, exist_ok=False)
        entries = []
        for item in self._files(row):
            self._target(row["project_id"], root, item["path"])
            data, info = read_file(root, item["path"], MAX_BYTES)
            check_owner(info)
            actual = digest(data)
            if actual != item["expected_sha256"]:
                raise StaleBaseError()
            mode = stat.S_IMODE(info.st_mode) & 0o777 if info is not None else None
            backup = ""
            if data is not None:
                backup = os.path.join("files", *PurePosixPath(item["path"]).parts)
                backup_path = os.path.join(backup_dir, backup)
                os.makedirs(os.path.dirname(backup_path), exist_ok=True)
                with open(backup_path, "xb") as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
            entries.append({"path": item["path"], "existed": data is not None, "old_sha256": actual,
                            "new_sha256": item["new_sha256"], "mode": mode, "backup": backup})
        created = set()
        for item in self._files(row):
            parent = os.path.dirname(os.path.join(root, *PurePosixPath(item["path"]).parts))
            while parent != root and not os.path.exists(parent):
                created.add(os.path.relpath(parent, root).replace("\\", "/"))
                parent = os.path.dirname(parent)
        manifest = {"version": 1, "project_id": row["project_id"], "prepared_id": row["prepared_id"],
                    "change_id": change_id, "files": entries,
                    "created_directories": sorted(created, key=lambda value: value.count("/"), reverse=True)}
        with open(os.path.join(backup_dir, "manifest.json"), "x", encoding="utf-8") as output:
            json.dump(manifest, output, sort_keys=True)
            output.flush()
            os.fsync(output.fileno())
        return os.path.relpath(backup_dir, self.workdir_root).replace("\\", "/"), manifest

    def _backup_bytes(self, manifest: dict[str, Any], entry: dict[str, Any]) -> bytes | None:
        if not entry["existed"]:
            return None
        path = os.path.join(self.workdir_root, "backups", manifest["change_id"], entry["backup"])
        with open(path, "rb") as source:
            old = source.read(MAX_BYTES + 1)
        if _hash(old) != entry["old_sha256"]:
            raise ValueError("Backup hash verification failed.")
        return old

    def _restore(self, row: dict[str, Any], manifest: dict[str, Any], *,
                 only_paths: set[str] | None = None) -> None:
        """Put the old files back. Files that already hold their old content are skipped, so this can be repeated."""
        root = self._root(row["project_id"])
        pending = []
        # Validate every current and backup hash before the first restore write.
        for entry in manifest["files"]:
            if only_paths is not None and entry["path"] not in only_paths:
                continue
            self._target(row["project_id"], root, entry["path"])
            current = digest(read_file(root, entry["path"], MAX_BYTES)[0])
            old = self._backup_bytes(manifest, entry)
            if current == entry["old_sha256"]:
                continue
            if current != entry["new_sha256"]:
                raise StaleBaseError("A promoted file changed before rollback.")
            pending.append((entry, old))
        for entry, old in pending:
            if old is not None:
                replace_file(root, entry["path"], old, int(entry["mode"]), expected=entry["new_sha256"], maximum=MAX_BYTES)
                if digest(read_file(root, entry["path"], MAX_BYTES)[0]) != entry["old_sha256"]:
                    raise ValueError("Restored file hash verification failed.")
            else:
                remove_file(root, entry["path"], expected=entry["new_sha256"], maximum=MAX_BYTES)
        for directory in manifest["created_directories"]:
            try:
                with folder_of(root, directory) as (folder, name):
                    os.rmdir(os.path.join(folder, name))
            except OSError:
                pass

    def recover_interrupted(self) -> list[dict[str, str]]:
        """Finish promotions that a crash cut short, by putting the old files back. Called at start-up."""
        rows = self.db.execute("SELECT prepared_id FROM vps_patches WHERE state='approved' ORDER BY updated_at").fetchall()
        results = []
        for (prepared_id,) in [tuple(item) for item in rows]:
            row = self._load(prepared_id)
            try:
                root = self._root(row["project_id"])
                for item in self._files(row):
                    remove_leftovers(root, item["path"])
                self._restore(row, self._manifest(row))
                state, extra = "rolled_back", {}
            except Exception as exc:
                state, extra = "needs_attention", {"rollback_error": type(exc).__name__}
            self._set_state(prepared_id, state, drop_content=True)
            self._audit("writer", row["project_id"], row["change_id"] or prepared_id, state, {
                "reason": "interrupted_promotion", "diff_sha256": _hash(row["diff_text"].encode()), **extra})
            results.append({"prepared_id": prepared_id, "state": state})
        return results

    def _authorize(self, scope: str, subject: Callable[[], dict[str, Any]], approval: Any, project: str) -> dict[str, Any]:
        """Return the approval to record. Without a gate (local use) only its shape and scope are checked."""
        if self.gate is None:
            error = _approval_error(approval, scope)
            if error:
                raise ApprovalRefused(error)
            return approval
        return self.gate.check(scope=scope, subject=subject(), approval=approval,
                               required=self._approval_mode(project) == "human")

    def promote(self, prepared_id: str, *, approval: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            row = self._load(prepared_id)
        except Exception:
            self._audit("unknown", "", prepared_id, "denied", {"error": "unknown_prepared_patch"})
            raise
        actor, project = row["actor"], row["project_id"]
        try:
            approval = self._authorize("vps.patch.promote:" + prepared_id, lambda: self._promote_subject(row),
                                       approval, project)
        except ApprovalRefused as exc:
            self._audit(actor, project, prepared_id, "denied", {
                "error": exc.code, "diff_sha256": _hash(row["diff_text"].encode()),
                "approver": str(approval.get("approved_by", "")) if isinstance(approval, dict) else ""})
            raise
        try:
            self._promotable(row)
        except ValueError:
            self._audit(actor, project, prepared_id, "denied", {
                "error": "tests_not_passed", "diff_sha256": _hash(row["diff_text"].encode()),
                "evidence": json.loads(row["test_evidence_json"])})
            raise
        try:
            base_matches = self._base_matches(row)
        except Exception as exc:
            self._audit(actor, project, prepared_id, "denied", {"error": type(exc).__name__})
            raise
        if not base_matches:
            return self._stale(row)
        if self.gate is not None:
            self.gate.spend(approval)
        change_id = "vpsc_" + secrets.token_hex(12)
        try:
            backup_ref, manifest = self._backup(row, change_id)
        except StaleBaseError:
            return self._stale(row)
        except Exception as exc:
            self._audit(actor, project, prepared_id, "backup_failed", {
                "diff_sha256": _hash(row["diff_text"].encode()), "error": type(exc).__name__})
            raise
        with self.db:
            cursor = self.db.execute("""UPDATE vps_patches SET state='approved',approval_json=?,backup_ref=?,change_id=?,updated_at=?
                WHERE prepared_id=? AND state='tested_pass'""",
                (_json(approval), backup_ref, change_id, self.now(), prepared_id))
        if cursor.rowcount != 1:
            raise ValueError("Patch is no longer available for promotion.")

        policy = self.guard.project(project)
        root = os.path.realpath(os.fspath(policy.root))
        approver, diff_sha256 = approval["approved_by"], _hash(row["diff_text"].encode())
        applied: set[str] = set()
        try:
            # Recorded before the first write, so a crash cannot leave an unexplained change.
            self._audit(approver, project, change_id, "promoting", {
                "diff_sha256": diff_sha256, "approver": approver, "decision_id": approval["decision_id"],
                "files": [{"path": item["path"], "new_sha256": item["new_sha256"]} for item in self._files(row)]})
            for item, entry in zip(self._files(row), manifest["files"]):
                self._target(project, root, item["path"])
                try:
                    replace_file(root, item["path"], item["new_content"].encode("utf-8"),
                                 0o644 if entry["mode"] is None else int(entry["mode"]),
                                 expected=item["expected_sha256"], maximum=MAX_BYTES)
                except UnsyncedWriteError:
                    applied.add(item["path"])
                    raise
                applied.add(item["path"])
            health: dict[str, Any] | None = None
            if getattr(policy, "health_check", None) or getattr(policy, "health_check_argv", None):
                health = self._health(row)
                if not health["passed"]:
                    self._restore(row, manifest)
                    self._set_state(prepared_id, "rolled_back", drop_content=True)
                    self._audit(approver, project, change_id, "rolled_back", {
                        "diff_sha256": diff_sha256, "approver": approver,
                        "evidence": {"health_check": health}, "reason": "health_check_failed"})
                    return {"prepared_id": prepared_id, "change_id": change_id, "state": "rolled_back",
                            "error": "health_check_failed", "health_check": health}
            self._set_state(prepared_id, "promoted", drop_content=True)
            self._audit(approver, project, change_id, "promoted", {
                "diff_sha256": diff_sha256, "approver": approver,
                "evidence": {"tests": json.loads(row["test_evidence_json"]), "health_check": health or "not_configured"}})
            result = {"prepared_id": prepared_id, "change_id": change_id, "state": "promoted"}
            return {**result, "health_check": health} if health else result
        except Exception as exc:
            try:
                self._restore(row, manifest, only_paths=applied)
                state, extra = ("rolled_back" if applied else "rejected"), {}
            except Exception as rollback_exc:
                # Some new content is still live: never report that as a clean rejection.
                state, extra = "needs_attention", {"rollback_error": type(rollback_exc).__name__}
            self._set_state(prepared_id, state, drop_content=True)
            self._audit(approver, project, change_id, state, {
                "diff_sha256": diff_sha256, "approver": approver,
                "evidence": json.loads(row["test_evidence_json"]),
                "error": type(exc).__name__, **extra})
            return {"prepared_id": prepared_id, "change_id": change_id,
                    "state": state, "error": "promotion_failed", "reason": type(exc).__name__}

    def _health(self, row: dict[str, Any]) -> dict[str, Any]:
        """Check a fresh copy of the live files. A check that cannot start counts as failed."""
        snapshot = os.path.join(self.snapshot_root, row["prepared_id"] + "-health")
        try:
            os.makedirs(self.snapshot_root, exist_ok=True)
            self._discard(snapshot)
            self._copy_project(row["project_id"], snapshot)
            return self._command_evidence(row["project_id"], "health_check", snapshot)
        except Exception as exc:
            return {"commands": [], "network_isolated": False, "passed": False, "error": type(exc).__name__,
                    "isolation_note": "The health check could not start."}
        finally:
            self._discard(snapshot)

    def rollback(self, change_id: str, *, approval: dict[str, Any] | None = None) -> dict[str, Any]:
        row = self._by_change(change_id)
        if row is None:
            actor = approval.get("approved_by", "unknown") if isinstance(approval, dict) else "unknown"
            self._audit(actor, "", change_id, "denied", {"error": "unknown_change"})
            raise ValueError("Unknown patch change.")
        project, diff_sha256 = row["project_id"], _hash(row["diff_text"].encode())
        try:
            if self.gate is not None and row["state"] not in {"promoted", "needs_attention"}:
                raise ValueError("Only promoted patches can be rolled back.")
            approval = self._authorize("vps.patch.rollback:" + change_id, lambda: self._rollback_subject(row),
                                       approval, project)
        except Exception as exc:
            self._audit(row["actor"], project, change_id, "denied", {
                "error": str(getattr(exc, "code", "") or type(exc).__name__), "diff_sha256": diff_sha256,
                "approver": str(approval.get("approved_by", "")) if isinstance(approval, dict) else ""})
            raise
        approver = approval["approved_by"]
        if row["state"] not in {"promoted", "needs_attention"}:
            self._audit(approver, project, change_id, "denied", {
                "error": "not_promoted", "diff_sha256": diff_sha256, "approver": approver})
            raise ValueError("Only promoted patches can be rolled back.")
        if self.gate is not None:
            self.gate.spend(approval)
        try:
            manifest = self._manifest(row)
            self._restore(row, manifest)
            self._set_state(row["prepared_id"], "rolled_back", drop_content=True)
            self._audit(approver, project, change_id, "rolled_back", {
                "diff_sha256": diff_sha256, "approver": approver,
                "evidence": {"restored_hashes": [item["old_sha256"] for item in manifest["files"]]}})
            return {"change_id": change_id, "state": "rolled_back"}
        except Exception as exc:
            self._audit(approver, project, change_id, "rollback_failed", {
                "diff_sha256": diff_sha256, "approver": approver, "error": type(exc).__name__})
            raise

    def get(self, identifier: str) -> dict[str, Any]:
        """One patch by prepared_id or change_id, with its redacted diff and evidence."""
        row = self._by_change(identifier) or self._load(identifier)
        diff = _clip(row["diff_text"])
        approval = json.loads(row["approval_json"])
        return {**self._summary(row), "files": [
            {"path": item["path"], "before_sha256": item["expected_sha256"], "after_sha256": item["new_sha256"]}
            for item in self._files(row)
        ], "diff": diff, "diff_truncated": diff != row["diff_text"],
            "hidden_values": json.loads(row["review_json"]).get("hidden", []),
            "tests": json.loads(row["test_evidence_json"]),
            "approved_by": approval.get("approved_by", ""), "approved_at": approval.get("approved_at")}

    def _summary(self, row: dict[str, Any]) -> dict[str, Any]:
        policy = self.guard.policy.projects.get(row["project_id"])
        return {"prepared_id": row["prepared_id"], "change_id": row["change_id"], "project": row["project_id"],
                "environment": policy.environment if policy else None, "state": row["state"],
                "paths": sorted(json.loads(row["base_hashes_json"])), "prepared_by": row["actor"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "expires_at": row["created_at"] + PATCH_TTL_SECONDS}

    def list(self, project: str = "", limit: int = 20) -> dict[str, Any]:
        if project:
            self.guard.project(project)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be 1 to 100.")
        cursor = self.db.execute("SELECT * FROM vps_patches WHERE (?='' OR project_id=?) "
                                 "ORDER BY created_at DESC, rowid DESC LIMIT ?", (project, project, limit))
        names = [column[0] for column in cursor.description]
        return {"patches": [self._summary(dict(zip(names, tuple(row)))) for row in cursor.fetchall()]}
