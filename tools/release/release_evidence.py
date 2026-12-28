#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Record and enforce test evidence for release revisions."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

TOOL_VERSION = "1.0.0"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_EVIDENCE_AGE = timedelta(days=14)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return result.stdout.strip()


def parse_junit(data: bytes) -> dict[str, int]:
    root = ET.fromstring(data)
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    cases = list(root.iter("testcase"))

    def count(name: str, child: str) -> int:
        if name in root.attrib:
            return int(root.attrib[name])
        if suites:
            return sum(int(suite.attrib.get(name, "0")) for suite in suites)
        return sum(len(case.findall(child)) for case in cases)

    tests = int(root.attrib["tests"]) if "tests" in root.attrib else (
        sum(int(suite.attrib.get("tests", "0")) for suite in suites) if suites else len(cases)
    )
    failures = count("failures", "failure")
    errors = count("errors", "error")
    skipped = count("skipped", "skipped")
    return {
        "tests": tests,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
        "passed": max(0, tests - failures - errors - skipped),
    }


def record(args: argparse.Namespace) -> int:
    if not SHA_RE.fullmatch(args.commit):
        print("record_failed: commit must be a full lowercase Git SHA", file=sys.stderr)
        return 2
    try:
        repo = Path.cwd()
        commit = git(repo, "rev-parse", "--verify", f"{args.commit}^{{commit}}")
        tree = git(repo, "rev-parse", "--verify", f"{commit}^{{tree}}")
        parents = git(repo, "show", "-s", "--format=%P", commit).split()
        junit_path = Path(args.junit).expanduser()
        junit_bytes = junit_path.read_bytes()
        counts = parse_junit(junit_bytes)
        evidence = {
            "commit": commit,
            "tree": tree,
            "test_counts": counts,
            "base_revision": parents[0] if parents else None,
            "recorded_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "tool_version": TOOL_VERSION,
            "junit_sha256": hashlib.sha256(junit_bytes).hexdigest(),
        }
        if args.ci_run_url:
            evidence["ci_run_url"] = args.ci_run_url
        evidence_dir = Path(args.out).expanduser() / "release-evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        output = evidence_dir / f"{commit}.json"
        output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, ET.ParseError, subprocess.CalledProcessError) as exc:
        print(f"record_failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"release_evidence_recorded={output} sha256={hashlib.sha256(output.read_bytes()).hexdigest()}")
    return 0


def fail(reason: str, detail: str) -> int:
    print(f"{reason}: {detail}", file=sys.stderr)
    return 1


def check(args: argparse.Namespace) -> int:
    if not SHA_RE.fullmatch(args.commit) or not SHA_RE.fullmatch(args.live_revision):
        return fail("not_descendant", "commit and live revision must be full lowercase Git SHAs")
    repo = Path(args.repo).expanduser()
    try:
        ancestry = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", args.live_revision, args.commit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError as exc:
        return fail("not_descendant", f"Git ancestry check could not run ({type(exc).__name__})")
    if ancestry.returncode != 0:
        return fail("not_descendant", f"{args.live_revision} is not an ancestor of {args.commit}")

    evidence_path = Path(args.evidence_dir).expanduser() / f"{args.commit}.json"
    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return fail("evidence_missing", f"no valid evidence for {args.commit}")
    if not isinstance(evidence, dict) or evidence.get("commit") != args.commit:
        return fail("evidence_missing", f"evidence does not match {args.commit}")

    counts = evidence.get("test_counts")
    try:
        tests = int(counts["tests"])
        failures = int(counts["failures"])
        errors = int(counts["errors"])
    except (KeyError, TypeError, ValueError):
        return fail("tests_failed", "evidence has invalid test counts")
    if failures != 0 or errors != 0:
        return fail("tests_failed", f"failures={failures} errors={errors}")
    if tests <= 0:
        # An empty run (nothing collected/selected) is not evidence that anything passed.
        return fail("tests_failed", "evidence records no tests")

    try:
        timestamp = evidence.get("recorded_at")
        if not isinstance(timestamp, str):
            raise ValueError("timestamp is not a string")
        recorded_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if recorded_at.tzinfo is None:
            raise ValueError("timestamp has no timezone")
        age = datetime.now(timezone.utc) - recorded_at.astimezone(timezone.utc)
    except (KeyError, TypeError, ValueError):
        return fail("evidence_stale", "evidence timestamp is invalid")
    if age < timedelta(0) or age >= MAX_EVIDENCE_AGE:
        return fail("evidence_stale", "evidence must be younger than 14 days")
    evidence_hash = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    print(f"release_evidence=PASS commit={args.commit} evidence_sha256={evidence_hash}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--commit", required=True)
    record_parser.add_argument("--junit", required=True)
    record_parser.add_argument("--ci-run-url")
    record_parser.add_argument("--out", required=True)
    record_parser.set_defaults(run=record)
    check_parser = commands.add_parser("check")
    check_parser.add_argument("--commit", required=True)
    check_parser.add_argument("--live-revision", required=True)
    check_parser.add_argument("--evidence-dir", required=True)
    check_parser.add_argument("--repo", required=True)
    check_parser.set_defaults(run=check)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
