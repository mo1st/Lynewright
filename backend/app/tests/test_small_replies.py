"""Every line, plan, rule, review and run tool answers small, however large the line is."""
from __future__ import annotations

import json

import pytest

import app.database as database
from app.services import runtime_limits
from app.services.line_engine import ProductionLineEngine, ProductionLineStore
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError
from app.services.tool_replies import cut, part_of
from app.tests.test_tool_arguments import PROJECT, connected

CEILING = 20 * 1024


def _definition(kib: int, *, note: str = "") -> dict:
    """A line of the wanted size with a review first; the text is Arabic, two bytes per letter."""
    stages = [{"id": "check", "kind": "gate:review", "items_template": [{"id": "one", "title": "{{run.vars.topic}}"}]}]
    filler = "نص " * 200
    each = (kib * 1024 - 1200) // 5
    text = (filler * (each // len(filler.encode("utf-8")) + 1)).encode("utf-8")[:each].decode("utf-8", "ignore")
    stages += [{"id": f"say-{index}", "kind": "notify", "message_template": text + note} for index in range(5)]
    return {"review_by": "dashboard_or_assistant", "stages": stages}


@pytest.fixture()
def wire(monkeypatch, tmp_path):
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(tmp_path / "limits.sqlite3"))
    monkeypatch.setenv("LYNEWRIGHT_REDIS_URL", "")
    database.init_db()

    async def approved(**kwargs):
        return {"status": "approved", "decision": "approve", "approved_by": "mcp_user:owner"}

    monkeypatch.setattr("app.mcp_server.request_human_approval", approved)
    with connected(monkeypatch) as opened:
        for line_id in ("big", "big-next"):
            opened.engine.db.put_line(line_id, name=f"Line {line_id}", project_id=PROJECT, enabled=True, actor_id="admin",
                                      operation_directory=set(), definition=_definition(150))
        yield opened


VARS = {"topic": "First topic", "script": "بيت " * 3_000, "access_token": "very-secret-value-123"}


def _small(wire, name: str, **arguments):
    text = wire.text(name, **arguments)
    size = len(text.encode("utf-8"))
    print(f"{name}: {size:,}")
    assert size <= CEILING, f"{name}: {size:,} bytes"
    return json.loads(text)


def test_every_line_plan_rule_review_and_run_tool_stays_small_with_a_150_kib_line(wire, monkeypatch) -> None:
    """The lists must not even load everything: list_runs and list_lines return whole outputs and definitions."""
    def everything(*_args, **_kwargs):
        raise AssertionError("A tool loaded every full run or definition into memory.")

    monkeypatch.setattr(ProductionLineEngine, "list_runs", everything)
    monkeypatch.setattr(ProductionLineStore, "list_lines", everything)
    covered = set()

    def small(name: str, **arguments):
        covered.add(name)
        return _small(wire, name, **arguments)

    small("lines.list")
    line = small("lines.get", line_id="big")
    assert line["definition_bytes"] > 145 * 1024 and [stage["id"] for stage in line["stages"]][:2] == ["check", "say-0"]
    run_id = small("runs.start", line_id="big", vars=VARS)["job_id"]
    small("runs.get", run_id=run_id)
    small("runs.list")
    small("runs.diagnose", run_id=run_id)
    small("runs.artifacts", run_id=run_id)
    small("runs.hold", run_id=run_id, reason="Fixing a stage")
    small("runs.release", run_id=run_id)
    small("lines.hold", line_id="big", reason="Fixing a stage")
    small("lines.release", line_id="big")
    assert small("reviews.list")["items"][0]["line_name"] == "Line big"
    review = small("reviews.get", run_id=run_id)
    assert review["stage"]["kind"] == "gate:review" and review["stage"]["left_out"] == ["items_template"] and review["items"][0]["title"] == "First topic"
    small("reviews.list_superseded")

    # plans
    proposal = {"objective": "Large", "line_name": "Large plan", "definition": _definition(150)}
    checked = small("automation.preflight", **proposal)
    assert checked["receipt_ref"].startswith("pfr_") and len(checked["stages"]) == 6
    plan = small("automation.plan", receipt_ref=checked["receipt_ref"])
    reference = {"plan_id": plan["id"], "revision": plan["revision"], "plan_hash": plan["plan_hash"]}
    assert "automation.authorize" in plan["next_step"]
    small("automation.get_plan", plan_id=plan["id"])
    assert "automation.apply" in small("automation.authorize", **reference)["next_step"]
    assert small("automation.authorize", **reference)["status"] == "already_approved"
    new_line = small("automation.apply", **reference)["line_preview"]["id"]
    assert small("automation.activate", line_id=new_line)["status"] == "enabled"
    assert small("automation.activate", line_id=new_line)["status"] == "already_enabled"

    # rules
    saved = small("automation.save_rule", rule={
        "name": "Daily", "trigger_type": "schedule", "trigger_config": {"kind": "daily", "time": "05:00", "timezone": "UTC"},
        "action": {"line_id": "big", "payload": {"topic": "From the rule", "profile": "حرف " * 700}}})
    rule_id = saved["rule"]["id"]
    small("automation.list_rules")
    small("automation.rule_history", automation_id=rule_id)
    small("automation.rule_options")
    move = {"automation_id": rule_id, "target_line_id": "big-next"}
    hash_ = small("automation.prepare_promotion", **move)["plan_hash"]
    small("automation.promote", **move, plan_hash=hash_)
    back = small("automation.prepare_promotion", automation_id=rule_id, mode="rollback")
    small("automation.rollback_promotion", automation_id=rule_id, plan_hash=back["plan_hash"])
    small("automation.delete_rule", automation_id=rule_id)
    small("lines.compare", line_id=new_line, base_line_id="big")

    small("reviews.decide", run_id=run_id, stage_id="check", decision="approve")
    small("runs.get", run_id=run_id)
    other = small("runs.start", line_id="big-next", vars={"topic": "Second"})["job_id"]
    small("runs.cancel", run_id=other)
    small("lines.delete", line_id="big-next")

    listed = {tool["name"] for tool in wire.rpc("tools/list", {})["tools"]}
    of_these = {name for name in listed if name.split(".")[0] in {"lines", "runs", "reviews", "automation"}}
    assert of_these - covered == {"runs.retry_stage", "reviews.close_superseded"}  # same reply code as runs.cancel and list_superseded


def test_one_stage_one_path_and_a_byte_range_of_a_line(wire) -> None:
    definition = wire.engine.db.get_line("big")["definition"]
    stage = wire.call("lines.get", line_id="big", stage_id="say-3")
    assert stage["value"] == definition["stages"][4] and stage["stage_id"] == "say-3"
    text = definition["stages"][4]["message_template"]
    for path in ("stages.say-3.message_template", "/stages/say-3/message_template", "stages.4.message_template"):
        assert wire.call("lines.get", line_id="big", path=path)["value"] == text
    joined, offset = "", 0
    while offset is not None:  # odd lengths never split a two-byte letter
        part = wire.call("lines.get", line_id="big", stage_id="say-3", path="message_template", offset=offset, length=9_999)
        assert len(part["text"].encode("utf-8")) <= 9_999
        joined, offset = joined + part["text"], part["next_offset"]
    assert joined == text
    message = wire.refused("lines.get", line_id="big", stage_id="sya-3")
    assert "'sya-3'" in message and "say-3" in message
    assert wire.call("lines.get", line_id="big", include=["definition"])["definition"] == definition
    plan_part = wire.refused("automation.get_plan", plan_id="apl_unknown")
    assert "not found" in plan_part or "must match" in plan_part


def test_run_variables_and_outputs_on_request_are_redacted(wire) -> None:
    run_id = wire.call("runs.start", line_id="big", vars=VARS)["job_id"]
    short = wire.call("runs.get", run_id=run_id)
    assert short["vars"]["names"] == ["access_token", "script", "topic"] and short["vars"]["bytes"] > 20_000
    values = wire.call("runs.get", run_id=run_id, include=["vars"])["vars"]
    assert values["topic"] == "First topic" and values["access_token"] == "[redacted]" and values["script"] == VARS["script"]
    assert wire.call("runs.get", run_id=run_id, path="vars.topic")["value"] == "First topic"
    assert wire.call("runs.get", run_id=run_id, path="run.vars.access_token")["value"] == "[redacted]"
    assert "very-secret" not in wire.text("runs.get", run_id=run_id, path="vars")
    first = wire.call("runs.get", run_id=run_id, path="vars.script", length=1000)
    assert len(first["text"].encode("utf-8")) <= 1000 and first["next_offset"] == len(first["text"].encode("utf-8"))
    stage = wire.call("runs.get", run_id=run_id, stage_id="check")
    assert stage["value"]["status"] == "waiting"
    everything = wire.call("runs.get", run_id=run_id, verbose=True)
    assert everything["timeline"] and "vars" not in everything  # verbose stays as it was


def test_parts_of_values() -> None:
    data = "aبc".encode("utf-8")  # 1 + 2 + 1 bytes
    assert [cut(data, 0, 2, 9), cut(data, 1, 1, 9), cut(data, 2, 1, 9), cut(data, 99, 5, 9)] == [(0, 1), (1, 3), (1, 3), (4, 4)]
    root = {"a.b": {"c": [1, {"id": "x", "v": False}]}, "secret": "s3"}
    assert part_of(root, "a.b.c.x.v")["value"] is False
    assert part_of(root, "/a.b/c/0")["value"] == 1
    assert part_of(root, "secret", redacted=True)["value"] == "[redacted]"
    with pytest.raises(PlatformNotFoundError, match="Available: 0, x"):
        part_of(root, "a.b.c.7")
    with pytest.raises(PlatformNotFoundError, match="has no fields"):
        part_of(root, "secret.more")


def test_a_shortened_rule_value_can_never_be_saved(wire) -> None:
    long = "text " * 400
    rule = {"name": "Daily", "trigger_type": "schedule", "trigger_config": {"kind": "daily", "time": "05:00", "timezone": "UTC"},
            "action": {"line_id": "big", "payload": {"topic": "t", "profile": long}}}
    rule_id = wire.call("automation.save_rule", rule=rule)["rule"]["id"]
    listed = wire.call("automation.list_rules")
    short = listed["rules"][0]["action"]
    assert "bytes)" in short["payload"]["profile"] and "automation_id" in listed["more"]
    assert "shortened value" in wire.refused("automation.save_rule", automation_id=rule_id, rule={"action": short})
    full = wire.call("automation.list_rules", automation_id=rule_id)["rules"]
    assert len(full) == 1 and full[0]["action"]["payload"]["profile"] == long
    assert wire.call("automation.save_rule", automation_id=rule_id, rule={"action": full[0]["action"]})["status"] == "saved"


def test_the_definition_limit_is_a_setting_and_the_refusal_names_the_largest_stages(wire) -> None:
    large = _definition(200)
    large["stages"][2]["message_template"] += "x" * 5_000
    with pytest.raises(PlatformValidationError) as refused:
        wire.engine.db.put_line("larger", name="Larger", project_id=PROJECT, enabled=False, actor_id="admin",
                                operation_directory=set(), definition=large)
    text = str(refused.value)
    assert text.startswith("Line definition exceeds the 160 KiB limit.")
    assert "Largest stages: say-1 (" in text and "Settings > Limits > Line definition size" in text
    assert "say-1 (" in wire.refused("automation.preflight", objective="Large", line_name="Larger", definition=large)
    slightly = wire.call("automation.preflight", objective="Large", line_name="Larger", definition=_definition(165))
    assert slightly["status"] == "blocked" and "Largest stages: say-" in slightly["issues"][0]["message"]

    field = next(item for item in runtime_limits.FIELDS if item.key == runtime_limits.LINE_DEFINITION_BYTES)
    assert (field.minimum, field.maximum) == (160 * 1024, 512 * 1024)
    assert runtime_limits.defaults()[runtime_limits.LINE_DEFINITION_BYTES] == 160 * 1024
    runtime_limits.update({runtime_limits.LINE_DEFINITION_BYTES: 256 * 1024}, actor="admin")
    checked = wire.call("automation.preflight", objective="Large", line_name="Larger", definition=large, include=["receipt"])
    plan = wire.call("automation.plan", preflight_receipt=checked["preflight_receipt"])  # the whole receipt fits too
    reference = {"plan_id": plan["id"], "revision": 1, "plan_hash": plan["plan_hash"]}
    wire.call("automation.authorize", **reference)
    line = wire.call("automation.apply", **reference)["line_preview"]
    assert line["definition_bytes"] > 195 * 1024
    assert wire.engine.db.get_line(line["id"])["definition"]["stages"][2] == large["stages"][2]
