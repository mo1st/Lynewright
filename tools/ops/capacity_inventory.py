#!/usr/bin/env python3
"""Read-only inventory of source builds, runtimes, and local Podman images."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import selectors
import signal
import sqlite3
import subprocess
import sys
import time
from urllib.parse import quote


EXPECTED_BASENAMES = {
    "builder": "source-builds.sqlite3",
    "runtime": "runtimes.sqlite3",
    "backend": "lynewright.sqlite3",
}
JSON_OUTPUT_LIMIT = 8 * 1024 * 1024
OUTPUT_CHUNK = 64 * 1024
PODMAN_TIMEOUT_SECONDS = 30
INSPECT_BATCH_SIZE = 32
RECENT_SECONDS = 7 * 24 * 60 * 60
DIGEST_SUFFIX = re.compile(r"@sha256:([0-9a-f]{64})")
HEX_IMAGE_ID = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
INACTIVE_RUNTIME_STATES = {"stopped", "cancelled"}
ACTIVE_BUILD_PHASES = {"claimed", "executing", "packaging", "releasing"}
FAILED_BUILD_STATES = {"failed", "cancelled", "reported_failed"}


class InventoryError(RuntimeError):
    pass


class PodmanReadError(RuntimeError):
    pass


class OutputLimitError(PodmanReadError):
    pass


def _sqlite_uri(path: Path) -> str:
    return "file:" + quote(str(path), safe="/:") + "?mode=ro"


def _open_readonly(value: str, key: str) -> tuple[sqlite3.Connection, Path]:
    path = Path(value).expanduser()
    expected = EXPECTED_BASENAMES[key]
    if path.name != expected:
        raise InventoryError(f"{key} database basename must be {expected}.")
    if path.is_symlink():
        raise InventoryError(f"{key} database path must not be a symlink.")
    try:
        absolute = path.resolve(strict=True)
        if not absolute.is_file() or absolute.name != expected:
            raise InventoryError(f"{key} database path is not the expected file.")
        connection = sqlite3.connect(_sqlite_uri(absolute), uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=1")
        return connection, absolute
    except (OSError, sqlite3.Error) as exc:
        raise InventoryError(f"{key} database cannot be opened read-only: {exc}") from None


def _read_table(connection: sqlite3.Connection, table: str, columns: tuple[str, ...]):
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return [], set(columns), False
    actual = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
    missing = set(columns) - actual
    selected = [column for column in columns if column in actual]
    if not selected:
        return [], missing, True
    rows = [dict(row) for row in connection.execute(f"SELECT {','.join(selected)} FROM {table}")]
    return rows, missing, True


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _strings(child)


def _parse_json(value):
    try:
        return json.loads(value), None
    except (TypeError, ValueError):
        return None, "invalid_json"


def _epoch(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _byte_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _image_id(value):
    text = str(value or "").strip()
    if HEX_IMAGE_ID.fullmatch(text):
        return "sha256:" + text.lower()
    return text.lower()


def _json_rows(raw: bytes):
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise PodmanReadError("Podman returned invalid JSON.") from exc
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("Images", "images", "Containers", "containers"):
            if isinstance(value.get(key), list):
                return value[key]
        return [value]
    raise PodmanReadError("Podman JSON did not contain rows.")


def _allowed_podman_args(args: list[str]) -> bool:
    return (
        args == ["image", "ls", "--format", "json"]
        or args == ["ps", "-a", "--format", "json"]
        or (len(args) > 2 and args[:2] == ["image", "inspect"])
    )


def _kill_process(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _run_podman_json(args: list[str], runner=None, *, timeout=PODMAN_TIMEOUT_SECONDS,
                     max_bytes=JSON_OUTPUT_LIMIT) -> bytes:
    if not _allowed_podman_args(args):
        raise InventoryError("capacity inventory attempted a Podman command outside its read-only allowlist.")
    if runner is not None:
        raw = runner(args, timeout=timeout, max_bytes=max_bytes)
        output = raw.encode() if isinstance(raw, str) else bytes(raw)
        if len(output) > max_bytes:
            raise OutputLimitError("Podman JSON output exceeded the configured output limit.")
        return output

    process = subprocess.Popen(
        ["podman", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
    )
    output = bytearray()
    deadline = time.monotonic() + timeout
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process(process)
                raise PodmanReadError("Podman command timed out.")
            events = selector.select(min(remaining, 0.25))
            for key, _ in events:
                chunk = os.read(key.fd, min(OUTPUT_CHUNK, max_bytes + 1 - len(output)))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output.extend(chunk)
                if len(output) > max_bytes:
                    _kill_process(process)
                    raise OutputLimitError("Podman JSON output exceeded the configured output limit.")
        return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        if return_code:
            raise PodmanReadError(f"Podman exited with status {return_code}.")
        return bytes(output)
    except BaseException:
        if process.poll() is None:
            _kill_process(process)
        raise
    finally:
        selector.close()
        if process.stdout:
            process.stdout.close()


def _load_lines_json(path: Path | None):
    digests = set()
    if path is None:
        return digests, None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and isinstance(value.get("structuredContent"), dict):
            value = value["structuredContent"]
        items = value.get("items") if isinstance(value, dict) else None
        if not isinstance(items, list):
            return digests, "lines_json_missing_items"
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("enabled"), bool):
                return digests, "lines_json_item_invalid"
            if item["enabled"] is not True:
                continue
            definition = item.get("definition")
            if definition is None:
                return digests, "enabled_line_definition_missing"
            for text in _strings(definition):
                digests.update(match.group(1) for match in DIGEST_SUFFIX.finditer(text))
        return digests, None
    except (OSError, UnicodeDecodeError, ValueError):
        return digests, "lines_json_unreadable"


def _deploy_image_refs(deploy_dir: Path):
    expected = [deploy_dir / "deploy.yml"]
    backups = [
        path for path in deploy_dir.iterdir()
        if path.is_file() and re.fullmatch(r"deploy\.yml\.(?:pre-|bak-).+", path.name)
    ]
    backups.sort(key=lambda path: (path.stat().st_mtime, path.name), reverse=True)
    expected.extend(backups[:5])
    refs = set()
    missing = []
    for path in expected:
        if not path.is_file():
            missing.append(str(path.resolve(strict=False)))
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            missing.append(str(path.resolve(strict=False)))
            continue
        for line in text.splitlines():
            if not re.search(r"(?i)\bimage\s*:", line):
                continue
            value = re.split(r"(?i)\bimage\s*:", line, maxsplit=1)[1].strip()
            value = value.split("#", 1)[0].strip().strip("'\"")
            defaults = re.findall(r"\$\{[^}:]+:-([^}]+)\}", value)
            candidates = defaults or [value]
            for candidate in candidates:
                candidate = candidate.strip().strip("'\"")
                if candidate and re.search(r"(?i)(?:api|dashboard)", candidate):
                    refs.add(candidate)
    return refs, missing, [str(path.resolve(strict=False)) for path in expected if path.is_file()]


def _image_names(row: dict) -> set[str]:
    names = set()
    values = row.get("Names", row.get("names", []))
    if isinstance(values, str):
        values = [values]
    if isinstance(values, list):
        names.update(str(value) for value in values if value)
    repository = row.get("Repository", row.get("repository"))
    tag = row.get("Tag", row.get("tag"))
    if repository and tag and str(tag) not in {"<none>", "none"}:
        names.add(f"{repository}:{tag}")
    return names


def _labels(row: dict) -> dict:
    labels = row.get("Labels")
    if not isinstance(labels, dict):
        labels = (row.get("Config") or {}).get("Labels", {})
    return labels if isinstance(labels, dict) else {}


def _container_image_refs(row: dict) -> set[str]:
    refs = set()
    for key in ("ImageID", "ImageId", "Image", "ImageName", "ImageNames"):
        value = row.get(key)
        if isinstance(value, str) and value:
            refs.add(value)
        elif isinstance(value, list):
            refs.update(str(item) for item in value if item)
    return refs


def _add_result(targets, item_id, kind, reasons):
    if reasons:
        targets.append({"id": str(item_id), "kind": kind, "reasons": sorted(set(reasons))})


def _classify(item_id, kind, protected_reasons, unknown_reasons, *, bytes_value=0,
              release_reason="old_unreferenced"):
    protected_reasons = sorted(set(protected_reasons))
    unknown_reasons = sorted(set(unknown_reasons))
    if protected_reasons:
        return "protected", {"id": str(item_id), "kind": kind, "reasons": protected_reasons}
    if unknown_reasons:
        return "unknown", {"id": str(item_id), "kind": kind, "reasons": unknown_reasons}
    return "releasable", {
        "id": str(item_id), "kind": kind, "bytes": _byte_count(bytes_value),
        "reason": release_reason,
    }


def _load_podman(runner=None):
    errors = []
    try:
        listed = _json_rows(_run_podman_json(["image", "ls", "--format", "json"], runner))
    except (OSError, PodmanReadError, InventoryError) as exc:
        return {}, set(), False, False, [f"podman_image_list_unavailable:{exc}"]

    images = {}
    inspect_ids = []
    inspect_ok = True
    for row in listed:
        if not isinstance(row, dict):
            errors.append("podman_image_row_invalid")
            inspect_ok = False
            continue
        raw_id = row.get("Id", row.get("ID", row.get("id")))
        normalized = _image_id(raw_id)
        if not normalized:
            errors.append("podman_image_id_missing")
            inspect_ok = False
            continue
        images[normalized] = {
            "id": normalized,
            "names": _image_names(row),
            "refs": set(_image_names(row)),
            "digest_hashes": set(),
            "created_at": _epoch(row.get("CreatedAt", row.get("Created", row.get("created")))),
            "bytes": row.get("Size", row.get("size", 0)),
            "inspect_ok": False,
            "build_ids": set(),
        }
        for name in images[normalized]["names"]:
            tag = name.rsplit(":", 1)[-1]
            if re.fullmatch(r"bld_[a-f0-9]{32}", tag):
                images[normalized]["build_ids"].add(tag)
        inspect_ids.append(normalized)

    for offset in range(0, len(inspect_ids), INSPECT_BATCH_SIZE):
        batch = inspect_ids[offset:offset + INSPECT_BATCH_SIZE]
        try:
            inspected = _json_rows(_run_podman_json(["image", "inspect", *batch], runner))
        except (OSError, PodmanReadError, InventoryError) as exc:
            inspect_ok = False
            errors.append(f"podman_image_inspect_unavailable:{exc}")
            continue
        for row in inspected:
            if not isinstance(row, dict):
                errors.append("podman_image_inspect_row_invalid")
                inspect_ok = False
                continue
            image_key = _image_id(row.get("Id", row.get("ID", row.get("id"))))
            image = images.get(image_key)
            if image is None:
                errors.append("podman_image_inspect_id_unmatched")
                inspect_ok = False
                continue
            for key in ("RepoTags", "RepoDigests"):
                values = row.get(key, [])
                if isinstance(values, str):
                    values = [values]
                if isinstance(values, list):
                    refs = {str(value) for value in values if value}
                    image["refs"].update(refs)
                    if key == "RepoTags":
                        image["names"].update(refs)
            for text in _strings(row):
                image["digest_hashes"].update(match.group(1) for match in DIGEST_SUFFIX.finditer(text))
                if re.fullmatch(r"sha256:[0-9a-f]{64}", text, re.IGNORECASE):
                    image["digest_hashes"].add(text.split(":", 1)[1].lower())
            image["created_at"] = _epoch(row.get("Created", row.get("CreatedAt"))) or image["created_at"]
            size = row.get("Size", row.get("VirtualSize", image["bytes"]))
            image["bytes"] = size
            labels = _labels(row)
            build_id = labels.get("lynewright.source.build")
            if isinstance(build_id, str) and build_id:
                image["build_ids"].add(build_id)
            for name in image["names"]:
                tag = name.rsplit(":", 1)[-1]
                if re.fullmatch(r"bld_[a-f0-9]{32}", tag):
                    image["build_ids"].add(tag)
            image["inspect_ok"] = True

    try:
        containers = _json_rows(_run_podman_json(["ps", "-a", "--format", "json"], runner))
        containers_ok = True
    except (OSError, PodmanReadError, InventoryError) as exc:
        containers = []
        containers_ok = False
        errors.append(f"podman_container_list_unavailable:{exc}")

    container_refs = set()
    for row in containers:
        if isinstance(row, dict):
            container_refs.update(_container_image_refs(row))
        else:
            containers_ok = False
            errors.append("podman_container_row_invalid")
    return images, container_refs, inspect_ok, containers_ok, errors


def build_inventory(*, builder_db: str, runtime_db: str, backend_db: str, deploy_dir: str,
                    lines_json: str | None = None, images: bool = False, podman_runner=None,
                    now: float | None = None) -> tuple[dict, dict[str, str]]:
    connections = {}
    paths = {}
    try:
        for key, value in (("builder", builder_db), ("runtime", runtime_db), ("backend", backend_db)):
            connections[key], paths[key] = _open_readonly(value, key)
        now = time.time() if now is None else now
        builder_rows, builder_missing, builder_table = _read_table(
            connections["builder"], "builds", ("id", "phase", "result_json")
        )
        runtime_rows, runtime_missing, runtime_table = _read_table(
            connections["runtime"], "runtimes", ("id", "intent_json", "phase")
        )
        backend_build_rows, backend_build_missing, backend_build_table = _read_table(
            connections["backend"], "integration_source_builds",
            ("id", "draft_id", "created_at", "state", "result_json")
        )
        backend_runtime_rows, backend_runtime_missing, backend_runtime_table = _read_table(
            connections["backend"], "source_runtimes", ("id", "build_id", "state", "created_at")
        )
        line_rows, line_missing, line_table = _read_table(
            connections["backend"], "production_lines", ("id", "enabled", "definition_json")
        )
    finally:
        for connection in connections.values():
            connection.close()

    builder_ok = builder_table and not builder_missing
    runtime_ok = runtime_table and not runtime_missing
    backend_build_ok = backend_build_table and not backend_build_missing
    backend_runtime_ok = backend_runtime_table and not backend_runtime_missing
    lines_ok = line_table and not line_missing
    runtime_coverage_ok = runtime_ok and backend_runtime_ok

    line_digests = set()
    line_issue = None
    if lines_ok:
        for row in line_rows:
            try:
                enabled = int(row.get("enabled"))
            except (TypeError, ValueError, OverflowError):
                line_issue = "enabled_line_state_invalid"
                continue
            if enabled not in (0, 1):
                line_issue = "enabled_line_state_invalid"
                continue
            if enabled != 1:
                continue
            definition, error = _parse_json(row.get("definition_json"))
            if error:
                line_issue = "enabled_line_definition_invalid"
                continue
            for text in _strings(definition):
                line_digests.update(match.group(1) for match in DIGEST_SUFFIX.finditer(text))
    else:
        line_issue = "enabled_line_database_schema_unavailable"
    saved_digests, saved_issue = _load_lines_json(Path(lines_json).expanduser().resolve() if lines_json else None)
    line_digests.update(saved_digests)
    line_complete = lines_ok and line_issue is None and saved_issue is None

    deploy_dir_path = Path(deploy_dir).expanduser().resolve()
    try:
        deploy_refs, deploy_missing, deploy_files = _deploy_image_refs(deploy_dir_path)
        deploy_complete = not deploy_missing
    except OSError:
        deploy_refs, deploy_missing, deploy_files, deploy_complete = set(), [str(deploy_dir_path)], [], False

    podman_images = {}
    container_refs = set()
    inspect_ok = containers_ok = False
    podman_errors = []
    if images:
        podman_images, container_refs, inspect_ok, containers_ok, podman_errors = _load_podman(podman_runner)

    build_metadata = {str(row.get("id")): row for row in backend_build_rows if row.get("id") is not None}
    builds = {str(row.get("id")): {"worker": row, "backend": build_metadata.get(str(row.get("id")))}
              for row in builder_rows if row.get("id") is not None}
    for build_id, row in build_metadata.items():
        builds.setdefault(build_id, {"worker": None, "backend": row})

    reasons_by_build = defaultdict(set)
    unknown_by_build = defaultdict(set)
    latest_by_draft = {}
    draft_rows = defaultdict(list)
    draft_inventory_ok = backend_build_ok
    if backend_build_table and "id" not in backend_build_missing:
        for build_id, row in build_metadata.items():
            draft_id = row.get("draft_id")
            created = _epoch(row.get("created_at"))
            if draft_id is None or created is None:
                unknown_by_build[build_id].add("draft_or_creation_metadata_missing")
                draft_inventory_ok = False
                continue
            draft_rows[str(draft_id)].append((created, build_id))
        for draft_id, rows in draft_rows.items():
            latest_by_draft[max(rows)[1]] = draft_id
        for build_id in latest_by_draft:
            reasons_by_build[build_id].add("newest_build_for_draft")

    runtimes = {}
    runtime_reference_unknown = False

    def add_runtime(runtime_id, build_id, status, created_at, source):
        record = runtimes.setdefault(str(runtime_id), {"build_ids": set(), "states": [], "created": [], "sources": set()})
        if build_id:
            record["build_ids"].add(str(build_id))
        if status is not None:
            record["states"].append(str(status))
        created_epoch = _epoch(created_at)
        if created_epoch is not None:
            record["created"].append(created_epoch)
        record["sources"].add(source)

    for row in runtime_rows:
        runtime_id = row.get("id")
        intent, error = _parse_json(row.get("intent_json"))
        build = intent.get("build_intent") if isinstance(intent, dict) else None
        build_id = build.get("build_id") if isinstance(build, dict) else None
        if build_id and not re.fullmatch(r"bld_[a-f0-9]{32}", str(build_id)):
            build_id = None
        if runtime_id is None:
            runtime_reference_unknown = True
            continue
        add_runtime(runtime_id, build_id, row.get("phase"), None, "runtime-db")
        if error or not build_id:
            runtimes[str(runtime_id)]["sources"].add("intent_invalid")
            runtime_reference_unknown = True
        elif build_id not in builds:
            runtimes[str(runtime_id)]["sources"].add("build_reference_missing")
            runtime_reference_unknown = True

    for row in backend_runtime_rows:
        if row.get("id") is not None:
            runtime_id = str(row["id"])
            build_id = row.get("build_id")
            add_runtime(runtime_id, build_id, row.get("state"), row.get("created_at"), "backend-db")
            if not build_id:
                runtimes[runtime_id]["sources"].add("reference_invalid")
                runtime_reference_unknown = True
            elif str(build_id) not in builds:
                runtimes[runtime_id]["sources"].add("build_reference_missing")
                runtime_reference_unknown = True
        else:
            runtime_reference_unknown = True
    runtime_coverage_ok = runtime_coverage_ok and not runtime_reference_unknown

    runtime_ids_by_build = defaultdict(set)
    for runtime_id, runtime in runtimes.items():
        for build_id in runtime["build_ids"]:
            runtime_ids_by_build[build_id].add(runtime_id)
        if any(state not in INACTIVE_RUNTIME_STATES for state in runtime["states"]):
            for build_id in runtime["build_ids"]:
                reasons_by_build[build_id].add("non_stopped_runtime")
        elif runtime["sources"] & {"intent_invalid"}:
            for build_id in runtime["build_ids"]:
                unknown_by_build[build_id].add("runtime_build_reference_unknown")

    image_reasons = defaultdict(set)
    image_unknowns = defaultdict(set)
    build_images = defaultdict(set)
    digest_to_images = defaultdict(set)
    if images:
        for image_id, image in podman_images.items():
            for build_id in image["build_ids"]:
                build_images[build_id].add(image_id)
            for digest in image["digest_hashes"]:
                digest_to_images[digest].add(image_id)
            for text in image["refs"]:
                for match in DIGEST_SUFFIX.finditer(text):
                    digest_to_images[match.group(1)].add(image_id)
                image_id_ref = _image_id(text)
                if image_id_ref.startswith("sha256:"):
                    digest_to_images[image_id_ref.removeprefix("sha256:")].add(image_id)
            if not image["inspect_ok"]:
                image_unknowns[image_id].add("image_inspect_unavailable")
            if image["created_at"] is None:
                image_unknowns[image_id].add("image_creation_time_unknown")
            elif now - image["created_at"] < RECENT_SECONDS:
                image_reasons[image_id].add("created_within_7_days")
            for digest in line_digests:
                if digest in image["digest_hashes"] or image_id in digest_to_images.get(digest, set()):
                    image_reasons[image_id].add("enabled_line_digest")
            for ref in deploy_refs:
                if ref in image["names"] or ref in image["refs"]:
                    image_reasons[image_id].add("api_or_dashboard_release_tag")
            for ref in container_refs:
                if ref == image_id or _image_id(ref) == image_id or ref in image["names"] or ref in image["refs"]:
                    image_reasons[image_id].add("used_by_container")
            if not line_complete:
                image_unknowns[image_id].add(line_issue or saved_issue or "enabled_line_inventory_incomplete")
            if not deploy_complete:
                image_unknowns[image_id].add("deployment_tag_inventory_incomplete")
            if not containers_ok:
                image_unknowns[image_id].add("container_inventory_incomplete")
            if not builder_ok:
                image_unknowns[image_id].add("build_inventory_incomplete")
            if not runtime_coverage_ok:
                image_unknowns[image_id].add("runtime_inventory_incomplete")
            if not draft_inventory_ok:
                image_unknowns[image_id].add("draft_inventory_incomplete")
            if not inspect_ok:
                image_unknowns[image_id].add("image_inspection_incomplete")

    for build_id, item in builds.items():
        for source in (item["worker"], item["backend"]):
            if not source:
                continue
            result, error = _parse_json(source.get("result_json"))
            if error or not isinstance(result, dict):
                unknown_by_build[build_id].add("build_result_invalid")
                continue
            output_image_id = _image_id(result.get("output_image_id"))
            if images and output_image_id in podman_images:
                build_images[build_id].add(output_image_id)

    for build_id, item in builds.items():
        worker = item["worker"] or {}
        backend = item["backend"] or {}
        phase = str(worker.get("phase") or "")
        backend_state = str(backend.get("state") or "")
        ids = build_images.get(build_id, set())
        if phase in ACTIVE_BUILD_PHASES:
            reasons_by_build[build_id].add("build_in_progress")
        if not item["worker"] or not builder_ok:
            unknown_by_build[build_id].add("worker_build_record_or_schema_unavailable")
        if not item["backend"] or not backend_build_ok:
            unknown_by_build[build_id].add("backend_draft_record_or_schema_unavailable")
        if not runtime_coverage_ok:
            unknown_by_build[build_id].add("runtime_inventory_incomplete")
        if not draft_inventory_ok:
            unknown_by_build[build_id].add("draft_inventory_incomplete")
        if not phase or phase not in ACTIVE_BUILD_PHASES | FAILED_BUILD_STATES | {"built", "reported_built", "released", "release_unacknowledged"}:
            unknown_by_build[build_id].add("build_phase_unrecognized")
        if not backend_state:
            unknown_by_build[build_id].add("backend_build_state_unknown")
        created = _epoch(backend.get("created_at"))
        if created is None:
            unknown_by_build[build_id].add("build_creation_time_unknown")
        elif now - created < RECENT_SECONDS:
            reasons_by_build[build_id].add("created_within_7_days")
        if backend_build_table and not backend_build_ok:
            unknown_by_build[build_id].add("draft_inventory_incomplete")
        if images:
            if not inspect_ok:
                unknown_by_build[build_id].add("image_inventory_incomplete")
            if ids:
                for image_id in ids:
                    reasons_by_build[build_id].update(image_reasons[image_id])
                    unknown_by_build[build_id].update(image_unknowns[image_id])
            elif not podman_errors and inspect_ok:
                if phase in FAILED_BUILD_STATES or backend_state in {"failed", "cancelled"}:
                    pass
                elif phase in {"released", "release_unacknowledged"} or backend_state == "released":
                    pass
                else:
                    unknown_by_build[build_id].add("build_image_not_found")
            else:
                unknown_by_build[build_id].add("build_image_presence_unknown")
        else:
            if phase in ACTIVE_BUILD_PHASES:
                pass
            elif phase in FAILED_BUILD_STATES or backend_state in {"failed", "cancelled"}:
                unknown_by_build[build_id].add("image_scan_not_requested")
            else:
                unknown_by_build[build_id].add("image_scan_not_requested")

    for runtime_id, runtime in runtimes.items():
        states = runtime["states"]
        protected = {"non_stopped_runtime"} if any(state not in INACTIVE_RUNTIME_STATES for state in states) else set()
        unknown = set()
        if (not runtime_coverage_ok or not states
                or runtime["sources"] & {"intent_invalid", "reference_invalid", "build_reference_missing"}):
            unknown.add("runtime_state_or_build_reference_unknown")
        created = max(runtime["created"], default=None)
        if created is None:
            unknown.add("runtime_creation_time_unknown")
        elif now - created < RECENT_SECONDS:
            protected.add("created_within_7_days")
        if not runtime["build_ids"]:
            unknown.add("runtime_build_reference_unknown")
        result_type, result = _classify(runtime_id, "runtime", protected, unknown,
                                        release_reason="runtime_stopped")
        runtime["classification"] = (result_type, result)

    for build_id, item in builds.items():
        for runtime_id in runtime_ids_by_build.get(build_id, set()):
            classified = runtimes[runtime_id].get("classification")
            if classified and classified[0] == "protected":
                reasons_by_build[build_id].add("non_stopped_runtime")

    outputs = {"protected": [], "releasable": [], "unknown": []}
    for build_id, item in sorted(builds.items()):
        worker = item["worker"] or {}
        backend = item["backend"] or {}
        phase = str(worker.get("phase") or "")
        backend_state = str(backend.get("state") or "")
        image_ids = build_images.get(build_id, set())
        for image_id in image_ids:
            reasons_by_build[build_id].update(image_reasons[image_id])
        release_reason = "old_unreferenced_build"
        if (phase in FAILED_BUILD_STATES or backend_state in {"failed", "cancelled"}) and image_ids:
            release_reason = "failed_with_image"
        elif (phase in FAILED_BUILD_STATES or backend_state in {"failed", "cancelled"}) and images and not image_ids and not podman_errors:
            release_reason = "failed_without_image"
        elif (phase == "released" or backend_state == "released") and images and not image_ids and not podman_errors:
            release_reason = "released_without_image"
        if phase in ACTIVE_BUILD_PHASES:
            reasons_by_build[build_id].add("build_in_progress")
        kind, result = _classify(build_id, "build", reasons_by_build[build_id], unknown_by_build[build_id],
                                 bytes_value=sum(_byte_count(podman_images[image_id]["bytes"]) for image_id in image_ids),
                                 release_reason=release_reason)
        outputs[kind].append(result)

    for build_id, image_ids in build_images.items():
        for image_id in image_ids:
            image_reasons[image_id].update(reasons_by_build[build_id])
            image_unknowns[image_id].update(unknown_by_build[build_id])

    for runtime_id, runtime in sorted(runtimes.items()):
        classification = runtime.get("classification")
        if classification:
            outputs[classification[0]].append(classification[1])

    if images:
        for image_id, image in sorted(podman_images.items()):
            result_type, result = _classify(
                image_id, "image", image_reasons[image_id], image_unknowns[image_id],
                bytes_value=image["bytes"], release_reason="old_unreferenced_image",
            )
            outputs[result_type].append(result)

    if not builder_table:
        outputs["unknown"].append({"id": "builder-db", "kind": "database", "reasons": ["builds_table_missing"]})
    elif builder_missing:
        outputs["unknown"].append({"id": "builder-db", "kind": "database", "reasons": ["missing_build_columns:" + ",".join(sorted(builder_missing))]})
    if not runtime_table:
        outputs["unknown"].append({"id": "runtime-db", "kind": "database", "reasons": ["runtimes_table_missing"]})
    elif runtime_missing:
        outputs["unknown"].append({"id": "runtime-db", "kind": "database", "reasons": ["missing_runtime_columns:" + ",".join(sorted(runtime_missing))]})
    if not backend_build_table:
        outputs["unknown"].append({"id": "backend-db", "kind": "database", "reasons": ["integration_source_builds_table_missing"]})
    elif backend_build_missing:
        outputs["unknown"].append({"id": "backend-db", "kind": "database", "reasons": ["missing_source_build_columns:" + ",".join(sorted(backend_build_missing))]})
    if not backend_runtime_table:
        outputs["unknown"].append({"id": "backend-db", "kind": "database", "reasons": ["source_runtimes_table_missing"]})
    elif backend_runtime_missing:
        outputs["unknown"].append({"id": "backend-db", "kind": "database", "reasons": ["missing_source_runtime_columns:" + ",".join(sorted(backend_runtime_missing))]})
    if not line_table:
        outputs["unknown"].append({"id": "backend-db", "kind": "database", "reasons": ["production_lines_table_missing"]})
    elif line_missing:
        outputs["unknown"].append({"id": "backend-db", "kind": "database", "reasons": ["missing_production_line_columns:" + ",".join(sorted(line_missing))]})
    if images and podman_errors:
        outputs["unknown"].append({"id": "podman", "kind": "inventory", "reasons": sorted(set(podman_errors))})
    if line_issue or saved_issue:
        outputs["unknown"].append({"id": "enabled-lines", "kind": "inventory", "reasons": sorted(set(filter(None, (line_issue, saved_issue))))})
    if deploy_missing:
        outputs["unknown"].append({"id": "deploy-dir", "kind": "inventory", "reasons": ["deployment_tag_inventory_incomplete"]})

    document = {
        "generated_at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "protected": outputs["protected"],
        "releasable": outputs["releasable"],
        "unknown": outputs["unknown"],
    }
    header_paths = {
        "builder-db": str(paths["builder"]),
        "runtime-db": str(paths["runtime"]),
        "backend-db": str(paths["backend"]),
        "deploy-dir": str(deploy_dir_path),
        "deploy-files": ", ".join([*deploy_files, *deploy_missing]) or "none",
    }
    if lines_json:
        header_paths["lines-json"] = str(Path(lines_json).expanduser().resolve())
    if images:
        header_paths["podman"] = "local rootless image store"
    return document, header_paths


def _render_table(document: dict) -> str:
    rows = []
    for status in ("protected", "releasable", "unknown"):
        for item in document[status]:
            reason = "; ".join(item.get("reasons", [])) if "reasons" in item else item.get("reason", "")
            rows.append((status, item.get("kind", ""), item.get("id", ""), reason))
    widths = [max([len(header), *(len(str(row[index])) for row in rows)]) for index, header in enumerate(("STATUS", "KIND", "ID", "REASON"))]
    header = "  ".join(value.ljust(widths[index]) for index, value in enumerate(("STATUS", "KIND", "ID", "REASON")))
    rule = "  ".join("-" * width for width in widths)
    return "\n".join([header, rule, *("  ".join(str(value).ljust(widths[index]) for index, value in enumerate(row)) for row in rows)])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--builder-db", required=True)
    parser.add_argument("--runtime-db", required=True)
    parser.add_argument("--backend-db", required=True)
    parser.add_argument("--lines-json")
    parser.add_argument("--deploy-dir", required=True)
    parser.add_argument("--images", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    try:
        document, paths = build_inventory(
            builder_db=args.builder_db, runtime_db=args.runtime_db, backend_db=args.backend_db,
            lines_json=args.lines_json, deploy_dir=args.deploy_dir, images=args.images,
        )
    except (InventoryError, OSError, sqlite3.Error) as exc:
        print(f"capacity inventory refused: {exc}", file=sys.stderr)
        return 2
    print("Read-only capacity inventory")
    for name, value in paths.items():
        print(f"{name}: {value}")
    print(_render_table(document))
    if args.json_output:
        print(json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
