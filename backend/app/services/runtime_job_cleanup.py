"""Bounded retention for resolved runtime jobs and inactive worker records."""
from contextlib import closing
from app.config import get_settings
from app.database import get_connection, init_db


def cleanup_runtime_jobs() -> None:
    init_db(); settings = get_settings()
    with closing(get_connection()) as db, db:
        reservation_guards = ""
        for table in ("integration_source_acquisition_jobs", "integration_source_archive_acquisition_jobs"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                columns = {str(row["name"]) for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
                # Older source schemas are migrated when their service starts.
                # Preserve their jobs until the checkpoint reservation is known.
                reserved = " AND s.reserved_bytes>0" if "reserved_bytes" in columns else ""
                reservation_guards += f" AND NOT EXISTS(SELECT 1 FROM {table} s WHERE s.runtime_job_id=runtime_jobs.id{reserved})"
        for status, days in (("completed", settings.runtime_completed_job_retention_days), ("cancelled", settings.runtime_cancelled_job_retention_days), ("failed", settings.runtime_failed_job_retention_days)):
            db.execute("DELETE FROM runtime_jobs WHERE status=? AND completed_at<datetime('now', ?)" + reservation_guards, (status, f"-{days} days"))
        db.execute("DELETE FROM runtime_workers WHERE last_heartbeat_at<datetime('now', ?)", (f"-{settings.runtime_worker_retention_days} days",))
