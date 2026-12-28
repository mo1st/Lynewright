"""Explicit, approval-bound line promotion and superseded-review hygiene.

Two problems this solves:

* "a better line exists, but the scheduled trigger still runs the old one":
  ``prepare`` builds a read-only plan with a ``plan_hash``; ``apply`` re-points
  one automation's ``action.line_id`` (and nothing else) only with a human
  approval bound to that exact hash, and records ``line.promotion.applied``.
  ``mode="rollback"`` restores the old target recorded in the last applied
  event through the same flow (``line.promotion.rolled_back``).
* "an obsolete video sits at a publication gate": ``list_superseded`` is a
  read-only report, and ``close_superseded`` REJECTS (never approves) only gates
  that are in the current superseded list, with a fixed reason, and records
  ``review.superseded.closed``. A gate on a ``review_by: telegram`` line closed
  with the owner's Telegram approval goes through the Telegram bot's own reject
  path (``ProductionLineEngine.continue_run`` with ``decision_source="telegram"``);
  every other gate goes through the caller-supplied ``reviews.decide`` path.

Nothing here decides a real review or changes an automation without a bound
human approval; every lookup error fails closed.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable, Iterable

from app.services.platform_services import (
    EventService,
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformOperationError,
    PlatformStore,
    PlatformValidationError,
)
from app.services.tenant_schema import DEFAULT_TENANT_ID

PLAN_SCHEMA = "lw.line-promotion/1"
EVENT_PROMOTION_APPLIED = "line.promotion.applied"
EVENT_PROMOTION_ROLLED_BACK = "line.promotion.rolled_back"
EVENT_REVIEW_CLOSED = "review.superseded.closed"
SUPERSEDED_REASON = "superseded: closed by line promotion hygiene"
STALE_AFTER_SECONDS = 72 * 3600
MAX_CLOSE_IDS = 100
MODES = ("promote", "rollback")

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_PUBLISH_RE = re.compile(r"publish", re.IGNORECASE)
# A run that reached the end of its stages is "completed". The engine marks it
# done_with_errors (not done) when a for_each stage finished with some items
# failed, e.g. a skipped bad source page; the run still ran (and published).
_COMPLETED_STATUSES = ("done", "done_with_errors")
_NEWER_STATUSES = frozenset({*_COMPLETED_STATUSES, "waiting"})
_NAME_SEPARATOR = " — "  # " — ", as used in line names


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def line_fingerprint(line: dict[str, Any]) -> str:
    """Same fields as assistant_tools._line_fingerprint (automation.activate)."""
    return canonical_hash({
        "id": str(line.get("id") or ""),
        "project_id": str(line.get("project_id") or ""),
        "name": str(line.get("name") or ""),
        "version": int(line.get("version") or 0),
        "definition": line.get("definition") if isinstance(line.get("definition"), dict) else {},
    })


def name_prefix(name: str) -> str:
    """Line purpose: the name up to the first " — " (the whole name if absent)."""
    text = str(name or "").strip()
    return text.split(_NAME_SEPARATOR, 1)[0].strip()


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def image_digests(definition: Any) -> list[str]:
    return sorted({match for text in _strings(definition) for match in _DIGEST_RE.findall(text)})


def _stages(definition: Any) -> list[dict[str, Any]]:
    stages = definition.get("stages") if isinstance(definition, dict) else None
    return [stage for stage in stages if isinstance(stage, dict)] if isinstance(stages, list) else []


def _is_publish_stage(stage: dict[str, Any]) -> bool:
    fields = (stage.get("id"), stage.get("operation"), stage.get("operation_id"), stage.get("contract"))
    return any(isinstance(value, str) and _PUBLISH_RE.search(value) for value in fields)


def publication_stages(definition: Any, *, after_stage: str | None = None) -> list[str]:
    """Publish stages in the line, or only those after ``after_stage``."""
    stages = _stages(definition)
    if after_stage is not None:
        index = next((i for i, stage in enumerate(stages) if str(stage.get("id") or "") == after_stage), None)
        if index is None:
            # Unknown gate position: assume the worst for a safety flag.
            return [str(stage.get("id") or "") for stage in stages if _is_publish_stage(stage)]
        stages = stages[index + 1:]
    return [str(stage.get("id") or "") for stage in stages if _is_publish_stage(stage)]


def _automation_config(automation: dict[str, Any]) -> dict[str, Any]:
    """Every automation field promotion must not change; part of the plan hash."""
    config = {key: automation.get(key) for key in (
        "id", "project_id", "name", "enabled", "trigger_type", "trigger_config",
        "objective_template", "objective_title", "notification_policy", "cooldown_seconds", "action",
    )}
    if automation.get("guard"):
        # Only present when set, so plans of automations without a guard hash as before.
        config["guard"] = automation["guard"]
    return config


def _supersede_telegram_prompt(tenant_id: str, project_id: str, run_id: str, stage_id: str) -> None:
    """Best-effort: retire the open Telegram review message of a closed gate.

    A later tap on it is already refused by the engine (the stage no longer
    waits); this only marks the prompt superseded, like an edited review.
    """
    try:
        from contextlib import closing

        from app.services import choice_channel

        live = ("sending", "open", "delivering")
        with closing(choice_channel._db()) as db:
            rows = db.execute(
                "SELECT id FROM choice_sessions WHERE tenant_id=? AND project_id=? AND set_key=? "
                "AND status IN (" + ",".join("?" for _ in live) + ")",
                (tenant_id, project_id, f"production-line-review:{run_id}:{stage_id}", *live),
            ).fetchall()
        for row in rows:
            choice_channel.supersede(str(row[0]))
    except Exception:  # the rejection already stands
        return


class LinePromotionService:
    def __init__(
        self, store: PlatformStore | None = None, *, tenant_id: str = DEFAULT_TENANT_ID,
        now: Callable[[], float] = time.time,
    ) -> None:
        from app.services.line_engine import ProductionLineEngine
        from app.services.operator_automation import OperatorAutomationService

        self.store = store or PlatformStore()
        self.tenant_id = tenant_id
        self.now = now
        self.events = EventService(self.store, tenant_id=tenant_id)
        self.engine = ProductionLineEngine(self.store, tenant_id=tenant_id)
        self.automations = OperatorAutomationService(
            self.store, tenant_id=tenant_id, events=self.events, metric_resolvers={},
        )

    # ----------------------------------------------------------- promotion

    def _automation(self, project_id: str, automation_id: str) -> dict[str, Any]:
        automation = self.automations.get(str(automation_id or ""))
        if str(automation.get("project_id") or "") != project_id:
            raise PlatformNotFoundError("Operator automation not found in this project.")
        action = automation.get("action")
        if not isinstance(action, dict) or not str(action.get("line_id") or "").strip():
            raise PlatformValidationError("This automation does not run a production line.")
        return automation

    def _line_summary(self, line: dict[str, Any]) -> dict[str, Any]:
        definition = line.get("definition") if isinstance(line.get("definition"), dict) else {}
        return {
            "line_id": line["id"], "name": line["name"], "project_id": line["project_id"],
            "version": int(line["version"]), "enabled": bool(line["enabled"]),
            "updated_at": float(line["updated_at"]), "line_fingerprint": line_fingerprint(line),
            "image_digests": image_digests(definition),
            "publication_stages": publication_stages(definition),
        }

    def last_applied_event(self, project_id: str, automation_id: str) -> dict[str, Any] | None:
        with self.store.connection() as db:
            rows = db.execute(
                """SELECT id, payload_json FROM platform_events
                   WHERE tenant_id=? AND project_id=? AND event_type=? ORDER BY rowid DESC LIMIT 200""",
                (self.tenant_id, project_id, EVENT_PROMOTION_APPLIED),
            ).fetchall()
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("automation_id") == automation_id:
                return {"id": str(row["id"]), **payload}
        return None

    def prepare(
        self, project_id: str, automation_id: str, target_line_id: str | None = None, *, mode: str = "promote",
    ) -> dict[str, Any]:
        """Read-only plan. Its ``plan_hash`` binds the approval to this exact state."""
        if mode not in MODES:
            raise PlatformValidationError("mode must be promote or rollback.")
        automation = self._automation(project_id, automation_id)
        current_line_id = str(automation["action"]["line_id"])
        rollback_of = None
        if mode == "rollback":
            event = self.last_applied_event(project_id, automation["id"])
            if event is None:
                raise PlatformConflictError("No applied promotion is recorded for this automation; nothing to roll back.")
            if str(event.get("new_line_id") or "") != current_line_id:
                raise PlatformConflictError(
                    "The automation no longer targets the line set by the last promotion; nothing to roll back."
                )
            target = str(event.get("old_line_id") or "")
            rollback_of = event["id"]
        else:
            target = str(target_line_id or "").strip()
        if not target or len(target) > 160:
            raise PlatformValidationError("A target line id is required.")
        if target == current_line_id:
            raise PlatformConflictError("The automation already targets this line.")
        try:
            current = self._line_summary(self.engine.db.get_line(current_line_id))
        except PlatformNotFoundError:
            current = {"line_id": current_line_id, "missing": True}
        candidate_line = self.engine.db.get_line(target)
        # Same visibility rule as lines.get / lines.delete: a line with an empty project_id
        # is shared and usable in every project; a line of another project is not.
        if str(candidate_line.get("project_id") or "") not in {"", project_id}:
            raise PlatformNotFoundError("Candidate line was not found in this project.")
        if not candidate_line["enabled"]:
            raise PlatformValidationError("The candidate line is disabled. Enable it first with automation.activate.")
        candidate = self._line_summary(candidate_line)
        completed = self._completed_runs(project_id, line_id=target, limit=1)
        candidate["has_completed_run"] = bool(completed)
        warnings: list[dict[str, str]] = []
        if not completed:
            warnings.append({"code": "candidate_never_completed",
                             "message": "The candidate line has never completed a run."})
        # The executor's approved-image list is only readable live from the
        # executor (a network call); the api settings do not hold it.
        warnings.append({"code": "image_allowlist_unverified",
                         "message": "Candidate image digests were not checked against the executor allowed list (not readable from settings)."})
        if candidate["publication_stages"]:
            warnings.append({"code": "candidate_publishes",
                             "message": "The candidate line contains publication stages: " + ", ".join(candidate["publication_stages"])})
        plan = {
            "schema": PLAN_SCHEMA, "mode": mode, "project_id": project_id,
            "automation_id": automation["id"], "automation_name": automation["name"],
            "automation": _automation_config(automation),
            "current_target": current, "candidate": candidate,
            "change": {"field": "action.line_id", "old": current_line_id, "new": target},
            "rollback_of_event_id": rollback_of, "warnings": warnings,
        }
        return {**plan, "plan_hash": canonical_hash(plan)}

    @staticmethod
    def approval_subject(project_id: str, automation_id: str, plan_hash: str) -> dict[str, str]:
        return {"project_id": project_id, "automation_id": automation_id, "plan_hash": plan_hash}

    @staticmethod
    def _require_approval(approval: dict[str, Any] | None, subject: dict[str, Any], project_id: str) -> dict[str, Any]:
        if not isinstance(approval, dict) or approval.get("decision") != "approve":
            raise PlatformOperationError(
                "A human approval through MCP elicitation or the linked Telegram reviewer is required."
            )
        if approval.get("approval_subject") != subject or approval.get("approval_project_id") != project_id:
            raise PlatformConflictError("The approval does not match this exact plan. Prepare it again and request approval.")
        return approval

    def _raw_automation(self, automation_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            row = db.execute(
                "SELECT * FROM operator_automations WHERE id=? AND tenant_id=?", (automation_id, self.tenant_id),
            ).fetchone()
        if row is None:
            raise PlatformNotFoundError("Operator automation not found.")
        return dict(row)

    def apply(
        self, project_id: str, automation_id: str, plan_hash: str, approval: dict[str, Any] | None, *,
        mode: str = "promote", target_line_id: str | None = None,
    ) -> dict[str, Any]:
        """Re-point ``action.line_id`` only, after re-checking the approved hash."""
        subject = self.approval_subject(project_id, automation_id, str(plan_hash or ""))
        approval = self._require_approval(approval, subject, project_id)
        plan = self.prepare(project_id, automation_id, target_line_id, mode=mode)
        if plan["plan_hash"] != plan_hash:
            raise PlatformConflictError("The automation or the candidate line changed since the plan. Prepare it again.")
        old_line_id, new_line_id = plan["change"]["old"], plan["change"]["new"]
        before = self._raw_automation(automation_id)
        old_action = json.loads(before["action_json"])
        new_action = {**old_action, "line_id": new_line_id}
        self.automations.update(automation_id, {"action": new_action})
        after = self._raw_automation(automation_id)
        unchanged = all(after[key] == before[key] for key in before if key not in {"action_json", "updated_at"})
        if not unchanged or json.loads(after["action_json"]) != new_action:
            self._restore(automation_id, before)
            raise PlatformOperationError("The automation changed more than action.line_id; the change was reverted.")
        event_type = EVENT_PROMOTION_ROLLED_BACK if mode == "rollback" else EVENT_PROMOTION_APPLIED
        try:
            event = self.events.publish({"type": event_type, "project_id": project_id, "payload": {
                "automation_id": automation_id, "old_line_id": old_line_id, "new_line_id": new_line_id,
                "plan_hash": plan_hash, "mode": mode, "rollback_of_event_id": plan.get("rollback_of_event_id"),
                "approved_by": str(approval.get("approved_by") or ""),
                "approval_action_id": str(approval.get("action_id") or ""),
            }})
        except Exception as exc:
            self._restore(automation_id, before)
            raise PlatformOperationError("The audit event could not be recorded; the change was reverted.") from exc
        return {
            "status": "rolled_back" if mode == "rollback" else "applied",
            "automation_id": automation_id, "old_line_id": old_line_id, "new_line_id": new_line_id,
            "plan_hash": plan_hash, "event_id": event["id"], "run_started": False,
        }

    def _restore(self, automation_id: str, before: dict[str, Any]) -> None:
        with self.store.connection() as db, db:
            db.execute(
                "UPDATE operator_automations SET action_json=? WHERE id=? AND tenant_id=?",
                (before["action_json"], automation_id, self.tenant_id),
            )

    # ------------------------------------------------------ review hygiene

    def _targets(self, project_id: str) -> dict[str, list[str]]:
        targets: dict[str, list[str]] = {}
        for automation in self.automations.list(project_id=project_id):
            action = automation.get("action")
            if automation.get("enabled") and isinstance(action, dict) and action.get("line_id"):
                targets.setdefault(str(action["line_id"]), []).append(str(automation["id"]))
        return targets

    def _run_automations(self, project_id: str) -> dict[str, str]:
        with self.store.connection() as db:
            self.automations.ensure_schema(db)
            rows = db.execute(
                """SELECT f.automation_id, f.request_id FROM operator_automation_firings f
                   JOIN operator_automations a ON a.id=f.automation_id AND a.tenant_id=f.tenant_id
                   WHERE f.tenant_id=? AND a.project_id=? AND f.reason='line_action' AND f.request_id<>''""",
                (self.tenant_id, project_id),
            ).fetchall()
        return {str(row["request_id"]): str(row["automation_id"]) for row in rows}

    def _completed_runs(self, project_id: str, *, line_id: str | None = None, limit: int) -> list[dict[str, Any]]:
        """Newest runs that finished all stages (done or done_with_errors), at most ``limit``, without outputs."""
        runs = [
            run for status in _COMPLETED_STATUSES
            for run in self.engine.list_run_heads(line_id=line_id, project_id=project_id, status=status, limit=limit)
        ]
        runs.sort(key=lambda run: float(run["created_at"]), reverse=True)
        return runs[:limit]

    def _waiting_gates(self, project_id: str) -> list[dict[str, Any]]:
        gates = []
        kinds: dict[str, dict[str, str]] = {}  # Per line only its stage kinds, not its definition.
        for run_id in self.engine.list_run_ids(project_id=project_id, status="waiting", limit=500):
            run = self.engine.get_run(run_id)  # One at a time: all of them together are tens of megabytes.
            if not run["current_stage"]:
                continue
            line_id = str(run["line_id"])
            if line_id not in kinds:
                kinds[line_id] = {str(stage["id"]): str(stage["kind"]) for stage in _stages(self.engine.db.get_line(line_id)["definition"])}
            stage_run = next((item for item in run["stages"] if item["stage_id"] == run["current_stage"]), {})
            output = stage_run.get("output", {}) if isinstance(stage_run, dict) else {}
            waiting = output.get("waiting", {}) if isinstance(output, dict) else {}
            if (kinds[line_id].get(run["current_stage"]) == "gate:review"
                    or (isinstance(waiting, dict) and waiting.get("kind") == "review")):
                gates.append({key: run[key] for key in ("id", "line_id", "status", "current_stage", "created_at", "updated_at")})
        return gates

    def list_superseded(self, project_id: str) -> dict[str, Any]:
        """Read-only. Never decides anything."""
        now = float(self.now())
        targets = self._targets(project_id)
        run_automation = self._run_automations(project_id)
        names = self.engine.db.line_names()
        publishes: dict[tuple[str, str], bool] = {}  # The answer per gate position, never the definitions.

        def can_publish(line_id: str, stage_id: str) -> bool:
            if (line_id, stage_id) not in publishes:
                try:
                    definition = self.engine.db.get_line(line_id)["definition"]
                except PlatformNotFoundError:
                    definition = {}
                publishes[line_id, stage_id] = bool(publication_stages(definition, after_stage=stage_id))
            return publishes[line_id, stage_id]

        def purposes(run: dict[str, Any]) -> set[str]:
            keys = set()
            prefix = name_prefix(names.get(run["line_id"], ""))
            if prefix:
                keys.add("name:" + prefix)
            automation_id = run_automation.get(run["id"])
            if automation_id:
                keys.add("automation:" + automation_id)
            return keys

        gates = self._waiting_gates(project_id)
        candidates = gates + self._completed_runs(project_id, limit=500)
        superseded, kept = [], []
        for run in gates:
            age = max(0.0, now - float(run["created_at"]))
            mine = purposes(run)
            newer = sorted(
                other["id"] for other in candidates
                if other["id"] != run["id"] and other["status"] in _NEWER_STATUSES
                and float(other["created_at"]) > float(run["created_at"]) and purposes(other) & mine
            )
            reasons = []
            if newer:
                reasons.append("newer_run_same_purpose")
            if age > STALE_AFTER_SECONDS:
                reasons.append("older_than_72h")
            is_target = run["line_id"] in targets
            entry = {
                "run_id": run["id"], "stage_id": run["current_stage"], "line_id": run["line_id"],
                "line_name": names.get(run["line_id"], ""), "created_at": float(run["created_at"]),
                "waiting_since": float(run["updated_at"]), "age_hours": round(age / 3600, 1),
                "is_automation_target": is_target,
                "publication_capable": can_publish(run["line_id"], run["current_stage"]),
                "newer_run_ids": newer[:10], "reasons": reasons,
            }
            (superseded if (not is_target and reasons) else kept).append(entry)
        target_prefixes = {name_prefix(names[line_id]) for line_id in targets if line_id in names}
        old_lines = [
            {"line_id": line["id"], "name": line["name"], "version": int(line["version"])}
            for line in self.engine.db.list_line_summaries(project_id=project_id)
            if line["enabled"] and line["id"] not in targets and name_prefix(line["name"]) in target_prefixes
        ]
        superseded.sort(key=lambda item: item["created_at"])
        return {
            "project_id": project_id, "generated_at": now, "rule": (
                "A waiting gate is superseded when its line is not an enabled automation target and a newer done "
                "(including done_with_errors) or waiting run exists for the same purpose (line name prefix up to ' — ', or the same automation), "
                "or the run is older than 72 h."
            ),
            "automation_targets": sorted(targets),
            "superseded": superseded, "not_superseded": kept,
            "old_line_candidates": old_lines,
            "advisory": "old_line_candidates are for the owner to decide; this tool never disables a line.",
        }

    def close_subject(self, project_id: str, review_ids: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Validate the selection against the CURRENT superseded list and hash it."""
        if not isinstance(review_ids, list) or not review_ids:
            raise PlatformValidationError("review_ids must be a non-empty list of run ids.")
        if len(review_ids) > MAX_CLOSE_IDS:
            raise PlatformValidationError(f"At most {MAX_CLOSE_IDS} reviews can be closed at once.")
        ids = sorted({str(item or "").strip() for item in review_ids})
        if "" in ids:
            raise PlatformValidationError("review_ids must not contain empty ids.")
        current = {item["run_id"]: item for item in self.list_superseded(project_id)["superseded"]}
        outside = [item for item in ids if item not in current]
        if outside:
            raise PlatformConflictError(
                "These reviews are not in the current superseded list and are refused: " + ", ".join(outside)
            )
        gates = [current[item] for item in ids]
        selection = [{"run_id": gate["run_id"], "stage_id": gate["stage_id"], "waiting_since": gate["waiting_since"]}
                     for gate in gates]
        subject = {"project_id": project_id, "review_ids": ids, "selection_hash": canonical_hash(selection)}
        return subject, gates

    def _telegram_gate(self, gate: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Refuse unless the run still waits at the listed Telegram review gate.

        Read-only; uses the engine's read methods and leaves its policy untouched.
        Only ``gate:review`` stages have a Telegram decision path (the bot's
        Approve/Reject buttons), so a waiting operation review is refused.
        """
        run = self.engine.get_run(gate["run_id"])
        if run["status"] != "waiting" or not run["current_stage"]:
            raise PlatformConflictError(f"Run {gate['run_id']} is not waiting for a review decision.")
        if run["current_stage"] != gate["stage_id"]:
            raise PlatformConflictError(
                f"Run {gate['run_id']} moved on from the listed review stage {gate['stage_id']}."
            )
        line = self.engine.db.get_line(str(run["line_id"]))
        if str(line["definition"].get("review_by", "dashboard")) != "telegram":
            raise PlatformConflictError(f"Run {gate['run_id']} is not on a Telegram-reviewed line.")
        stage = self.engine._stage(run["id"], run["current_stage"])
        if stage.get("kind") != "gate:review":
            stage_run = next((item for item in run["stages"] if item["stage_id"] == run["current_stage"]), {})
            output = stage_run.get("output", {}) if isinstance(stage_run, dict) else {}
            waiting = output.get("waiting", {}) if isinstance(output, dict) else {}
            if isinstance(waiting, dict) and waiting.get("kind") == "review":
                raise PlatformConflictError(
                    f"Run {gate['run_id']} waits at an operation review, which has no Telegram decision path; "
                    "decide it in the dashboard."
                )
            raise PlatformConflictError(f"Run {gate['run_id']} is not waiting for a review decision.")
        if stage.get("item_review"):
            # A per-item gate continues with the approved items even when all
            # are refused, so a Reject there does not end the run: never use it.
            raise PlatformConflictError(
                f"Run {gate['run_id']} waits at a per-item review gate, which a rejection does not end; "
                "decide it in Telegram or the dashboard."
            )
        return run, stage

    def _telegram_reject(self, gate: dict[str, Any], approval: dict[str, Any]) -> dict[str, Any]:
        """Reject one Telegram review gate exactly as the bot's Reject button does.

        Mirrors ``choice_channel._invoke_submit`` for a ``telegram_review``
        session: ``ProductionLineEngine.continue_run`` with ``value={"choice":
        <Reject key>}`` and ``decision_source="telegram"``. The Reject key is the
        one ``ProductionLineEngine._send_telegram_review`` sends for a whole-gate
        review, constant here (``approved: False``), so this path can never approve.
        """
        run, _stage = self._telegram_gate(gate)
        approved_by = str(approval.get("approved_by") or "")
        if not approved_by.startswith("telegram:") or approval.get("decision") != "approve":
            raise PlatformOperationError("Only an owner's Telegram approval can close a Telegram review gate.")
        # Top-level keys carry no "approved"/"items", so an on_reject: redo gate
        # is rejected (not redone), exactly like the bot's Reject button.
        result = self.engine.continue_run(
            run["id"],
            value={"choice": {"approved": False}, "reason": SUPERSEDED_REASON, "closed_by": "reviews.close_superseded",
                   "approval_action_id": str(approval.get("action_id") or "")},
            actor_id=approved_by, decision_source="telegram",
        )
        if result.get("status") != "rejected":
            raise PlatformOperationError(f"Run {run['id']} was not rejected (status {result.get('status')}).")
        _supersede_telegram_prompt(self.tenant_id, str(run["project_id"]), str(run["id"]), str(gate["stage_id"]))
        return {"decision": "reject", "run": {"id": result["id"], "status": result["status"]}}

    def close_superseded(
        self, project_id: str, review_ids: Any, approval: dict[str, Any] | None, *,
        decide: Callable[[dict[str, Any]], dict[str, Any]],
        precheck: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Reject each approved superseded gate. Never approves anything."""
        subject, gates = self.close_subject(project_id, review_ids)
        approval = self._require_approval(approval, subject, project_id)
        source = "telegram" if str(approval.get("approved_by") or "").startswith("telegram:") else "assistant"

        def telegram_close(gate: dict[str, Any]) -> bool:
            # The owner's Telegram approval of a close, for a gate on a
            # review_by: telegram line, is a Telegram decision.
            if source != "telegram":
                return False
            line = self.engine.db.get_line(str(self.engine.get_run(gate["run_id"])["line_id"]))
            return str(line["definition"].get("review_by", "dashboard")) == "telegram"

        def default_check(gate: dict[str, Any]) -> None:
            # Same two policy checks reviews.decide meets: the line must allow
            # assistant review, and the gate must accept this decision source.
            # A Telegram close of a Telegram gate skips only the assistant-review
            # policy (which refuses every Telegram line) and is checked like a
            # Telegram tap instead: still waiting, at the listed gate:review stage.
            if telegram_close(gate):
                self._telegram_gate(gate)
                return
            run = self.engine.assert_assistant_review_allowed(gate["run_id"])
            policy = str(self.engine.db.get_line(run["line_id"])["definition"].get("review_by", "dashboard"))
            allowed = {"dashboard_or_assistant": {"dashboard", "assistant"}, "telegram": {"telegram"}}.get(policy, {"dashboard"})
            if source not in allowed:
                raise PlatformConflictError(
                    f"Run {gate['run_id']} can only be decided through its configured review channel ({policy})."
                )

        check = precheck or default_check
        for gate in gates:
            check(gate)  # all-or-nothing: refuse before any decision
        closed: list[dict[str, Any]] = []
        for gate in gates:
            try:
                result = self._telegram_reject(gate, approval) if telegram_close(gate) else decide(gate)
                if str(result.get("decision") or "") != "reject":
                    raise PlatformOperationError("The review path did not record a rejection.")
                event = self.events.publish({"type": EVENT_REVIEW_CLOSED, "project_id": project_id, "payload": {
                    "run_id": gate["run_id"], "stage_id": gate["stage_id"], "line_id": gate["line_id"],
                    "decision": "reject", "reason": SUPERSEDED_REASON,
                    "publication_capable": gate["publication_capable"],
                    "approved_by": str(approval.get("approved_by") or ""),
                    "approval_action_id": str(approval.get("action_id") or ""),
                    "selection_hash": subject["selection_hash"],
                }})
            except Exception as exc:
                return {"status": "partial", "closed": closed,
                        "failed": {"run_id": gate["run_id"], "error": f"{type(exc).__name__}: {str(exc)[:300]}"},
                        "not_attempted": [item["run_id"] for item in gates[len(closed) + 1:]]}
            closed.append({"run_id": gate["run_id"], "stage_id": gate["stage_id"], "decision": "reject",
                           "event_id": event["id"]})
        return {"status": "closed", "closed": closed, "reason": SUPERSEDED_REASON, "approved_anything": False}


__all__ = [
    "EVENT_PROMOTION_APPLIED", "EVENT_PROMOTION_ROLLED_BACK", "EVENT_REVIEW_CLOSED",
    "LinePromotionService", "SUPERSEDED_REASON", "canonical_hash", "image_digests",
    "line_fingerprint", "name_prefix", "publication_stages",
]
