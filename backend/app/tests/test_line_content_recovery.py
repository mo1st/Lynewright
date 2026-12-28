from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.integrations.recoverable_executor.provider import RecoverableExecutor
from app.services import line_engine
from app.services.line_engine import ProductionLineEngine, _resolve, fresh_references, validate_definition
from app.services.platform_services import PlatformStore, PlatformValidationError

PROJECT = "content-recovery-project"
OPERATIONS = {
    ("demo", "generate_json"): {"schema": {"type": "object"}},
    ("demo", "claims_gate"): {"schema": {"type": "object"}},
    ("demo", "echo"): {"schema": {"type": "object"}},
    ("demo", "post"): {"schema": {"type": "object"}},
}


@pytest.fixture
def engine(tmp_path: Path):
    opened: list[sqlite3.Connection] = []

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(tmp_path / "content-recovery.sqlite3", timeout=10, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        opened.append(connection)
        return connection

    result = ProductionLineEngine(store=PlatformStore(connect), tenant_id="ten_content_recovery")
    yield result
    for connection in opened:
        connection.close()


def _operation(stage_id: str, operation: str, args: dict[str, Any], *, recovery: dict[str, Any] | None = None):
    stage = {"id": stage_id, "kind": "operation", "contract": "demo", "operation": operation,
             "args_template": args}
    if recovery is not None:
        stage["on_content_failure"] = recovery
    return stage


def _definition(*, gate_between: str = "", gate_after: bool = False, recovery: bool = True,
                max_attempts: int = 1) -> dict[str, Any]:
    stages = [_operation("script", "generate_json", {
        "idempotency_key": "{{run.vars.invocation_key}}-script",
        "recovery": "{{run.vars.recovery.claims_gate}}",
    })]
    if gate_between == "gate:review":
        stages.append({"id": "approve_draft", "kind": "gate:review", "items_template": [
            {"label": "Script", "text": "{{stages.script.output.text}}"},
        ]})
    elif gate_between == "gate:choice":
        stages.append({"id": "choose_script", "kind": "gate:choice", "options_template": ["again"]})
    claim = _operation("claims_gate", "claims_gate", {
        "idempotency_key": "{{run.vars.invocation_key}}-claims",
        "script": "{{stages.script.output.text}}",
        "recovery": "{{run.vars.recovery.claims_gate}}",
    })
    if recovery:
        claim["on_content_failure"] = {
            "rerun_from": "script", "max": max_attempts, "note": "Re-check the claim and rewrite the script.",
        }
    stages.append(claim)
    if gate_after:
        stages.extend([
            _operation("post", "post", {"idempotency_key": "{{run.vars.invocation_key}}-post"}),
            {"id": "approve_after", "kind": "gate:review", "items_template": [
                {"label": "Post", "value": "{{stages.post.output.ok}}"},
            ]},
        ])
    return {"stages": stages}


def _save(engine: ProductionLineEngine, definition: dict[str, Any],
          operation_directory: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
    engine.db.put_line("content-line", name="Content recovery", project_id=PROJECT, definition=definition,
                       enabled=True, actor_id="test", operation_directory=operation_directory or OPERATIONS,
                       create_only=True)


def _scheduler(engine: ProductionLineEngine, *, claims: list[str] | None = None,
               block_script: set[int] | None = None, block_items: set[tuple[str, int]] | None = None,
               stale_review_previous: bool = False) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    claims = list(claims or ["wait", "success"])
    block_script = set(block_script or ())
    block_items = set(block_items or ())

    def schedule(run_id: str, stage: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        stage_id = str(stage["id"])
        counts[stage_id] = counts.get(stage_id, 0) + 1
        number = counts[stage_id]
        item_index = kwargs.get("item_index")
        context = (engine._item_context(run_id, stage_id, int(item_index)) if item_index is not None
                   else engine.get_run(run_id)["context"])
        template = stage.get("args_template", {})
        args = _resolve(template, engine._template_context(run_id, context, template))
        reruns = int((context.get("review_reruns") or {}).get(stage_id, 0) or 0)
        if reruns:
            if item_index is None and stage.get("reuse_unchanged", True) is not False:
                reused = engine._reuse_unchanged(run_id, stage, context)
                if reused is not None:
                    return reused
            args = fresh_references(args, f"-rv{reruns}")
        run_key = f"{stage_id}-attempt-{number}"
        calls.append({"stage": stage_id, "number": number, "args": args, "run_key": run_key})
        if item_index is not None:
            engine._stage_item_update(run_id, stage_id, int(item_index), status="running", keep_output=True,
                                      runner_key=run_key, runner_phase="start",
                                      runner_payload=args if isinstance(args, dict) else {})
        else:
            engine._stage_update(run_id, stage_id, status="running", runner_key=run_key,
                                 runner_phase="start", runner_payload=args if isinstance(args, dict) else {},
                                 increment=True)
            engine._set_run(run_id, status="running", current_stage=stage_id)
        if stage_id == "claims_gate" and stale_review_previous and number == 1:
            old_context = engine.get_run(run_id)["context"]
            digest = engine._stage_input_hash(run_id, "script", old_context)
            old_context["review_previous"] = {"script": {"hash": digest, "output": {"text": "stale"}}}
            engine._set_run(run_id, context=old_context)
        if stage_id == "script" and number in block_script:
            return {"run_key": run_key, "status": "queued"}
        if item_index is not None and (stage_id, int(item_index)) in block_items:
            block_items.remove((stage_id, int(item_index)))
            return {"run_key": run_key, "status": "queued"}
        if stage_id == "claims_gate":
            behavior = claims[number - 1] if number <= len(claims) else "success"
            if behavior == "wait":
                return {"run_key": run_key, "status": "queued"}
            if behavior == "fail":
                engine._fail_stage(run_id, stage_id, RuntimeError("claim c-07 contradicted"))
                return {"run_key": run_key, "status": "queued"}
            output = {"ok": True, "seen_recovery": args.get("recovery") if isinstance(args, dict) else None}
        elif stage_id == "script":
            output = {"text": f"script-{number}"}
        else:
            output = {"ok": True}
        if item_index is not None:
            engine._stage_item_update(run_id, stage_id, int(item_index), status="succeeded", output=output)
        else:
            engine._stage_update(run_id, stage_id, status="done", output=output)
            engine._merge_stage_output(run_id, stage_id, output)
            engine._advance(run_id)
        return {"run_key": run_key, "status": "queued"}

    engine._schedule_stage = schedule
    return calls


def _fail_callback(engine: ProductionLineEngine, run_id: str, stage_id: str, error: str) -> None:
    runner = engine._stage_runner(run_id, stage_id) or {}
    line_engine.handle_runner_update({
        "tenant_id": engine.tenant_id, "run_key": str(runner.get("runner_key") or ""),
        "status": "failed", "error": error, "result": {},
        "metadata": {"line_run_id": run_id, "stage_id": stage_id, "phase": "start"},
    })


def _events(run: dict[str, Any], event_type: str) -> list[dict[str, Any]]:
    return [event for event in run["timeline"] if event["type"] == event_type]


def test_content_failure_reruns_source_with_note_fresh_key_and_no_stale_reuse(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _definition())
    calls = _scheduler(engine, claims=["wait", "success"], stale_review_previous=True)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-1"}, project_id=PROJECT)
    _fail_callback(engine, run["id"], "claims_gate", "claim c-07 contradicted")

    completed = engine.get_run(run["id"])
    scripts = [call for call in calls if call["stage"] == "script"]
    claims = [call for call in calls if call["stage"] == "claims_gate"]
    assert completed["status"] == "done"
    assert len(scripts) == len(claims) == 2
    assert scripts[0]["args"]["recovery"] == ""
    assert "Re-check the claim" in scripts[1]["args"]["recovery"]
    assert "claim c-07 contradicted" in scripts[1]["args"]["recovery"]
    assert scripts[1]["args"]["idempotency_key"] != scripts[0]["args"]["idempotency_key"]
    assert scripts[1]["args"]["idempotency_key"].endswith("-rv1")
    assert completed["context"]["content_recovery_attempts"] == {"claims_gate": 1}
    assert len(completed["context"]["vars"]["recovery"]["claims_gate"]) <= 2000
    assert _events(completed, "stage.content_recovery")[0]["detail"]["error"] == "claim c-07 contradicted"
    assert _events(completed, "stage.failed") == [] and _events(completed, "stage.reused") == []


def test_real_scheduler_uses_fresh_recovery_identity_and_clears_stale_review_reuse(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = _definition()
    executor_schema = {
        "type": "object",
        "properties": {
            "idempotency_key": {"type": "string"},
            "intent": RecoverableExecutor.operation_schemas["submit"]["properties"]["intent"],
        },
        "required": ["intent"], "additionalProperties": False,
    }
    definition["stages"][0].update({
        "contract": "lynewright.execution.executor", "operation": "submit",
        "args_template": {
            "idempotency_key": "{{run.vars.invocation_key}}-submit",
            "intent": {
                "execution_reference": "{{run.vars.invocation_key}}-executor",
                "image": "example/image@sha256:" + "a" * 64,
                "argv": ["echo", "{{run.vars.recovery.claims_gate}}"],
                "outputs": {"paths": ["result.json"]},
                "resources": {
                    "cpu_millis": 100, "memory_bytes": 16777216, "process_limit": 10,
                    "workspace_bytes": 1048576, "log_bytes": 0, "wall_time_seconds": 1,
                },
            },
        },
    })
    operation_directory = {
        **OPERATIONS,
        ("lynewright.execution.executor", "submit"): {"schema": executor_schema},
    }
    _save(engine, definition, operation_directory=operation_directory)

    class Operations:
        def resolve_operation(self, _actor: Any, **_kwargs: Any) -> dict[str, Any]:
            return {
                "descriptor": {"read_only": False, "capability": "network:use",
                               "input_schema": executor_schema},
                "entry": {"connection": {}, "transport": ""},
                "operation_id": "demo-operation",
            }

    scheduled: list[dict[str, Any]] = []

    def dispatch(contract: str, operation: str, args: dict[str, Any], **kwargs: Any) -> dict[str, str]:
        scheduled.append({"contract": contract, "operation": operation, "args": dict(args), **kwargs})
        return {"run_key": kwargs["run_key"], "status": "queued"}

    monkeypatch.setattr("app.services.integration_operations.build_tenant_operation_catalog",
                        lambda _tenant: Operations())
    monkeypatch.setattr("app.services.line_runner.schedule_step", dispatch)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-real"}, project_id=PROJECT)
    run_id = run["id"]

    def callback(stage_id: str, status: str, *, error: str = "", result: dict[str, Any] | None = None) -> None:
        runner = engine._stage_runner(run_id, stage_id) or {}
        line_engine.handle_runner_update({
            "tenant_id": engine.tenant_id, "run_key": str(runner.get("runner_key") or ""),
            "status": status, "error": error, "result": result or {},
            "metadata": {"line_run_id": run_id, "stage_id": stage_id, "phase": "start"},
        })

    callback("script", "succeeded", result={"text": "script-1"})
    expected_recovery = "Re-check the claim and rewrite the script.\n\nPrevious failure: claim c-07 contradicted"
    context = engine.get_run(run_id)["context"]
    context["vars"].setdefault("recovery", {})["claims_gate"] = expected_recovery
    digest = engine._stage_input_hash(run_id, "script", context)
    context["review_previous"] = {"script": {"hash": digest, "output": {"text": "stale"}}}
    engine._set_run(run_id, context=context)

    callback("claims_gate", "failed", error="claim c-07 contradicted")
    script_calls = [call for call in scheduled if call["operation"] == "submit"]
    assert len(script_calls) == 2
    first, recovered = script_calls
    assert first["args"]["idempotency_key"] != recovered["args"]["idempotency_key"]
    assert recovered["args"]["idempotency_key"].endswith("-rv1")
    first_reference = first["args"]["intent"]["execution_reference"]
    recovered_reference = recovered["args"]["intent"]["execution_reference"]
    assert first_reference != recovered_reference
    assert recovered_reference.endswith("-rv1")
    assert recovered["args"]["intent"]["argv"][1] == expected_recovery
    assert _events(engine.get_run(run_id), "stage.reused") == []
    assert engine.get_run(run_id)["context"]["_content_recovery_generations"]["script"] == 1


def test_exhausted_budget_fails_with_attempt_count(engine: ProductionLineEngine) -> None:
    _save(engine, _definition())
    _scheduler(engine, claims=["fail", "fail"])
    run = engine.start("content-line", variables={"invocation_key": "run-2"}, project_id=PROJECT)
    failed = engine.get_run(run["id"])
    stage = next(item for item in failed["stages"] if item["stage_id"] == "claims_gate")
    assert failed["status"] == "failed"
    assert stage["error"].startswith("Content recovery attempts used: 1/1.")
    assert len(_events(failed, "stage.content_recovery")) == 1
    assert len(_events(failed, "stage.failed")) == 1
    from app.services.run_failure_channel import readable_error
    assert "1/1" in readable_error(stage["error"])


def test_technical_failure_uses_auto_retry_and_not_content_recovery(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _definition())
    _scheduler(engine, claims=["wait"])
    run = engine.start("content-line", variables={"invocation_key": "run-3"}, project_id=PROJECT)
    automatic: list[str] = []
    monkeypatch.setattr(engine, "_auto_retry", lambda _run, _stage, error, _result: automatic.append(error) or True)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    _fail_callback(engine, run["id"], "claims_gate", "AI provider returned HTTP 503 Service Unavailable")
    current = engine.get_run(run["id"])
    assert automatic == ["AI provider returned HTTP 503 Service Unavailable"]
    assert current["status"] == "running" and _events(current, "stage.content_recovery") == []


def test_synchronous_stage_failure_uses_content_recovery(engine: ProductionLineEngine) -> None:
    _save(engine, _definition())
    _scheduler(engine, claims=["fail", "success"])
    run = engine.start("content-line", variables={"invocation_key": "run-4"}, project_id=PROJECT)
    assert run["status"] == "done"
    assert len(_events(run, "stage.content_recovery")) == 1 and _events(run, "stage.failed") == []


def test_waiting_stage_failure_can_start_content_recovery(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _definition())
    _scheduler(engine, claims=["wait", "success"])
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-waiting-stage"}, project_id=PROJECT)
    runner = engine._stage_runner(run["id"], "claims_gate") or {}
    update = {
        "tenant_id": engine.tenant_id, "run_key": runner["runner_key"], "error": "",
        "result": {"waiting": {"kind": "input"}},
        "metadata": {"line_run_id": run["id"], "stage_id": "claims_gate", "phase": "start"},
    }
    line_engine.handle_runner_update({**update, "status": "waiting"})
    assert engine.get_run(run["id"])["status"] == "waiting"
    line_engine.handle_runner_update({**update, "status": "failed", "error": "claim c-07 contradicted"})
    recovered = engine.get_run(run["id"])
    assert recovered["status"] == "done"
    assert len(_events(recovered, "stage.content_recovery")) == 1


def test_missing_and_dotted_recovery_template_resolve_to_string() -> None:
    assert _resolve("{{run.vars.recovery.claims_gate}}", {"vars": {}}) == ""
    assert _resolve("{{run.vars.recovery.claims.gate}}", {
        "vars": {"recovery": {"claims.gate": "review this"}},
    }) == "review this"
    assert _resolve("{{run.vars.recovery.claims.gate}}", {"vars": {"recovery": "bad-shape"}}) == ""


def test_recovery_path_preserves_existing_nested_and_non_string_values() -> None:
    context = {"vars": {"recovery": {"claims_gate": {"detail": "legacy"},
                                      "claims": {"gate": "nested"},
                                      "claims.gate": "exact"}}}
    assert _resolve("{{run.vars.recovery.claims_gate}}", context) == {"detail": "legacy"}
    assert _resolve("{{run.vars.recovery.claims.gate}}", context) == "nested"
    assert _resolve("{{run.vars.recovery.claims.gate}}", {
        **context, "content_recovery_attempts": {"claims.gate": 1},
    }) == "exact"
    assert _resolve("{{run.vars.recovery.absent}}", {"vars": {"recovery": {}}}) == ""
    assert _resolve("{{run.vars.recovery.absent?}}", {"vars": {"recovery": {}}}) is None


@pytest.mark.parametrize("gate_kind", ["gate:review", "gate:choice"])
def test_validation_refuses_gate_at_target_interval_or_failure(
    engine: ProductionLineEngine, gate_kind: str,
) -> None:
    between = _definition(gate_between=gate_kind)
    with pytest.raises(PlatformValidationError, match="content recovery cannot cross a review gate"):
        validate_definition(between, operation_directory=OPERATIONS)

    target_gate = {
        "stages": [
            {"id": "target", "kind": gate_kind,
             **({"items_template": []} if gate_kind == "gate:review" else {"options_template": []})},
            _operation("claims_gate", "claims_gate", {}, recovery={
                "rerun_from": "target", "max": 1, "note": "try again",
            }),
        ],
    }
    with pytest.raises(PlatformValidationError, match="content recovery cannot cross a review gate"):
        validate_definition(target_gate, operation_directory=OPERATIONS)

    failing_gate = {
        "stages": [
            _operation("script", "generate_json", {}),
            {"id": "claims_gate", "kind": gate_kind,
             **({"items_template": []} if gate_kind == "gate:review" else {"options_template": []}),
             "on_content_failure": {"rerun_from": "script", "max": 1, "note": "try again"}},
        ],
    }
    with pytest.raises(PlatformValidationError, match="content recovery cannot cross a review gate"):
        validate_definition(failing_gate, operation_directory=OPERATIONS)


def test_validation_rejects_invalid_source_budget_and_shape() -> None:
    valid = _definition()
    for maximum in (1, 2):
        valid["stages"][-1]["on_content_failure"]["max"] = maximum
        validate_definition(valid, operation_directory=OPERATIONS)
    bad_max = _definition()
    bad_max["stages"][-1]["on_content_failure"]["max"] = True
    with pytest.raises(PlatformValidationError, match="max"):
        validate_definition(bad_max, operation_directory=OPERATIONS)
    bad_source = _definition()
    bad_source["stages"][-1]["on_content_failure"]["rerun_from"] = "later"
    bad_source["stages"].append(_operation("later", "generate_json", {}))
    with pytest.raises(PlatformValidationError, match="earlier stage"):
        validate_definition(bad_source, operation_directory=OPERATIONS)
    bad_shape = _definition()
    bad_shape["stages"][-1]["on_content_failure"] = {"rerun_from": "script", "max": 1}
    with pytest.raises(PlatformValidationError, match="rerun_from, max and note"):
        validate_definition(bad_shape, operation_directory=OPERATIONS)


def test_transactional_runtime_guard_rechecks_gate_inclusive_interval(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _definition())
    calls = _scheduler(engine, claims=["wait", "success"])
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-gate-race"}, project_id=PROJECT)
    old_line = engine.db.get_line("content-line")
    with engine.db._connection() as db, db:
        row = db.execute(
            "SELECT definition_json FROM production_lines WHERE tenant_id=? AND id=?",
            (engine.tenant_id, "content-line"),
        ).fetchone()
        definition = json.loads(row["definition_json"])
        definition["stages"].insert(1, {"id": "concurrent_review", "kind": "gate:review", "items_template": []})
        db.execute(
            "UPDATE production_lines SET definition_json=? WHERE tenant_id=? AND id=?",
            (json.dumps(definition), engine.tenant_id, "content-line"),
        )
    monkeypatch.setattr(engine.db, "get_line", lambda _line_id: old_line)
    _fail_callback(engine, run["id"], "claims_gate", "claim c-07 contradicted")
    failed = engine.get_run(run["id"])
    assert failed["status"] == "failed"
    assert _events(failed, "stage.content_recovery") == []
    assert len([call for call in calls if call["stage"] == "script"]) == 1


def test_runtime_guard_fails_normally_if_a_gate_enters_recovery_interval(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _definition())
    calls = _scheduler(engine, claims=["wait", "success"])
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-5"}, project_id=PROJECT)
    original_get_line = engine.db.get_line

    def with_new_gate(line_id: str) -> dict[str, Any]:
        line = original_get_line(line_id)
        line["definition"]["stages"].insert(1, {
            "id": "inserted_review", "kind": "gate:review", "items_template": [],
        })
        return line

    monkeypatch.setattr(engine.db, "get_line", with_new_gate)
    _fail_callback(engine, run["id"], "claims_gate", "claim c-07 contradicted")
    failed = engine.get_run(run["id"])
    assert failed["status"] == "failed"
    assert _events(failed, "stage.content_recovery") == []
    assert len([call for call in calls if call["stage"] == "script"]) == 1


def test_recovery_resets_non_gate_suffix_but_never_a_downstream_gate(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _definition(gate_after=True))
    calls = _scheduler(engine, claims=["wait", "success"])
    reset_ids: list[str] = []
    original_reset = engine._reset_rerun_stages

    def capture_reset(run_id: str, **kwargs: Any) -> None:
        reset_ids.extend(kwargs["stage_ids"])
        original_reset(run_id, **kwargs)

    monkeypatch.setattr(engine, "_reset_rerun_stages", capture_reset)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-6"}, project_id=PROJECT)
    _fail_callback(engine, run["id"], "claims_gate", "claim c-07 contradicted")
    waiting = engine.get_run(run["id"])
    assert waiting["status"] == "waiting" and waiting["current_stage"] == "approve_after"
    assert reset_ids == ["script", "claims_gate", "post"]
    post = next(call for call in calls if call["stage"] == "post")
    assert post["args"]["idempotency_key"].endswith("-rv1")


def test_recovery_claim_is_single_winner(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(engine, _definition(max_attempts=2))
    _scheduler(engine, claims=["wait"], block_script={2})
    run = engine.start("content-line", variables={"invocation_key": "run-7"}, project_id=PROJECT)
    stage = engine._stage(run["id"], "claims_gate")
    monkeypatch.setattr(engine, "_advance", lambda *_args, **_kwargs: None)
    assert engine._try_content_recovery(run["id"], stage, "claim contradicted", guard_stage_status="running")
    assert engine.get_run(run["id"])["current_stage"] == "script"
    assert engine._try_content_recovery(run["id"], stage, "duplicate error", guard_stage_status="running")
    current = engine.get_run(run["id"])
    assert current["context"]["content_recovery_attempts"] == {"claims_gate": 1}
    assert len(_events(current, "stage.content_recovery")) == 1


def test_line_without_content_recovery_keeps_existing_failure(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(engine, _definition(recovery=False))
    _scheduler(engine, claims=["wait"])
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-8"}, project_id=PROJECT)
    _fail_callback(engine, run["id"], "claims_gate", "claim c-07 contradicted")
    failed = engine.get_run(run["id"])
    stage = next(item for item in failed["stages"] if item["stage_id"] == "claims_gate")
    assert failed["status"] == "failed" and stage["error"] == "claim c-07 contradicted"
    assert "content_recovery_attempts" not in failed["context"]
    assert _events(failed, "stage.content_recovery") == []


def test_recovered_suffix_ignores_stale_runner_callback(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    _save(engine, _definition())
    calls = _scheduler(engine, claims=["wait", "success"], block_script={2})
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-9"}, project_id=PROJECT)
    old_script_key = next(call["run_key"] for call in calls if call["stage"] == "script")
    _fail_callback(engine, run["id"], "claims_gate", "claim c-07 contradicted")
    current = engine.get_run(run["id"])
    new_script_key = engine._stage_runner(run["id"], "script")["runner_key"]
    assert current["status"] == "running" and current["current_stage"] == "script"
    assert old_script_key != new_script_key
    line_engine.handle_runner_update({
        "tenant_id": engine.tenant_id, "run_key": old_script_key, "status": "failed",
        "error": "stale content error", "result": {},
        "metadata": {"line_run_id": run["id"], "stage_id": "script", "phase": "start"},
    })
    after = engine.get_run(run["id"])
    assert after["status"] == "running" and after["current_stage"] == "script"
    assert _events(after, "stage.failed") == []


def test_waiting_for_each_item_failure_can_start_recovery(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = {"stages": [
        _operation("script", "generate_json", {"idempotency_key": "{{run.vars.invocation_key}}-script"}),
        {"id": "batch", "kind": "for_each", "items": "{{run.vars.items}}", "operation": "demo.echo",
         "input": {"value": "{{item.value}}", "idempotency_key": "{{run.vars.invocation_key}}-{{item_index}}",
                   "recovery": "{{run.vars.recovery.batch}}"},
         "on_item_error": "stop", "on_content_failure": {
             "rerun_from": "script", "max": 1, "note": "Fix the failed item.",
         }},
    ]}
    _save(engine, definition)
    _scheduler(engine, block_items={("batch", 0)})
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-waiting", "items": [{"value": "a"}]},
                       project_id=PROJECT)
    item = engine._stage_item_rows(run["id"], "batch")[0]
    engine._stage_item_update(run["id"], "batch", 0, status="waiting", keep_output=True)
    engine._stage_update(run["id"], "batch", status="waiting", output=engine._for_each_output(run["id"], "batch"))
    engine._set_run(run["id"], status="waiting", current_stage="batch")
    line_engine.handle_runner_update({
        "tenant_id": engine.tenant_id, "run_key": item["runner_key"], "status": "failed",
        "error": "claim c-07 contradicted", "result": {},
        "metadata": {"line_run_id": run["id"], "stage_id": "batch", "item_index": 0, "phase": "start"},
    })
    recovered = engine.get_run(run["id"])
    assert len(_events(recovered, "stage.content_recovery")) == 1
    assert recovered["status"] == "done"


def test_for_each_aggregate_uses_item_error_and_fresh_child_key(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = {"stages": [
        _operation("script", "generate_json", {"idempotency_key": "{{run.vars.invocation_key}}-script"}),
        {"id": "batch", "kind": "for_each", "items": "{{run.vars.items}}", "operation": "demo.echo",
         "input": {"value": "{{item.value}}", "idempotency_key": "{{run.vars.invocation_key}}-{{item_index}}",
                   "recovery": "{{run.vars.recovery.batch}}"},
         "on_item_error": "stop", "on_content_failure": {
             "rerun_from": "script", "max": 1, "note": "Fix the failed item.",
         }},
    ]}
    _save(engine, definition)
    calls = _scheduler(engine, block_items={("batch", 0)})
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-10", "items": [{"value": "a"}]},
                       project_id=PROJECT)
    item = engine._stage_item_rows(run["id"], "batch")[0]
    line_engine.handle_runner_update({
        "tenant_id": engine.tenant_id, "run_key": item["runner_key"], "status": "failed",
        "error": "claim c-07 contradicted", "result": {},
        "metadata": {"line_run_id": run["id"], "stage_id": "batch", "item_index": 0, "phase": "start"},
    })
    current = engine.get_run(run["id"])
    event = _events(current, "stage.content_recovery")[0]
    child_calls = [call for call in calls if call["stage"] == "batch"]
    assert event["detail"]["error"] == "claim c-07 contradicted"
    assert len(child_calls) == 2 and child_calls[1]["args"]["idempotency_key"] != child_calls[0]["args"]["idempotency_key"]
    assert "claim c-07 contradicted" in child_calls[1]["args"]["recovery"]
    assert current["status"] == "done"


# ---- what a failed job printed reaches the writer

JOB_ERROR = ("Integration execution did not succeed: failed (execution exec_" + "a" * 32 + "; job ej_7; task_nonzero_exit "
             "[category=nonzero_exit; exit=1; job=ej_7])")
NOTE = "Re-check the claim and rewrite the script."
LABEL = "\n\nPrevious failure: "


def _store_result(engine: ProductionLineEngine, result: Any, *, tenant_id: str = "") -> None:
    from app.services.integration_operations import IntegrationOperationExecutionStore

    with engine.store.connection() as db, db:
        IntegrationOperationExecutionStore(engine.store, tenant_id=engine.tenant_id)._ensure_schema(db)
        db.execute(
            "INSERT INTO platform_integration_executions (tenant_id,id,prepared_invocation_id,operation_id,status,result_json) "
            "VALUES (?,?,'prep','op','failed',?)",
            (tenant_id or engine.tenant_id, "exec_" + "a" * 32, result if isinstance(result, str) else json.dumps(result)))


def _recovery_text(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch, *, note: str = NOTE) -> str:
    """The recovery text the script stage receives after its checker's job failed."""
    definition = _definition()
    definition["stages"][-1]["on_content_failure"]["note"] = note
    _save(engine, definition)
    calls = _scheduler(engine, claims=["wait", "success"])
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-job"}, project_id=PROJECT)
    _fail_callback(engine, run["id"], "claims_gate", JOB_ERROR)
    done = engine.get_run(run["id"])
    assert done["status"] == "done"
    assert _events(done, "stage.content_recovery")[0]["detail"]["error"] == JOB_ERROR
    text = [call for call in calls if call["stage"] == "script"][1]["args"]["recovery"]
    assert len(text) <= 2000
    return text


@pytest.mark.parametrize("result, findings", [
    # Every item of a report, not only the first three; readable Arabic although the job printed escapes.
    ({"stderr_tail": "", "stdout_tail": json.dumps({"passed": False, "errors": ["سطر 1 طويل", "b", "c", "d", "e"],
                                                    "warnings": ["w"], "scene_timing": [1, 2]}) + "\n"},
     "- سطر 1 طويل\n- b\n- c\n- d\n- e"),
    ({"stdout_tail": json.dumps({"title": ["row 1 is empty", "الجملة طويلة"], "summary": ["missing"]})},
     '{"title": ["row 1 is empty", "الجملة طويلة"], "summary": ["missing"]}'),
    ({"stderr_tail": "## Checks\n- ERROR: row 3 has 19 words\n- ERROR: row 9 repeats row 2\n"},
     "## Checks\n- ERROR: row 3 has 19 words\n- ERROR: row 9 repeats row 2"),
    # Both streams, each line once; a report that passed and the frames of a traceback are left out.
    ({"stderr_tail": 'claims: failed (9 checks)\nfailed c-07: contradicted\nTraceback (most recent call last):\n  File "x.py", line 3\n',
      "stdout_tail": '{"passed": true, "errors": []}\nfailed c-07: contradicted\nfailed c-08: no source\n'},
     "claims: failed (9 checks)\nfailed c-07: contradicted\nfailed c-08: no source"),
    ({"stdout_tail": '{"errors": ["half an emoji \\ud83d"]}'}, "- half an emoji ?"),
])
def test_recovery_text_carries_everything_the_failed_job_reported(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch, result: dict[str, Any], findings: str,
) -> None:
    _store_result(engine, result)
    assert _recovery_text(engine, monkeypatch) == f"{NOTE}{LABEL}{findings}\n\n{JOB_ERROR}"


def test_secrets_in_job_output_never_reach_the_writer(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    _store_result(engine, {
        "stderr_tail": "refused: password=hunter22 for me@example.com, Authorization: Bearer abcdefgh12345678",
        "stdout_tail": json.dumps({"errors": ["api_key=zxcvbn99 was refused"]}),
    })
    text = _recovery_text(engine, monkeypatch)
    assert "refused" in text
    assert not any(secret in text for secret in ("hunter22", "me@example.com", "abcdefgh12345678", "zxcvbn99"))


@pytest.mark.parametrize("stored", [
    None, {}, {"stdout_tail": "", "stderr_tail": " \n"}, {"stdout_tail": '{"passed": true, "errors": []}'}, "not json", "[]",
])
def test_recovery_text_is_unchanged_when_the_job_stored_nothing_usable(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch, stored: Any,
) -> None:
    if stored is not None:
        _store_result(engine, stored)
    assert _recovery_text(engine, monkeypatch) == NOTE + LABEL + JOB_ERROR


def test_recovery_text_never_reads_another_tenants_result(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    _store_result(engine, {"stderr_tail": "error: private"}, tenant_id="ten_other")
    assert _recovery_text(engine, monkeypatch) == NOTE + LABEL + JOB_ERROR


@pytest.mark.parametrize("note_length, kept_note", [(300, 300), (1900, 2000 - len(LABEL) - 1000)])
def test_findings_come_before_chatter_and_the_generic_text_when_space_is_short(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch, note_length: int, kept_note: int,
) -> None:
    chatter = [f"measured panel {n} of 60 in a quiet way" for n in range(60)]
    findings = [f"- ERROR: row {n} is too long" for n in range(12)]
    _store_result(engine, {"stderr_tail": "\n".join(chatter), "stdout_tail": "\n".join(findings)})
    text = _recovery_text(engine, monkeypatch, note="n" * note_length)
    assert text.startswith("n" * kept_note) and "\n".join(findings) in text
    assert "measured panel" not in text


def test_findings_that_do_not_fit_are_cut_with_a_mark(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    _store_result(engine, {"stdout_tail": json.dumps({"errors": [f"row {n} is too long" for n in range(150)]})})
    text = _recovery_text(engine, monkeypatch)
    assert text.startswith(f"{NOTE}{LABEL}- row 0 is too long\n- row 1 ") and text.endswith("…")
    assert len(text) == 2000 and "Integration execution" not in text


def test_job_output_that_sounds_technical_does_not_stop_recovery(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_result(engine, {"stderr_tail": "error: HTTP 503 timeout, connection refused"})
    assert "HTTP 503 timeout" in _recovery_text(engine, monkeypatch)


def test_job_output_that_sounds_like_content_does_not_start_recovery(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_result(engine, {"stderr_tail": "error: schema validation did not match"})
    _save(engine, _definition())
    _scheduler(engine, claims=["wait"])
    run = engine.start("content-line", variables={"invocation_key": "run-technical"}, project_id=PROJECT)
    monkeypatch.setattr(engine, "_auto_retry", lambda *_args: False)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    _fail_callback(engine, run["id"], "claims_gate", JOB_ERROR.replace("nonzero_exit", "timeout"))
    failed = engine.get_run(run["id"])
    assert failed["status"] == "failed" and _events(failed, "stage.content_recovery") == []


# ---- a stage that recovers by itself


def _self_definition(**overrides: Any) -> dict[str, Any]:
    writer = _operation("claims_gate", "claims_gate", {
        "idempotency_key": "{{run.vars.invocation_key}}-claims", "recovery": "{{run.vars.recovery.claims_gate}}",
    }, recovery={"rerun_from": "claims_gate", "max": 1, "note": "Answer with one JSON object."})
    writer.update(overrides)
    return {"stages": [
        _operation("script", "generate_json", {"idempotency_key": "{{run.vars.invocation_key}}-script"}),
        writer,
        _operation("post", "post", {"idempotency_key": "{{run.vars.invocation_key}}-post"}),
    ]}


def test_a_stage_can_rerun_itself_and_leaves_the_earlier_stage_alone(
    engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(engine, _self_definition())
    calls = _scheduler(engine, claims=["wait", "wait"])
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-self"}, project_id=PROJECT)
    first_key = engine._stage_runner(run["id"], "claims_gate")["runner_key"]
    _fail_callback(engine, run["id"], "claims_gate", "The answer is not valid JSON.")

    again = engine.get_run(run["id"])
    assert again["status"] == "running" and again["current_stage"] == "claims_gate"
    assert [call["stage"] for call in calls] == ["script", "claims_gate", "claims_gate"]
    assert calls[2]["args"] == {
        "idempotency_key": "run-self-claims-rv1",
        "recovery": "Answer with one JSON object.\n\nPrevious failure: The answer is not valid JSON.",
    }
    assert again["context"]["stages"]["script"]["output"] == {"text": "script-1"}
    assert _events(again, "stage.content_recovery")[0]["detail"]["rerun_from"] == "claims_gate"

    # The first attempt reports again, late: it must not touch the second one.
    line_engine.handle_runner_update({
        "tenant_id": engine.tenant_id, "run_key": first_key, "status": "failed", "error": "late", "result": {},
        "metadata": {"line_run_id": run["id"], "stage_id": "claims_gate", "phase": "start"},
    })
    assert engine.get_run(run["id"])["status"] == "running"

    _fail_callback(engine, run["id"], "claims_gate", "The answer is not valid JSON.")
    failed = engine.get_run(run["id"])
    stage = next(item for item in failed["stages"] if item["stage_id"] == "claims_gate")
    assert failed["status"] == "failed" and stage["error"].startswith("Content recovery attempts used: 1/1.")


def test_a_stage_that_failed_at_once_reruns_itself_and_the_run_goes_on(engine: ProductionLineEngine) -> None:
    _save(engine, _self_definition())
    calls = _scheduler(engine, claims=["fail", "success"])
    run = engine.start("content-line", variables={"invocation_key": "run-self-sync"}, project_id=PROJECT)
    assert run["status"] == "done"
    assert [call["stage"] for call in calls] == ["script", "claims_gate", "claims_gate", "post"]


def test_real_scheduler_starts_the_same_stage_as_new_work(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    class Operations:
        def resolve_operation(self, _actor: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"descriptor": {"read_only": False, "capability": "network:use", "input_schema": {"type": "object"}},
                    "entry": {"connection": {}, "transport": ""}, "operation_id": "demo-operation"}

    definition = _self_definition()
    del definition["stages"][0]
    _save(engine, definition)
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr("app.services.integration_operations.build_tenant_operation_catalog", lambda _tenant: Operations())
    monkeypatch.setattr("app.services.line_runner.schedule_step", lambda _contract, _operation, args, **kwargs: (
        scheduled.append({"args": args, **kwargs}) or {"run_key": kwargs["run_key"], "status": "queued"}))
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-self-real"}, project_id=PROJECT)
    _fail_callback(engine, run["id"], "claims_gate", "The answer is not valid JSON.")
    first, second = scheduled
    assert first["run_key"] != second["run_key"] and not second["retry"] and not second["resume"]
    assert second["args"]["idempotency_key"] == first["args"]["idempotency_key"] + "-rv1"
    assert "not valid JSON" in second["args"]["recovery"]


def test_self_recovery_claim_is_single_winner(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    definition = _self_definition()
    definition["stages"][1]["on_content_failure"]["max"] = 2
    _save(engine, definition)
    _scheduler(engine, claims=["wait"])
    run = engine.start("content-line", variables={"invocation_key": "run-self-race"}, project_id=PROJECT)
    stage = engine._stage(run["id"], "claims_gate")
    key = engine._stage_runner(run["id"], "claims_gate")["runner_key"]
    monkeypatch.setattr(engine, "_advance", lambda *_args, **_kwargs: None)
    for error in ("bad answer", "duplicate"):
        assert engine._try_content_recovery(run["id"], stage, error, runner_key=key, guard_stage_status="running")
    current = engine.get_run(run["id"])
    assert current["context"]["content_recovery_attempts"] == {"claims_gate": 1}
    assert len(_events(current, "stage.content_recovery")) == 1


def test_self_recovery_never_resets_a_later_gate(engine: ProductionLineEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    definition = _self_definition()
    definition["stages"].insert(2, {"id": "approve", "kind": "gate:review", "items_template": [
        {"label": "Answer", "value": "{{stages.claims_gate.output.ok}}"}]})
    _save(engine, definition)
    _scheduler(engine, claims=["wait", "success"])
    reset: list[str] = []
    original = engine._reset_rerun_stages

    def capture_reset(run_id: str, **kwargs: Any) -> None:
        reset.extend(kwargs["stage_ids"])
        original(run_id, **kwargs)

    monkeypatch.setattr(engine, "_reset_rerun_stages", capture_reset)
    monkeypatch.setattr(line_engine, "ProductionLineEngine", lambda **_kwargs: engine)
    run = engine.start("content-line", variables={"invocation_key": "run-self-gate"}, project_id=PROJECT)
    _fail_callback(engine, run["id"], "claims_gate", "bad answer")
    waiting = engine.get_run(run["id"])
    assert waiting["status"] == "waiting" and waiting["current_stage"] == "approve"
    assert reset == ["claims_gate", "post"]


@pytest.mark.parametrize("kind", ["operation", "stepped_operation", "async_operation"])
def test_validation_allows_the_stage_itself_for_operation_stages(kind: str) -> None:
    extra = ({"status_operation": {"contract": "demo", "operation": "echo"}, "async_ref_path": "job_id"}
             if kind == "async_operation" else {})
    validate_definition(_self_definition(kind=kind, **extra), operation_directory=OPERATIONS)


@pytest.mark.parametrize("stage, message", [
    ({"kind": "for_each", "items": "{{run.vars.items}}", "operation": "demo.echo", "input": {}}, "earlier operation stage"),
    ({"kind": "map", "items": "{{run.vars.items}}", "fields": {"a": "b"}}, "earlier operation stage"),
    ({"kind": "gate:review", "items_template": []}, "cannot cross a review gate"),
    ({"kind": "gate:choice", "options_template": ["a"]}, "cannot cross a review gate"),
])
def test_validation_refuses_the_stage_itself_for_other_kinds(stage: dict[str, Any], message: str) -> None:
    recovery = {"rerun_from": "own", "max": 1, "note": "again"}
    with pytest.raises(PlatformValidationError, match=message):
        validate_definition({"stages": [{"id": "own", **stage, "on_content_failure": recovery}]},
                            operation_directory=OPERATIONS)
