from __future__ import annotations

import sqlite3

from app import database
from app.prepare_database import prepare


def test_the_database_is_complete_before_the_servers_start(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "prepare.sqlite3"))
    prepare()
    prepare()  # safe to repeat, for example when an installation is tried again
    with sqlite3.connect(database.get_db_path()) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert {"line_runs_overview", "production_lines_overview", "attention_dismissed", "sign_in_addresses"} <= names
