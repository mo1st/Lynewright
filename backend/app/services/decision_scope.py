"""What a person's decision in a production line covers.

An approval belongs to what the person was asked about and to the steps it set free. When a
run is continued or a step is run again with other inputs, or on a changed line, that is
something else: the earlier approval must not be used for it and the question is asked again.

The scope of each question is kept in the run's context under ``KEY``, as one fingerprint per
deciding stage. The functions are pure; ``Decisions`` is the part of ``ProductionLineEngine``
that applies them to its runs.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from app.services import publish_platforms
from app.services.platform_services import PlatformConflictError

KEY = "_decision_scope"
# Stages that already sent something out before the question was asked again; they are not repeated.
ALREADY_OUT = "_already_out"
_OPERATION_KINDS = frozenset({"operation", "stepped_operation", "async_operation"})
_FINISHED = frozenset({"done", "done_with_errors", "skipped"})
# Kinds of ``waiting`` an operation reports when a person decides (its images, for example).
_PERSON_WAITS = frozenset({"review", "choice"})
# They name an attempt, not content: a new value publishes the same thing under a new reference.
_REFERENCE_KEYS = frozenset({"idempotency_key", "execution_reference"})
_VARIABLE = re.compile(r"run\.vars(?:\.([A-Za-z0-9_-]+))?")
_MAX_SHOWN_CHANGES = 5


class DecisionOutdated(PlatformConflictError):
    """The approval given earlier does not cover this step any more."""


def waits_for_a_person(output: Any) -> bool:
    """Whether an operation that reported ``waiting`` waits for somebody's decision."""
    waiting = output.get("waiting") if isinstance(output, dict) else None
    return isinstance(waiting, dict) and str(waiting.get("kind") or "") in _PERSON_WAITS


def _next_review(stages: list[dict[str, Any]], position: int) -> int | None:
    return next((index for index in range(position, len(stages))
                 if stages[index].get("kind") == "gate:review"), None)


def released(stages: list[dict[str, Any]], position: int) -> list[dict[str, Any]]:
    """The stages from ``position`` on that run without anybody being asked to review again."""
    return stages[position:_next_review(stages, position)]


def fingerprint(definition: dict[str, Any], stage_id: str) -> str:
    """Identifies what a decision at ``stage_id`` sets free, and who may take that decision."""
    stages = definition["stages"]
    position = next(index for index, stage in enumerate(stages) if str(stage["id"]) == stage_id) + 1
    body = json.dumps({
        "after": released(stages, position), "review_follows": _next_review(stages, position) is not None,
        "review_by": str(definition.get("review_by") or "dashboard"),
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def with_question(context: dict[str, Any], definition: dict[str, Any], stage_id: str) -> dict[str, Any]:
    """The run context once ``stage_id`` asks a person: remembers what the answer will be about."""
    known = context.get(KEY) if isinstance(context.get(KEY), dict) else {}
    return {**context, KEY: {**known, stage_id: fingerprint(definition, stage_id)}}


def recorded(context: dict[str, Any], stage_id: str) -> str:
    known = context.get(KEY)
    return str(known.get(stage_id) or "") if isinstance(known, dict) else ""


def governing(stages: list[dict[str, Any]], position: int, deciders: set[str]) -> int | None:
    """The position of the decision that lets the stage at ``position`` run.

    The latest review before it; without a review, the latest other decision
    (a choice, or an operation in ``deciders`` that waited for a person).
    """
    other = None
    for index in range(position - 1, -1, -1):
        kind = str(stages[index].get("kind") or "")
        if kind == "gate:review":
            return index
        if other is None and (kind.startswith("gate:") or str(stages[index]["id"]) in deciders):
            other = index
    return other


def _without_references(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_references(item) for key, item in value.items() if key not in _REFERENCE_KEYS}
    if isinstance(value, list):
        return [_without_references(item) for item in value]
    return value


def changed_inputs(before: dict[str, Any], after: dict[str, Any], stages: list[dict[str, Any]]) -> list[str]:
    """Names of the run variables that differ and that one of ``stages`` reads."""
    different = [name for name in {**before, **after}
                 if (name in before) != (name in after) or before.get(name) != after.get(name)]
    if not different:
        return []
    text = json.dumps(_without_references(stages), ensure_ascii=False)
    used = {match.group(1) for match in _VARIABLE.finditer(text)}
    if "review.feedback" in text:
        used.add("review_feedback")
    # A bare ``run.vars`` hands over every variable.
    return different if None in used else [name for name in different if name in used]


def reason(inputs: list[str], *, steps_changed: bool) -> str:
    """Why the earlier decision was not reused, for a person."""
    parts = []
    if inputs:
        more = len(inputs) - _MAX_SHOWN_CHANGES
        parts.append("the inputs changed (" + ", ".join(name.replace("_", " ") for name in inputs[:_MAX_SHOWN_CHANGES])
                     + (f" and {more} more" if more > 0 else "") + ")")
    if steps_changed:
        parts.append("the steps after it changed")
    return " and ".join(parts)


def change_summary(inputs: list[str], variables: dict[str, Any], *, steps_changed: bool) -> str:
    """What is different now, for the message that asks again. Values only when they are short plain text."""
    lines = []
    for name in inputs[:_MAX_SHOWN_CHANGES]:
        value = variables.get(name)
        shown = " ".join(str(value).split())[:200] if isinstance(value, (str, int, float)) else ""
        lines.append(f"• {name.replace('_', ' ')}: {shown}" if shown else f"• {name.replace('_', ' ')}")
    if len(inputs) > _MAX_SHOWN_CHANGES:
        lines.append(f"• and {len(inputs) - _MAX_SHOWN_CHANGES} more inputs")
    if steps_changed:
        lines.append("• the steps after this decision")
    return "\n".join(lines)


class Decisions:
    """The engine's side: which decision a stage depends on, and when it must be asked again."""

    def _deciders(self, run: dict[str, Any], context: dict[str, Any]) -> set[str]:
        """Stages of this run where a person decided or was asked to, besides the gates."""
        known = context.get(KEY)
        return {*(known if isinstance(known, dict) else {}),
                *(str(event["stage_id"]) for event in run["timeline"]
                  if event["type"] == "stage.waiting" and waits_for_a_person(event["detail"]))}

    def _reaches_outside(self, stage: dict[str, Any], project_id: str) -> bool:
        """Whether this stage may send or change something outside Lynewright. Unknown counts as yes."""
        if stage.get("kind") not in {*_OPERATION_KINDS, "for_each"}:
            return False
        contract, operation = str(stage.get("contract") or ""), str(stage.get("operation") or "")
        if publish_platforms.stage_services(stage) or operation.startswith("publish"):
            return True
        risky = {"DESTRUCTIVE", "MONEY_MOVING", "SECURITY_SENSITIVE"}
        try:
            from app.services.line_engine import _operation_directory

            declared = _operation_directory().get((contract, operation))
            if declared is not None:
                return declared.get("requires_review_gate") is True or str(declared.get("risk_class") or "") in risky
            # A connected tool that writes may send anything to anybody.
            return self._connected_operation(stage, project_id).get("read_only") is not True
        except Exception:
            return True

    def _seen_before_it_counts(self, stages: list[dict[str, Any]], position: int, project_id: str) -> bool:
        """A later review shows the result before anything from ``position`` on leaves Lynewright."""
        coming = released(stages, position)
        return (position + len(coming) < len(stages)
                and not any(self._reaches_outside(stage, project_id) for stage in coming))

    def _decision_to_repeat(
        self, run: dict[str, Any], earlier: dict[str, Any], line: dict[str, Any], *, position: int,
        variables: dict[str, Any], project_id: str, earlier_definition: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """The decision that must be taken again before ``line`` goes on at ``position``, or None.

        ``earlier_definition`` is what the run was started with, or None when that is no longer known.
        Also returns the scopes to remember in the new run.
        """
        definition = line["definition"]
        stages = definition["stages"]
        known = earlier.get(KEY)
        scope = dict(known) if isinstance(known, dict) else {}
        index = governing(stages, position, self._deciders(run, earlier))
        if index is None:
            return None, scope
        decision_id = str(stages[index]["id"])
        covers = fingerprint(definition, decision_id)
        if scope.get(decision_id):
            steps_changed = scope[decision_id] != covers
        else:
            steps_changed = (earlier_definition is None
                             or fingerprint(earlier_definition, decision_id) != covers)
        inputs = changed_inputs(
            earlier.get("vars") or {}, variables, [stages[index], *released(stages, position)])
        if not steps_changed:
            scope[decision_id] = covers
        if not (inputs or steps_changed) or self._seen_before_it_counts(stages, position, project_id):
            return None, scope
        return {"stage_id": decision_id, "reason": reason(inputs, steps_changed=steps_changed),
                "summary": change_summary(inputs, variables, steps_changed=steps_changed)}, scope

    def _asked(self, run: dict[str, Any], stage_id: str, output: Any) -> dict[str, Any] | None:
        """The run context once an operation waits for a person, or None when it waits for something else."""
        if not waits_for_a_person(output):
            return None
        definition = self.db.get_line(str(run["line_id"]))["definition"]
        if all(str(stage["id"]) != stage_id for stage in definition["stages"]):
            return None
        return with_question(run["context"], definition, stage_id)

    def _require_current_decision(self, row: sqlite3.Row | dict[str, Any], stage_id: str) -> None:
        """Refuse a stage whose approval was given before the line was changed. Takes a stored run or a loaded one."""
        if isinstance(row, dict) and not any(
            item["status"] in _FINISHED and item["stage_id"] != stage_id for item in row["stages"]
        ):
            return  # no other step is finished, so nothing was approved
        with self.db._connection() as db:
            current = db.execute("SELECT version FROM production_lines WHERE tenant_id=? AND id=?",
                                 (self.tenant_id, str(row["line_id"]))).fetchone()
        if current is None or int(current["version"]) == int(row["line_version"] or 0):
            return
        definition = self.db.get_line(str(row["line_id"]))["definition"]
        stages = definition["stages"]
        position = next((index for index, stage in enumerate(stages) if str(stage["id"]) == stage_id), None)
        if position is None:
            return
        run = row if isinstance(row, dict) else self.get_run(str(row["id"]))
        index = governing(stages, position, self._deciders(run, run["context"]))
        if index is None:
            return
        decision_id = str(stages[index]["id"])
        if (recorded(run["context"], decision_id) == fingerprint(definition, decision_id)
                or self._seen_before_it_counts(stages, position, str(row["project_id"] or ""))):
            return
        raise DecisionOutdated(
            "This line was changed after the approval, so that approval does not cover this step any more. "
            "Nothing was started. Restart the run, or continue it as a new run on the line as it is now: "
            "the approval is asked again first.")

    def _ask_later_decisions_again(self, run: dict[str, Any], stage_id: str, *, actor_id: str = "") -> None:
        """``stage_id`` makes new results: later approvals that still have to release something are asked again."""
        stages = {str(stage["id"]): stage for stage in self.db.get_line(str(run["line_id"]))["definition"]["stages"]}
        ids = list(stages)
        if stage_id not in ids:
            return
        finished = {item["stage_id"] for item in run["stages"] if item["status"] in _FINISHED}
        context = run["context"]
        deciders = self._deciders(run, context)
        decisions = [item for item in ids[ids.index(stage_id) + 1:]
                     if item in finished and (str(stages[item]["kind"]).startswith("gate:") or item in deciders)]
        if not decisions or all(item in finished for item in ids[ids.index(decisions[0]):]):
            return
        reruns, notes = dict(context.get("review_reruns") or {}), dict(context.get("review_last_change") or {})
        for item in decisions:
            self._stage_update(str(run["id"]), item, status="queued", output={}, error="")
            reruns[item] = int(reruns.get(item, 0) or 0) + 1
            notes[item] = {"summary": "• some results before this decision were made again"}
            self._event(str(run["id"]), "stage.asks_again", stage_id=item,
                        detail={"reason": "earlier results are made again"}, actor_id=actor_id)
        out = [item for item in ids[ids.index(decisions[0]) + 1:]
               if item in finished and self._reaches_outside(stages[item], str(run["project_id"]))]
        self._set_run(str(run["id"]), context={
            **context, "review_reruns": reruns, "review_last_change": notes, ALREADY_OUT: out,
            "stages": {key: value for key, value in (context.get("stages") or {}).items() if key not in decisions},
        })


__all__ = [
    "ALREADY_OUT", "DecisionOutdated", "Decisions", "KEY", "change_summary", "changed_inputs", "fingerprint",
    "governing", "reason", "recorded", "released", "waits_for_a_person", "with_question",
]
