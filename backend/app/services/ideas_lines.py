"""The production-line side of an idea: which steps this server knows, the check before saving, and saving."""
from __future__ import annotations

import re
import secrets
import time
from typing import Any

from app.services.ideas_proposals import ProposalProblem
from app.services.platform_services import PlatformNotFoundError, PlatformServiceError, PlatformStore

# "waiting" is a good end of a first run too: it stands at a decision of the person.
RUN_GOOD, RUN_BAD = {"done", "done_with_errors", "waiting"}, {"failed", "cancelled"}


class IdeaLines:
    def __init__(self, store: PlatformStore, *, tenant_id: str, directory: Any = None) -> None:
        self.store, self.tenant_id, self._given = store, tenant_id, directory

    def _directory(self) -> Any:
        if self._given is None:
            from app.services.integration_operations import build_tenant_operation_catalog

            self._given = build_tenant_operation_catalog(self.tenant_id)
        return self._given

    @staticmethod
    def _authority() -> Any:
        from app.services.platform_capabilities import CapabilityActor

        return CapabilityActor(client_id="idea", name="Idea", client_type="automation", permission_mode="full", granted_capabilities=frozenset())

    def _engine(self) -> Any:
        from app.services.line_engine import ProductionLineEngine

        return ProductionLineEngine(self.store, tenant_id=self.tenant_id)

    def _rules(self) -> Any:
        from app.services.operator_automation import OperatorAutomationService

        return OperatorAutomationService(self.store, tenant_id=self.tenant_id)

    def operations(self, project_id: str) -> list[dict[str, Any]]:
        """What the steps of a line can use here, without the examples for developers."""
        found = self._directory().operations_for_lines(self._authority(), project_id=project_id)
        return [item for item in found if item.get("purpose") != "development_example"]

    def missing(self, needs: list[dict[str, Any]], project_id: str) -> list[dict[str, str]]:
        """The parts of a starter that are not connected yet, with the place where a person connects them."""
        if not needs:
            return []
        there = {(item["contract"], item["operation"]) for item in self.operations(project_id)}
        return [{"text": item["text"], "where": item["where"]} for item in needs if (item["contract"], item["operation"]) not in there]

    def check(self, definition: dict[str, Any], rule: dict[str, Any] | None, project_id: str) -> None:
        """The same check that every line passes before it is saved."""
        from app.services.automation_plans import preflight_definition

        found = preflight_definition(definition, constraints={}, operation_directory=self._directory(), operation_actor=self._authority(), project_id=project_id)
        if found["status"] == "blocked":
            raise ProposalProblem("The steps do not fit together. " + " ".join(str(item["message"]) for item in found["issues"])[:1500])
        if rule:
            from app.services.operator_schedule import parse_schedule

            try:
                parse_schedule(rule["trigger_config"])
            except PlatformServiceError as exc:
                raise ProposalProblem(f"The times do not work. {exc}") from exc

    def save(self, proposal: dict[str, Any], *, line_id: str, rule_id: str, project_id: str, actor: str) -> dict[str, str]:
        """Save the line with its times. A line that is there already gets the new steps and times."""
        engine, rules, new = self._engine(), self._rules(), not line_id
        line_id = line_id or f"{re.sub(r'[^a-z0-9]+', '-', proposal['name'].lower()).strip('-')[:40] or 'line'}-{secrets.token_hex(4)}"
        if not new and engine.db.get_line(line_id)["project_id"] != project_id:
            raise PlatformNotFoundError("Production line was not found.")
        engine.db.put_line(line_id, name=proposal["name"], project_id=project_id, definition=proposal["definition"], enabled=True, actor_id=actor,
                           operation_directory=self._directory(), operation_actor=self._authority(), create_only=new)
        try:
            rule_id = self._save_rule(rules, proposal, line_id=line_id, rule_id=rule_id, project_id=project_id)
        except PlatformServiceError:
            if new:  # A line without its times would look finished and never start.
                engine.db.delete_line(line_id, actor_id=actor)
            raise
        return {"line_id": line_id, "rule_id": rule_id}

    @staticmethod
    def _save_rule(rules: Any, proposal: dict[str, Any], *, line_id: str, rule_id: str, project_id: str) -> str:
        rule, made = proposal["rule"], ""
        if rule:
            made = str(rules.create(name=proposal["name"][:120], trigger_type=rule["trigger_type"], trigger_config=rule["trigger_config"],
                                    action={"line_id": line_id, "payload": rule["payload"]}, project_id=project_id)["id"])
        if rule_id:
            try:
                rules.delete(rule_id)
            except PlatformNotFoundError:
                pass  # A person removed it in the meantime.
        return made

    def first_run(self, line_id: str, rule_id: str, *, project_id: str, actor: str) -> str:
        variables: dict[str, Any] = {}
        if rule_id:
            rules = self._rules()
            variables = rules.line_variables(rules.get(rule_id), moment=time.time())
        return str(self._engine().start(line_id, variables=variables, project_id=project_id, actor={"user_id": actor})["id"])

    def run_state(self, run_id: str) -> tuple[str, str]:
        """``working``, ``good`` or ``bad``, and the reason."""
        run = self._engine().get_run(run_id)
        if run["status"] in RUN_GOOD:
            return "good", ""
        if run["status"] in RUN_BAD:
            return "bad", next((str(stage["error"]) for stage in run["stages"] if stage["error"]), "")[:500]
        return "working", ""
