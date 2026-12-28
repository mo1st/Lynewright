"""Preview or prune expired, unreferenced input blobs in one executor scope."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from .config import Settings
from .inputs import InputRejected, InputStore
from .journal import JobJournal, JournalError


_BLOB = re.compile(r"^[a-f0-9]{64}$")
_PARTIAL = re.compile(r"^\.pending-[A-Za-z0-9_-]{6,64}$")


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def retain_inputs(
    settings: Settings, journal: JobJournal, *, older_than_days: int,
    apply: bool = False, max_delete_files: int = 1000,
    max_scan_jobs: int = 100_000, max_scan_entries: int = 100_000,
) -> dict[str, Any]:
    """Use the upload/admission lock and one journal snapshot; dry-run by default.

    Unknown entries, links, unfinished/uncertain jobs, pending cleanup, and
    recent uploads or completed job references are never deletion candidates.
    No caller path is accepted: the root is derived from configured scope.
    """
    if (not isinstance(apply, bool) or not 1 <= older_than_days <= 36500 or not 1 <= max_delete_files <= 10000
            or not 1 <= max_scan_jobs <= 1_000_000 or not 1 <= max_scan_entries <= 1_000_000):
        raise ValueError("Input retention bounds are invalid.")
    cutoff = (datetime.now(UTC) - timedelta(days=older_than_days)).timestamp()
    store = InputStore(settings)
    deadline = time.monotonic() + 15
    with store.acquire():
        root_fd = os.open(store.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            names = []
            with os.scandir(root_fd) as entries:
                for entry in entries:
                    names.append(entry.name)
                    if len(names) > max_scan_entries or time.monotonic() >= deadline:
                        raise InputRejected("Input cache scan exceeded its safe work limit; no files were removed.")
            digests = {name for name in names if _BLOB.fullmatch(name)}
            references = journal.input_retention_references(
                scope=settings.scope, digests=digests, deadline=deadline, max_jobs=max_scan_jobs,
            )
            counts = {"referenced": 0, "recent": 0, "unknown": 0, "unsafe": 0, "unavailable": 0}
            candidates = []
            eligible_files = eligible_bytes = 0
            for name in sorted(names):
                if time.monotonic() >= deadline:
                    raise InputRejected("Input candidate scan exceeded its safe work limit; no files were removed.")
                if name == ".lock":
                    continue
                is_blob = bool(_BLOB.fullmatch(name))
                if not is_blob and not _PARTIAL.fullmatch(name):
                    counts["unknown"] += 1
                    continue
                try:
                    info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                except FileNotFoundError:
                    counts["unavailable"] += 1
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    counts["unsafe"] += 1
                    continue
                if is_blob and name in references["protected"]:
                    counts["referenced"] += 1
                    continue
                last_use = max(info.st_mtime, info.st_ctime, references["latest"].get(name, 0.0))
                if last_use > cutoff:
                    counts["recent"] += 1
                    continue
                eligible_files += 1
                eligible_bytes += info.st_size
                if len(candidates) < max_delete_files:
                    candidates.append({"name": name, "kind": "blob" if is_blob else "partial",
                                       "bytes": info.st_size, "last_use_epoch": last_use,
                                       "identity": _identity(info)})
            # All scans/validation complete before any deletion can occur.
            if time.monotonic() >= deadline:
                raise InputRejected("Input retention preview exceeded its safe work limit; no files were removed.")
            report: dict[str, Any] = {
                "schema_version": 1, "mode": "apply" if apply else "preview",
                "scope": {"tenant_id": settings.scope.tenant_id, "project_id": settings.scope.project_id,
                          "integration_id": settings.scope.integration_id},
                "cutoff": datetime.fromtimestamp(cutoff, UTC).isoformat(),
                "jobs_scanned": references["jobs_scanned"], "entries_scanned": len(names),
                "eligible_files": eligible_files, "eligible_bytes": eligible_bytes,
                "selected_files": len(candidates), "selected_bytes": sum(item["bytes"] for item in candidates),
                "kept": counts, "removed_files": 0, "removed_bytes": 0,
                "removed": [], "skipped_changed": 0, "skipped_changed_names": [],
                "errors": [], "stopped_early": False,
                "candidates": [{key: value for key, value in item.items() if key != "identity"} for item in candidates],
            }
            if apply:
                # Keep the same scope lock throughout. Each deletion is
                # relative to the already opened root and rechecks identity.
                delete_deadline = time.monotonic() + 15
                for item in candidates:
                    if time.monotonic() >= delete_deadline:
                        report["stopped_early"] = True
                        break
                    try:
                        current = os.stat(item["name"], dir_fd=root_fd, follow_symlinks=False)
                        if _identity(current) != item["identity"]:
                            report["skipped_changed"] += 1
                            report["skipped_changed_names"].append(item["name"])
                            continue
                        os.unlink(item["name"], dir_fd=root_fd)
                        report["removed_files"] += 1
                        report["removed_bytes"] += item["bytes"]
                        report["removed"].append({"name": item["name"], "bytes": item["bytes"]})
                    except FileNotFoundError:
                        report["skipped_changed"] += 1
                        report["skipped_changed_names"].append(item["name"])
                    except OSError:
                        report["errors"].append({"name": item["name"], "reason": "removal_failed"})
                if report["removed_files"]:
                    try:
                        os.fsync(root_fd)
                    except OSError:
                        report["errors"].append({"reason": "directory_sync_failed_deletion_durability_uncertain"})
            return report
        finally:
            os.close(root_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-than-days", type=int, required=True,
                        help="minimum unused age; at least 1 day, including upload and final job/cleanup use")
    parser.add_argument("--apply", action="store_true", help="delete eligible files after a fresh protected scan; default is preview")
    parser.add_argument("--max-delete-files", type=int, default=1000)
    parser.add_argument("--max-scan-jobs", type=int, default=100_000)
    parser.add_argument("--max-scan-entries", type=int, default=100_000)
    args = parser.parse_args()
    if (not 1 <= args.older_than_days <= 36500 or not 1 <= args.max_delete_files <= 10000
            or not 1 <= args.max_scan_jobs <= 1_000_000 or not 1 <= args.max_scan_entries <= 1_000_000):
        parser.error("age must be 1–36500 days; deletion limit 1–10000; scan limits 1–1000000")
    try:
        settings = Settings.from_env()
        journal = JobJournal(
            settings.data_dir, max_pending_jobs=settings.max_pending_jobs,
            max_concurrent_jobs=settings.max_concurrent_jobs,
            max_reserved_workspace_bytes=settings.max_reserved_workspace_bytes,
            max_reserved_memory_bytes=settings.max_reserved_memory_bytes,
            max_artifact_storage_bytes=settings.max_artifact_storage_bytes,
        )
        report = retain_inputs(
            settings, journal, older_than_days=args.older_than_days, apply=args.apply,
            max_delete_files=args.max_delete_files, max_scan_jobs=args.max_scan_jobs,
            max_scan_entries=args.max_scan_entries,
        )
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        # Do not echo environment values or filesystem diagnostics.
        print(json.dumps({"status": "blocked", "error_type": type(exc).__name__,
                          "message": str(exc) if isinstance(exc, (InputRejected, JournalError)) else
                          "Retention did not complete. Check scope, configuration, and journal integrity before retrying."}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 1 if report["errors"] or report["stopped_early"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
