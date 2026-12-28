"""Compact run views, a "why is it stuck" diagnosis, and the stalled-stage watchdog.

Generic for every line: nothing here knows about a particular operation. Executor details
(job id, lifecycle, exit code, log tail) are read from what the step queue already stored
for the stage's latest step, so diagnosing never calls the executor.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

_LOG_LINES = 40
_LOST_FAILURE_SECONDS = 120.0
_TAKE_UP_SECONDS = 86_400.0  # a run that stood still longer is left alone: what it would publish is out of date
_TEXT_LIMIT = 300
_REDACT_MARGIN = 2_000
_SECRET_RE = re.compile(
    r"(?i)(bearer\s+[A-Za-z0-9._~+/=-]{8,}|(?:api[_-]?key|token|secret|password|authorization)"
    r"[\"']?\s*[:=]\s*[\"']?[^\s\"',}]{4,}|sk-[A-Za-z0-9_-]{12,})"
)
# The part before the @ is bounded: without a bound, long unbroken text takes minutes.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_JOB_ID_KEYS = ("job_id", "task_id", "execution_id", "id", "ref")
_DETAIL_KEYS = ("status", "state", "lifecycle", "phase", "exit_code", "reason", "started_at", "finished_at",
                "elapsed_seconds", "error")
_LOG_KEYS = ("stderr_tail", "stdout_tail", "log_tail", "logs", "stderr", "stdout", "log")
_TERMINAL_STEP = {"succeeded", "failed", "cancelled"}
HOLD_FIELDS = ("held", "held_at", "held_by", "hold_reason", "hold_source")


def redact(text: Any) -> str:
    clean = _SECRET_RE.sub("[redacted]", str(text or ""))
    return _EMAIL_RE.sub("[redacted]", clean) if "@" in clean else clean


def _short(value: Any, limit: int = _TEXT_LIMIT) -> Any:
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    # Redaction gets very slow on one long unbroken string, so skip what is cut off anyway.
    # The margin keeps a secret that starts just before the cut whole enough to be recognised.
    text = redact(text[: limit + _REDACT_MARGIN])
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _age(now: float, at: Any) -> int | None:
    try:
        return max(0, int(now - float(at)))
    except (TypeError, ValueError):
        return None


def _find(value: Any, keys: tuple[str, ...], depth: int = 0) -> dict[str, Any]:
    """First occurrence of each key in a nested result (async results nest job data)."""
    found: dict[str, Any] = {}
    if depth > 4:
        return found
    if isinstance(value, dict):
        for key in keys:
            if key in value and key not in found and (key == "failure" or not isinstance(value[key], (dict, list))):
                found[key] = value[key]
            elif key in value and key in _LOG_KEYS and key not in found:
                found[key] = value[key]
        for child in value.values():
            if isinstance(child, (dict, list)):
                for key, item in _find(child, keys, depth + 1).items():
                    found.setdefault(key, item)
    elif isinstance(value, list):
        for child in value[:20]:
            for key, item in _find(child, keys, depth + 1).items():
                found.setdefault(key, item)
    return found


def log_tail(result: Any, lines: int = _LOG_LINES) -> list[str]:
    logs = _find(result, _LOG_KEYS)
    keys = ("stderr_tail",) if logs.get("stderr_tail") else _LOG_KEYS
    out: list[str] = []
    for key in keys:
        raw = logs.get(key)
        if raw is None:
            continue
        text = "\n".join(map(str, raw)) if isinstance(raw, list) else str(raw)
        out.extend(f"[{key}] {redact(line)[:240]}" for line in text.splitlines()[-lines:])
    return out[-lines:]


def executor_view(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    ids = _find(result, _JOB_ID_KEYS)
    details = _find(result, _DETAIL_KEYS)
    view: dict[str, Any] = {}
    job_id = next((ids[key] for key in _JOB_ID_KEYS if ids.get(key)), None)
    if job_id is not None:
        view["job_id"] = _short(job_id, 120)
    view.update({key: _short(value, 200) for key, value in details.items()})
    failure = _find(result, ("failure",)).get("failure")
    if isinstance(failure, dict):
        view["failure"] = {
            key: _short(failure[key], 200)
            for key in ("category", "exit_code", "signal", "oom_killed", "timed_out", "log_capture")
            if key in failure
        }
    tail = log_tail(result)
    if tail:
        view["log_tail"] = tail
    return view


def compact_run(run: dict[str, Any], *, events: int = 15) -> dict[str, Any]:
    """Small run view for MCP: no stage outputs, no context, last events only."""
    now = time.time()
    timeline = run.get("timeline") or []
    return {
        "id": run["id"], "line_id": run["line_id"], "project_id": run["project_id"],
        "status": run["status"], "current_stage": run["current_stage"],
        **{key: run.get(key) for key in HOLD_FIELDS},
        "created_at": run["created_at"], "updated_at": run["updated_at"],
        "stages": [{
            "stage_id": s["stage_id"], "status": s["status"], "attempts": s["attempts"],
            "started_at": s.get("started_at"), "ended_at": s.get("ended_at"),
            **({"error": _short(s["error"])} if s.get("error") else {}),
        } for s in run.get("stages") or []],
        "recent_events": [{
            "type": e["type"], "stage_id": e["stage_id"], "actor_id": e.get("actor_id", ""),
            "age_seconds": _age(now, e["created_at"]),
            "detail": _short(e.get("detail"), 200),
        } for e in timeline[-events:]],
        "events_total": len(timeline),
        "verbose_hint": "Pass verbose=true for stage outputs and the full timeline.",
    }


def _step_row(engine: Any, run_key: str) -> dict[str, Any] | None:
    if not run_key:
        return None
    from app.services.line_runner import ContractStepRunStore

    try:
        row = ContractStepRunStore(engine.store, tenant_id=engine.tenant_id).get(run_key)
    except Exception:
        return None
    with engine.db._connection() as db:
        times = db.execute(
            "SELECT created_at,updated_at,available_at FROM contract_step_runs WHERE tenant_id=? AND run_key=?",
            (engine.tenant_id, run_key)).fetchone()
    if times is not None:
        row["created_at"], row["updated_at"] = float(times[0]), float(times[1])
        row["available_at"] = float(times[2] or 0)
    return row


def _stage_rows(engine: Any, run_id: str) -> dict[str, dict[str, Any]]:
    with engine.db._connection() as db:
        rows = db.execute("SELECT stage_id,runner_key,runner_phase FROM line_stage_runs WHERE tenant_id=? AND run_id=?",
                          (engine.tenant_id, run_id)).fetchall()
    return {str(r[0]): {"runner_key": str(r[1] or ""), "runner_phase": str(r[2] or "")} for r in rows}


def _utc(moment: float) -> str:
    return time.strftime("%d %b %H:%M UTC", time.gmtime(float(moment)))


def why_stuck(stage: dict[str, Any], step: dict[str, Any] | None, *, last_event_age: int | None,
              stall_seconds: int) -> str:
    status = stage["status"]
    phase = stage.get("runner_phase") or "start"
    if status in {"done", "skipped"}:
        return ""
    if status == "failed":
        return "Stage failed: " + str(_short(stage.get("error") or "no error text", 200))
    if status == "waiting":
        return "Waiting for a human decision or an external callback."
    if step is None:
        return "Stage is " + status + " but no queued step exists for it; retry the stage."
    step_status = step["status"]
    step_age = _age(time.time(), step.get("updated_at"))
    if step_status in _TERMINAL_STEP:
        return (f"The {phase} step {step_status} {step_age}s ago but the stage was never updated; "
                "the result was lost between the queue and the line. Retry the stage.")
    if step_status == "queued" and step.get("retry_at"):
        when = f"at {_utc(step['retry_at'])}" if step["retry_at"] > time.time() else "as soon as a worker is free"
        return f"The step failed and starts again by itself {when}; nothing to do."
    if step_status == "queued" and step.get("busy_since"):
        return (f"Waiting in line for {_age(time.time(), step['busy_since'])}s; it asks again by itself: "
                f"{_short(step.get('error'), 160)}")
    if step_status == "queued" and (step.get("retry_count") or 0):
        return (f"The {phase} step is waiting to retry after a transient error "
                f"(retry {step['retry_count']}): {_short(step.get('error'), 160)}")
    if last_event_age is not None and last_event_age > stall_seconds:
        return f"No progress for {last_event_age}s (step {step_status}, phase {phase})."
    return f"Running normally (step {step_status}, phase {phase})."


def _held_hint(run: dict[str, Any], stage_reason: str) -> str:
    """Why a held run stands still and how to let it go on; the stage's own state comes second."""
    from app.services.line_holds import held_explanation

    text = held_explanation(run)
    current = next((s for s in run["stages"] if s["stage_id"] == run["current_stage"]), None)
    status = str((current or {}).get("status") or "")
    if run["status"] == "failed":
        return f"{text} The run also failed, so it needs a retry after the release. {stage_reason}".strip()
    if status == "running" and "starts again by itself" in stage_reason:
        return f"{text} Stage {run['current_stage']} failed before; its next automatic try waits for the release."
    if status == "running":
        return f"{text} Stage {run['current_stage']} was in flight and is left to finish; nothing starts after it."
    if status == "waiting":
        return f"{text} {stage_reason} A decision is recorded now; the next stage waits for the release."
    if status == "failed":
        return f"{text} Stage {run['current_stage']} failed meanwhile; its automatic retry runs after the release."
    return f"{text} No stage is in flight."


def stall_seconds_for(stage_def: dict[str, Any] | None) -> int:
    from app.services import runtime_limits

    minutes = runtime_limits.get_limit(runtime_limits.STAGE_STALL_ALERT)
    own = float((stage_def or {}).get("timeout_seconds") or 0)
    return int(max(minutes * 60, own + 300))


def diagnose(engine: Any, run_id: str) -> dict[str, Any]:
    run = engine.get_run(run_id)
    now = time.time()
    runners = _stage_rows(engine, run_id)
    line = engine.db.get_line(str(run["line_id"]))
    definitions = {str(s["id"]): s for s in line["definition"].get("stages", [])}
    last_by_stage: dict[str, float] = {}
    for event in run.get("timeline") or []:
        last_by_stage[event["stage_id"]] = float(event["created_at"])
    stages = []
    hint = ""
    for entry in run["stages"]:
        sid = entry["stage_id"]
        runner = runners.get(sid, {})
        stage_def = definitions.get(sid) or {}
        last = last_by_stage.get(sid)
        view: dict[str, Any] = {
            "stage_id": sid, "kind": stage_def.get("kind"), "status": entry["status"],
            "attempts": entry["attempts"], "phase": runner.get("runner_phase") or None,
            "last_event_age_seconds": _age(now, last), "started_at": entry.get("started_at"),
            "elapsed_seconds": _age(now, entry.get("started_at")) if entry["status"] == "running" else entry.get("duration_s"),
        }
        if entry.get("error"):
            view["error"] = _short(entry["error"])
        if entry["status"] not in {"done", "skipped"} or sid == run["current_stage"]:
            step = _step_row(engine, runner.get("runner_key", ""))
            if step is not None:
                view["step_queue"] = {
                    "status": step["status"], "attempts": step["attempts"], "retry_count": step["retry_count"],
                    "manual_retries": step["manual_retry_count"], "age_seconds": _age(now, step.get("updated_at")),
                    **({"error": _short(step["error"], 200)} if step.get("error") else {}),
                }
            executor = executor_view(step.get("result") if step else None) or (
                executor_view(entry.get("output")) if stage_def.get("kind") == "async_operation" else {})
            if executor:
                view["executor"] = executor
            reason = why_stuck({**entry, "runner_phase": runner.get("runner_phase")}, step,
                               last_event_age=_age(now, last), stall_seconds=stall_seconds_for(stage_def))
            if reason:
                view["why"] = reason
                if sid == run["current_stage"]:
                    hint = reason
        stages.append(view)
    if run["held"]:
        hint = _held_hint(run, hint)
    return {
        "run_id": run["id"], "status": run["status"], "current_stage": run["current_stage"],
        **{key: run[key] for key in HOLD_FIELDS},
        "age_seconds": _age(now, run["created_at"]), "last_update_age_seconds": _age(now, run["updated_at"]),
        "why_stuck": hint or ("Run is " + run["status"] + "."), "stages": stages,
        "recent_events": compact_run(run, events=8)["recent_events"],
    }


def sweep_stalled_stages(*, store: Any = None, now: float | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Fail visibly any running stage with no progress past its stall limit.

    Progress is the newest of: a run event for the stage, and an update of its queued step.
    A step held back until a later time (a paced status check, a retry backoff) is progress.
    A step that already finished while the stage still runs counts as stalled after 2 minutes:
    its stored result is applied to the stage first. When that is not possible the stage gets its
    automatic tries, and after those it is marked failed (which sends the Telegram failure prompt with
    Retry), with a ``stage.stalled`` event recording why. Retrying an async stage resumes polling its job.
    A stage that failed, but got neither its next try nor an end of the run (the process stopped in between),
    gets that decision again. A run that stands between a finished stage and the next one, or that was created
    and never began, goes on. Both only within a day: what an older run would publish is out of date.
    A held run with nothing in flight stands still on purpose and is never stalled.
    One row that cannot be examined is logged and skipped; the others are still checked.
    """
    from app.services.line_holds import IDLE_HELD_RUN_SQL
    from app.services.platform_services import PlatformStore

    store = store or PlatformStore()
    now = time.time() if now is None else now
    with store.connection() as db:
        rows = db.execute(
            """SELECT r.tenant_id,r.id,s.stage_id,s.runner_key,s.runner_phase,s.started_at
               FROM line_runs r JOIN line_stage_runs s ON s.tenant_id=r.tenant_id AND s.run_id=r.id
               WHERE r.status='running' AND s.status IN ('running','queued') AND r.current_stage=s.stage_id
                 AND NOT """ + IDLE_HELD_RUN_SQL + " LIMIT ?", (limit,),
        ).fetchall()
        lost = db.execute(
            """SELECT r.tenant_id,r.id,s.stage_id,s.error,s.ended_at
               FROM line_runs r JOIN line_stage_runs s ON s.tenant_id=r.tenant_id AND s.run_id=r.id
               WHERE r.status='running' AND s.status='failed' AND r.current_stage=s.stage_id
                 AND r.held_at IS NULL AND r.hold_resume_at=0 AND s.ended_at<? AND s.ended_at>? LIMIT ?""",
            (now - _LOST_FAILURE_SECONDS, now - _TAKE_UP_SECONDS, limit),
        ).fetchall()
        between = db.execute(
            """SELECT r.tenant_id,r.id,r.current_stage,MAX(r.updated_at,COALESCE(s.ended_at,0))
               FROM line_runs r LEFT JOIN line_stage_runs s
                 ON s.tenant_id=r.tenant_id AND s.run_id=r.id AND s.stage_id=r.current_stage
               WHERE r.status IN ('queued','running','waiting') AND r.held_at IS NULL AND r.hold_resume_at=0
                 AND (r.current_stage='' OR s.status IN ('done','done_with_errors','skipped'))
                 AND MAX(r.updated_at,COALESCE(s.ended_at,0))<?
                 AND MAX(r.updated_at,COALESCE(s.ended_at,0))>? LIMIT ?""",
            (now - _LOST_FAILURE_SECONDS, now - _TAKE_UP_SECONDS, limit),
        ).fetchall()
    flagged = []
    for sweep, row in ([(_sweep_stalled_row, row) for row in rows] + [(_sweep_lost_failure, row) for row in lost]
                       + [(_sweep_between_stages, row) for row in between]):
        try:
            outcome = sweep(store, now, *row)
        except Exception as exc:
            from app.services.application_logging import log_event

            log_event(level="error", category="production_line", source="run_diagnostics",
                      message="A running stage could not be checked for a stall; the other stages were still checked.",
                      tenant_id=str(row[0]),
                      details={"run_id": str(row[1]), "stage_id": str(row[2]),
                               "error": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        if outcome is not None:
            flagged.append(outcome)
    return flagged


def _stage_still_open(store: Any, tenant_id: str, run_id: str, stage_id: str, runner_key: str) -> bool:
    with store.connection() as db:
        row = db.execute(
            """SELECT 1 FROM line_runs r JOIN line_stage_runs s ON s.tenant_id=r.tenant_id AND s.run_id=r.id
               WHERE r.tenant_id=? AND r.id=? AND s.stage_id=? AND r.status='running' AND r.current_stage=s.stage_id
                 AND s.status IN ('running','queued') AND COALESCE(s.runner_key,'')=?""",
            (tenant_id, run_id, stage_id, runner_key),
        ).fetchone()
    return row is not None


def _sweep_lost_failure(store: Any, now: float, tenant_id: Any, run_id: Any, stage_id: Any, error: Any,
                        ended_at: Any) -> dict[str, Any] | None:
    from app.services.line_engine import ProductionLineEngine

    tenant_id, run_id, stage_id = str(tenant_id), str(run_id), str(stage_id)
    with store.connection() as db:
        still = db.execute(
            """SELECT 1 FROM line_runs r JOIN line_stage_runs s ON s.tenant_id=r.tenant_id AND s.run_id=r.id
               WHERE r.tenant_id=? AND r.id=? AND s.stage_id=? AND r.status='running' AND r.current_stage=s.stage_id
                 AND s.status='failed' AND s.ended_at=? AND r.held_at IS NULL""",
            (tenant_id, run_id, stage_id, ended_at)).fetchone()
    if still is None:
        return None
    engine = ProductionLineEngine(store, tenant_id=tenant_id)
    reason = "The stage failed, but nothing followed: a restart came before its next try was planned."
    engine._event(run_id, "stage.stalled", stage_id=stage_id,
                  detail={"reason": reason, "idle_seconds": int(now - float(ended_at))})
    engine._fail_stage(run_id, stage_id, RuntimeError(str(error or "") or f"Stalled: {reason}"), retry=True)
    return {"tenant_id": tenant_id, "run_id": run_id, "stage_id": stage_id, "reason": reason}


def _sweep_between_stages(store: Any, now: float, tenant_id: Any, run_id: Any, stage_id: Any,
                          changed_at: Any) -> dict[str, Any] | None:
    from app.services.line_engine import ProductionLineEngine
    from app.services.line_runner import _database_was_busy

    tenant_id, run_id, stage_id = str(tenant_id), str(run_id), str(stage_id)
    engine = ProductionLineEngine(store, tenant_id=tenant_id)
    reason = ("The next stage never began: a restart came between two stages." if stage_id
              else "The run was created but never began: a restart came in between.")
    try:
        engine.go_on(run_id)
    except Exception as exc:
        if _database_was_busy(exc):
            return None  # the next sweep takes it up
        raise
    engine._event(run_id, "run.taken_up", stage_id=stage_id,
                  detail={"reason": reason, "idle_seconds": int(now - float(changed_at))})
    return {"tenant_id": tenant_id, "run_id": run_id, "stage_id": stage_id, "reason": reason, "recovered": True}


def _sweep_stalled_row(store: Any, now: float, tenant_id: Any, run_id: Any, stage_id: Any, runner_key: Any,
                       phase: Any, started_at: Any) -> dict[str, Any] | None:
    from app.services.line_engine import ProductionLineEngine

    tenant_id, run_id, stage_id, runner_key = str(tenant_id), str(run_id), str(stage_id), str(runner_key or "")
    engine = ProductionLineEngine(store, tenant_id=tenant_id)
    with store.connection() as db:
        last_event = db.execute(
            "SELECT MAX(created_at) FROM line_run_events WHERE tenant_id=? AND run_id=? AND stage_id=?",
            (tenant_id, run_id, stage_id),
        ).fetchone()[0]
    step = _step_row(engine, runner_key)
    # A planned try stands still only since it became due, not since the failure before it.
    due = (step or {}).get("retry_at") if (step or {}).get("status") == "queued" else None
    marks = [float(x) for x in (last_event, started_at, (step or {}).get("updated_at"), due) if x is not None]
    last = max(marks) if marks else now
    try:
        stage_def = engine._stage(run_id, stage_id)
    except Exception:
        stage_def = {}
    limit_s = stall_seconds_for(stage_def)
    finished_step = step is not None and step["status"] in _TERMINAL_STEP and now - float(step.get("updated_at") or now) > 120
    held_back = step is not None and step["status"] == "queued" and float(step.get("available_at") or 0) > now
    if not finished_step and (held_back or now - last <= limit_s):
        return None
    recovery_error = ""
    if finished_step:
        # The step's result is stored but never reached the stage (a restart in between): apply it now.
        from app.services.line_engine import handle_runner_update
        from app.services.line_runner import _database_was_busy

        try:
            handle_runner_update(step, store=store)
        except Exception as exc:
            if _database_was_busy(exc):
                return None  # the next sweep applies it
            recovery_error = f"{type(exc).__name__}: {exc}"[:300]
        else:
            if not _stage_still_open(store, tenant_id, run_id, stage_id, runner_key):
                engine._event(run_id, "stage.result_recovered", stage_id=stage_id,
                              detail={"step_status": step["status"], "run_key": runner_key,
                                      "idle_seconds": int(now - last)})
                return {"tenant_id": tenant_id, "run_id": run_id, "stage_id": stage_id,
                        "reason": f"The stored {phase or 'start'} result was applied to the stage.",
                        "recovered": True}
        if not _stage_still_open(store, tenant_id, run_id, stage_id, runner_key):
            return None  # the stage moved on or failed on its own while its result was applied
    reason = why_stuck({"status": "running", "runner_phase": phase, "error": ""}, step,
                       last_event_age=int(now - last), stall_seconds=limit_s)
    engine._event(run_id, "stage.stalled", stage_id=stage_id,
                  detail={"reason": reason, "idle_seconds": int(now - last), "limit_seconds": limit_s,
                          "step_status": (step or {}).get("status"), "run_key": runner_key,
                          **({"recovery_error": recovery_error} if recovery_error else {})})
    if step is not None and step["status"] in {"queued", "running"}:
        from app.services.line_runner import cancel_run

        cancel_run(runner_key, tenant_id=tenant_id, store=store)
    engine._fail_stage(run_id, stage_id, RuntimeError(f"Stalled: {reason} Use Retry to continue."), retry=True)
    return {"tenant_id": tenant_id, "run_id": run_id, "stage_id": stage_id, "reason": reason}


def sweep_waiting_gates(*, store: Any = None, now: float | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    """Supervise runs that wait for a person's decision: expiry, missing prompts, reminders.

    The rules live with the engine (``supervise_gate``); this finds the waiting runs and
    keeps one bad row from stopping the others.
    """
    from app.config import get_settings
    from app.services.line_engine import ProductionLineEngine
    from app.services.platform_services import PlatformStore

    store = store or PlatformStore()
    limit = int(limit if limit is not None else get_settings().line_gate_sweep_limit)
    with store.connection() as db:
        rows = db.execute(
            """SELECT r.tenant_id,r.id,s.stage_id
               FROM line_runs r JOIN line_stage_runs s ON s.tenant_id=r.tenant_id AND s.run_id=r.id
               WHERE r.status='waiting' AND s.status='waiting' AND r.current_stage=s.stage_id
               ORDER BY r.updated_at LIMIT ?""", (limit,),
        ).fetchall()
    handled = []
    for tenant_id, run_id, stage_id in rows:
        try:
            outcome = ProductionLineEngine(store, tenant_id=str(tenant_id)).supervise_gate(
                str(run_id), str(stage_id), now=now)
        except Exception as exc:
            from app.services.application_logging import log_event

            log_event(level="error", category="production_line", source="run_diagnostics",
                      message="A waiting decision stage could not be supervised; the others were still checked.",
                      tenant_id=str(tenant_id),
                      details={"run_id": str(run_id), "stage_id": str(stage_id),
                               "error": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        if outcome:
            handled.append({"tenant_id": str(tenant_id), "run_id": str(run_id), "stage_id": str(stage_id), **outcome})
    return handled


__all__ = ["compact_run", "diagnose", "executor_view", "log_tail", "redact", "stall_seconds_for",
           "sweep_stalled_stages", "sweep_waiting_gates", "why_stuck"]
