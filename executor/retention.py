"""Prune acknowledged executor exports while retaining idempotency receipts."""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta

from .config import Settings
from .journal import JobJournal


def prune_acknowledged_older_than(
    journal: JobJournal, *, seconds: float, max_bytes: int | None = None,
) -> dict[str, object]:
    """Prune exports whose import acknowledgement is at least this old.

    Shared by this command, the worker's periodic sweep and submit-time
    recovery of the artifact storage cap. Unacknowledged exports are never
    touched (see JobJournal.prune_acknowledged_before).
    """
    cutoff = (datetime.now(UTC) - timedelta(seconds=max(0.0, float(seconds)))).isoformat(timespec="milliseconds")
    return {"cutoff": cutoff, **journal.prune_acknowledged_before(cutoff, max_bytes=max_bytes)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--older-than-days",
        type=int,
        required=True,
        help="remove exports whose successful import acknowledgement is at least this old",
    )
    arguments = parser.parse_args()
    if arguments.older_than_days < 1:
        parser.error("--older-than-days must be at least 1")

    settings = Settings.from_env()
    journal = JobJournal(
        settings.data_dir,
        max_pending_jobs=settings.max_pending_jobs,
        max_concurrent_jobs=settings.max_concurrent_jobs,
        max_reserved_workspace_bytes=settings.max_reserved_workspace_bytes,
        max_reserved_memory_bytes=settings.max_reserved_memory_bytes,
        max_artifact_storage_bytes=settings.max_artifact_storage_bytes,
    )
    result = prune_acknowledged_older_than(
        journal, seconds=timedelta(days=arguments.older_than_days).total_seconds(),
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
