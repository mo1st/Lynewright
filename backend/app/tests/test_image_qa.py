from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.integrations.image_qa.provider import ImageQAIntegration
from app.services import image_qa as image_qa_module
from app.services.asset_library import ASSET_LIBRARY_SCHEMA_SQL, AssetLibrary
from app.services.capability_context import CapabilityInvocationContext, bind_capability_context
from app.services.line_engine import ProductionLineStore
from app.services.image_qa import (
    IMAGE_QA_SCHEMA_SQL,
    RUBRIC_VERSION,
    ImageQA,
    deterministic_checks,
)
from app.services.platform_services import (
    MediaService,
    PlatformStore,
    PlatformValidationError,
)
from tools.image_qa.image_qa_calibrate import calibrate, load_labels, main, metrics


def _png(width: int = 64, height: int = 64, *, palette=None) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (len(payload).to_bytes(4, "big") + kind + payload
                + (zlib.crc32(kind + payload) & 0xFFFFFFFF).to_bytes(4, "big"))

    palette = palette or [(20, 40, 60, 255)]
    pixels = [bytes(value) for value in palette]
    raw = b"".join(b"\x00" + b"".join(pixels[x % len(pixels)] for x in range(width)) for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "platform.sqlite3"
    connections: list[sqlite3.Connection] = []
    connect_lock = threading.Lock()

    def connect():
        db = sqlite3.connect(db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with connect_lock:
            connections.append(db)
        return db

    store = PlatformStore(connection_factory=connect)
    media_root = tmp_path / "managed"
    media_root.mkdir()
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(media_root))
    monkeypatch.setenv("LYNEWRIGHT_ASSET_LIBRARY_MIN_FREE_BYTES", "0")
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_QA_MODE", "advisory")
    monkeypatch.delenv("LYNEWRIGHT_IMAGE_QA_CALIBRATION_PATH", raising=False)
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_QA_VISION_CALLS_PER_ITEM", "25")
    library = AssetLibrary(store, tenant_id="tenant-test", media_root=media_root)
    service = ImageQA(store, tenant_id="tenant-test", media_root=media_root)
    service._request_human_review = lambda *args: None
    with store.connection() as db:
        ImageQA.ensure_schema(db)
        ProductionLineStore.ensure_schema(db)
        for run_id in ("run-a", "repeat-run", "source-run", "run-30", "run-calibrated",
                       "integration-run", "thumbnail-run"):
            _start_run(db, run_id)
        db.commit()
    yield SimpleNamespace(store=store, root=media_root, library=library, service=service,
                          db_path=db_path, connections=connections)
    for db in connections:
        try:
            db.close()
        except sqlite3.Error:
            pass


def _start_run(db, run_id: str, *, status: str = "running", project_id: str = "project-a") -> None:
    db.execute("""INSERT INTO line_runs(tenant_id,id,line_id,project_id,status,created_at,updated_at)
        VALUES('tenant-test',?,'line-fixture',?,?,0,0)""", (run_id, project_id, status))


def _add_asset(env, *, body: bytes | None = None, source: str | None = "upload",
               kind: str = "illustration") -> dict[str, str]:
    body = body or _png()
    name = f"source-{threading.get_ident()}-{time.time_ns()}.png"
    (env.root / name).write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    metadata = {"stored_as": name, "sha256": digest, "bytes": len(body)}
    if source is not None:
        metadata["source_stage"] = source
    media = MediaService(env.store, tenant_id="tenant-test").create_managed(
        name=name, content_type="image/png", metadata=metadata,
        project_id="project-a",
    )
    asset = env.library.ingest(
        "project-a", media["id"], rights={"license_code": "by", "verification": "verified"},
        metadata={"title_en": "fixture image", "tags": [], "transform": "original"},
        kind=kind, idempotency_key=f"qa:{media['id']}",
    )
    return {"asset_id": asset["asset_id"], "version_id": asset["version_id"],
            "media_id": media["id"], "sha256": digest, "name": name}


def _model_output(**overrides):
    result = {
        "scores": {"alignment": 100, "accuracy": 80, "style": 90, "clarity": 70, "animation": 60},
        "hard_failures": [],
        "findings": [{"criterion": "style", "observation": "Edge weight differs.",
                      "evidence": "upper-left region", "repair": "Match the reference stroke."}],
        "uncertain": False,
    }
    result.update(overrides)
    return result


def _patch_provider(monkeypatch, output=None, *, error=None, calls=None):
    calls = calls if calls is not None else []
    monkeypatch.setattr(image_qa_module, "get_ai_settings", lambda: {"provider": "mock", "model": "mock-model"})
    monkeypatch.setattr(image_qa_module, "selected_provider", lambda settings: "mock")

    def describe(settings, **kwargs):
        calls.append({"settings": settings, **kwargs})
        if error is not None:
            raise error
        return output if output is not None else _model_output()

    monkeypatch.setattr(image_qa_module, "describe_image_json", describe)
    return calls


def _evaluate(env, asset, *, run_id="run-a", brief=None, thumbnail_concept=None):
    body = (env.root / asset["name"]).read_bytes()
    return env.service.evaluate(
        "project-a", asset["asset_id"], asset["version_id"],
        brief or {"beat_id": "n-04", "minimum_width": 64, "minimum_height": 64}, {}, {},
        item_budget={"run_id": run_id}, image_bytes=body, mime="image/png",
        media_id=asset["media_id"], media_sha256=asset["sha256"], media_path=env.root / asset["name"],
        thumbnail_concept=thumbnail_concept,
    )


def _calibration_record(path: Path) -> None:
    path.write_text(json.dumps({
        "schema": "lynewright.image-qa-calibration/1", "rubric_version": RUBRIC_VERSION,
        "example_count": 30, "holdout_count": 10, "holdout_recall": 0.9,
        "calibration_passed": True,
    }), encoding="utf-8")


def test_deterministic_hard_failure_skips_provider_and_stores_exact_result(env, monkeypatch):
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)

    result = _evaluate(env, asset, brief={"beat_id": "n-04", "minimum_width": 80})

    assert calls == []
    assert result["decision"] == "replace"
    assert result["hard_failures"] == ["severe_layout_defect"]
    assert result["evaluator"] is None
    assert set(result) == {"beat_id", "asset_version_id", "rubric_version", "scores", "hard_failures",
                           "findings", "decision", "uncertain", "weighted_score", "evaluator"}


def test_deterministic_image_checks_cover_decode_layout_transparency_and_illustration_colors():
    findings = deterministic_checks(_png(), "image/png", {
        "minimum_width": 80, "minimum_height": 64, "aspect": "portrait", "requires_transparency": True,
    }, {"kind": "illustration"})
    text = " ".join(item["observation"] for item in findings)
    assert "below the beat minimum" in text
    assert "does not fit" in text
    assert "two or fewer colors" in text
    assert "Required transparency is absent" not in text  # PNG has an alpha channel.

    colorful = deterministic_checks(_png(palette=[(0, 0, 0, 255), (50, 50, 50, 255), (100, 100, 100, 255)]),
                                    "image/png", {"minimum_width": 64}, {"kind": "illustration"})
    assert not any("two or fewer colors" in item["observation"] for item in colorful)
    assert any("cannot be decoded" in item["observation"] for item in deterministic_checks(
        _png()[:-5], "image/png", {}, {}))
    assert any("fully transparent" in item["observation"] for item in deterministic_checks(
        _png(palette=[(20, 40, 60, 0)]), "image/png", {}, {}))


def test_exact_adjacent_duplicate_is_reported_and_missing_phash_is_not_tested(env, monkeypatch):
    _patch_provider(monkeypatch)
    env.service._request_human_review = lambda *args: None
    asset = _add_asset(env)
    body = (env.root / asset["name"]).read_bytes()
    result = env.service.evaluate(
        "project-a", asset["asset_id"], asset["version_id"], {"beat_id": "n-04", "minimum_width": 64},
        {"previous_asset_id": asset["asset_id"], "previous_version_id": asset["version_id"]}, {},
        item_budget="repeat-run", image_bytes=body, mime="image/png", media_id=asset["media_id"],
        media_sha256=asset["sha256"], media_path=env.root / asset["name"],
    )
    observations = [item["observation"] for item in result["findings"]]
    assert "repeat_adjacent: exact image repeats a neighboring beat." in observations
    assert "not_tested: adjacent previous perceptual hash is missing." in observations


def test_valid_model_result_uses_server_score_and_sends_only_four_model_fields(env, monkeypatch):
    response = _model_output() | {"overall": 1, "decision": "replace"}
    calls = _patch_provider(monkeypatch, response)
    review_requests = []
    monkeypatch.setattr(ImageQA, "_request_human_review", lambda *args: review_requests.append(args))
    asset = _add_asset(env, body=_png(palette=[(0, 0, 0, 255), (50, 50, 50, 255), (100, 100, 100, 255)]),
                       source=None)
    sdk, allowed = _integration_sdk(env, asset)
    result = ImageQAIntegration().invoke(sdk, "evaluate_asset", {
        "asset_id": asset["asset_id"], "version_id": asset["version_id"], "run_id": "source-run",
        "brief": {"beat_id": "n-04", "minimum_width": 64},
    })

    assert result["weighted_score"] == 85
    assert result["decision"] == "pass"
    assert result["evaluator"] == {"provider": "mock", "model": "mock-model"}
    assert set(calls[0]["json_schema"]["properties"]) == {"scores", "hard_failures", "findings", "uncertain"}
    assert calls[0]["json_schema"]["additionalProperties"] is False
    assert result["findings"][0]["evidence"] == "upper-left region"
    assert allowed[0] == ("media:create", "project-a")
    assert len(review_requests) == 1
    assert set(result) == {"beat_id", "asset_version_id", "rubric_version", "scores", "hard_failures",
                           "findings", "decision", "uncertain", "weighted_score", "evaluator"}


@pytest.mark.parametrize("output", [
    _model_output(scores={"alignment": 101, "accuracy": 80, "style": 90, "clarity": 70, "animation": 60}),
    _model_output(hard_failures=["made_up_failure"]),
    _model_output(scores={"alignment": 100, "accuracy": 80, "style": 90, "clarity": 70,
                          "animation": 60, "extra": 1}),
    _model_output(scores={"alignment": 100, "accuracy": 80, "style": 90, "clarity": 70}),
    _model_output() | {"debug": "unexpected"},
    "not json",
])
def test_invalid_model_output_fails_closed_to_needs_review(env, monkeypatch, output):
    _patch_provider(monkeypatch, output)
    asset = _add_asset(env)

    result = _evaluate(env, asset)

    assert result["decision"] == "needs_review"
    assert result["uncertain"] is True
    assert result["weighted_score"] == 0


def test_thirty_concurrent_evaluations_reserve_exactly_twenty_five_calls(env, monkeypatch):
    calls: list[dict] = []
    calls_lock = threading.Lock()
    _patch_provider(monkeypatch, calls=calls)

    def slow_describe(settings, **kwargs):
        with calls_lock:
            calls.append({"settings": settings, **kwargs})
        time.sleep(0.01)
        return _model_output()

    monkeypatch.setattr(image_qa_module, "describe_image_json", slow_describe)
    asset = _add_asset(env)
    env.service._request_human_review = lambda *args: None

    def evaluate_one(index):
        body = (env.root / asset["name"]).read_bytes()
        return env.service.evaluate(
            "project-a", asset["asset_id"], asset["version_id"], {"beat_id": f"n-{index:02}",
            "minimum_width": 64}, {}, {}, item_budget={"run_id": "run-30"},
            image_bytes=body, mime="image/png", media_id=asset["media_id"],
            media_sha256=asset["sha256"], media_path=env.root / asset["name"],
        )

    with ThreadPoolExecutor(max_workers=30) as pool:
        results = list(pool.map(evaluate_one, range(30)))

    assert len(calls) == 25
    assert sum(row["decision"] == "pass" for row in results) == 25
    assert sum(row["decision"] == "needs_review" for row in results) == 5
    with env.store.connection() as db:
        used = db.execute("SELECT used FROM image_qa_item_budget WHERE project_id=? AND run_id=?",
                          ("project-a", "run-30")).fetchone()[0]
    assert used == 25


def test_unsupported_capability_is_needs_review_and_reason_is_stored(env, monkeypatch):
    error = RuntimeError("mock unsupported provider")
    error.context = {"failure_kind": "unsupported_capability"}
    calls = _patch_provider(monkeypatch, error=error)
    asset = _add_asset(env)

    result = _evaluate(env, asset)

    assert len(calls) == 1
    assert result["decision"] == "needs_review"
    assert result["evaluator"] is None
    with env.store.connection() as db:
        row = db.execute("SELECT evaluator,reason FROM asset_reviews WHERE asset_id=?", (asset["asset_id"],)).fetchone()
    assert row["evaluator"] == "image_qa:no_model"
    assert json.loads(row["reason"])["reason_code"] == "unsupported_capability"


def test_gate_mode_requires_calibration_then_runs_with_valid_record(env, monkeypatch, tmp_path):
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_QA_MODE", "gate")
    monkeypatch.delenv("LYNEWRIGHT_IMAGE_QA_CALIBRATION_PATH", raising=False)
    review_requests = []
    env.service._request_human_review = lambda *args: review_requests.append(args)
    asset = _add_asset(env)
    calls = _patch_provider(monkeypatch)

    with pytest.raises(PlatformValidationError, match="calibration record"):
        _evaluate(env, asset)
    assert calls == []

    calibration = tmp_path / "calibration.json"
    _calibration_record(calibration)
    env.service.calibration_path = calibration
    result = _evaluate(env, asset, run_id="run-calibrated")
    assert env.service.calibration_status()["calibrated"] is True
    assert result["decision"] == "pass"
    assert len(calls) == 1
    assert review_requests == []


def _integration_sdk(env, asset, *, override_record=None):
    allowed: list[tuple[str, str]] = []
    media_service = MediaService(env.store, tenant_id="tenant-test")

    class MediaProxy:
        @property
        def store(self):
            assert allowed, "integration touched the store before sdk._allow"
            return env.store

        def get(self, media_id):
            record = media_service.get(media_id)
            if override_record is not None:
                record.update(override_record)
            return record

    class MediaFacade:
        def read_managed(self, media_id, *, max_bytes):
            assert ("media:read", "project-a") in allowed
            record = media_service.get(media_id)
            return (env.root / record["metadata"]["stored_as"]).read_bytes()

    sdk = SimpleNamespace(
        project_id="project-a", tenant_id="tenant-test", caller=SimpleNamespace(name="fixture reviewer"),
        _media=MediaProxy(), media=MediaFacade(),
        _allow=lambda capability, *, project_id: allowed.append((capability, project_id)),
    )
    return sdk, allowed


@pytest.mark.parametrize("override, message", [
    ({"content_type": "video/mp4"}, "Video and render-extracted"),
    ({"metadata": {"stored_as": "source", "sha256": "0" * 64, "source_stage": "render_extracted_frame"}},
     "extracted from rendered video"),
])
def test_integration_rejects_video_and_render_extracted_media_before_ai(env, monkeypatch, override, message):
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)
    sdk, allowed = _integration_sdk(env, asset, override_record=override)

    with pytest.raises(PlatformValidationError, match=message):
        ImageQAIntegration().invoke(sdk, "evaluate_asset", {
            "asset_id": asset["asset_id"], "version_id": asset["version_id"], "run_id": "integration-run",
            "brief": {"beat_id": "n-04", "minimum_width": 64},
        })

    assert allowed[0] == ("media:create", "project-a")
    assert ("media:read", "project-a") in allowed
    assert calls == []


def test_thumbnail_uses_thumbnail_weights_and_null_or_existing_version_as_supplied(env, monkeypatch):
    calls = _patch_provider(monkeypatch, _model_output(scores={"alignment": 100, "accuracy": 80,
        "clarity": 90, "style": 70}))
    asset = _add_asset(env, kind="thumbnail")
    review_requests = []
    monkeypatch.setattr(ImageQA, "_request_human_review", lambda *args: review_requests.append(args))
    sdk, allowed = _integration_sdk(env, asset)
    result = ImageQAIntegration().invoke(sdk, "evaluate_thumbnail", {
        "asset_id": asset["asset_id"], "media_id": asset["media_id"], "concept": "curiosity",
        "run_id": "thumbnail-run", "brief": {"minimum_width": 64},
    })

    assert result["beat_id"] == "thumbnail:curiosity"
    assert result["asset_version_id"] is None
    assert result["scores"] == {"alignment": 100, "accuracy": 80, "clarity": 90, "style": 70}
    assert result["weighted_score"] == 87
    assert "animation" not in result["scores"]
    assert allowed[0] == ("media:create", "project-a")
    assert len(review_requests) == 1
    assert set(calls[0]["json_schema"]["properties"]["scores"]["properties"]) == {
        "alignment", "accuracy", "clarity", "style"
    }


def test_asset_review_stores_versions_sha_and_human_override_reason(env, monkeypatch):
    _patch_provider(monkeypatch)
    asset = _add_asset(env)
    result = _evaluate(env, asset)
    with env.store.connection() as db:
        row = db.execute("SELECT review_id,evaluator,reason FROM asset_reviews WHERE asset_id=?", (asset["asset_id"],)).fetchone()
    reason = json.loads(row["reason"])
    assert row["evaluator"] == "image_qa:mock:mock-model"
    assert reason["reviewer_version"] == RUBRIC_VERSION
    assert reason["provider"] == "mock" and reason["model"] == "mock-model"
    assert reason["asset_sha256"] == asset["sha256"]

    sdk, allowed = _integration_sdk(env, asset)
    sdk.caller = SimpleNamespace(name="human-owner", client_id="telegram:fixture-link", client_type="external")
    payload = {
        "asset_id": asset["asset_id"], "asset_version_id": asset["version_id"],
        "review_id": row["review_id"], "asset_sha256": asset["sha256"], "decision": "pass",
        "asset_sha256s": [asset["sha256"]],
        "refusals": [{"asset_sha256": asset["sha256"], "feedback": "Please replace the incorrect outline."}],
    }
    with pytest.raises(PlatformValidationError, match="host-bound Telegram"):
        ImageQAIntegration().invoke(sdk, "record_human_review", payload)
    context = CapabilityInvocationContext.from_actor(
        sdk.caller, tenant_id="tenant-test", actor_type="integration-agent",
        entry_point="integration.operation.invoke", project_id="project-a",
        integration_id="lynewright.integration.image-qa",
    )
    with bind_capability_context(context):
        override = ImageQAIntegration().invoke(sdk, "record_human_review", payload)
    assert override["human_decision"] == "replace"
    assert allowed[0] == ("media:read", "project-a")
    with env.store.connection() as db:
        stored = json.loads(db.execute("SELECT human_decision FROM asset_reviews WHERE review_id=?",
                                       (row["review_id"],)).fetchone()[0])
    assert stored == {"asset_sha256": asset["sha256"], "decision": "replace",
                      "reason": "Please replace the incorrect outline.", "reviewer": "human-owner",
                      "reviewer_version": RUBRIC_VERSION}
    assert reason["findings"][0]["evidence"] == "upper-left region"
    assert result["decision"] == "pass"


def test_calibration_status_operation_checks_capability_before_store(env):
    asset = _add_asset(env)
    sdk, allowed = _integration_sdk(env, asset)
    status = ImageQAIntegration().invoke(sdk, "calibration_status", {})
    assert allowed[0] == ("media:read", "project-a")
    assert status == {"mode": "advisory", "calibrated": False, "rubric_version": RUBRIC_VERSION,
                      "holdout_recall": None, "holdout_count": 0}


def test_calibration_harness_metrics_match_synthetic_set(tmp_path, capsys):
    path = Path(__file__).parents[3] / "tools" / "image_qa" / "synthetic_labels.jsonl"
    rows = load_labels(path)
    assert len(rows) == 6
    assert metrics(rows) == {
        "examples": 6, "recall_on_mismatches": 0.75, "precision": 0.75,
        "false_pass_count": 1, "needs_review_rate": 1 / 6, "calls_used": 5,
    }
    record = calibrate(rows)
    assert record["holdout_recall"] == 0.5
    assert record["holdout_count"] == 3
    assert record["example_count"] == 6
    assert record["calibration_passed"] is False
    out = tmp_path / "calibration.json"
    assert main(["--labels", str(path), "--out", str(out)]) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written == record
    assert json.loads(capsys.readouterr().out)["holdout"]["calls_used"] == 3


def test_record_migration_create_statements_match_ensure_schema_ddl():
    migration = Path(__file__).parents[1] / "migrations" / "004_image_qa_budget.sql"
    lines = migration.read_text(encoding="utf-8-sig").splitlines()
    assert lines[:2] == [
        "-- ImageQA.ensure_schema applies this idempotently at service startup.",
        "-- Record of the change; do not run it against a database the service has started on.",
    ]

    def normalized(sql: str) -> list[str]:
        return [" ".join(statement.split()) for statement in sql.split(";") if statement.strip()]

    assert normalized("\n".join(lines[2:])) == normalized(IMAGE_QA_SCHEMA_SQL)
    assert "CREATE TABLE IF NOT EXISTS asset_reviews" in ASSET_LIBRARY_SCHEMA_SQL


# --- Cost-safety and calibration regressions -------------------------------

def test_vision_calls_are_off_by_default_without_an_explicit_budget(env, monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_IMAGE_QA_VISION_CALLS_PER_ITEM", raising=False)
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)

    result = _evaluate(env, asset)

    assert calls == []
    assert result["decision"] == "needs_review" and result["evaluator"] is None
    with env.store.connection() as db:
        reason = json.loads(db.execute("SELECT reason FROM asset_reviews WHERE asset_id=?",
                                       (asset["asset_id"],)).fetchone()[0])
        assert db.execute("SELECT COUNT(*) FROM image_qa_item_budget").fetchone()[0] == 0
    assert reason["reason_code"] == "vision_disabled"


@pytest.mark.parametrize("value", ["26", "-1", "abc", "2.5", "100"])
def test_invalid_vision_budget_is_refused_before_any_call(env, monkeypatch, value):
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_QA_VISION_CALLS_PER_ITEM", value)
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)

    with pytest.raises(PlatformValidationError, match="VISION_CALLS_PER_ITEM"):
        _evaluate(env, asset)
    assert calls == []


def test_configured_budget_below_d2_cap_is_enforced(env, monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_QA_VISION_CALLS_PER_ITEM", "3")
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)

    results = [_evaluate(env, asset, brief={"beat_id": f"n-{i}", "minimum_width": 64}) for i in range(5)]

    assert len(calls) == 3
    assert [row["decision"] for row in results].count("needs_review") == 2


@pytest.mark.parametrize("run_status, project_id", [
    (None, "project-a"),            # invented run id
    ("succeeded", "project-a"),     # finished run
    ("running", "project-b"),       # another project's run
])
def test_budget_requires_an_active_run_in_this_project(env, monkeypatch, run_status, project_id):
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)
    if run_status is not None:
        with env.store.connection() as db:
            _start_run(db, "other-run", status=run_status, project_id=project_id)
            db.commit()

    results = [_evaluate(env, asset, run_id="other-run") for _ in range(3)]
    results += [_evaluate(env, asset, run_id=f"invented-{i}") for i in range(3)]

    assert calls == []
    assert {row["decision"] for row in results} == {"needs_review"}
    with env.store.connection() as db:
        codes = {json.loads(row[0])["reason_code"] for row in db.execute("SELECT reason FROM asset_reviews")}
        assert db.execute("SELECT COUNT(*) FROM image_qa_item_budget").fetchone()[0] == 0
    assert codes == {"item_run_not_active"}


def test_ledger_error_fails_closed_without_a_provider_call(env, monkeypatch):
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)
    with env.store.connection() as db:
        db.execute("""CREATE TRIGGER broken_ledger BEFORE UPDATE ON image_qa_item_budget
            BEGIN SELECT RAISE(ABORT, 'ledger unavailable'); END""")
        db.commit()

    with pytest.raises(sqlite3.Error):
        _evaluate(env, asset)
    assert calls == []


def test_svg_never_consumes_a_vision_reservation(env, monkeypatch):
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128"><rect width="10" height="10"/></svg>'
    result = env.service.evaluate(
        "project-a", asset["asset_id"], None, {"beat_id": "n-04", "minimum_width": 64}, {}, {},
        item_budget={"run_id": "run-a"}, image_bytes=svg, mime="image/svg+xml",
        media_id=asset["media_id"], media_sha256=hashlib.sha256(svg).hexdigest(),
        media_path=env.root / asset["name"],
    )

    assert calls == []
    assert result["decision"] == "needs_review" and result["evaluator"] is None
    with env.store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM image_qa_item_budget").fetchone()[0] == 0


@pytest.mark.parametrize("example_count", [6, None])
def test_gate_refuses_calibration_record_with_fewer_than_thirty_examples(env, monkeypatch, tmp_path, example_count):
    monkeypatch.setenv("LYNEWRIGHT_IMAGE_QA_MODE", "gate")
    calls = _patch_provider(monkeypatch)
    asset = _add_asset(env)
    record = {"schema": "lynewright.image-qa-calibration/1", "rubric_version": RUBRIC_VERSION,
              "holdout_count": 10, "holdout_recall": 1.0, "calibration_passed": True}
    if example_count is not None:
        record["example_count"] = example_count
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    env.service.calibration_path = path

    assert env.service.calibration_status()["calibrated"] is False
    with pytest.raises(PlatformValidationError, match="calibration record"):
        _evaluate(env, asset)
    assert calls == []
