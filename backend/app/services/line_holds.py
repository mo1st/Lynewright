"""Holding runs and lines: stop before the next stage, then go on from the same place.

A hold is separate from a run's status. A held run keeps its status; the stage that
is already in flight finishes and its result is stored, but no further stage (and no
further item of a for_each stage) starts until the hold is lifted.

Two transactions make this safe across processes: starting a stage or an item claims
it and checks the hold in one step (``_claim_next_stage``, ``_claim_stage_item``), and
lifting a hold leaves ``hold_resume_at`` behind until the run has really gone on, so a
restart in between is finished by ``sweep_released_runs``.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from typing import Any

from app.services.line_corrections import correction_of, correction_sql
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformValidationError,
)


ACTIVE_STATUSES = ("queued", "running", "waiting")
# Where a run's hold came from: someone held this run, or a hold on its line did.
RUN_HOLD, LINE_HOLD = "run", "line"
# Who held a line: a person (or their assistant), or the failed-runs limit.
PERSON_HOLD, AUTOMATIC_HOLD = "person", "automatic"
MAX_REASON_LENGTH = 500
# How long one process may take to continue a released run before another may try.
_RESUME_LEASE_SECONDS = 120.0
# Events after which a run is no longer held even without a run.released event.
_HOLD_ENDING_EVENTS = ("run.released", "run.done", "run.done_with_errors", "run.stopped", "run.rejected", "run.cancelled")

_HOLD_COLUMNS = (
    ("held_at", "REAL"),
    ("held_by", "TEXT NOT NULL DEFAULT ''"),
    ("hold_reason", "TEXT NOT NULL DEFAULT ''"),
    ("hold_source", "TEXT NOT NULL DEFAULT ''"),
)
_RUN_ONLY_COLUMNS = (
    # An automatic retry that came due while the run was held, as JSON; '' when there is none.
    ("hold_deferred_json", "TEXT NOT NULL DEFAULT ''"),
    # Set when a hold is lifted, cleared when the run has gone on; 0 means nothing is due.
    ("hold_resume_at", "REAL NOT NULL DEFAULT 0"),
)
# Assignments that end a run's hold together with the run itself.
CLEAR_RUN_HOLD_SQL = ("held_at=NULL,held_by='',hold_reason='',hold_source='',"
                      "hold_deferred_json='',hold_resume_at=0")

# True for a held run with nothing in flight (``r`` is line_runs): it uses no capacity and
# must not look busy or stalled.
IDLE_HELD_RUN_SQL = """(r.held_at IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM line_stage_runs hs
    WHERE hs.tenant_id=r.tenant_id AND hs.run_id=r.id AND hs.stage_id=r.current_stage
      AND hs.status IN ('running','waiting')
      AND (NOT EXISTS (SELECT 1 FROM line_stage_items hi WHERE hi.tenant_id=hs.tenant_id
                       AND hi.run_id=hs.run_id AND hi.stage_id=hs.stage_id)
           OR EXISTS (SELECT 1 FROM line_stage_items ha WHERE ha.tenant_id=hs.tenant_id
                      AND ha.run_id=hs.run_id AND ha.stage_id=hs.stage_id AND ha.status IN ('running','waiting')))))"""


def ensure_hold_columns(db: sqlite3.Connection) -> None:
    """Additive only: an older build ignores these columns and still opens the database."""
    for table, columns in (("line_runs", _HOLD_COLUMNS + _RUN_ONLY_COLUMNS), ("production_lines", _HOLD_COLUMNS)):
        present = {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, declaration in columns:
            if name in present:
                continue
            try:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
    db.execute("CREATE INDEX IF NOT EXISTS line_runs_hold_resume ON line_runs(hold_resume_at) WHERE hold_resume_at>0")


def hold_view(row: Any) -> dict[str, Any]:
    held = row["held_at"] is not None
    return {
        "held": held, "held_at": float(row["held_at"]) if held else None,
        "held_by": str(row["held_by"] or ""), "hold_reason": str(row["hold_reason"] or ""),
        "hold_source": str(row["hold_source"] or ""),
    }


def clean_reason(reason: Any) -> str:
    text = " ".join(str(reason or "").split())
    if not text:
        raise PlatformValidationError("A reason is required to hold.")
    if len(text) > MAX_REASON_LENGTH:
        raise PlatformValidationError(f"The reason must be at most {MAX_REASON_LENGTH} characters.")
    return text


def held_explanation(run: dict[str, Any]) -> str:
    """One sentence for people and assistants: that the run is held, why, and how to go on."""
    by_line = run.get("hold_source") == LINE_HOLD
    who = f" by {run['held_by']}" if run.get("held_by") else ""
    text = (f"This run is held{who}: {run.get('hold_reason') or 'no reason given'}. "
            f"Release it with runs.release (run_id {run['id']})")
    return text + (f", or release its whole line with lines.release (line_id {run['line_id']})." if by_line else ".")


def _overlap(intervals: list[tuple[float, float]], since: float, until: float) -> float:
    return sum(max(0.0, min(end, until) - max(start, since)) for start, end in intervals)


class LineHolds:
    """Hold and release, mixed into ``ProductionLineEngine``."""

    # ---- runs

    def hold_run(self, run_id: str, *, reason: str, actor_id: str = "") -> dict[str, Any]:
        """Let the stage in flight finish, then start nothing more. Holding a held run changes nothing."""
        reason = clean_reason(reason)
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
            if row is None:
                db.rollback()
                raise PlatformNotFoundError("Production line run was not found.")
            if str(row["status"]) not in ACTIVE_STATUSES:
                db.rollback()
                raise PlatformConflictError(f"Only an active run can be held; this run is {row['status']}.")
            # A run held through its line becomes individually held, so releasing the line keeps it held.
            if row["held_at"] is None or str(row["hold_source"]) != RUN_HOLD:
                self._hold_row(db, row, reason=reason, actor_id=actor_id, source=RUN_HOLD)
            db.commit()
        return self.get_run(run_id)

    def release_run(self, run_id: str, *, actor_id: str = "", actor: Any = None) -> dict[str, Any]:
        """Lift the hold and continue from where the run stopped. Releasing a run that is not held is a no-op."""
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM line_runs WHERE tenant_id=? AND id=?", (self.tenant_id, run_id)).fetchone()
            if row is None:
                db.rollback()
                raise PlatformNotFoundError("Production line run was not found.")
            if row["held_at"] is not None:
                self._release_row(db, row, actor_id=actor_id)
            db.commit()
        self.resume_released(run_id, actor=actor)
        return self.get_run(run_id)

    def _hold_row(self, db: sqlite3.Connection, row: Any, *, reason: str, actor_id: str, source: str,
                  at: float | None = None) -> None:
        db.execute(
            "UPDATE line_runs SET held_at=COALESCE(held_at,?),held_by=?,hold_reason=?,hold_source=? WHERE tenant_id=? AND id=?",
            (time.time() if at is None else at, actor_id, reason, source, self.tenant_id, str(row["id"])),
        )
        self.db._event(
            db, run_id=str(row["id"]), line_id=str(row["line_id"]), event_type="run.held", actor_id=actor_id,
            stage_id=str(row["current_stage"] or ""),
            detail={"reason": reason, "source": source, "status": str(row["status"])},
        )

    def _release_row(self, db: sqlite3.Connection, row: Any, *, actor_id: str) -> None:
        now = time.time()
        status = str(row["status"])
        db.execute(
            """UPDATE line_runs SET held_at=NULL,held_by='',hold_reason='',hold_source='',hold_resume_at=?,updated_at=?
               WHERE tenant_id=? AND id=?""",
            (now if status in ACTIVE_STATUSES else 0,
             # A waiting run keeps its time: reviews show it as "waiting since".
             now if status in {"queued", "running"} else float(row["updated_at"]), self.tenant_id, str(row["id"])),
        )
        # Recorded on the current stage, so the stall watchdog counts from the release.
        self.db._event(
            db, run_id=str(row["id"]), line_id=str(row["line_id"]), event_type="run.released", actor_id=actor_id,
            stage_id=str(row["current_stage"] or ""),
            detail={"reason": str(row["hold_reason"]), "source": str(row["hold_source"]),
                    "held_seconds": int(max(0.0, now - float(row["held_at"])))},
        )

    def resume_released(self, run_id: str, *, actor: Any = None) -> bool:
        """Continue a released run once. False when there is nothing to continue or another process does it.

        The work itself is safe to repeat: every stage and item start is claimed atomically.
        """
        now = time.time()
        lease = now + _RESUME_LEASE_SECONDS
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT r.status,r.current_stage,r.held_at,r.hold_resume_at,r.hold_deferred_json,s.status AS stage_status
                   FROM line_runs r LEFT JOIN line_stage_runs s
                     ON s.tenant_id=r.tenant_id AND s.run_id=r.id AND s.stage_id=r.current_stage
                   WHERE r.tenant_id=? AND r.id=?""", (self.tenant_id, run_id),
            ).fetchone()
            if row is None or row["held_at"] is not None or not 0 < float(row["hold_resume_at"] or 0) <= now:
                db.rollback()
                return False
            db.execute("UPDATE line_runs SET hold_resume_at=? WHERE tenant_id=? AND id=?", (lease, self.tenant_id, run_id))
            db.commit()
        status, stage_id, stage_status = str(row["status"]), str(row["current_stage"] or ""), str(row["stage_status"] or "")
        deferred_json = str(row["hold_deferred_json"] or "")
        if status in ACTIVE_STATUSES:
            stage = self._stage(run_id, stage_id) if stage_id else {}
            deferred = self.db._object(deferred_json, {}) if deferred_json else {}
            if stage_status == "failed" and deferred.get("stage_id") == stage_id:
                error, result = str(deferred.get("error") or "Operation failed."), deferred.get("result") or {}
                if not self._auto_retry(run_id, stage, error, result):
                    self._finish_failed_stage(run_id, stage, error, result)
            elif stage.get("kind") == "for_each" and stage_status in {"running", "waiting"}:
                self._dispatch_for_each(run_id, stage, actor=actor)
            elif stage_status != "waiting":
                self.go_on(run_id, actor=actor)
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE line_runs SET hold_resume_at=0 WHERE tenant_id=? AND id=? AND hold_resume_at=?",
                       (self.tenant_id, run_id, lease))
            if deferred_json:
                db.execute("UPDATE line_runs SET hold_deferred_json='' WHERE tenant_id=? AND id=? AND hold_deferred_json=?",
                           (self.tenant_id, run_id, deferred_json))
            db.commit()
        return True

    @staticmethod
    def _refuse_while_held(run: dict[str, Any], action: str) -> None:
        if run.get("held"):
            raise PlatformConflictError(f"{held_explanation(run)} Then {action}.")

    def _claim_next_stage(self, run_id: str, stage_id: str) -> bool:
        """Claim the next stage for exactly one caller; False when the run is held or the stage is already taken."""
        now = time.time()
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT line_id,status,current_stage,held_at,hold_reason FROM line_runs WHERE tenant_id=? AND id=?",
                             (self.tenant_id, run_id)).fetchone()
            if run is None or str(run["status"]) not in ACTIVE_STATUSES:
                db.rollback()
                return False
            if run["held_at"] is not None:
                # A skipped gate leaves "waiting" behind; nobody is asked for anything now.
                db.execute("UPDATE line_runs SET status='running' WHERE tenant_id=? AND id=? AND status='waiting'",
                           (self.tenant_id, run_id))
                self.db._event(db, run_id=run_id, line_id=str(run["line_id"]), event_type="run.hold_reached",
                               stage_id=stage_id, detail={"next_stage": stage_id, "reason": str(run["hold_reason"])})
                db.commit()
                return False
            stage = db.execute("SELECT status FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                               (self.tenant_id, run_id, stage_id)).fetchone()
            if stage is None:
                db.execute(
                    "INSERT INTO line_stage_runs(tenant_id,run_id,stage_id,status,attempts,started_at) VALUES(?,?,?,'running',0,?)",
                    (self.tenant_id, run_id, stage_id, now))
            elif str(stage["status"]) == "queued" or (
                    # The run went back to an earlier stage (its failed items were retried, for example):
                    # what this stage failed at or asked for before is out of date, so it is entered again.
                    str(run["current_stage"]) != stage_id and str(stage["status"]) in {"failed", "waiting"}):
                db.execute(
                    """UPDATE line_stage_runs SET status='running',started_at=COALESCE(started_at,?)
                       WHERE tenant_id=? AND run_id=? AND stage_id=?""", (now, self.tenant_id, run_id, stage_id))
            else:
                db.rollback()
                return False
            db.execute("UPDATE line_runs SET status='running',current_stage=?,updated_at=? WHERE tenant_id=? AND id=?",
                       (stage_id, now, self.tenant_id, run_id))
            db.commit()
        return True

    def _defer_auto_retry(self, run_id: str, stage_id: str, error: str, result: Any) -> bool:
        """Keep an automatic retry that came due while the run is held; the release performs it."""
        from app.services.line_engine import _encode

        now = time.time()
        output = result if isinstance(result, dict) else {}
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT line_id,status,held_at FROM line_runs WHERE tenant_id=? AND id=?",
                             (self.tenant_id, run_id)).fetchone()
            if run is None or run["held_at"] is None or str(run["status"]) not in ACTIVE_STATUSES:
                db.rollback()
                return False
            db.execute(
                "UPDATE line_stage_runs SET status='failed',error=?,output_json=?,ended_at=? WHERE tenant_id=? AND run_id=? AND stage_id=?",
                (error[:1000], _encode(output, "Stage output"), now, self.tenant_id, run_id, stage_id))
            db.execute(
                "UPDATE line_runs SET status='running',hold_deferred_json=?,updated_at=? WHERE tenant_id=? AND id=?",
                (json.dumps({"id": uuid.uuid4().hex, "stage_id": stage_id, "error": error[:1000], "result": output},
                            ensure_ascii=False, default=str), now, self.tenant_id, run_id))
            self.db._event(db, run_id=run_id, line_id=str(run["line_id"]), event_type="stage.auto_retry_deferred",
                           stage_id=stage_id, detail={"error": error[:300], "until": "release"})
            db.commit()
        return True

    def _held_intervals(self, run_id: str) -> list[tuple[float, float]]:
        """When this run was held, from its own events; an open hold ends "never"."""
        with self.db._connection() as db:
            rows = db.execute(
                f"""SELECT event_type,created_at FROM line_run_events WHERE tenant_id=? AND run_id=?
                    AND event_type IN ('run.held',{','.join('?' for _ in _HOLD_ENDING_EVENTS)}) ORDER BY id""",
                (self.tenant_id, run_id, *_HOLD_ENDING_EVENTS),
            ).fetchall()
        intervals: list[tuple[float, float]] = []
        opened: float | None = None
        for row in rows:
            if row["event_type"] == "run.held":
                opened = float(row["created_at"]) if opened is None else opened
            elif opened is not None:
                intervals.append((opened, float(row["created_at"])))
                opened = None
        if opened is not None:
            intervals.append((opened, float("inf")))
        return intervals

    def held_seconds(self, run_id: str, since: float, until: float) -> float:
        """How much of ``since``..``until`` this run spent on hold (waiting limits do not count it)."""
        return _overlap(self._held_intervals(run_id), since, until)

    # ---- lines

    def hold_line(self, line_id: str, *, reason: str, actor_id: str = "", include_active: bool = False,
                  source: str = PERSON_HOLD) -> dict[str, Any]:
        """Hold every new run of a line from its start; with ``include_active`` also the runs it has now."""
        reason = clean_reason(reason)
        held_runs: list[str] = []
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            line = db.execute("SELECT * FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id)).fetchone()
            if line is None:
                db.rollback()
                raise PlatformNotFoundError("Production line was not found.")
            if include_active:
                for row in db.execute(
                    """SELECT * FROM line_runs WHERE tenant_id=? AND line_id=? AND held_at IS NULL
                       AND status IN ('queued','running','waiting') ORDER BY rowid""", (self.tenant_id, line_id),
                ).fetchall():
                    self._hold_row(db, row, reason=reason, actor_id=actor_id, source=LINE_HOLD)
                    held_runs.append(str(row["id"]))
            if line["held_at"] is None:
                db.execute(
                    "UPDATE production_lines SET held_at=?,held_by=?,hold_reason=?,hold_source=? WHERE tenant_id=? AND id=?",
                    (time.time(), actor_id, reason, source, self.tenant_id, line_id))
            if line["held_at"] is None or held_runs:
                self.db._event(db, line_id=line_id, event_type="line.held", actor_id=actor_id,
                               detail={"reason": reason, "source": source, "held_runs": len(held_runs)})
            db.commit()
        return {**self.db.get_line(line_id), "held_runs": held_runs}

    def release_line(self, line_id: str, *, release_runs: bool = True, actor_id: str = "") -> dict[str, Any]:
        """Lift a line's hold and, by default, release the runs that hold caused.

        Runs someone held individually stay held. With ``release_runs`` false the runs stay
        held as individual holds, to be released one at a time.
        """
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            line = db.execute("SELECT * FROM production_lines WHERE tenant_id=? AND id=?", (self.tenant_id, line_id)).fetchone()
            if line is None:
                db.rollback()
                raise PlatformNotFoundError("Production line was not found.")
            caused = db.execute(
                "SELECT * FROM line_runs WHERE tenant_id=? AND line_id=? AND held_at IS NOT NULL AND hold_source=? ORDER BY rowid",
                (self.tenant_id, line_id, LINE_HOLD),
            ).fetchall()
            for row in caused:
                if release_runs:
                    self._release_row(db, row, actor_id=actor_id)
                else:
                    db.execute("UPDATE line_runs SET hold_source=? WHERE tenant_id=? AND id=?",
                               (RUN_HOLD, self.tenant_id, str(row["id"])))
            if line["held_at"] is not None:
                db.execute(
                    "UPDATE production_lines SET held_at=NULL,held_by='',hold_reason='',hold_source='' WHERE tenant_id=? AND id=?",
                    (self.tenant_id, line_id))
            if line["held_at"] is not None or (release_runs and caused):
                self.db._event(
                    db, line_id=line_id, event_type="line.released", actor_id=actor_id,
                    detail={"reason": str(line["hold_reason"]), "source": str(line["hold_source"]),
                            "released_runs": len(caused) if release_runs else 0,
                            "runs_still_held": 0 if release_runs else len(caused)})
            db.commit()
        run_ids = [str(row["id"]) for row in caused]
        if release_runs:
            for run_id in run_ids:
                try:
                    self.resume_released(run_id)
                except Exception as exc:
                    # The release is recorded; the worker's sweep continues this run.
                    _log_resume_error(self.tenant_id, run_id, exc)
        return {**self.db.get_line(line_id), "released_runs": run_ids if release_runs else [],
                "still_held_runs": [] if release_runs else run_ids}

    def _hold_after_failures(self, run_id: str) -> None:
        """Hold a line whose last N finished runs all failed (Settings > Limits; 0 = off). Never raises."""
        try:
            from app.services import runtime_limits

            limit = runtime_limits.get_limit(runtime_limits.HOLD_AFTER_FAILED_RUNS)
            if limit <= 0:
                return
            run = self._run_row(run_id)
            line_id = str(run["line_id"])
            line = self.db.get_line(line_id)
            if line["held"] or correction_of(self.db._object(run["vars_json"], {})):
                return
            with self.db._connection() as db:
                released = db.execute(
                    "SELECT MAX(id) FROM line_run_events WHERE tenant_id=? AND run_id='' AND line_id=? AND event_type='line.released'",
                    (self.tenant_id, line_id)).fetchone()[0]
                # A cancelled run or a correction says nothing about whether the line works.
                rows = db.execute(
                    f"""SELECT id,status FROM line_runs WHERE tenant_id=? AND line_id=? AND NOT {correction_sql()}
                       AND status IN ('failed','done','done_with_errors','rejected') ORDER BY rowid DESC LIMIT ?""",
                    (self.tenant_id, line_id, limit)).fetchall()
                if len(rows) < limit or any(str(row["status"]) != "failed" for row in rows):
                    return
                if released is not None:
                    # Failures from before the last release were already dealt with.
                    for row in rows:
                        if str(row["id"]) == run_id:
                            continue
                        failed = db.execute(
                            """SELECT MAX(id) FROM line_run_events WHERE tenant_id=? AND run_id=?
                               AND event_type IN ('stage.failed','run.workflow_revision_changed')""",
                            (self.tenant_id, str(row["id"]))).fetchone()[0]
                        if failed is None or failed <= released:
                            return
                stage = db.execute(
                    "SELECT error FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                    (self.tenant_id, run_id, str(run["current_stage"]))).fetchone()
            error = " ".join(str(stage["error"] if stage else "").split())[:200]
            where = f" at stage {run['current_stage']}" if run["current_stage"] else ""
            reason = (f"Held automatically: the last {limit} finished run(s) of this line failed. "
                      f"Latest: run {run_id}{where}" + (f": {error}" if error else "") + ".")[:MAX_REASON_LENGTH]
            self.hold_line(line_id, reason=reason, actor_id="system", source=AUTOMATIC_HOLD)
            self._notify_line_held(line_id, str(line["name"]), str(run["project_id"] or ""), reason)
        except Exception as exc:
            _log_resume_error(self.tenant_id, run_id, exc, message="The failed-runs limit of a line could not be checked.")

    def _notify_line_held(self, line_id: str, line_name: str, project_id: str, reason: str) -> None:
        if not project_id:
            return
        tenant_id = self.tenant_id

        def send() -> None:
            try:
                from app.services.notification_gateway import send_notification

                asyncio.run(send_notification(
                    tenant_id=tenant_id, project_id=project_id, event_class="run_failed", title="⏸ A line was paused",
                    body=(f"Line: {line_name}\nWhat happened: {reason}\n"
                          "What to do: nothing is lost. New runs wait until you release the line, "
                          "in the dashboard or by asking your assistant."), intent="IMMEDIATE",
                    dedupe_key=f"line-held:{line_id}:{int(time.time())}", actor="system",
                ))
            except Exception:
                pass

        threading.Thread(target=send, name=f"line-held-{line_id[:8]}", daemon=True).start()


def _log_resume_error(tenant_id: str, run_id: str, exc: BaseException,
                      message: str = "A released run could not be continued yet; it will be tried again.") -> None:
    try:
        from app.services.application_logging import log_event

        log_event(level="error", category="production_line", source="line_holds", message=message, tenant_id=tenant_id,
                  details={"run_id": run_id, "error": f"{type(exc).__name__}: {exc}"[:300]})
    except Exception:
        pass


def sweep_released_runs(*, store: Any = None, now: float | None = None, limit: int = 50) -> int:
    """Continue runs whose hold was lifted but that a restart kept from going on."""
    from app.services.line_engine import ProductionLineEngine
    from app.services.platform_services import PlatformStore

    store = store or PlatformStore()
    now = time.time() if now is None else now
    with store.connection() as db:
        rows = db.execute(
            "SELECT tenant_id,id FROM line_runs WHERE hold_resume_at>0 AND hold_resume_at<=? AND held_at IS NULL "
            "ORDER BY hold_resume_at LIMIT ?", (now, limit)).fetchall()
    continued = 0
    for tenant_id, run_id in rows:
        try:
            continued += ProductionLineEngine(store, tenant_id=str(tenant_id)).resume_released(str(run_id))
        except Exception as exc:
            _log_resume_error(str(tenant_id), str(run_id), exc)
    return continued


__all__ = ["ACTIVE_STATUSES", "AUTOMATIC_HOLD", "CLEAR_RUN_HOLD_SQL", "IDLE_HELD_RUN_SQL", "LINE_HOLD", "LineHolds",
           "PERSON_HOLD", "RUN_HOLD", "clean_reason", "ensure_hold_columns", "held_explanation", "hold_view",
           "sweep_released_runs"]
