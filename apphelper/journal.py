# SPDX-License-Identifier: AGPL-3.0-or-later
"""The small memory of the helper: what should run here, which images are ready, what is not reported yet.

It never holds a secret. Files are only for the owner of the helper.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

TABLES = """
CREATE TABLE IF NOT EXISTS facts(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS apps(
  app_id TEXT PRIMARY KEY, slug TEXT NOT NULL, project_id TEXT NOT NULL, version_id TEXT NOT NULL,
  plan_sha256 TEXT NOT NULL, plan_json TEXT NOT NULL, image_id TEXT NOT NULL,
  desired TEXT NOT NULL, state TEXT NOT NULL, instance_json TEXT NOT NULL DEFAULT '{}',
  restarts INTEGER NOT NULL DEFAULT 0, next_start REAL NOT NULL DEFAULT 0, error_code TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS images(
  app_id TEXT NOT NULL, version_id TEXT NOT NULL, plan_sha256 TEXT NOT NULL, source_sha256 TEXT NOT NULL,
  image_id TEXT NOT NULL, help_text TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, PRIMARY KEY(app_id, version_id));
CREATE TABLE IF NOT EXISTS layers(name TEXT PRIMARY KEY, image_id TEXT NOT NULL, created_at REAL NOT NULL, used_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, lease_id TEXT NOT NULL, report_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token_sha256 TEXT PRIMARY KEY, slug TEXT NOT NULL, until REAL NOT NULL, person TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS jobs(job_id TEXT PRIMARY KEY, app_id TEXT NOT NULL, job_json TEXT NOT NULL);
"""
MAX_REPORTS = 2000


class Journal:
    def __init__(self, folder: Path):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / "helper.sqlite3"
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        if os.name == "posix":
            os.chmod(path, 0o600)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(TABLES)
        if "person" not in {row["name"] for row in self.db.execute("PRAGMA table_info(sessions)")}:  # From an older version.
            self.db.execute("ALTER TABLE sessions ADD COLUMN person TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _all(self, text: str, *values: Any) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute(text, values).fetchall()]

    def _one(self, text: str, *values: Any) -> dict | None:
        rows = self._all(text, *values)
        return rows[0] if rows else None

    def _do(self, text: str, *values: Any) -> int:
        with self.lock:
            return self.db.execute(text, values).rowcount

    # --- facts

    def fact(self, name: str, make=lambda: "") -> str:
        row = self._one("SELECT value FROM facts WHERE name=?", name)
        if row:
            return row["value"]
        value = make()
        if value:
            self.set_fact(name, value)
        return value

    def set_fact(self, name: str, value: str) -> None:
        self._do("INSERT INTO facts VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", name, value)

    def mark(self) -> str:
        """A name for this installation, so two helpers on one computer never touch each other's containers."""
        return self.fact("mark", lambda: secrets.token_hex(8))

    # --- apps

    def app(self, app_id: str) -> dict | None:
        return self._one("SELECT * FROM apps WHERE app_id=?", app_id)

    def by_slug(self, slug: str) -> dict | None:
        return self._one("SELECT * FROM apps WHERE slug=? ORDER BY desired='running' DESC, updated_at DESC LIMIT 1", slug)

    def apps(self) -> list[dict]:
        return self._all("SELECT * FROM apps ORDER BY app_id")

    def put_app(self, **values: Any) -> None:
        values["updated_at"] = time.time()
        names = list(values)
        self._do(f"INSERT INTO apps({','.join(names)}) VALUES({','.join('?' * len(names))}) ON CONFLICT(app_id) DO UPDATE SET "
                 + ",".join(f"{name}=excluded.{name}" for name in names if name != "app_id"), *values.values())

    def change_app(self, app_id: str, **values: Any) -> None:
        values["updated_at"] = time.time()
        self._do(f"UPDATE apps SET {','.join(name + '=?' for name in values)} WHERE app_id=?", *values.values(), app_id)

    def drop_app(self, app_id: str) -> None:
        with self.lock:
            for table in ("apps", "images", "jobs"):
                self.db.execute(f"DELETE FROM {table} WHERE app_id=?", (app_id,))
            self.db.execute("DELETE FROM facts WHERE name=?", ("open:" + app_id,))

    # --- images

    def put_image(self, *, app_id: str, version_id: str, plan_sha256: str, source_sha256: str, image_id: str, help_text: str = "") -> None:
        self._do("INSERT OR REPLACE INTO images VALUES(?,?,?,?,?,?,?)", app_id, version_id, plan_sha256, source_sha256, image_id, help_text, time.time())

    def image(self, app_id: str, version_id: str) -> dict | None:
        return self._one("SELECT * FROM images WHERE app_id=? AND version_id=?", app_id, version_id)

    def images(self) -> list[dict]:
        return self._all("SELECT * FROM images ORDER BY created_at DESC")

    def drop_image(self, app_id: str, version_id: str) -> None:
        self._do("DELETE FROM images WHERE app_id=? AND version_id=?", app_id, version_id)

    # --- layers with system packages

    def layer(self, name: str, *, newest: float = 0) -> str:
        row = self._one("SELECT image_id FROM layers WHERE name=? AND created_at>=?", name, newest)
        if row:
            self._do("UPDATE layers SET used_at=? WHERE name=?", time.time(), name)
        return row["image_id"] if row else ""

    def put_layer(self, name: str, image_id: str) -> None:
        self._do("INSERT OR REPLACE INTO layers VALUES(?,?,?,?)", name, image_id, time.time(), time.time())

    def layers(self) -> list[dict]:
        return self._all("SELECT * FROM layers")

    def drop_layer(self, name: str) -> None:
        self._do("DELETE FROM layers WHERE name=?", name)

    # --- reports that the server has not taken yet

    def queue_report(self, report_json: str, lease_id: str = "") -> None:
        with self.lock:
            self.db.execute("INSERT INTO reports(lease_id,report_json) VALUES(?,?)", (lease_id, report_json))
            self.db.execute("DELETE FROM reports WHERE id <= (SELECT MAX(id) FROM reports) - ?", (MAX_REPORTS,))

    def reports(self, limit: int = 20) -> list[dict]:
        """The oldest ones that share a lease."""
        rows = self._all("SELECT * FROM reports ORDER BY id LIMIT ?", limit)
        return [row for index, row in enumerate(rows) if all(other["lease_id"] == rows[0]["lease_id"] for other in rows[:index + 1])]

    def drop_reports(self, ids: list[int]) -> None:
        with self.lock:
            self.db.executemany("DELETE FROM reports WHERE id=?", [(value,) for value in ids])

    # --- browser sessions

    def add_session(self, token: str, slug: str, until: float, person: str = "") -> None:
        with self.lock:
            self.db.execute("DELETE FROM sessions WHERE until<?", (time.time(),))
            self.db.execute("INSERT OR REPLACE INTO sessions(token_sha256,slug,until,person) VALUES(?,?,?,?)",
                            (hashlib.sha256(token.encode()).hexdigest(), slug, until, person))

    def session(self, token: str, slug: str) -> bool:
        return self._one("SELECT 1 AS yes FROM sessions WHERE token_sha256=? AND slug=? AND until>?",
                         hashlib.sha256(token.encode()).hexdigest(), slug, time.time()) is not None

    def drop_sessions(self, slug: str, *, nameless: bool = False) -> None:
        """All of an app, or only those of which nobody knows whose they are."""
        self._do("DELETE FROM sessions WHERE slug=?" + (" AND person=''" if nameless else ""), slug)

    def drop_visitor(self, person: str) -> None:
        self._do("DELETE FROM sessions WHERE person=?", person)

    def visitors(self) -> list[str]:
        """Who has apps open now, in the words of the server."""
        return [row["person"] for row in self._all("SELECT DISTINCT person FROM sessions WHERE person<>'' AND until>? ORDER BY person", time.time())]

    # --- jobs of command programs

    def put_job(self, job_id: str, app_id: str, job: dict) -> None:
        self._do("INSERT OR REPLACE INTO jobs VALUES(?,?,?)", job_id, app_id, json.dumps(job))

    def jobs(self) -> list[dict]:
        return [{**row, "job": json.loads(row["job_json"])} for row in self._all("SELECT * FROM jobs")]

    def drop_job(self, job_id: str) -> None:
        self._do("DELETE FROM jobs WHERE job_id=?", job_id)
