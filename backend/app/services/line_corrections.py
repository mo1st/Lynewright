"""Corrections: change the file a finished result was made from, then run its line again from there.

A line allows this with an optional ``corrections`` block beside its stages. It names the file that
may be changed, the stage that reads it again, the condition stage where a preview ends, and the
files of the earlier run that the new run gets, so that unchanged work is not done twice.

A correction is an ordinary run of the line that continues from the earlier one and has one more
variable, ``correction``. A normal run does not have it, and the list entries of a stage's arguments
that carry ``$when`` exist only when their value is there.

A new result that an assistant wrote (``line_creations``) uses the same way: its first run has no
earlier run (``of_run`` is empty) and is marked ``created``, and every later change is a correction.
"""
from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from app.services.platform_services import (
    MediaService,
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformValidationError,
)


WHEN = "$when"
_VARIABLE = "run.vars.correction"
_REFERENCE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+\??)\s*\}\}")
_REVISION = re.compile(r"(preview-[0-9a-f]{32}-)(\d+)")
_KEY_FIELDS = frozenset({"idempotency_key", "execution_reference"})
_BLOCK_FIELDS = {"file", "rerun_from", "preview_until", "keep", "pictures", "times", "guide", "words", "minutes"}
_FINISHED = frozenset({"done", "done_with_errors", "skipped"})
_ENDED = frozenset({"done", "done_with_errors", "failed", "rejected", "cancelled", "canceled"})
_MAX_FILES = 60
_MAX_CHAIN = 100
# Recorded on every version that still waits for a decision when a corrected version of it is started.
_STARTED = "run.correction_started"
REPLACED = "Replaced by a corrected version."


# ---- list entries that exist only when their value is there


def is_empty(value: Any) -> bool:
    return value is None or value is False or value == "" or value == [] or value == {}


def entries_in_use(entries: list[Any], resolve: Callable[[Any], Any]) -> list[Any]:
    """The entries of a list in a template, without those whose ``$when`` has no value."""
    used = []
    for entry in entries:
        if isinstance(entry, dict) and WHEN in entry:
            if is_empty(resolve(entry[WHEN])):
                continue
            entry = {key: value for key, value in entry.items() if key != WHEN}
        used.append(entry)
    return used


def template_in_use(template: Any, resolve: Callable[[Any], Any]) -> Any:
    """``template`` as this run uses it, so that its positions fit the resolved arguments."""
    if isinstance(template, dict):
        return {key: template_in_use(value, resolve) for key, value in template.items()}
    if isinstance(template, list):
        return [template_in_use(entry, resolve) for entry in entries_in_use(template, resolve)]
    return template


def _references(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [path for item in value.values() for path in _references(item)]
    if isinstance(value, list):
        return [path for item in value for path in _references(item)]
    return [match.group(1) for match in _REFERENCE.finditer(value)] if isinstance(value, str) else []


def check_when_entries(stage: dict[str, Any]) -> None:
    """``$when`` belongs to an object in a list of the stage's arguments and is one reference."""
    def walk(value: Any, *, allowed: bool, entry: bool) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item, allowed=allowed, entry=True)
        elif isinstance(value, dict):
            if WHEN in value:
                if not (allowed and entry):
                    raise PlatformValidationError(
                        f'Stage {stage["id"]}: "{WHEN}" may only stand in an entry of a list inside args_template.')
                if not isinstance(value[WHEN], str) or _REFERENCE.fullmatch(value[WHEN]) is None:
                    raise PlatformValidationError(
                        f'Stage {stage["id"]}: "{WHEN}" must be one reference such as {{{{run.vars.name?}}}}.')
            for item in value.values():
                walk(item, allowed=allowed, entry=False)

    for field, value in stage.items():
        walk(value, allowed=field in {"args_template", "input"}, entry=False)


# ---- the "corrections" block of a line definition


def _bad(message: str) -> PlatformValidationError:
    return PlatformValidationError(f"corrections: {message}")


def _output_paths(value: Any) -> list[str] | None:
    """The files a stage declares under ``outputs.paths``; None when it declares none by name."""
    if isinstance(value, dict):
        outputs = value.get("outputs")
        paths = outputs.get("paths") if isinstance(outputs, dict) else None
        if isinstance(paths, list) and all(isinstance(item, str) and "{{" not in item for item in paths):
            return paths
        for item in value.values():
            found = _output_paths(item)
            if found is not None:
                return found
    return None


def validate_block(block: Any, stages: list[dict[str, Any]],
                   stops: Callable[[dict[str, Any], dict[str, Any]], bool]) -> None:
    """Check the ``corrections`` block of a definition whose stages are valid.

    ``stops(context, stage)``: whether a condition stage ends the run in that context.
    """
    if not isinstance(block, dict):
        raise _bad("must be an object.")
    unknown = set(block) - _BLOCK_FIELDS
    if unknown:
        raise _bad(f"unsupported fields: {', '.join(sorted(str(item) for item in unknown))}.")
    missing = [field for field in ("file", "rerun_from") if field not in block]
    if missing:
        raise _bad(f"{' and '.join(missing)} must be given.")
    by_id = {str(stage["id"]): stage for stage in stages}
    order = list(by_id)
    first = block["rerun_from"]
    if not isinstance(first, str) or first not in by_id:
        raise _bad(f"rerun_from names a stage that does not exist: {first}.")
    if str(by_id[first]["kind"]).startswith("gate:") or by_id[first]["kind"] == "condition":
        raise _bad(f"rerun_from must be a stage that does work, but {first} is a {by_id[first]['kind']} stage.")

    def check_file(label: str, value: Any) -> None:
        if (not isinstance(value, dict) or set(value) != {"stage", "path"}
                or not all(isinstance(item, str) and item for item in value.values())):
            raise _bad(f'{label} must be {{"stage": "...", "path": "..."}}.')
        if value["stage"] not in by_id:
            raise _bad(f"{label} names a stage that does not exist: {value['stage']}.")
        if order.index(value["stage"]) < order.index(first):
            raise _bad(f"{label} names the stage {value['stage']}, which runs before {first} and never runs again.")
        declared = _output_paths(by_id[value["stage"]].get("args_template"))
        if declared is not None and value["path"] not in declared:
            raise _bad(f"{label}: the stage {value['stage']} does not list {value['path']} in its outputs.")

    check_file("file", block["file"])
    keep = block.get("keep", {})
    if not isinstance(keep, dict) or len(keep) > _MAX_FILES:
        raise _bad(f"keep must be an object with at most {_MAX_FILES} files.")
    for name, value in keep.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", str(name)):
            raise _bad(f"keep.{name}: a name may only have letters, digits, _ and -.")
        check_file(f"keep.{name}", value)
    for field in ("pictures", "times"):
        files = block.get(field, [])
        if not isinstance(files, list) or len(files) > _MAX_FILES:
            raise _bad(f"{field} must be a list with at most {_MAX_FILES} files.")
        for index, value in enumerate(files):
            check_file(f"{field}.{index}", value)
    for field in ("guide", "words"):
        if field in block:
            _check_media_reference(field, block[field])
    minutes = block.get("minutes", 1)
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 0 < float(minutes) <= 1440:
        raise _bad("minutes must be a number above 0.")
    if "preview_until" in block:
        _check_preview_stop(block["preview_until"], by_id, order, first, stops)
    _check_references(by_id, keep)


def _check_media_reference(field: str, value: Any) -> None:
    if (not isinstance(value, dict) or set(value) != {"media_id", "sha256", "bytes"}
            or not isinstance(value["media_id"], str) or not value["media_id"]
            or not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
            or isinstance(value["bytes"], bool) or not isinstance(value["bytes"], int) or value["bytes"] < 1):
        raise _bad(f"{field} must name an uploaded text file: media_id, sha256 and bytes.")


def _check_preview_stop(stage_id: Any, by_id: dict[str, dict[str, Any]], order: list[str], first: str,
                        stops: Callable[[dict[str, Any], dict[str, Any]], bool]) -> None:
    if not isinstance(stage_id, str) or stage_id not in by_id:
        raise _bad(f"preview_until names a stage that does not exist: {stage_id}.")
    stage = by_id[stage_id]
    if stage["kind"] != "condition" or order.index(stage_id) <= order.index(first):
        raise _bad(f"preview_until must be a condition stage after {first}.")
    gate = next((item for item in order[order.index(first):order.index(stage_id)]
                 if str(by_id[item]["kind"]).startswith("gate:")), "")
    if gate:
        raise _bad(f"preview_until must stand before the first question, but {gate} comes earlier.")
    normal, preview, full = ({"vars": value} for value in (
        {}, {"correction": {"of_run": "x", "preview": True}}, {"correction": {"of_run": "x", "preview": False}}))
    if stops(normal, stage) or stops(full, stage) or not stops(preview, stage):
        raise _bad(f"{stage_id} must end a preview and nothing else. Use "
                   f'"when": {{"action": "stop", "path": "{_VARIABLE}.preview?", "truthy": false}}.')


def _check_references(by_id: dict[str, dict[str, Any]], keep: dict[str, Any]) -> None:
    """Everything a stage reads from ``correction`` is optional or stands in a ``$when`` entry."""
    def walk(stage_id: str, value: Any, optional: bool) -> None:
        if isinstance(value, dict):
            for item in value.values():
                walk(stage_id, item, optional or WHEN in value)
        elif isinstance(value, list):
            for item in value:
                walk(stage_id, item, optional)
        else:
            for path in _references(value):
                plain = path.removesuffix("?")
                if plain != _VARIABLE and not plain.startswith(_VARIABLE + "."):
                    continue
                if not optional and not path.endswith("?"):
                    raise _bad(f"stage {stage_id} uses {{{{{path}}}}}, which a normal run does not have. "
                               f"Write {{{{{path}?}}}}.")
                kept = re.match(re.escape(_VARIABLE) + r"\.kept\.([^.]+)", plain)
                if kept and kept.group(1) not in keep:
                    raise _bad(f"stage {stage_id} uses the kept file {kept.group(1)}, which is not in keep.")

    for stage_id, stage in by_id.items():
        walk(stage_id, stage, False)


# ---- which runs are corrections


def correction_of(context: Any) -> dict[str, Any]:
    """The ``correction`` variable of a run; empty for an ordinary run. ``of_run`` is empty in a new, written result."""
    variables = context.get("vars") if isinstance(context, dict) else None
    value = variables.get("correction") if isinstance(variables, dict) else None
    return value if isinstance(value, dict) and (value.get("of_run") or value.get("created")) else {}


def correction_sql(alias: str = "") -> str:
    """Condition on ``line_runs``: the run is a correction, a written new result or a preview of one."""
    column = f"{alias}vars_json"
    # The text search is cheap and spares parsing the variables of every ordinary run.
    return (f"(instr({column},'\"correction\"')>0"
            f" AND json_extract({column},'$.vars.correction.of_run') IS NOT NULL)")


def preview_sql(alias: str = "") -> str:
    """Condition on ``line_runs``: the run only made the preview of a correction."""
    column = f"{alias}vars_json"
    return (f"(instr({column},'\"correction\"')>0"
            f" AND COALESCE(json_extract({column},'$.vars.correction.preview'),0)=1)")


def fresh_variables(stages: list[dict[str, Any]], variables: dict[str, Any]) -> dict[str, Any]:
    """New values for the run variables that make the idempotency keys of ``stages`` unique.

    A variable that also means something elsewhere keeps its value when another one already makes
    the key new; otherwise its value gets a new ending, so that it still says what it said.
    """
    keys: list[list[str]] = []
    elsewhere: set[str] = set()

    def walk(value: Any, in_key: bool) -> None:
        if isinstance(value, dict):
            for name, item in value.items():
                walk(item, in_key or name in _KEY_FIELDS)
            return
        if isinstance(value, list):
            for item in value:
                walk(item, in_key)
            return
        names = [path.removesuffix("?").removeprefix("run.vars.") for path in _references(value)
                 if path.startswith("run.vars.")]
        if in_key and names:
            keys.append(names)
        elif not in_key:
            elsewhere.update(names)

    for stage in stages:
        walk(stage, False)
        condition = stage.get("when")
        if isinstance(condition, dict):
            elsewhere.add(str(condition.get("path") or "").removesuffix("?").removeprefix("run.vars."))
    fresh: dict[str, Any] = {}
    changed: set[str] = set()
    for names in keys:
        only_in_keys = [name for name in names if name not in elsewhere]
        for name in only_in_keys or names:
            top, *inner = name.split(".")
            if name in changed or top not in variables:
                continue
            value = fresh.get(top, copy.deepcopy(variables[top]))
            holder = {top: value}
            path = [top, *inner]
            for part in path[:-1]:
                holder = holder.get(part) if isinstance(holder, dict) else None
            old = holder.get(path[-1]) if isinstance(holder, dict) else None
            if old is None or isinstance(old, (dict, list)):
                continue
            new = uuid.uuid4().hex if only_in_keys else f"{old}-{uuid.uuid4().hex[:8]}"
            if inner:
                holder[path[-1]] = new
                fresh[top] = value
            else:
                fresh[top] = new
            changed.add(name)
    return fresh


# ---- the engine's part


class LineCorrections:
    """Corrections of finished runs, mixed into ``ProductionLineEngine``."""

    def _corrections_block(self, line_id: str) -> dict[str, Any]:
        try:
            block = self.db.get_line(line_id)["definition"].get("corrections")
        except PlatformNotFoundError:
            return {}
        return block if isinstance(block, dict) else {}

    def _run_context(self, run_id: str) -> dict[str, Any]:
        context = self.db._object(self._run_row(run_id)["vars_json"], {})
        return context if isinstance(context, dict) else {}

    def _check_correctable(self, source: Any) -> None:
        """A correction may start from any run except one that is still working."""
        if str(source["status"]) in _ENDED or self._waits_for_a_person(source):
            return
        raise PlatformConflictError(
            "This run is still working. It can be corrected when it is finished or asks for a decision.")

    def _waits_for_a_person(self, row: Any) -> bool:
        if str(row["status"]) != "waiting":
            return False
        try:
            stage = self._stage(str(row["id"]), str(row["current_stage"]))
        except PlatformNotFoundError:
            return False
        return str(stage.get("kind") or "").startswith("gate:")

    def _corrected_from(self, line: dict[str, Any], variables: Any) -> dict[str, Any] | None:
        """Where a run with a ``correction`` variable starts: it goes on from the run it corrects."""
        correction = correction_of({"vars": variables})
        if not correction:
            return None
        block = line["definition"].get("corrections")
        if not isinstance(block, dict):
            raise PlatformConflictError(f"The line {line['name']} cannot make corrected versions.")
        if not correction["of_run"]:  # a new result: every stage runs
            return None
        return {"run_id": str(correction["of_run"]), "stage_id": str(block["rerun_from"])}

    # ---- what other parts of the platform must not hear of

    def refused_change(self, run_id: str) -> bool:
        """Whether this correction ended because its first stage did not accept the changed file."""
        row = self._run_row(run_id)
        if str(row["status"]) != "failed" or not correction_of(self.db._object(row["vars_json"], {})):
            return False
        stage_id = str(row["current_stage"] or "")
        if not stage_id or stage_id != self._corrections_block(str(row["line_id"])).get("rerun_from"):
            return False
        from app.services.run_failure_channel import is_technical_failure

        return not is_technical_failure(self._stage_error(run_id, stage_id))

    def _stage_error(self, run_id: str, stage_id: str) -> str:
        with self.db._connection() as db:
            row = db.execute("SELECT error FROM line_stage_runs WHERE tenant_id=? AND run_id=? AND stage_id=?",
                             (self.tenant_id, run_id, stage_id)).fetchone()
        return str(row["error"] or "") if row is not None else ""

    def _told_by_assistant(self, run_id: str, status: str) -> bool:
        """No message to the person: the assistant that asked for the change shows its preview or refusal."""
        try:
            correction = correction_of(self._run_context(run_id))
            if not correction:
                return False
            return self.refused_change(run_id) if status == "failed" else bool(correction.get("preview"))
        except Exception:
            return False

    def _unknown_to_rules(self, run_id: str) -> bool:
        """No platform event: rules must not react to a preview or to a change that was refused."""
        try:
            correction = correction_of(self._run_context(run_id))
            return bool(correction) and (bool(correction.get("preview")) or self.refused_change(run_id))
        except Exception:
            return False

    # ---- the versions of one result

    def correction_family(self, run_id: str) -> list[dict[str, Any]]:
        """Every version of one result, oldest first: the first run and all its corrections."""
        row = self._run_row(run_id)
        first = str(correction_of(self.db._object(row["vars_json"], {})).get("first_run") or run_id)
        with self.db._connection() as db:
            rows = db.execute(
                """SELECT id,line_id,project_id,status,current_stage,created_at,updated_at,
                          json_extract(vars_json,'$.vars.correction') AS correction
                   FROM line_runs WHERE tenant_id=? AND project_id=? AND (id=? OR (instr(vars_json,?)>0
                     AND json_extract(vars_json,'$.vars.correction.first_run')=?)) ORDER BY id<>?,rowid""",
                (self.tenant_id, str(row["project_id"]), first, f'"first_run":"{first}"', first, first)).fetchall()
        return [{**{key: item[key] for key in item.keys() if key != "correction"},
                 "correction": correction_of({"vars": {"correction": self.db._object(item["correction"] or "{}", {})}})}
                for item in rows]

    def correction_line(self, run_id: str) -> dict[str, Any]:
        """The line that makes a corrected version of this run: its own, or the newest revision after it."""
        row = self._run_row(run_id)
        line_id = str(row["line_id"])
        try:
            own: dict[str, Any] | None = self.db.get_line(line_id)
        except PlatformNotFoundError:
            own = None
        if own is not None and own["enabled"] and own["definition"].get("corrections"):
            return own
        revision = _REVISION.fullmatch(line_id)
        if revision:
            prefix = revision.group(1)
            with self.db._connection() as db:
                ids = [str(item["id"]) for item in db.execute(
                    "SELECT id FROM production_lines WHERE tenant_id=? AND enabled=1 AND project_id=? AND substr(id,1,?)=?",
                    (self.tenant_id, str(row["project_id"]), len(prefix), prefix))]
            for newer in sorted((item for item in ids if _REVISION.fullmatch(item)),
                                key=lambda item: int(_REVISION.fullmatch(item).group(2)), reverse=True):
                line = self.db.get_line(newer)
                if line["definition"].get("corrections"):
                    return line
        if own is None:
            raise PlatformConflictError("The line of this run was removed, so it cannot make a corrected version.")
        if not own["definition"].get("corrections"):
            raise PlatformConflictError(f"Results of the line {own['name']} cannot be corrected.")
        raise PlatformConflictError(f"The line {own['name']} is switched off. Switch it on to make a corrected version.")

    # ---- the files a corrected run gets

    def managed_file(self, media_id: str, project_id: str) -> dict[str, Any] | None:
        """Media id, size and checksum of a stored file of this project; None when it is gone."""
        found = self._stored(media_id, project_id)
        if found is None or not found[0].get("sha256"):
            return None
        metadata, path = found
        return {"media_id": media_id, "bytes": int(metadata.get("bytes") or path.stat().st_size),
                "sha256": str(metadata["sha256"])}

    def read_file(self, media_id: str, project_id: str, limit: int) -> bytes | None:
        """The bytes of a stored file of this project; None when it is gone or larger than ``limit``."""
        found = self._stored(media_id, project_id)
        return found[1].read_bytes() if found is not None and found[1].stat().st_size <= limit else None

    def _stored(self, media_id: str, project_id: str) -> tuple[dict[str, Any], Path] | None:
        from app.services.integration_media_transfer import IntegrationMediaTransferService, managed_media_root

        try:
            media = MediaService(self.store, tenant_id=self.tenant_id).get(media_id)
            metadata = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
            if str(media.get("project_id") or "") != project_id or not metadata.get("stored_as"):
                return None
            path = IntegrationMediaTransferService(temp_dir=managed_media_root()).resolve_managed_path(
                str(metadata["stored_as"]))
        except (PlatformNotFoundError, PlatformValidationError):
            return None
        return (metadata, path) if path.is_file() else None

    def run_file(self, run_id: str, where: dict[str, Any], context: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The stored file ``where`` (stage and path) of this run; None when the run did not make it."""
        context = self._run_context(run_id) if context is None else context
        output = ((context.get("stages") or {}).get(where["stage"]) or {}).get("output")
        for item in (output.get("artifacts") if isinstance(output, dict) else None) or []:
            if isinstance(item, dict) and item.get("path") == where["path"]:
                media_id = str(item.get("media_id") or item.get("artifact_id") or "")
                return self.managed_file(media_id, str(self._run_row(run_id)["project_id"] or "")) if media_id else None
        return None

    def correction_file(self, run_id: str, block: dict[str, Any]) -> dict[str, Any] | None:
        """The file the next change is applied to: the one this run used, else the changed one it was given."""
        context = self._run_context(run_id)
        own = self.run_file(run_id, block["file"], context)
        given = correction_of(context).get("file")
        if own is None and isinstance(given, dict):
            own = self.managed_file(str(given.get("media_id") or ""), str(self._run_row(run_id)["project_id"] or ""))
        return own

    def _kept_files(self, run_id: str, block: dict[str, Any]) -> dict[str, Any]:
        """Files of earlier work for the new run, each from the newest version that still has it."""
        project_id = str(self._run_row(run_id)["project_id"] or "")
        wanted, kept, seen = block.get("keep") or {}, {}, set()
        while run_id and run_id not in seen and len(seen) < _MAX_CHAIN and len(kept) < len(wanted):
            seen.add(run_id)
            try:
                context = self._run_context(run_id)
            except PlatformNotFoundError:
                break
            correction = correction_of(context)
            given = correction.get("kept") if isinstance(correction.get("kept"), dict) else {}
            for name, where in wanted.items():
                if name in kept:
                    continue
                found = self.run_file(run_id, where, context)
                if found is None and isinstance(given.get(name), dict):
                    found = self.managed_file(str(given[name].get("media_id") or ""), project_id)
                if found is not None:
                    kept[name] = found
            run_id = str(correction.get("of_run") or "")
        return kept

    # ---- a new corrected version

    def start_correction(self, run_id: str, *, file: dict[str, Any], preview: bool, summary: str,
                         request: str = "", actor: Any = None) -> dict[str, Any]:
        """Run the line again from its first content stage, with ``file`` in place of the old one."""
        row = self._run_row(run_id)
        self._check_correctable(row)
        line = self.correction_line(run_id)
        block = line["definition"]["corrections"]
        if preview and "preview_until" not in block:
            raise PlatformConflictError(
                f"The line {line['name']} has no preview. Leave preview out to make the corrected version.")
        context = self._run_context(run_id)
        stages = line["definition"]["stages"]
        position = next(index for index, stage in enumerate(stages) if stage["id"] == block["rerun_from"])
        family = self.correction_family(run_id)
        numbers = [int(item["correction"].get("number") or 0) for item in family]
        own = correction_of(context)
        # It stays a new result until a person has seen one of its versions.
        new = {"created": True} if own.get("created") and not self._asked_stage(run_id, line, row) else {}
        correction = {
            **new, "of_run": run_id, "first_run": str(own.get("first_run") or run_id),
            "number": 1 + max(numbers, default=0), "preview": bool(preview), "summary": summary, "request": request,
            "file": file, "kept": self._kept_files(run_id, block),
        }
        run = self.start(
            str(line["id"]), project_id=str(row["project_id"] or ""), actor=actor,
            variables={**fresh_variables(stages[position:], context.get("vars") or {}), "correction": correction})
        for version in family:
            if version["status"] == "waiting":
                self._event(str(version["id"]), _STARTED, detail={"run_id": run["id"], "preview": bool(preview)})
        return run

    # ---- the question about a corrected version

    def published_version(self, run_id: str) -> bool:
        """Whether another version of this result went public, or may have."""
        from app.services import clear_messages

        for version in self.correction_family(run_id):
            if version["id"] == run_id:
                continue
            try:
                definition = self.db.get_line(str(version["line_id"]))["definition"]
            except PlatformNotFoundError:
                continue
            public = clear_messages.published_so_far(definition, self._stage_statuses(str(version["id"])))
            if public.startswith(("yes", "not certain")):
                return True
        return False

    def _stage_statuses(self, run_id: str) -> dict[str, str]:
        with self.db._connection() as db:
            return {str(item["stage_id"]): str(item["status"]) for item in db.execute(
                "SELECT stage_id,status FROM line_stage_runs WHERE tenant_id=? AND run_id=?", (self.tenant_id, run_id))}

    def _correction_lines(self, run_id: str) -> list[str]:
        """What the question about a corrected version says first; nothing for an ordinary run."""
        from app.services import clear_messages

        try:
            correction = correction_of(self._run_context(run_id))
            if not correction:
                return []
            lines = [("✏️ This is a new result that was asked for: " if correction.get("created")
                      else "✏️ This is a corrected version. Changed: ")
                     + clear_messages.short(correction.get("summary") or "see the file", 600)]
            if self.published_version(run_id):
                lines.append("⚠️ An earlier version is already published and stays there. "
                             "If you approve, this one goes out as a new post.")
            return lines
        except Exception:
            return []

    def _asked_stage(self, run_id: str, line: dict[str, Any], row: Any) -> str:
        """The last question stage this corrected run has put to a person, answered or not; empty when none yet."""
        from app.services import choice_channel

        stages = line["definition"]["stages"]
        ids = [str(stage["id"]) for stage in stages]
        first = str((line["definition"].get("corrections") or {}).get("rerun_from") or "")
        statuses = self._stage_statuses(run_id)
        asked = ""
        for stage in stages[ids.index(first) if first in ids else 0:]:
            stage_id = str(stage["id"])
            if not str(stage["kind"]).startswith("gate:"):
                continue
            if statuses.get(stage_id) in _FINISHED:
                asked = stage_id
            elif statuses.get(stage_id) == "waiting" and str(row["status"]) == "waiting":
                if self._gate_channel(row, stage, [True]) != "chat":
                    return stage_id
                session = choice_channel.latest_session(
                    tenant_id=self.tenant_id, project_id=str(row["project_id"]), set_key=self._gate_set_key(run_id, stage))
                sent = choice_channel.get_session(str(session["id"])) if session else None
                return stage_id if sent and sent.get("message_id") else asked
        return asked

    def close_replaced(self, run_id: str) -> list[str]:
        """A corrected version has asked its own question: close the questions about the versions before it."""
        closed: list[str] = []
        try:
            row = self._run_row(run_id)
            correction = correction_of(self.db._object(row["vars_json"], {}))
            if not correction or correction.get("preview"):
                return []
            line = self.db.get_line(str(row["line_id"]))
            asked = self._asked_stage(run_id, line, row)
            if not asked:
                return []
            order = [str(stage["id"]) for stage in line["definition"]["stages"]]
            for version in self.correction_family(run_id):
                if version["id"] == run_id:
                    break
                stage_id = str(version["current_stage"] or "")
                if (self._waits_for_a_person(version)
                        and (stage_id not in order or order.index(stage_id) <= order.index(asked))
                        and self._close_as_replaced(str(version["id"]), stage_id, by=run_id)):
                    closed.append(str(version["id"]))
        except Exception as exc:  # the older version only keeps its question; the watch tries again
            from app.services.application_logging import log_event

            log_event(level="warning", category="line", source="lynewright.production_line",
                      message="The question about an earlier version could not be closed.", tenant_id=self.tenant_id,
                      details={"run_id": run_id, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return closed

    def _closed_by_newer(self, run_id: str) -> bool:
        """Close this waiting run when a newer corrected version has asked its own question."""
        with self.db._connection() as db:
            if db.execute("SELECT 1 FROM line_run_events WHERE tenant_id=? AND run_id=? AND event_type=? LIMIT 1",
                          (self.tenant_id, run_id, _STARTED)).fetchone() is None:
                return False
        newer = False
        for version in self.correction_family(run_id):
            if version["id"] == run_id:
                newer = True
            elif newer and version["correction"] and not version["correction"].get("preview"):
                if run_id in self.close_replaced(str(version["id"])):
                    return True
        return False

    def _close_as_replaced(self, run_id: str, stage_id: str, *, by: str) -> bool:
        """End a run that waits for a decision; False when a decision got there first."""
        with self.db._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute(
                "UPDATE line_runs SET status='running',updated_at=? WHERE tenant_id=? AND id=? AND status='waiting' AND current_stage=?",
                (time.time(), self.tenant_id, run_id, stage_id)).rowcount
            if not claimed:
                db.rollback()
                return False
            db.commit()
        self._stage_update(run_id, stage_id, status="cancelled", output={"replaced_by": by})
        self._set_run(run_id, status="cancelled")
        self._event(run_id, "run.replaced", stage_id=stage_id, detail={"by": by})
        self._show_as_replaced(run_id, stage_id)
        return True

    def _show_as_replaced(self, run_id: str, stage_id: str) -> None:
        """Take the buttons off the old question and say what happened to it. Best effort, in the background."""
        from app.services import choice_channel

        try:
            row = self._run_row(run_id)
            stage = self._stage(run_id, stage_id)
            if not row["project_id"]:
                return
            session = choice_channel.latest_session(
                tenant_id=self.tenant_id, project_id=str(row["project_id"]), set_key=self._gate_set_key(run_id, stage))
            self._close_gate_prompt(run_id, stage)
            if session:
                threading.Thread(target=choice_channel.show_closed, args=(str(session["id"]), REPLACED),
                                 name=f"line-replaced-{run_id[:8]}", daemon=True).start()
        except Exception:
            pass


__all__ = [
    "LineCorrections", "REPLACED", "WHEN", "check_when_entries", "correction_of", "correction_sql", "entries_in_use",
    "fresh_variables", "is_empty", "preview_sql", "template_in_use", "validate_block",
]
