"""Plain wording for the messages a person gets in chat: approval requests and failures.

Every approval message answers the same questions in the same order: what is asked, why, what
changes, what happens after Approve and after Refuse. The facts come from the stored state the
decision is bound to. The one part written by an assistant, the reason, is always marked as such.

Nothing here decides anything. If a text cannot be built from exactly the state being approved,
the builders raise and the caller keeps its complete technical text.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from app.services.json_edits import canonical, changes as field_changes, same, split_path

# Telegram allows 4096 UTF-16 units per message; the rest is room for the settled header.
MAX_APPROVAL_TEXT = 3900
_MAX_DETAILS = 1900
_MAX_REASON = 450
_MAX_CHANGES = 1900  # of one message, for the exact changes inside a line
_REFUSE = "Nothing changes."
_OPEN_FOR = "This question is open for"
_LINE_ID = re.compile(r"^preview-([0-9a-f]{32})-(\d+)$")


def short(value: Any, limit: int = 120) -> str:
    """One line of text, or compact JSON, cut with a visible mark."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def duration(seconds: float) -> str:
    """An exact length of time as a person says it: 45 seconds, 90 minutes, 3 hours, 1 day."""
    total = max(1, round(seconds))
    size, unit = next((size, unit) for size, unit in ((86_400, "day"), (3600, "hour"), (60, "minute"), (1, "second"))
                      if total % size == 0)
    count = total // size
    return f"{count} {unit}{'' if count == 1 else 's'}"


def ago(seconds: float) -> str:
    """About how long ago something happened."""
    if seconds < 60:
        return "less than a minute ago"
    size = 86_400 if seconds >= 2 * 86_400 else 3600 if seconds >= 2 * 3600 else 60
    return f"{duration(round(seconds / size) * size)} ago"


def time_line(open_seconds: float, use_seconds: float) -> str:
    """How long a person can answer, and how long the answer then counts."""
    return f"{_OPEN_FOR} {duration(open_seconds)}. Approve allows it once, within {duration(use_seconds)} after your tap."


def states_time(text: str) -> bool:
    return any(line.startswith(_OPEN_FOR) for line in str(text or "").splitlines())


def words(identifier: Any) -> str:
    return str(identifier or "").replace("_", " ").replace("-", " ").strip()


def stage_name(stage: dict[str, Any]) -> str:
    return short(stage.get("label") or stage.get("title") or words(stage.get("id")), 60)


def _stages(definition: Any) -> list[dict[str, Any]]:
    stages = definition.get("stages") if isinstance(definition, dict) else None
    return [stage for stage in stages if isinstance(stage, dict)] if isinstance(stages, list) else []


def _listed(names: list[str], limit: int = 8) -> str:
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


# ---- what a run or a line is about


def run_subject(definition: Any, context: dict[str, Any]) -> str:
    """What this run is about: the option a person picked, or the run's own title or topic."""
    outputs = context.get("stages") if isinstance(context.get("stages"), dict) else {}
    for stage in _stages(definition):
        if stage.get("kind") != "gate:choice":
            continue
        output = (outputs.get(str(stage.get("id"))) or {}).get("output")
        if isinstance(output, dict):
            for key in ("label", "title", "name"):
                if isinstance(output.get(key), str) and output[key].strip():
                    return short(output[key], 160)
    variables = context.get("vars") if isinstance(context.get("vars"), dict) else {}
    for key in ("title", "topic"):
        if isinstance(variables.get(key), str) and variables[key].strip():
            return short(variables[key], 160)
    return ""


def publishing(stages: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """(platform names, whether these stages publish anything at all)."""
    from app.services import publish_platforms
    from app.services.line_promotion import publication_stages

    names: list[str] = []
    for stage in stages:
        names += [publish_platforms.name(item) for item in publish_platforms.stage_services(stage)]
    return list(dict.fromkeys(names)), bool(publication_stages({"stages": stages}))


def publishing_fact(definition: Any) -> str:
    """Whether a line publishes, where, and whether a person is asked first."""
    from app.services.line_promotion import publication_stages

    stages = _stages(definition)
    names, publishes = publishing(stages)
    if not publishes:
        return "This line does not publish anything."
    first = publication_stages(definition)[0]
    before = stages[: next(i for i, stage in enumerate(stages) if str(stage.get("id") or "") == first)]
    where = f" on {', '.join(names)}" if names else ""
    if any(stage.get("kind") == "gate:review" for stage in before):
        return f"It asks for your OK before it publishes{where}."
    return f"⚠️ It publishes{where} by itself, without asking you first."


def line_changes(old: Any, new: Any) -> str:
    """The steps that differ between two versions of a line."""
    before = {str(stage.get("id")): stage for stage in _stages(old)}
    after = {str(stage.get("id")): stage for stage in _stages(new)}
    parts = []
    for title, names in (
        ("changed steps", [stage_name(after[key]) for key in after if key in before and not same(after[key], before[key])]),
        ("new steps", [stage_name(after[key]) for key in after if key not in before]),
        ("removed steps", [stage_name(before[key]) for key in before if key not in after]),
    ):
        if names:
            parts.append(f"{title}: {_listed(names)}")
    if [key for key in before if key in after] != [key for key in after if key in before]:
        parts.append("the order of the steps")
    old_rest = {key: value for key, value in (old or {}).items() if key != "stages"}
    new_rest = {key: value for key, value in (new or {}).items() if key != "stages"}
    settings = sorted(key for key in {*old_rest, *new_rest}
                      if key not in old_rest or key not in new_rest or not same(old_rest[key], new_rest[key]))
    if settings:
        parts.append(f"line settings: {_listed([words(key) for key in settings])}")
    return "; ".join(parts) or "no step is different"


# ---- exactly what is different, field by field


_RIGHT_TO_LEFT = {"R", "AL"}


def _units(text: str) -> int:
    """Length as Telegram counts it."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _seen(text: str) -> str:
    """A value on one line in which nothing stays hidden: line breaks, odd spaces and control characters get a visible sign."""
    signs = {"\n": "⏎", "\t": "⇥", " ": " "}
    return "".join(
        signs.get(char) or (f"[U+{ord(char):04X}]" if unicodedata.category(char) in {"Cc", "Cf", "Zs", "Zl", "Zp", "Cs"}
                            and char not in "\u200c\u200d" else char)
        for char in text)


def _from_to(before: str, after: str) -> str:
    """Two values side by side. Right-to-left text goes on lines of its own, so that old and new never look swapped."""
    one, two = _seen(before), _seen(after)
    mixed = any(unicodedata.bidirectional(char) in _RIGHT_TO_LEFT for char in one + two)
    text = f": “{one}” → “{two}”" if len(one) + len(two) <= 60 and not mixed else f"\n   Before: “{one}”\n   After: “{two}”"
    plain = [re.sub("[\u200c\u200d\ufe0e\ufe0f]", "", unicodedata.normalize("NFC", value)) for value in (one, two)]
    return text + (" (only marks that cannot be seen differ)" if plain[0] == plain[1] else "")


def _change_line(label: str, change: dict[str, str], bullet: str) -> str:
    kind = change["change"]
    if kind == "added":
        return f"{bullet} {label}, new: “{_seen(change['after'])}”"
    if kind == "removed":
        return f"{bullet} {label}, removed. It was: “{_seen(change['before'])}”"
    return f"{bullet} {label}{', new order' if kind == 'reordered' else ''}{_from_to(change['before'], change['after'])}"


def change_lines(old: Any, new: Any, *, budget: int = _MAX_CHANGES, width: int = 160, bullet: str = "◦",
                 within: str = "") -> list[str]:
    """Every difference between two documents as a person reads it, one entry each.

    What does not fit is counted and named, so that nobody approves an unseen change without knowing it.
    """
    stages = {str(stage.get("id")): stage_name(stage) for stage in [*_stages(old), *_stages(new)]}

    def label(path: str) -> list[str]:
        parts = split_path(path) if path else []
        if len(parts) > 1 and parts[0] == "stages" and parts[1] in stages:
            parts = [f"step {stages[parts[1]]}", *(part for part in parts[2:] if part != "args_template" or len(parts) == 3)]
        return [*([within] if within else []), *(short(words(part) or part, 60) for part in parts)]

    lines: list[str] = []
    hidden: list[str] = []
    used = 0
    for change in field_changes(old, new, width=width):
        names = label(change["path"])
        line = _change_line(" › ".join(names), change, bullet)
        used += _units(line) + 1
        if hidden or (lines and used > budget):
            hidden.append(names[0] if names else "")
        else:
            lines.append(line)
    if hidden:
        lines.append(f"⚠️ {len(hidden)} more changes are not shown here, in: {_listed(list(dict.fromkeys(hidden)))}. "
                     "Refuse if you want to see them first.")
    return lines


def version(line_id: Any) -> str:
    """"version 15" for a planned line, otherwise the line's own id."""
    match = _LINE_ID.match(str(line_id or ""))
    return f"version {match.group(2)}" if match else str(line_id or "")


# ---- approval requests


# question, what Approve does, what Refuse does (default: nothing changes)
_ASKS: dict[str, tuple[str, ...]] = {
    # The two rule requests set their own question: it depends on create, change or delete.
    "automation.save_rule": ("Save this automation?", "The automation is saved. Nothing runs now."),
    "automation.delete_rule": ("Delete this automation?", "It never starts again. Its line and past runs stay."),
    "automation.authorize": ("Save a new version of this line?",
                             "The version is saved, switched off. Nothing runs and nothing is published. "
                             "Another question follows before it can be used."),
    "automation.activate": ("Switch on this version of the line?",
                            "The version can be used from now on. Nothing runs now, and no schedule changes."),
    "automation.promote": ("Use another version of the line in this automation?",
                           "The automation uses the new version from its next start. Nothing runs now."),
    "automation.rollback_promotion": ("Go back to the previous version of the line in this automation?",
                                      "The automation uses the previous version from its next start. Nothing runs now."),
    "lines.delete": ("Delete this line?",
                     "The line is removed for good. Its past runs and files stay."),
    "social.publish.now": ("Publish this now?", "It goes public right away."),
    "social.publish.retry_safe": ("Try this post again?", "Lynewright tries to publish it one more time."),
    "social.accounts.disconnect": ("Disconnect this social account?",
                                   "Lynewright can no longer post there until you connect it again."),
    "social.publisher_mode.set": ("Change how Lynewright posts to this account?",
                                  "The new posting mode applies at once. Nothing is posted now."),
    "reviews.close_superseded": ("Close these old review questions?",
                                 "Each one is rejected because a newer one replaced it. Nothing is published or deleted."),
    "reviews.decide": ("Approve this finished work?", "The run goes on to its next step.",
                       "The work is rejected and the run does not go on."),
    "repairs.approve": ("Apply this repair?", "Lynewright applies exactly the repair below.",
                        "The repair is rejected. Nothing changes."),
    "source_storage.cleanup": ("Delete these unused drafts and source files for good?",
                               "They are deleted and cannot be restored. Nothing in use is touched."),
    "environments.create": ("Create a new, empty workspace and move this connection to it?",
                            "This assistant connection works only in the new workspace. The current one stays as it is."),
    "deployments.enroll_worker": ("Register a new worker?",
                                  "The worker gets its own one-time access. No software runs yet."),
    "deployments.approve": ("Install this integration on the worker?",
                            "The worker installs it and gets access of its own. No line starts."),
    "deployments.enable": ("Switch on this installed integration?",
                           "It gets the permissions listed below, for the whole workspace. No line starts."),
    "integrations.install": ("Download this signed integration?",
                             "It is prepared, switched off and without permissions."),
    "integrations.enable_bundled": ("Switch on this built-in integration?",
                                    "It gets the permissions listed below, for the whole workspace. No line starts."),
    "integrations.probe_draft": ("Test this outside service with one real call?",
                                 "One call goes to the service below, with the arguments shown."),
    "integrations.enable_draft": ("Switch on this outside service?",
                                  "It gets network access and the credentials listed below, for the whole workspace."),
    "source_builds.approve": ("Build this public source code?",
                              "Its build script runs once, without network and without your data. Nothing is installed."),
    "source_runtimes.approve": ("Run this built software on the server?",
                                "It starts in its own container with the limits below. Lines cannot use it yet."),
    "source_runtimes.verify_candidate": ("Test the new version of this software?",
                                         "Only the read-only calls below are made. The current version stays in use."),
    "apps.approve": ("Build and start this app?",
                     "It is built, tested and started in its own closed container. Lines cannot use it yet."),
    "apps.delete": ("Delete this app?", "It is stopped and removed for good.", "The app stays as it is."),
    "apps.call": ("Send this request to an app?", "It is sent once, exactly as shown. What it does is up to the app.", "Nothing is sent."),
    "ideas.accept": ("Build this idea?", "What is listed below is built, tested and started."),
}


def _rule_when(rule: dict[str, Any]) -> str:
    config = rule.get("trigger_config") if isinstance(rule.get("trigger_config"), dict) else {}
    kind = rule.get("trigger_type")
    if kind == "schedule" and config.get("kind") == "daily":
        days = config.get("days") or []
        return (f"{'every day' if not days else 'on days ' + short(days, 60)} at {config.get('time')} "
                f"({config.get('timezone') or 'UTC'})")
    if kind == "schedule" and config.get("interval_seconds"):
        from app.services.line_engine import _duration_text

        return f"every {_duration_text(float(config['interval_seconds']))}"
    if kind == "event":
        where = f", only when {short(config['where'], 200)}" if config.get("where") else ""
        return f"after the event {short(config.get('patterns'), 120)}{where}"
    return f"{words(kind)}: {short(config, 300)}"


def _payload(rule: dict[str, Any]) -> dict[str, Any]:
    payload = (rule.get("action") or {}).get("payload")
    return payload if isinstance(payload, dict) else {}


class _Approval:
    def __init__(self, *, store: Any, actor: Any, name: str, arguments: dict[str, Any],
                 subject: dict[str, Any], project_id: str) -> None:
        self.store, self.actor, self.name = store, actor, name
        self.arguments, self.subject, self.project_id = arguments, subject, project_id
        self.tenant_id = str(getattr(actor, "tenant_id", "") or "ten_default")
        self.question, self.approve, *rest = _ASKS[name]
        self.refuse = rest[0] if rest else _REFUSE
        self.reason = ""
        self.compared_with: dict[str, Any] | None = None

    def _line(self, line_id: Any) -> dict[str, Any] | None:
        from app.services.line_engine import ProductionLineStore
        from app.services.platform_services import PlatformNotFoundError

        try:
            line = ProductionLineStore(self.store, tenant_id=self.tenant_id).get_line(str(line_id or ""))
        except PlatformNotFoundError:
            return None
        return line if str(line.get("project_id") or "") in {"", self.project_id} else None

    def _objective(self, line_id: Any) -> str:
        """Why this version was made, as written in the plan it came from."""
        match = _LINE_ID.match(str(line_id or ""))
        if not match:
            return ""
        with self.store.connection() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='automation_plan_revisions'").fetchone() is None:
                return ""
            rows = db.execute("SELECT plan_id,payload_json FROM automation_plan_revisions WHERE tenant_id=? AND revision=?",
                              (self.tenant_id, int(match.group(2)))).fetchall()
        for row in rows:
            if str(row["plan_id"])[4:] == match.group(1):
                return str(json.loads(row["payload_json"]).get("objective") or "")
        return ""

    def _rules(self) -> list[dict[str, Any]]:
        from app.services.operator_automation import OperatorAutomationService

        return [rule for rule in OperatorAutomationService(self.store, tenant_id=self.tenant_id).list(project_id=self.project_id)
                if rule.get("enabled") and (rule.get("action") or {}).get("line_id")]

    def _compared(self, line_id: str, definition: Any) -> list[str]:
        """The difference from the version in use now, or from the newest saved one before this."""
        match = _LINE_ID.match(line_id)
        if not match:
            return []
        family, number = f"preview-{match.group(1)}-", int(match.group(2))
        used = [rule for rule in self._rules() if str(rule["action"]["line_id"]).startswith(family)]
        versions = [int(_LINE_ID.match(str(rule["action"]["line_id"])).group(2)) for rule in used]
        in_use = [item for item in versions if item != number]
        base = max(in_use, default=0)
        label = "the version in use now"
        if not base:
            label = "the version before it"
            base = next((item for item in range(number - 1, 0, -1) if self._line(f"{family}{item}")), 0)
        old = self.compared_with = self._line(f"{family}{base}") if base else None
        lines = [f"Compared with version {base} ({label}): {line_changes(old['definition'], definition)}."] if old else [
            f"A new line with {len(_stages(definition))} steps."]
        if used:
            lines.append(f"Automations that use this line: {_listed([str(rule['name']) for rule in used], 5)}.")
        return lines

    def _exact(self, definition: Any, **limits: Any) -> list[str]:
        """What is different inside the steps. It comes last in a message, so that it never pushes a warning out."""
        lines = change_lines(self.compared_with["definition"], definition, **limits) if self.compared_with else []
        return ["", "What changes in the line:", *lines] if lines else []

    # one builder per common request; each returns the lines between the reason and the outcome

    def automation_authorize(self) -> list[str]:
        from app.services.automation_plans import AutomationPlanService

        plan = AutomationPlanService(self.store).get_plan(
            str(self.subject["plan_id"]), tenant_id=self.tenant_id, project_id=self.project_id)
        if (plan["revision"], plan["plan_hash"]) != (self.subject["revision"], self.subject["plan_hash"]):
            raise ValueError("The plan changed.")
        line = plan["line_preview"]
        self.reason = str(plan.get("objective") or "")
        if int(plan["revision"]) == 1:
            self.question = "Create this new line?"
        return [f"Line: {short(line.get('name') or plan['id'], 160)} (version {plan['revision']})", "",
                *self._compared(str(line["id"]), line["definition"]), publishing_fact(line["definition"]),
                *self._exact(line["definition"])]

    def automation_activate(self) -> list[str]:
        from app.services.assistant_tools import _line_fingerprint

        line = self._line(self.subject["line_id"])
        if line is None or _line_fingerprint(line) != self.subject["line_fingerprint"]:
            raise ValueError("The line changed.")
        self.reason = self._objective(line["id"])
        return [f"Line: {short(line['name'], 160)} ({version(line['id'])})", "",
                *self._compared(str(line["id"]), line["definition"]), publishing_fact(line["definition"]),
                *self._exact(line["definition"])]

    def lines_delete(self) -> list[str]:
        line = self._line(self.subject["line_id"])
        if line is None:
            raise ValueError("The line changed.")
        used = [str(rule["name"]) for rule in self._rules() if rule["action"]["line_id"] == line["id"]]
        return [f"Line: {short(line['name'], 160)} ({version(line['id'])})", "",
                f"⚠️ Automations that still use it: {_listed(used)}." if used else "No active automation uses it."]

    def automation_promote(self) -> list[str]:
        from app.services.line_promotion import LinePromotionService

        plan = LinePromotionService(self.store, tenant_id=self.tenant_id).prepare(
            self.project_id, str(self.arguments.get("automation_id") or ""), self.arguments.get("target_line_id"),
            mode="rollback" if self.name == "automation.rollback_promotion" else "promote")
        if plan["plan_hash"] != str(self.arguments.get("plan_hash") or ""):
            raise ValueError("The promotion plan changed.")
        old, new = self._line(plan["change"]["old"]), self._line(plan["change"]["new"])
        if new is None:
            raise ValueError("The new line is not available.")
        if self.name == "automation.promote":
            self.reason = self._objective(new["id"])
        lines = [f"Automation: {short(plan['automation_name'], 160)}",
                 f"Starts: {_rule_when(plan['automation'])}",
                 f"Line: {short(new['name'], 160)}", "",
                 f"Now: {version(plan['change']['old'])}. After: {version(plan['change']['new'])}."]
        if old is not None:
            lines.append(f"Difference: {line_changes(old['definition'], new['definition'])}.")
        lines.append(publishing_fact(new["definition"]))
        if not plan["candidate"]["has_completed_run"]:
            lines.append("⚠️ The new version has not finished a run yet.")
        self.compared_with = old
        return [*lines, *self._exact(new["definition"])]

    automation_rollback_promotion = automation_promote

    def _rule(self) -> list[str]:
        from app.services import automation_rule_tools as rules

        plan = rules._planned(self.store, self.actor, self.name, self.arguments)
        if rules._subject(plan) != self.subject:
            raise ValueError("The rule changed.")
        old, new = plan["current"], plan["rule"]
        shown = new or old
        line = self._line((shown.get("action") or {}).get("line_id"))
        line_text = f"{short(line['name'], 140)} ({version(line['id'])})" if line else str(shown["action"].get("line_id"))
        state = "on" if shown.get("enabled") else "off"
        head = [f"Automation: {short(shown['name'], 160)}", f"Starts: {_rule_when(shown)}", f"Line: {line_text}"]
        if plan["mode"] == "delete":
            self.question, self.approve = "Delete this automation?", "It never starts again. Its line and past runs stay."
            return [*head, f"It is switched {state} now."]
        fact = [publishing_fact(line["definition"])] if line else []
        if plan["mode"] == "create":
            self.question = "Create this automation?"
            self.approve = ("From then on it starts by itself at those moments, without asking you each time."
                            if new.get("enabled") else "It is saved, switched off. It starts nothing.")
            settings = [f"• {key}: {short(value)}" for key, value in _payload(new).items()]
            guard = [f"It starts only if: {short(new['guard'], 400)}"] if new.get("guard") else []
            return [*head, *fact, *guard, *(["", "Settings it sends to the line:", *settings] if settings else [])]
        self.question = "Change this automation?"
        self.approve = ("The change counts from its next start. Nothing runs now." if new.get("enabled")
                        else "The change is saved. The automation is switched off, so it starts nothing.")
        return [*head, *fact, "", "What changes:", *self._rule_changes(old, new),
                *(self._exact(line["definition"]) if line else [])]

    automation_save_rule = automation_delete_rule = _rule

    def _rule_changes(self, old: dict[str, Any], new: dict[str, Any]) -> list[str]:
        from app.services.line_engine import _duration_text

        changes = []
        if bool(old.get("enabled")) != bool(new.get("enabled")):
            changes.append("• It is switched ON." if new.get("enabled") else "• It is switched OFF.")
        if old.get("name") != new.get("name"):
            changes.append(f"• Name: {short(old.get('name'))} → {short(new.get('name'))}")
        old_start, new_start = old.get("trigger_config") or {}, new.get("trigger_config") or {}
        if not same(old_start, new_start):
            before, after = _rule_when(old), _rule_when(new)
            told = _TOLD_START if before != after and "…" not in before + after else ()
            if before != after:
                changes.append(f"• Start: {_arrow(before, after)}")
            changes += change_lines({key: value for key, value in old_start.items() if key not in told},
                                    {key: value for key, value in new_start.items() if key not in told},
                                    bullet="•", within="Start details")
        old_action, new_action = old.get("action") or {}, new.get("action") or {}
        if old_action.get("line_id") != new_action.get("line_id"):
            before, after = self._line(old_action.get("line_id")), self._line(new_action.get("line_id"))
            self.compared_with = before
            difference = f" ({line_changes(before['definition'], after['definition'])})" if before and after else ""
            changes.append(f"• Line: {version(old_action.get('line_id'))} → {version(new_action.get('line_id'))}{difference}")
        before, after = _payload(old), _payload(new)
        for key in [*after, *(key for key in before if key not in after)]:
            if key not in after:
                changes.append(f"• Setting {key}: removed (was {short(before[key], 80)})")
            elif key not in before:
                changes.append(f"• New setting {key}: {short(after[key])}")
            elif not same(before[key], after[key]):
                changes += _setting_changes(key, before[key], after[key])
        rest = ({key: value for key, value in old_action.items() if key not in {"line_id", "payload"}},
                {key: value for key, value in new_action.items() if key not in {"line_id", "payload"}})
        changes += change_lines(*rest, bullet="•", within="Other action details")
        old_guard, new_guard = old.get("guard") or "no condition", new.get("guard") or "no condition"
        if not same(old_guard, new_guard):
            before, after = short(old_guard, 250), short(new_guard, 250)
            changes += ([f"• It starts only if: {_arrow(before, after)}"] if "…" not in before + after else
                        change_lines(old_guard, new_guard, bullet="•", within="It starts only if"))
        if float(old.get("cooldown_seconds") or 0) != float(new.get("cooldown_seconds") or 0):
            changes.append(f"• Shortest time between two starts: {_duration_text(float(old.get('cooldown_seconds') or 0))}"
                           f" → {_duration_text(float(new.get('cooldown_seconds') or 0))}")
        return changes or ["• Nothing is different from the current automation."]

    def _accounts(self, keys: list[str]) -> str:
        from app.services import publish_platforms

        names = []
        for key in keys:
            brand, _, provider = str(key).rpartition(":")
            names.append(f"{publish_platforms.name(provider)} ({brand})" if brand else str(key))
        return ", ".join(names)

    def _title(self) -> str:
        """The public title (or the start of the caption) of the prepared content."""
        content_id, variant_id = self.subject["content_id"], self.subject["variant_id"]
        with self.store.connection() as db:
            row = db.execute("SELECT package_json FROM social_publish_packages WHERE content_id=? AND variant_id=?",
                             (str(content_id), str(variant_id))).fetchone()
        package = json.loads(str(row[0])) if row else {}
        metadata = package.get("metadata") if isinstance(package.get("metadata"), dict) else {}
        for values in (value for value in reversed(list(metadata.values())) if isinstance(value, dict)):
            for key in ("title", "caption", "description"):
                if isinstance(values.get(key), str) and values[key].strip():
                    return short(values[key], 200)
        return ""

    def social_publish_now(self) -> list[str]:
        title, content = self._title(), self.subject["content_id"]
        accounts = self._accounts(self.subject["account_keys"])
        if not self.subject["account_keys"]:
            self.approve = "Nothing is waiting to be published."
        lines = [f"Title: {title}" if title else "", f"Content: {short(content)} / {short(self.subject['variant_id'])}",
                 f"Where: {accounts or 'no account'}"]
        if self.subject.get("playlist"):
            lines.append(f"Playlist: {short(self.subject['playlist'])}")
        return [line for line in lines if line]

    def social_publish_retry_safe(self) -> list[str]:
        title, content = self._title(), self.subject["content_id"]
        return [*([f"Title: {title}"] if title else []), f"Content: {short(content)} / {short(self.subject['variant_id'])}",
                f"Where: {self._accounts([self.subject['account_key']])}",
                f"State now: {words(self.subject['state'])}"]

    def apps_approve(self) -> list[str]:
        from app.services.app_tools import approve_lines
        from app.services.apps import Apps

        # Only words are made here. Who may approve was checked before this question was asked and is checked again after the answer.
        found = Apps(self.store, tenant_id=self.tenant_id, server_admin=True).approval(
            self.subject["app_id"], project_id=self.project_id, version_id=self.subject["version_id"],
            plan_hash=self.subject["plan_sha256"], source_hash=self.subject["source_sha256"])
        if found["subject"] != self.subject:
            raise ValueError("The app changed.")
        if found["number"] > 1:
            self.question = "Build and start this new version of the app?"
        return approve_lines(found)

    def apps_delete(self) -> list[str]:
        from app.services.app_tools import delete_lines
        from app.services.apps import Apps

        app = Apps(self.store, tenant_id=self.tenant_id).get(self.subject["app_id"], project_id=self.project_id)
        if app["name"] != self.subject["name"]:
            raise ValueError("The app changed.")
        return delete_lines(app, self.subject["remove_data"])

    def apps_call(self) -> list[str]:
        from app.services.app_tools import _call_subject, call_lines
        from app.services.apps import Apps

        subject, app = _call_subject(Apps(self.store, tenant_id=self.tenant_id), self.subject["app_id"], self.project_id, self.arguments)
        if subject != self.subject:
            raise ValueError("The app changed.")
        return call_lines(app, self.subject, self.arguments)

    def ideas_accept(self) -> list[str]:
        from app.services import ideas

        subject, lines = ideas.approval_request(
            self.store, tenant_id=self.tenant_id, project_id=self.project_id, idea_id=str(self.arguments.get("idea_id") or ""))
        if subject != self.subject:
            raise ValueError("The idea changed.")
        return lines

    def social_accounts_disconnect(self) -> list[str]:
        return [f"Account: {self._accounts([self.subject['account_key']])}"]

    def social_publisher_mode_set(self) -> list[str]:
        return [f"Account: {self._accounts([self.subject['account_key']])}",
                f"Posting mode: {self.subject['current_mode']} → {self.subject['mode']}"]


# What _rule_when already says about a start.
_TOLD_START = ("kind", "time", "days", "timezone", "interval_seconds", "patterns", "where")


def _arrow(before: str, after: str) -> str:
    """"old → new" in which a right-to-left value cannot turn the direction of the arrow around."""
    if any(unicodedata.bidirectional(char) in _RIGHT_TO_LEFT for char in before + after):
        return f"\u2068{before}\u2069 → \u2068{after}\u2069"
    return f"{before} → {after}"


def _difference(old: Any, new: Any) -> str:
    """The difference between two values or two lists on one line."""
    if isinstance(old, list) and isinstance(new, list):
        one, two = {canonical(item) for item in old}, {canonical(item) for item in new}
        added, removed = [item for item in new if canonical(item) not in one], [item for item in old if canonical(item) not in two]
        parts = [f"{len(items)} {verb} ({short(items, 160)})" for items, verb in ((added, "added"), (removed, "removed")) if items]
        return ", ".join(parts) or "same entries in another order"
    before, after = short(old), short(new)
    if before != after and "…" not in before + after:
        return _arrow(before, after)
    return "; ".join(line.removeprefix("•").strip(" :") for line in change_lines(old, new, bullet="•"))


def _setting_changes(key: str, old: Any, new: Any) -> list[str]:
    """One setting of an automation: a line for a short value or a plain list, otherwise one per changed place."""
    lists = [isinstance(value, list) and not any(isinstance(item, (dict, list)) for item in value) for value in (old, new)]
    before, after = short(old), short(new)
    # A cut, or text that only looks the same on one line, needs the exact place.
    if all(lists) or (before != after and "…" not in before + after):
        return [f"• Setting {key}: {_difference(old, new)}"]
    return change_lines(old, new, bullet="•", within=f"Setting {key}")


def _details(prompt: str) -> list[str]:
    """The technical part of a full prompt (everything after its introduction), cut with a visible mark.

    Each line is quoted, so text from outside can never look like one of our own lines.
    """
    _, _, body = prompt.partition("\n\n")
    body = (body or prompt).strip()
    quoted = [f"| {line}" for line in body[:_MAX_DETAILS].rstrip().splitlines()]
    if len(body) > _MAX_DETAILS:
        quoted.append(f"⚠️ {len(body) - _MAX_DETAILS:,} more characters are not shown here.")
    return ["Details:", *quoted]


def _fit(lines: list[str], limit: int) -> list[str]:
    """Drop lines from the end of a long list and say how many are missing."""
    if _units("\n".join(lines)) <= limit:
        return lines
    kept: list[str] = []
    for line in lines:
        if _units("\n".join([*kept, line])) > limit - 80:
            break
        kept.append(line)
    return [*kept, f"⚠️ {len(lines) - len(kept)} more lines do not fit here. Refuse if you want to see them first."]


def approval_text(name: str, *, prompt: str, subject: dict[str, Any], arguments: dict[str, Any], store: Any,
                  actor: Any, project_id: str, purpose: str = "") -> str:
    """The approval request as a person reads it in chat. Raises when it cannot match the exact request."""
    if name not in _ASKS:
        raise ValueError("No plain wording for this request.")
    ask = _Approval(store=store, actor=actor, name=name, arguments=arguments, subject=subject, project_id=project_id)
    builder = getattr(ask, name.replace(".", "_"), None)
    body = builder() if builder is not None else _details(prompt)
    reason = short(purpose or ask.reason, _MAX_REASON)
    asked_by = short(getattr(actor, "name", "") or "", 60)
    head = [f"❓ {ask.question}", *([f"Asked by: {asked_by}"] if asked_by else []), "",
            f"Why (the assistant's words): {reason}" if reason else "Why: the assistant gave no reason.", ""]
    from app.services.mcp_human_approval import approval_open_seconds, approval_use_seconds

    tail = ["", f"✅ If you approve: {ask.approve}", f"❌ If you refuse: {ask.refuse}",
            time_line(approval_open_seconds(), approval_use_seconds(name))]
    return "\n".join([*head, *_fit(body, MAX_APPROVAL_TEXT - _units("\n".join([*head, *tail])) - 200), *tail])


def line_review_text(*, store: Any, actor: Any, project_id: str, line_id: str, definition: Any) -> str:
    """The same comparison for a prompt inside the conversation, which has more room. Empty for a line that is new."""
    ask = _Approval(store=store, actor=actor, name="automation.activate", arguments={}, subject={}, project_id=project_id)
    compared = ask._compared(str(line_id), definition)
    if ask.compared_with is None:
        return ""
    return "\n".join([*compared, publishing_fact(definition), *ask._exact(definition, budget=6000, width=400)])


def settled_text(summary: str, *, approved: bool, outcome: str, problem: bool = False) -> str:
    """The same message after the decision: what was decided, about what, without the open question."""
    mark = "⚠️" if problem else "✅" if approved else "❌"
    unwanted = ("❌ If you refuse:" if approved else "✅ If you approve:", _OPEN_FOR)
    lines: list[str] = []
    in_details = False
    for line in str(summary or "").splitlines():
        in_details = line == "Details:" or (in_details and line.startswith("| "))
        if in_details or line.startswith(unwanted):
            continue
        line = line.removeprefix("❓ ")
        line = re.sub(r"^✅ If you approve:", "What you allowed:", line)
        lines.append(re.sub(r"^❌ If you refuse:", "Result:", line))
    return f"{mark} {outcome}\n{chr(10).join(lines).strip()}".strip()[:4000]


# ---- reviews and choices inside a run


def after_approval(stages: list[dict[str, Any]], *, asks_platforms: bool) -> str:
    """What a run does once its review is approved. ``stages`` are those up to the next review or stop."""
    names, publishes = publishing(stages)
    if asks_platforms:
        return f"I ask you where to publish ({', '.join(names)}). Nothing goes out before that."
    if publishes:
        return f"it is published{' on ' + ', '.join(names) if names else ''} right away."
    return "the run goes on. Nothing is published by this approval."


# ---- failures


_REASON_WORDS = re.compile(r"(?i)fail|error|refus|reject|denied|cannot|can't|could not|must |missing|invalid|not found|low disk|no space|✗|✖|❌")
_MAX_JOB_OUTPUT = 4000  # the executor keeps 3000 bytes of each stream
_NOISE = re.compile(r"^(Traceback|File \"|\s*\^+\s*$|at .+:\d+)")


def _json_report(line: str) -> dict[str, Any]:
    if not (line.startswith("{") and line.endswith("}")):
        return {}
    try:
        return json.loads(line)
    except ValueError:
        return {}


def _problems(report: dict[str, Any]) -> list[str]:
    """What a check listed in its JSON report, for example {"passed": false, "errors": [...]}."""
    for key in ("errors", "problems", "violations", "failed"):
        found = report.get(key)
        if isinstance(found, list) and found:
            return [item if isinstance(item, str) else ": ".join(str(value) for value in item.values())
                    if isinstance(item, dict) else str(item) for item in found]
    return []


def _structured_reason(text: str) -> str:
    """The first problems a check printed as JSON."""
    for line in reversed(text.splitlines()):
        items = _problems(_json_report(line.strip()))
        if items:
            return "; ".join(items[:3]) + (f" (and {len(items) - 3} more)" if len(items) > 3 else "")
    return ""


def job_reason(result: Any) -> str:
    """What a failed job said about itself, from the end of its stored output; empty when it said nothing useful."""
    if not isinstance(result, dict):
        return ""
    from app.services.run_failure_channel import readable_error
    from app.services.vps_access.redaction import redact_text

    errors, output = str(result.get("stderr_tail") or ""), str(result.get("stdout_tail") or "")
    reason = ""
    for line in reversed(errors.splitlines()):
        line = line.strip()
        if line and not line.startswith("{") and not _NOISE.match(line) and _REASON_WORDS.search(line):
            reason = line
            break
    reason = reason or _structured_reason(errors) or _structured_reason(output)
    return readable_error(redact_text(reason.lstrip("✗✖❌ "))[0]) if reason else ""


def job_findings(result: Any, limit: int) -> str:
    """Everything a failed job said about itself, for the step that has to correct it; empty when it said nothing.

    Unlike ``job_reason`` (one line for a person) this keeps every finding. When they do not all fit,
    ordinary progress lines go first and the end is cut with a visible mark.
    """
    if not isinstance(result, dict):
        return ""
    from app.services.run_diagnostics import redact
    from app.services.vps_access.redaction import redact_text

    lines: list[str] = []
    for key in ("stderr_tail", "stdout_tail"):
        for line in str(result.get(key) or "")[-_MAX_JOB_OUTPUT:].splitlines():
            line = line.strip()
            report = _json_report(line)
            if report:
                if report.get("passed") is True:
                    continue
                # Decoded, so text the job printed as \uXXXX is readable and takes less room.
                lines += [f"- {item}" for item in _problems(report)] or [json.dumps(report, ensure_ascii=False)]
            elif line and not _NOISE.match(line):
                lines.append(line)
    lines = redact(redact_text("\n".join(dict.fromkeys(lines)))[0]).splitlines()
    if len("\n".join(lines)) > limit:
        lines = [line for line in lines if line.startswith(("- ", "{")) or _REASON_WORDS.search(line)] or lines
    text = "\n".join(lines).encode("utf-8", "replace").decode("utf-8")  # half a surrogate pair cannot be stored
    return text if len(text) <= limit else text[:limit - 1] + "…"


def job_result(store: Any, tenant_id: str, error: str) -> Any:
    """The stored result of the execution a stage error names; None when it names none."""
    execution = re.search(r"\bexec_[0-9a-f]{32}\b", error)
    if execution is None:
        return None
    with store.connection() as db:
        row = db.execute("SELECT result_json FROM platform_integration_executions WHERE tenant_id=? AND id=?",
                         (tenant_id, execution.group(0))).fetchone()
    return json.loads(row["result_json"] or "{}") if row is not None else None


def published_so_far(definition: Any, statuses: dict[str, str]) -> str:
    """Whether anything went public before the run stopped. Says so when it is not certain."""
    from app.services.line_promotion import publication_stages

    ids = publication_stages(definition)
    if not ids:
        return ""
    by_id = {str(stage.get("id")): stage for stage in _stages(definition)}
    done = [by_id[key] for key in ids if statuses.get(key) in {"done", "done_with_errors"}]
    open_ones = [by_id[key] for key in ids if statuses.get(key) in {"running", "failed", "waiting"}]
    if open_ones:
        names = publishing(open_ones)[0] or [stage_name(stage) for stage in open_ones]
        return f"not certain. The run stopped while publishing ({', '.join(names)}). Check the account before you retry."
    if done:
        return f"yes, already on {', '.join(publishing(done)[0] or [stage_name(stage) for stage in done])}."
    return "no, nothing went public."


def failure_facts(store: Any, tenant_id: str, *, definition: dict[str, Any], context: dict[str, Any],
                  statuses: dict[str, str], stage_id: str, error: str, automation_id: str = "") -> dict[str, str]:
    """Stored facts that make a failure message concrete. A fact that cannot be read is left out."""
    facts = {"about": run_subject(definition, context), "published": published_so_far(definition, statuses)}
    stages = _stages(definition)
    position = next((index for index, stage in enumerate(stages, start=1) if str(stage.get("id")) == stage_id), 0)
    if position:
        facts["step"] = f"{stage_name(stages[position - 1])} (step {position} of {len(stages)})"
    if automation_id:
        with store.connection() as db:
            row = db.execute("SELECT name FROM operator_automations WHERE tenant_id=? AND id=?",
                             (tenant_id, automation_id)).fetchone()
            facts["started_by"] = short(row["name"], 160) if row is not None else ""
    facts["job_said"] = job_reason(job_result(store, tenant_id, error))
    return facts


__all__ = ["ago", "change_lines", "line_review_text", "failure_facts", "after_approval", "approval_text", "job_findings", "job_reason", "job_result", "line_changes",
           "duration", "published_so_far", "publishing_fact", "run_subject", "settled_text", "short", "stage_name", "states_time",
           "time_line", "version", "words"]
