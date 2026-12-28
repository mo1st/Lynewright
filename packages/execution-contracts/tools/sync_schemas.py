"""Generate or check JSON Schemas for the Node source-build contracts."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT))

from execution_contracts import (  # noqa: E402
    NodeMcpBuildIntent, SourceBuildResult, SourceBuildWorkerCapabilities, SourceDependencyBundle,
    SourceRuntimeIntent, SourceRuntimeWorkerCapabilities,
)


SCHEMAS = {
    "node-mcp-build-intent-v1.schema.json": NodeMcpBuildIntent,
    "source-build-result-v1.schema.json": SourceBuildResult,
    "source-build-worker-capabilities-v1.schema.json": SourceBuildWorkerCapabilities,
    "source-dependency-bundle-v1.schema.json": SourceDependencyBundle,
    "source-runtime-intent-v1.schema.json": SourceRuntimeIntent,
    "source-runtime-worker-capabilities-v1.schema.json": SourceRuntimeWorkerCapabilities,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail if checked-in schemas are stale.")
    args = parser.parse_args()
    schema_dir = PACKAGE_ROOT / "execution_contracts" / "schemas"
    stale: list[str] = []
    for filename, model in SCHEMAS.items():
        path = schema_dir / filename
        expected = json.dumps(model.model_json_schema(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != expected:
                stale.append(filename)
        else:
            path.write_text(expected, encoding="utf-8")
            print(f"wrote {filename}")
    if stale:
        print("stale schemas: " + ", ".join(stale), file=sys.stderr)
        return 1
    if args.check:
        print("source-build schemas are current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
