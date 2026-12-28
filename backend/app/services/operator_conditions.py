"""Deterministic, bounded condition evaluation for operator automations.

The automation module owns triggers. Conditions decide *whether an objective should be
requested* — that decision must never need a model, so this evaluator is pure:
the same metrics in, the same answer out.

Two hard boundaries:

* Inputs come from registered metric resolvers only — never arbitrary SQL,
  Python expressions, or model-generated code. The grammar is a flat list of
  clauses over named metrics with a fixed operator set:

      eq neq gt gte lt lte in changed percent_change_gt

  Every clause of the ``all`` list must hold; when an ``any`` list is given,
  at least one of its clauses must hold as well. A clause whose metric cannot
  be resolved evaluates to ``None`` (not evaluated), and an unevaluated clause
  never triggers — guessing either direction would turn missing data into
  false alarms or silent blindness.
* State for ``changed`` / ``percent_change_gt`` lives outside the evaluator.
  Callers persist baselines between evaluations; the evaluator itself is
  stateless and therefore safe to run from any process.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from app.services.platform_services import PlatformValidationError


CONDITION_OPERATORS: tuple[str, ...] = (
    "eq", "neq", "gt", "gte", "lt", "lte", "in", "changed", "percent_change_gt",
)
MAX_CLAUSES = 8
MAX_METRIC_NAME_LENGTH = 96
# Operators that compare with the previous evaluation; they need saved state.
STATEFUL_OPERATORS: tuple[str, ...] = ("changed", "percent_change_gt")
GROUPS: tuple[str, ...] = ("all", "any")

MetricResolver = Callable[[dict[str, Any]], Any]


@dataclass(frozen=True)
class ClauseResult:
    index: int
    metric: str
    operator: str
    observed: Any
    satisfied: bool | None  # None = not evaluated (missing metric/baseline)
    group: str = "all"
    expected: Any = None
    metric_args: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        value = {
            "index": self.index,
            "metric": self.metric,
            "operator": self.operator,
            "observed": self.observed,
            "satisfied": self.satisfied,
            "group": self.group,
            "expected": self.expected,
        }
        if self.metric_args:
            value["metric_args"] = self.metric_args
        return value


def clause_key(clause: dict[str, Any]) -> str:
    """Identity of a clause's observation.

    A metric read with arguments (for example the last status of one named
    line) is a different observation per argument set; a metric without
    arguments keeps its bare name, which is also the key of saved baselines.
    """
    name = str(clause["metric"])
    args = clause.get("metric_args")
    if not args:
        return name
    return name + "|" + json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)


def spec_clauses(spec: Any) -> list[tuple[str, dict[str, Any]]]:
    """Every clause of a validated spec with its group, ``all`` first."""
    source = spec if isinstance(spec, dict) else {}
    return [(group, clause) for group in GROUPS for clause in (source.get(group) or [])]


def validate_condition_spec(spec: Any, *, stateless: bool = False) -> dict[str, Any]:
    """Validate a condition spec without resolving any metric.

    ``{"all": [...], "any": [...]}`` -- at least one list must have a clause.
    ``stateless=True`` (guards) refuses the operators that compare with the
    previous evaluation.
    """
    source = spec if isinstance(spec, dict) else {}
    normalized: dict[str, Any] = {}
    total = 0
    for group in GROUPS:
        clauses = source.get(group)
        if clauses is None:
            continue
        if not isinstance(clauses, list):
            raise PlatformValidationError(f"'{group}' must be a list of condition clauses.")
        entries: list[dict[str, Any]] = []
        for raw in clauses:
            clause = raw if isinstance(raw, dict) else {}
            name = str(clause.get("metric") or "").strip()
            if not name or len(name) > MAX_METRIC_NAME_LENGTH:
                raise PlatformValidationError("Each condition clause needs a bounded metric name.")
            operator = str(clause.get("op") or "").strip().lower()
            if operator not in CONDITION_OPERATORS:
                raise PlatformValidationError(
                    f"Unknown condition operator {operator!r}; allowed: {', '.join(CONDITION_OPERATORS)}."
                )
            if stateless and operator in STATEFUL_OPERATORS:
                raise PlatformValidationError(
                    f"The operator {operator!r} compares with an earlier check and cannot be used in a guard."
                )
            entry: dict[str, Any] = {"metric": name, "op": operator}
            if "value" in clause:
                entry["value"] = clause["value"]
            args = clause.get("metric_args")
            if args is not None:
                if not isinstance(args, dict):
                    raise PlatformValidationError("metric_args must be an object.")
                if args:
                    entry["metric_args"] = dict(args)
            window = clause.get("window_seconds")
            if window is not None:
                try:
                    window_value = int(window)
                except (TypeError, ValueError) as exc:
                    raise PlatformValidationError("window_seconds must be an integer.") from exc
                if not 0 < window_value <= 30 * 24 * 3600:
                    raise PlatformValidationError("window_seconds must be between 1 and 30 days.")
                entry["window_seconds"] = window_value
            entries.append(entry)
        total += len(entries)
        if entries or group == "all":
            normalized[group] = entries
    if total == 0:
        raise PlatformValidationError("Conditions require at least one clause in an 'all' or 'any' list.")
    if total > MAX_CLAUSES:
        raise PlatformValidationError(f"Conditions accept at most {MAX_CLAUSES} clauses.")
    normalized.setdefault("all", [])
    return normalized


def resolve_metrics(
    spec: dict[str, Any],
    resolvers: dict[str, MetricResolver],
    scope: dict[str, Any],
) -> dict[str, tuple[Any, str]]:
    """Resolve every referenced metric once per evaluation.

    Returns ``{clause_key: (value, resolver_name)}``; clauses sharing a metric
    and its arguments share one lookup. Unresolvable metrics yield ``None``
    values rather than exceptions: one bad resolver must not abort the whole
    evaluation.
    """
    resolved: dict[str, tuple[Any, str]] = {}
    for _group, clause in spec_clauses(spec):
        name = str(clause["metric"])
        key = clause_key(clause)
        if key in resolved:
            continue
        resolver = resolvers.get(name)
        if resolver is None:
            resolved[key] = (None, "")
            continue
        call_scope = dict(scope)
        call_scope.update(clause.get("metric_args") or {})
        if "window_seconds" in clause:
            call_scope.setdefault("window_seconds", clause["window_seconds"])
        try:
            resolved[key] = (resolver(call_scope), name)
        except Exception:
            resolved[key] = (None, name)
    return resolved


def evaluate_conditions(
    spec: Any,
    resolved: dict[str, Any],
    *,
    baselines: dict[str, float | None] | None = None,
) -> dict[str, Any]:
    """Evaluate a validated condition spec against already-resolved metrics.

    ``resolved`` maps clause key (see ``clause_key``) -> observed value.
    ``baselines`` maps clause key -> previously persisted value for
    ``changed`` / ``percent_change_gt`` clauses.
    """
    previous = baselines if isinstance(baselines, dict) else {}
    results: list[ClauseResult] = []
    next_baselines: dict[str, float | None] = {}
    for index, (group, clause) in enumerate(spec_clauses(spec)):
        name = str(clause["metric"])
        key = clause_key(clause)
        operator = str(clause["op"])
        observed = resolved.get(key)
        if operator == "changed":
            satisfied = _changed(observed, previous.get(key))
        elif operator == "percent_change_gt":
            threshold = _number(clause.get("value"))
            satisfied = _percent_change(observed, previous.get(key), threshold)
        else:
            satisfied = _compare(observed, operator, clause.get("value"))
        results.append(ClauseResult(
            index=index, metric=name, operator=operator, observed=observed, satisfied=satisfied,
            group=group, expected=clause.get("value"), metric_args=clause.get("metric_args"),
        ))
        # Baselines advance for every numeric observation, triggered or not,
        # so `changed` measures movement since the last evaluation tick.
        number = _number(observed)
        next_baselines[key] = number
    required = [item for item in results if item.group == "all"]
    optional = [item for item in results if item.group == "any"]
    triggered = (
        bool(results)
        and all(item.satisfied is True for item in required)
        and (not optional or any(item.satisfied is True for item in optional))
    )
    return {
        "triggered": triggered,
        "results": [item.as_dict() for item in results],
        "not_evaluated": [item.metric for item in results if item.satisfied is None],
        "next_baselines": next_baselines,
    }


def describe_clause(result: dict[str, Any]) -> str:
    """One clause result as short text: ``line.last_run_status(line_id=a) is 'failed', wanted eq 'done'``."""
    args = result.get("metric_args") or {}
    label = str(result.get("metric") or "")
    if args:
        label += "(" + ", ".join(f"{key}={value}" for key, value in sorted(args.items())) + ")"
    observed = result.get("observed")
    seen = "has no value" if observed is None else f"is {observed!r}"
    return f"{label} {seen}, wanted {result.get('operator')} {result.get('expected')!r}"


def unmet_clauses(evaluation: dict[str, Any]) -> list[dict[str, Any]]:
    """The clause results that kept an evaluation from passing."""
    results = [item for item in evaluation.get("results", []) if isinstance(item, dict)]
    unmet = [item for item in results if item.get("group") != "any" and item.get("satisfied") is not True]
    optional = [item for item in results if item.get("group") == "any"]
    if optional and not any(item.get("satisfied") is True for item in optional):
        unmet.extend(optional)
    return unmet


def register_default_resolvers(registry: dict[str, MetricResolver], store: Any, *, tenant_id: str) -> dict[str, MetricResolver]:
    """Attach the built-in platform metric resolvers to a registry dict.

    Resolvers read only small aggregate queries over existing platform tables;
    they never expose rows to conditions. Unknown/failed lookups become None.
    """
    def jobs_count(scope: dict[str, Any], statuses: tuple[str, ...]) -> int | None:
        try:
            with store.connection() as db:
                window = max(0, min(int(scope.get("window_seconds") or 24 * 3600), 30 * 24 * 3600))
                placeholders = ",".join("?" for _ in statuses)
                row = db.execute(
                    f"""SELECT COUNT(*) AS total FROM platform_jobs
                    WHERE tenant_id=? AND status IN ({placeholders})
                    AND created_at >= datetime('now', ?)""",
                    (tenant_id, *statuses, f"-{int(window)} seconds"),
                ).fetchone()
            return int(row["total"]) if row is not None else 0
        except Exception:
            return None

    def failed_jobs(scope: dict[str, Any]) -> int | None:
        return jobs_count(scope, ("failed",))

    def pending_jobs(scope: dict[str, Any]) -> int | None:
        return jobs_count(scope, ("queued", "running"))

    def event_count(scope: dict[str, Any]) -> int | None:
        event_type = str(scope.get("event_type") or "").strip()
        if not event_type:
            return None
        try:
            with store.connection() as db:
                window = max(0, min(int(scope.get("window_seconds") or 24 * 3600), 30 * 24 * 3600))
                row = db.execute(
                    """SELECT COUNT(*) AS total FROM platform_events
                    WHERE tenant_id=? AND event_type=?
                    AND created_at >= datetime('now', ?)""",
                    (tenant_id, event_type, f"-{int(window)} seconds"),
                ).fetchone()
            return int(row["total"]) if row is not None else 0
        except Exception:
            return None

    # ------------------------------------------------------------ line runs
    # All line metrics read only run status and times; ``line_id`` comes from
    # the clause's metric_args. Archived runs and corrections of earlier runs are ignored.
    from app.services.line_corrections import correction_sql

    finished = ("done", "done_with_errors", "failed", "rejected", "cancelled", "canceled")

    def clock(scope: dict[str, Any]) -> float:
        try:
            return float(scope.get("now")) if scope.get("now") is not None else time.time()
        except (TypeError, ValueError):
            return time.time()

    def line_rows(scope: dict[str, Any], where: str = "", params: tuple[Any, ...] = (), limit: int = 1) -> list[Any] | None:
        line_id = str(scope.get("line_id") or "").strip()
        if not line_id:
            return None
        try:
            with store.connection() as db:
                return db.execute(
                    f"""SELECT status,created_at,updated_at FROM line_runs
                    WHERE tenant_id=? AND line_id=? AND archived_at IS NULL AND NOT {correction_sql()} {where}
                    ORDER BY rowid DESC LIMIT ?""",
                    (tenant_id, line_id, *params, int(limit)),
                ).fetchall()
        except Exception:
            return None

    def line_last_run_status(scope: dict[str, Any]) -> str | None:
        rows = line_rows(scope)
        if rows is None:
            return None
        return str(rows[0]["status"]) if rows else "never_run"

    def line_consecutive_failures(scope: dict[str, Any]) -> int | None:
        marks = ",".join("?" for _ in finished)
        rows = line_rows(scope, f"AND status IN ({marks})", finished, limit=50)
        if rows is None:
            return None
        count = 0
        for row in rows:
            if str(row["status"]) != "failed":
                break
            count += 1
        return count

    def line_seconds_since_last_success(scope: dict[str, Any]) -> float | None:
        rows = line_rows(scope, "AND status='done'")
        if not rows:
            return None       # never succeeded (or unknown): not evaluated
        return max(0.0, round(clock(scope) - float(rows[0]["updated_at"]), 1))

    def line_seconds_since_last_run(scope: dict[str, Any]) -> float | None:
        rows = line_rows(scope)
        if not rows:
            return None
        return max(0.0, round(clock(scope) - float(rows[0]["created_at"]), 1))

    def line_runs_count(scope: dict[str, Any]) -> int | None:
        """Runs of one line started inside the window (default 24 h); optional ``status``."""
        line_id = str(scope.get("line_id") or "").strip()
        if not line_id:
            return None
        window = max(1, min(int(scope.get("window_seconds") or 24 * 3600), 30 * 24 * 3600))
        status = str(scope.get("status") or "").strip()
        try:
            with store.connection() as db:
                row = db.execute(
                    f"""SELECT COUNT(*) AS total FROM line_runs
                    WHERE tenant_id=? AND line_id=? AND archived_at IS NULL AND created_at>=?
                    AND (?='' OR status=?) AND NOT {correction_sql()}""",
                    (tenant_id, line_id, clock(scope) - window, status, status),
                ).fetchone()
            return int(row["total"]) if row is not None else 0
        except Exception:
            return None

    def runs_by_status(statuses: tuple[str, ...], condition: str = "") -> list[Any] | None:
        marks = ",".join("?" for _ in statuses)
        try:
            with store.connection() as db:
                return db.execute(
                    f"""SELECT r.status,r.current_stage,l.definition_json FROM line_runs r
                    LEFT JOIN production_lines l ON l.tenant_id=r.tenant_id AND l.id=r.line_id
                    WHERE r.tenant_id=? AND r.archived_at IS NULL AND r.status IN ({marks}){condition}""",
                    (tenant_id, *statuses),
                ).fetchall()
        except Exception:
            return None

    def at_human_gate(row: Any) -> bool:
        try:
            stages = json.loads(str(row["definition_json"] or "{}")).get("stages") or []
        except (ValueError, AttributeError):
            return False
        return any(
            isinstance(stage, dict) and stage.get("id") == row["current_stage"]
            and str(stage.get("kind") or "").startswith("gate:")
            for stage in stages
        )

    def runs_active_count(scope: dict[str, Any]) -> int | None:
        """Line runs queued or working now; not runs that only wait for a person or stand still on hold."""
        from app.services.line_holds import IDLE_HELD_RUN_SQL

        rows = runs_by_status(("queued", "running", "waiting"), f" AND NOT {IDLE_HELD_RUN_SQL}")
        if rows is None:
            return None
        return sum(1 for row in rows if not (row["status"] == "waiting" and at_human_gate(row)))

    def reviews_pending_count(scope: dict[str, Any]) -> int | None:
        """Line runs waiting for a person's review or choice."""
        rows = runs_by_status(("waiting",))
        if rows is None:
            return None
        return sum(1 for row in rows if at_human_gate(row))

    # ----------------------------------------------------------------- clock
    def local_time(scope: dict[str, Any]) -> Any:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(str(scope.get("timezone"))) if scope.get("timezone") else timezone.utc
        return datetime.fromtimestamp(clock(scope), tz=zone)

    def clock_hour(scope: dict[str, Any]) -> int:
        return int(local_time(scope).hour)

    def clock_weekday(scope: dict[str, Any]) -> int:
        """1 = Monday ... 7 = Sunday."""
        return int(local_time(scope).isoweekday())

    registry.update({
        "jobs.failed_count": failed_jobs,
        "jobs.pending_count": pending_jobs,
        "events.count": event_count,
        "line.last_run_status": line_last_run_status,
        "line.consecutive_failures": line_consecutive_failures,
        "line.seconds_since_last_success": line_seconds_since_last_success,
        "line.seconds_since_last_run": line_seconds_since_last_run,
        "line.runs_count": line_runs_count,
        "runs.active_count": runs_active_count,
        "reviews.pending_count": reviews_pending_count,
        "clock.hour": clock_hour,
        "clock.weekday": clock_weekday,
    })
    return registry


# What each built-in metric means; shown by the API so the panel and
# assistants can offer them without guessing names.
METRIC_DESCRIPTIONS: tuple[dict[str, Any], ...] = (
    {"metric": "line.last_run_status", "args": ["line_id"], "value": "text",
     "description": "Status of the line's latest run (done, failed, running, waiting, ... or never_run)."},
    {"metric": "line.consecutive_failures", "args": ["line_id"], "value": "number",
     "description": "How many of the line's latest finished runs failed in a row."},
    {"metric": "line.seconds_since_last_success", "args": ["line_id"], "value": "number",
     "description": "Seconds since the line last finished successfully (no value if it never did)."},
    {"metric": "line.seconds_since_last_run", "args": ["line_id"], "value": "number",
     "description": "Seconds since the line's latest run was started (no value if it never ran)."},
    {"metric": "line.runs_count", "args": ["line_id", "status", "window_seconds"], "value": "number",
     "description": "Runs of the line started in the window (default 24 hours), optionally with one status."},
    {"metric": "runs.active_count", "args": [], "value": "number",
     "description": "Line runs queued or working right now. Runs that stand still on hold are not counted."},
    {"metric": "reviews.pending_count", "args": [], "value": "number",
     "description": "Line runs waiting for a person's review or choice."},
    {"metric": "clock.hour", "args": ["timezone"], "value": "number",
     "description": "Current hour 0-23 in the given timezone (UTC if none)."},
    {"metric": "clock.weekday", "args": ["timezone"], "value": "number",
     "description": "Current weekday, 1 = Monday to 7 = Sunday."},
    {"metric": "jobs.failed_count", "args": ["window_seconds"], "value": "number",
     "description": "Platform jobs that failed in the window (default 24 hours)."},
    {"metric": "jobs.pending_count", "args": ["window_seconds"], "value": "number",
     "description": "Platform jobs queued or running, created in the window."},
    {"metric": "events.count", "args": ["event_type", "window_seconds"], "value": "number",
     "description": "Platform events of one type in the window."},
)


def compare_value(observed: Any, operator: str, expected: Any) -> bool | None:
    """Public form of the comparison clauses use (eq neq gt gte lt lte in).

    ``None`` means "not evaluated" (the observed value is missing).
    """
    return _compare(observed, operator, expected)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _compare(observed: Any, operator: str, expected: Any) -> bool | None:
    if operator == "eq":
        return None if observed is None else observed == expected
    if operator == "neq":
        return None if observed is None else observed != expected
    if operator == "in":
        members = expected if isinstance(expected, list) else None
        if members is None:
            return False
        return None if observed is None else any(observed == member for member in members)
    left, right = _number(observed), _number(expected)
    if right is None:
        return False
    if left is None:
        return None
    if operator == "gt":
        return left > right
    if operator == "gte":
        return left >= right
    if operator == "lt":
        return left < right
    if operator == "lte":
        return left <= right
    return None


def _changed(observed: Any, baseline: Any) -> bool | None:
    current = _number(observed)
    if current is None:
        return None
    if baseline is None:
        # No prior observation: report movement honestly instead of inventing
        # a first value that would make every first tick a trigger.
        return False
    return current != float(baseline)


def _percent_change(observed: Any, baseline: Any, threshold: Any) -> bool | None:
    current = _number(observed)
    previous = _number(baseline)
    limit = _number(threshold)
    if current is None or limit is None:
        return None
    if previous is None or previous == 0:
        return None
    change_percent = abs(current - previous) / abs(previous) * 100.0
    return change_percent > limit


__all__ = [
    "CONDITION_OPERATORS",
    "ClauseResult",
    "MAX_CLAUSES",
    "METRIC_DESCRIPTIONS",
    "STATEFUL_OPERATORS",
    "clause_key",
    "compare_value",
    "describe_clause",
    "spec_clauses",
    "unmet_clauses",
    "evaluate_conditions",
    "register_default_resolvers",
    "resolve_metrics",
    "validate_condition_spec",
]
