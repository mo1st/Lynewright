# Image QA calibration

You supply the real `labels.jsonl` after collecting at least 30 examples labelled by a person, including at least 10 holdout examples. Labels are never created or inferred by a model.

Each real line contains `beat_text`, `claims`, `media_id` or `image_path`, `label` (`pass`, `repair`, or `replace`), `reason`, `split` (`tune` or `holdout`), and a stored `prediction` object with `decision` and `calls_used`. Predictions come from a recorded evaluation; the harness never calls a provider or reads image bytes.

Run from this directory:

```bash
python -m image_qa_calibrate --labels labels.jsonl --out calibration_record.json
```

The harness writes a `visual-qa@1` calibration record. Gate mode accepts it only when holdout recall is at least 0.90, the holdout has at least 10 examples, and the record covers at least 30 owner-labelled examples. `synthetic_labels.jsonl` is six explicitly synthetic metric fixtures and must never be treated as calibration evidence.
