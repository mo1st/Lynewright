"""Compare stored QA predictions with owner labels without making model calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

RUBRIC_VERSION = "visual-qa@1"
LABELS = {"pass", "repair", "replace"}
PREDICTIONS = LABELS | {"needs_review"}


def load_labels(path: str | Path) -> list[dict[str, Any]]:
    rows = []
    for line_number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"line {line_number} is not JSON") from exc
        if not isinstance(row, dict):
            raise ValueError(f"line {line_number} must be an object")
        if not isinstance(row.get("beat_text"), str) or len(row["beat_text"]) > 2000:
            raise ValueError(f"line {line_number} has invalid beat_text")
        if not isinstance(row.get("claims"), list) or any(not isinstance(item, str) for item in row["claims"]):
            raise ValueError(f"line {line_number} has invalid claims")
        if not (isinstance(row.get("media_id"), str) and row["media_id"]
                or isinstance(row.get("image_path"), str) and row["image_path"]):
            raise ValueError(f"line {line_number} needs media_id or image_path")
        if row.get("label") not in LABELS or row.get("split") not in {"tune", "holdout"}:
            raise ValueError(f"line {line_number} has an invalid label or split")
        if not isinstance(row.get("reason"), str) or len(row["reason"]) > 1000:
            raise ValueError(f"line {line_number} has invalid reason")
        prediction = row.get("prediction")
        if not isinstance(prediction, dict) or prediction.get("decision") not in PREDICTIONS:
            raise ValueError(f"line {line_number} needs a stored prediction decision")
        calls = prediction.get("calls_used")
        if type(calls) is not int or calls < 0:
            raise ValueError(f"line {line_number} has invalid calls_used")
        rows.append(row)
    if not rows:
        raise ValueError("labels file is empty")
    return rows


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    actual = [row["label"] != "pass" for row in rows]
    predicted = [row["prediction"]["decision"] != "pass" for row in rows]
    true_positive = sum(a and p for a, p in zip(actual, predicted))
    actual_mismatches = sum(actual)
    predicted_mismatches = sum(predicted)
    needs_review = sum(row["prediction"]["decision"] == "needs_review" for row in rows)
    return {
        "examples": total,
        "recall_on_mismatches": true_positive / actual_mismatches if actual_mismatches else None,
        "precision": true_positive / predicted_mismatches if predicted_mismatches else None,
        "false_pass_count": sum(a and row["prediction"]["decision"] == "pass" for a, row in zip(actual, rows)),
        "needs_review_rate": needs_review / total if total else 0.0,
        "calls_used": sum(row["prediction"]["calls_used"] for row in rows),
    }


def calibrate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    tune = [row for row in rows if row["split"] == "tune"]
    holdout = [row for row in rows if row["split"] == "holdout"]
    holdout_metrics = metrics(holdout)
    recall = holdout_metrics["recall_on_mismatches"]
    return {
        "schema": "lynewright.image-qa-calibration/1",
        "rubric_version": RUBRIC_VERSION,
        "example_count": len(rows),
        "tune": metrics(tune),
        "holdout": holdout_metrics,
        "holdout_recall": recall,
        "holdout_count": len(holdout),
        "calibration_passed": bool(len(rows) >= 30 and len(holdout) >= 10 and recall is not None and recall >= 0.90),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    result = calibrate(load_labels(args.labels))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"tune": result["tune"], "holdout": result["holdout"],
                      "holdout_recall": result["holdout_recall"], "holdout_count": result["holdout_count"],
                      "calibration_passed": result["calibration_passed"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
