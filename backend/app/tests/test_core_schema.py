from __future__ import annotations

from app.database import get_connection, init_db


def test_empty_database_has_the_core_schema(tmp_path, monkeypatch) -> None:
    database_path = tmp_path / "core.sqlite3"
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(database_path))

    init_db()
    with get_connection() as db:
        tables = {
            str(row[0]) for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        journal_mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    assert journal_mode == "wal"
    assert {
        "tenants", "users", "sessions", "application_logs", "production_lines",
        "line_runs", "platform_integration_connections", "runtime_jobs", "runtime_workers",
    } <= tables
    assert any(name.startswith("operator_") for name in tables)

