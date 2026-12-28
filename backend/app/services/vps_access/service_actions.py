"""Allowlisted, single-use VPS service restart and pinned-image actions."""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from typing import Any, Callable


from app.services.vps_access.approvals import ApprovalRefused, seal
from app.services.vps_access.guard import AccessDenied


ACTION_TTL_SECONDS = 3600
_IMAGE_COMPONENT = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
_SERVICE = re.compile(r"^[A-Za-z0-9_.@:-]{1,128}$")
_ACTION_ID = re.compile(r"^vpsa_[0-9a-f]{24}$")
_MAX_OUTPUT = 64 * 1024


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _redact(value: str) -> str:
    from app.services.vps_access.redaction import redact_text
    return redact_text(value)[0]


def _clip(value: str) -> str:
    return value.encode("utf-8")[:_MAX_OUTPUT].decode("utf-8", errors="ignore")


def _row(db, query: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
    cursor = db.execute(query, params)
    value = cursor.fetchone()
    if value is None:
        return None
    return dict(value) if hasattr(value, "keys") else dict(zip((col[0] for col in cursor.description), value))


def _approval_error(value: Any, scope: str) -> str:
    if not isinstance(value, dict):
        return "approval_required"
    if any(not str(value.get(key) or "").strip() for key in ("approved_by", "decision_id", "approved_at")):
        return "approval_required"
    return "" if value.get("scope") == scope else "approval_scope_mismatch"


def _pinned_image(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 512 or value.count("@sha256:") != 1:
        return False
    repository, digest = value.split("@sha256:", 1)
    if not re.match(r"^[a-z0-9]", repository) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        return False
    parts = repository.split("/")
    if not parts or any(not part for part in parts):
        return False
    for index, part in enumerate(parts):
        if index == 0 and len(parts) > 1:
            host = part
            if ":" in host:
                host, port = host.rsplit(":", 1)
                if not port.isdigit():
                    return False
            if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
                return False
        elif not _IMAGE_COMPONENT.fullmatch(part):
            return False
    return True


_DIGESTS = "{{range .RepoDigests}}{{println .}}{{end}}"


def pinned_image(value: Any) -> bool:
    return _pinned_image(value)


def recreate_argv(policy: Any, service: str, image: str) -> list[str]:
    templates = getattr(policy, "recreate_argv", None) or getattr(policy, "recreate_commands", None) or {}
    template = templates.get(service) if isinstance(templates, dict) else None
    if not isinstance(template, (tuple, list)) or not template or not all(
        isinstance(value, str) and value for value in template
    ):
        raise ValueError("Project policy has no declared recreate argv for this service.")
    prefixes = (
        ("podman", "run"), ("podman", "container", "run"), ("podman", "compose", "up"),
    )
    if not any(tuple(template[:len(prefix)]) == prefix for prefix in prefixes):
        raise ValueError("Recreate argv is outside the approved Podman templates.")
    if list(template).count("{image}") != 1:
        raise ValueError("Recreate argv must contain exactly one {image} argument.")
    return [image if value == "{image}" else value for value in template]


def service_plan(policy: Any, service: str, action: str, params: Any, previous_image: str = "") -> dict[str, Any]:
    """Every command of one action, built only from the policy and fixed templates.

    The action unit calls this again on its own copy of the policy, so nothing it runs comes from a request.
    """
    if service not in tuple(getattr(policy, "managed_services", ()) or ()):
        raise PermissionError("Service is not allowlisted for managed actions.")
    if not _SERVICE.fullmatch(service) or service.startswith("-"):
        raise ValueError("Invalid managed service name.")
    if action not in {"restart", "update_image"}:
        raise ValueError("Unsupported service action.")
    if not isinstance(params, dict):
        raise ValueError("Action params must be an object.")
    container_probe = ["podman", "inspect", "--format", "{{.State.Status}}", service]
    if action == "restart":
        if params:
            raise ValueError("Restart takes no parameters.")
        declared = (getattr(policy, "restart_argv", None) or {}).get(service)
        restart = list(declared) if declared else ["systemctl", "--user", "restart", service]
        if restart[0] == "podman":
            return {"commands": [restart], "health_probe_argv": container_probe, "healthy_output": "running",
                    "recovery_commands": [restart]}
        # reset-failed clears systemd's start limit, which otherwise blocks every later start.
        return {"commands": [restart], "health_probe_argv": ["systemctl", "--user", "is-active", service],
                "healthy_output": "active",
                "recovery_commands": [["systemctl", "--user", "reset-failed", service], restart]}
    if set(params) != {"image"} or not _pinned_image(params["image"]):
        raise ValueError("update_image requires a repository pinned by @sha256 digest.")
    recreate = recreate_argv(policy, service, params["image"])
    if not _pinned_image(previous_image):
        raise ValueError("Current service has no pinned repository digest for recovery.")
    return {"commands": [["podman", "pull", params["image"]], recreate], "health_probe_argv": container_probe,
            "healthy_output": "running",
            "recovery_commands": [["podman", "pull", previous_image], recreate_argv(policy, service, previous_image)]}


def current_image(service: str, run: Callable[[list[str]], dict[str, Any]]) -> str:
    """The digest-pinned image a container runs now."""
    result = run(["podman", "inspect", "--format", _DIGESTS, service])
    if not result["passed"]:
        # A container record has no RepoDigests field; look at the image it was created from.
        container = run(["podman", "container", "inspect", "--format", "{{.Image}}", service])
        image_id = container["stdout"].strip().removeprefix("sha256:")
        if not container["passed"] or not re.fullmatch(r"[0-9a-f]{12,64}", image_id):
            raise ValueError("Could not inspect the current service image.")
        result = run(["podman", "image", "inspect", "--format", _DIGESTS, image_id])
        if not result["passed"]:
            raise ValueError("Could not inspect the current service image.")
    for candidate in result["stdout"].splitlines():
        candidate = candidate.strip()
        if _pinned_image(candidate):
            return candidate
    raise ValueError("Current service has no pinned repository digest for recovery.")


def execute_plan(plan: dict[str, Any], run: Callable[[list[str]], dict[str, Any]], *, settle_seconds: float = 0,
                 sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Run the commands, prove the service is healthy, and otherwise run the recovery once."""
    def commands(items: list[list[str]]) -> tuple[list[dict[str, Any]], bool]:
        results = []
        for argv in items:
            results.append(run(list(argv)))
            if not results[-1]["passed"]:
                break
        return results, bool(results) and len(results) == len(items) and all(item["passed"] for item in results)

    def healthy() -> tuple[dict[str, Any], bool]:
        probe: dict[str, Any] = {}
        # A crashing service can look healthy for a moment, so ask again after a short wait.
        for attempt in range(2 if settle_seconds else 1):
            if attempt:
                sleep(settle_seconds)
            probe = run(plan["health_probe_argv"])
            if not probe["passed"] or probe["stdout"].strip() != plan["healthy_output"]:
                return probe, False
        return probe, True

    evidence: dict[str, Any] = {}
    evidence["commands"], success = commands(plan["commands"])
    if success:
        evidence["health_probe"], success = healthy()
    recovered = False
    pull_failed = (not success and len(evidence["commands"]) == 1 and plan["commands"][0][:2] == ["podman", "pull"])
    if pull_failed:
        evidence["service_untouched"] = True  # Nothing was replaced yet, so there is nothing to recover.
    if not success and not pull_failed:
        first = plan["recovery_commands"]
        if first and first[0][:3] == ["systemctl", "--user", "reset-failed"]:
            evidence["recovery_preparation"] = run(first[0])  # Fails harmlessly when nothing had failed.
            first = first[1:]
        evidence["recovery_commands"], recovery_ok = commands(first)
        if recovery_ok:
            evidence["recovery_health_probe"], recovered = healthy()
        evidence["recovered"] = recovered
    return {"evidence": evidence, "success": success, "recovered": recovered}


def service_subject(policy: Any, record: dict[str, Any]) -> dict[str, Any]:
    """What a person approves. ``record`` holds the prepared action; every command is rebuilt from ``policy``."""
    plan = service_plan(policy, record["service"], record["action"], record["params"], record["previous_image"])
    restart = record["action"] == "restart"
    return seal({
        "kind": "vps.service.apply_approved_action", "action_id": record["action_id"], "project": policy.project_id,
        "environment": str(getattr(policy, "environment", "")),
        "approval": "not_required" if getattr(policy, "approval", "human") == "none" else "human",
        "service": record["service"], "action": record["action"], "params": record["params"],
        "previous_image": record["previous_image"], "commands": plan["commands"],
        "health_probe_argv": plan["health_probe_argv"], "healthy_output": plan["healthy_output"],
        "recovery_commands": plan["recovery_commands"],
        "recovery": ("If the service is not healthy, it is restarted once more. If that also fails, it stays down."
                     if restart else "If the new container is not healthy, the previous image is started again."),
        "last_change_id": record["last_change_id"],
        "blast_radius": f"Project {policy.project_id}, service {record['service']}",
        "prepared_by": record["prepared_by"], "prepared_at": record["prepared_at"], "expires_at": record["expires_at"],
    })


class ServiceActions:
    """``runner`` runs commands in this process. The writer passes ``executor`` and ``inspector`` instead: they ask
    the separate action unit, because the writer itself may not reach the service manager."""

    def __init__(self, db, guard, audit, *, runner, now: Callable[[], float] = time.time, gate: Any = None,
                 executor: Callable[..., dict[str, Any]] | None = None,
                 inspector: Callable[[str, str], str] | None = None) -> None:
        self.db, self.guard, self.audit = db, guard, audit
        self.runner, self.now, self.gate = runner, now, gate
        self.executor, self.inspector = executor, inspector
        self.ensure_schema(db)

    @staticmethod
    def ensure_schema(db) -> None:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS vps_service_actions (
                action_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, actor TEXT NOT NULL,
                service TEXT NOT NULL, action TEXT NOT NULL, params_json TEXT NOT NULL,
                argv_json TEXT NOT NULL, recovery_json TEXT NOT NULL DEFAULT '{}',
                previous_image TEXT NOT NULL DEFAULT '', state TEXT NOT NULL CHECK(state IN
                    ('prepared','applying','applied','failed','rejected')),
                approval_json TEXT NOT NULL DEFAULT '{}', evidence_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_vps_service_actions_state
                ON vps_service_actions(state, created_at);
        """)

    def _audit(self, actor: str, project: str, target: str, outcome: str, detail: dict[str, Any]) -> None:
        self.audit.record(
            actor=str(actor or "unknown"), tool="vps.service.actions",
            project_id=str(project or ""), target=str(target or ""),
            outcome=outcome, detail=detail,
        )

    def _load(self, action_id: str) -> dict[str, Any]:
        if not _ACTION_ID.fullmatch(str(action_id or "")):
            raise ValueError("Unknown service action.")
        row = _row(self.db, "SELECT * FROM vps_service_actions WHERE action_id=?", (action_id,))
        if row is None:
            raise ValueError("Unknown service action.")
        return row

    def _run(self, argv: list[str], cwd: str) -> dict[str, Any]:
        try:
            result = self.runner(argv, cwd=cwd, timeout=300, capture_output=True, text=True, check=False)
            stdout = _redact(str(result.stdout or ""))
            stderr = _redact(str(result.stderr or ""))
            return {
                "argv": argv, "returncode": int(result.returncode),
                "stdout": _clip(stdout), "stderr": _clip(stderr),
                "passed": int(result.returncode) == 0,
            }
        except Exception as exc:
            return {
                "argv": argv, "returncode": None,
                "stdout": "", "stderr": _clip(_redact(str(exc))),
                "passed": False, "error": type(exc).__name__,
            }

    def _record(self, row: dict[str, Any]) -> dict[str, Any]:
        recovery = json.loads(row["recovery_json"])
        return {"action_id": row["action_id"], "service": row["service"], "action": row["action"],
                "params": json.loads(row["params_json"]), "previous_image": row["previous_image"],
                "last_change_id": recovery.get("last_change_id", ""), "prepared_by": row["actor"],
                "prepared_at": row["created_at"], "expires_at": row["created_at"] + ACTION_TTL_SECONDS}

    def approval_subject(self, action_id: str) -> tuple[str, dict[str, Any]]:
        row = self._load(action_id)
        if row["state"] != "prepared":
            raise ValueError("Service action is single-use.")
        if self.now() >= row["created_at"] + ACTION_TTL_SECONDS:
            raise ValueError("The prepared action expired. Prepare it again.")
        return ("vps.service.apply_approved_action:" + action_id,
                service_subject(self.guard.project(row["project_id"]), self._record(row)))

    def _last_change(self, project_id: str) -> str:
        """The newest promoted patch of the project: the first thing to undo when a restart does not help."""
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='vps_patches'").fetchone():
            return ""
        row = self.db.execute("SELECT change_id FROM vps_patches WHERE project_id=? AND state='promoted' "
                              "ORDER BY updated_at DESC LIMIT 1", (project_id,)).fetchone()
        return str(row[0]) if row else ""

    def prepare_action(
        self, actor: str, project: str, service: str, action: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        project_id = str(project or "")
        service_name = str(service or "")
        target = service_name
        try:
            policy = self.guard.project(project_id)
            root = os.path.realpath(os.fspath(policy.root))
            previous_image = ""
            if (action == "update_image" and isinstance(params, dict) and _pinned_image(params.get("image"))
                    and service_name in tuple(getattr(policy, "managed_services", ()) or ())):
                recreate_argv(policy, service_name, params["image"])
                previous_image = (self.inspector(project_id, service_name) if self.inspector is not None
                                  else current_image(service_name, lambda argv: self._run(argv, root)))
            plan = service_plan(policy, service_name, action, params, previous_image)
            commands, health = plan["commands"], plan["health_probe_argv"]
            last_change_id = self._last_change(project_id)
            recovery: dict[str, Any] = {"commands": plan["recovery_commands"], "health_probe_argv": health,
                                        "last_change_id": last_change_id}
            if previous_image:
                recovery["image"] = previous_image

            action_id = "vpsa_" + secrets.token_hex(12)
            record = {"commands": commands, "health_probe_argv": health}
            with self.db:
                self.db.execute("DELETE FROM vps_service_actions WHERE state='prepared' AND created_at < ?",
                                (self.now() - 7 * 86400,))
                self.db.execute(
                    """INSERT INTO vps_service_actions
                       (action_id,project_id,actor,service,action,params_json,argv_json,recovery_json,
                        previous_image,state,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,'prepared',?,?)""",
                    (action_id, project_id, str(actor), service_name, action, _json(params),
                     _json(record), _json(recovery), previous_image, self.now(), self.now()),
                )
            self._audit(actor, project_id, action_id, "prepared", {
                "service": service_name, "action": action, "argv": record,
                "previous_image": previous_image,
            })
            return {
                "action_id": action_id, "state": "prepared", "argv": record,
                "blast_radius": f"Project {project_id}, service {service_name}",
                "recovery_plan": recovery, "environment": str(getattr(policy, "environment", "")),
            }
        except Exception as exc:
            self._audit(actor, project_id, target, "denied", {
                "action": str(action or ""), "error": type(exc).__name__,
            })
            raise

    def apply_approved_action(self, action_id: str, *, approval: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            row = self._load(action_id)
        except Exception:
            self._audit("unknown", "", action_id, "denied", {"error": "unknown_service_action"})
            raise
        policy = self.guard.project(row["project_id"])
        scope = "vps.service.apply_approved_action:" + action_id
        subject: dict[str, Any] = {}
        try:
            if self.gate is None:
                error = _approval_error(approval, scope)
                if error:
                    raise ApprovalRefused(error)
            elif row["state"] == "prepared":
                subject = service_subject(policy, self._record(row))
                shown = {"commands": subject["commands"], "health_probe_argv": subject["health_probe_argv"]}
                if json.loads(row["argv_json"]) != shown:
                    raise ApprovalRefused("policy_changed")
                approval = self.gate.check(scope=scope, subject=subject, approval=approval,
                                           required=subject["approval"] == "human")
        except (ValueError, PermissionError) as exc:
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            self._audit(row["actor"], row["project_id"], action_id, "denied", {"error": code})
            if isinstance(exc, PermissionError):
                self._reject(action_id)
            raise
        approver = str(approval.get("approved_by", "")) if isinstance(approval, dict) else ""
        if row["state"] != "prepared":
            self._audit(approver, row["project_id"], action_id, "denied", {
                "error": "action_already_used", "state": row["state"],
            })
            raise ValueError("Service action is single-use.")
        if row["service"] not in tuple(getattr(policy, "managed_services", ()) or ()):
            self._reject(action_id)
            self._audit(approver, row["project_id"], action_id, "denied", {
                "error": "service_no_longer_allowlisted",
            })
            raise ValueError("Service is no longer allowlisted.")
        if self.gate is not None:
            self.gate.spend(approval)
        with self.db:
            cursor = self.db.execute(
                "UPDATE vps_service_actions SET state='applying',approval_json=?,updated_at=? WHERE action_id=? AND state='prepared'",
                (_json(approval), self.now(), action_id),
            )
        if cursor.rowcount != 1:
            self._audit(approver, row["project_id"], action_id, "denied", {
                "error": "action_already_used",
            })
            raise ValueError("Service action is single-use.")

        self._audit(approver, row["project_id"], action_id, "applying", {
            "service": row["service"], "action": row["action"], "approver": approver,
            "decision_id": approval["decision_id"]})
        if self.executor is not None:
            try:
                outcome = self.executor(subject=subject, approval=approval)
            except Exception as exc:
                # A refusal ran nothing. After a broken connection the command may have run, so do not claim either way.
                code = str(getattr(exc, "code", "") or "actions_unavailable")
                refused = isinstance(exc, AccessDenied) and code != "internal_error"
                outcome = {"success": False, "recovered": False, "evidence": {
                    "error": code, "outcome": "not_run" if refused else "unknown"}}
        else:
            root = os.path.realpath(os.fspath(policy.root))
            plan = service_plan(policy, row["service"], row["action"], json.loads(row["params_json"]), row["previous_image"])
            stored = json.loads(row["argv_json"])
            outcome = execute_plan({**plan, "commands": stored["commands"], "health_probe_argv": stored["health_probe_argv"]},
                                   lambda argv: self._run(argv, root))
        evidence, recovered = outcome["evidence"], outcome["recovered"] is True
        # A second restart that brings the service up is the result that was asked for; an old image is not.
        success = outcome["success"] is True or (recovered and row["action"] == "restart")

        state = "applied" if success else "failed"
        with self.db:
            self.db.execute(
                "UPDATE vps_service_actions SET state=?,evidence_json=?,updated_at=? WHERE action_id=? AND state='applying'",
                (state, _json(evidence), self.now(), action_id),
            )
        self._audit(approver, row["project_id"], action_id, state, {
            "service": row["service"], "action": row["action"],
            "approver": approver, "evidence": evidence,
            "previous_image": row["previous_image"],
        })
        return {"action_id": action_id, "state": state, "evidence": evidence, "recovered": recovered}

    def _reject(self, action_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE vps_service_actions SET state='rejected',updated_at=? "
                            "WHERE action_id=? AND state='prepared'", (self.now(), action_id))

    def recover_interrupted(self) -> list[str]:
        """An action that was running when the writer stopped has an unknown result; it is never run again."""
        rows = self.db.execute("SELECT action_id, project_id FROM vps_service_actions WHERE state='applying'").fetchall()
        for action_id, project_id in [tuple(item) for item in rows]:
            with self.db:
                self.db.execute("UPDATE vps_service_actions SET state='failed',evidence_json=?,updated_at=? WHERE action_id=?",
                                (_json({"error": "interrupted", "outcome": "unknown"}), self.now(), action_id))
            self._audit("writer", project_id, action_id, "failed", {"reason": "interrupted_action"})
        return [str(item[0]) for item in rows]

    def get(self, action_id: str) -> dict[str, Any]:
        row = self._load(action_id)
        approval = json.loads(row["approval_json"])
        policy = self.guard.policy.projects.get(row["project_id"])
        return {"action_id": action_id, "project": row["project_id"],
                "environment": policy.environment if policy else None, "service": row["service"],
                "action": row["action"], "params": json.loads(row["params_json"]), "state": row["state"],
                **json.loads(row["argv_json"]), "recovery_plan": json.loads(row["recovery_json"]),
                "evidence": json.loads(row["evidence_json"]), "prepared_by": row["actor"],
                "approved_by": approval.get("approved_by", ""), "created_at": row["created_at"],
                "updated_at": row["updated_at"], "expires_at": row["created_at"] + ACTION_TTL_SECONDS}
