"""New results on request: which kinds of result a project makes, and how one more of a kind is started.

The kinds are data, stored as the setting ``platform.creations`` (docs: Making a new result). A kind names an
automation rule, or a line, and what is different when a person asks for one instead of the clock. So
it always uses the line version and the variables the rule uses at that moment.

A kind can take three things: a file the assistant wrote (``file``), a topic that is already prepared
(``topics``), or a few chosen values (``fields``). A written file goes the way of a changed file in
``line_corrections``: the first content stage checks it, a preview shows pictures, and every later
change is an ordinary correction. An ordinary run does not know about any of this.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import time
import uuid
import zipfile
from datetime import UTC, datetime
from typing import Any

from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformStore,
    PlatformValidationError,
)


SETTING = "platform.creations"
_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,40}")
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_KIND_FIELDS = {"id", "name", "about", "project_id", "rule", "line", "without", "vars", "file", "topics", "fields",
                "guide", "note", "off"}
_FILE_FIELDS = {"store", "entry", "numbers", "set", "index", "title", "texts", "examples", "sample"}
_TEXT_NAME = re.compile(r"[a-z][a-z_]{0,40}")
_OWN_NAMES = {"number", "n", "title", "key", "today"}
_FIELD_FIELDS = {"var", "about", "one_of", "count", "count_var", "join", "max", "required", "default"}
_MAX_STORE = 20_000_000
_MAX_ENTRY = 1_000_000
# The same request within this time is taken for a repeated call, not for a second result.
_SAME_REQUEST_SECONDS = 86_400


def _bad(kind: Any, message: str) -> PlatformValidationError:
    return PlatformValidationError(f"creations, {kind}: {message}")


# ---- the setting


def validate(value: Any) -> dict[str, Any]:
    """The setting, checked. It is written by an administrator, so every mistake is named."""
    kinds = value.get("kinds") if isinstance(value, dict) else None
    if not isinstance(kinds, list) or set(value) - {"kinds"}:
        raise PlatformValidationError('creations: must be {"kinds": [...]}.')
    seen: set[str] = set()
    for kind in kinds:
        name = kind.get("id") if isinstance(kind, dict) else None
        if not isinstance(name, str) or not _ID.fullmatch(name) or name in seen:
            raise _bad(name, "id must be a new short name of small letters, digits and -.")
        seen.add(name)
        unknown = set(kind) - _KIND_FIELDS
        if unknown:
            raise _bad(name, f"unsupported fields: {', '.join(sorted(unknown))}.")
        for field in ("name", "about", "project_id"):
            if not isinstance(kind.get(field), str) or not kind[field].strip():
                raise _bad(name, f"{field} must be a text.")
        if bool(kind.get("rule")) == bool(kind.get("line")):
            raise _bad(name, "give either rule or line.")
        if not isinstance(kind.get("without", []), list) or not isinstance(kind.get("vars", {}), dict):
            raise _bad(name, "without must be a list and vars an object.")
        if not any(kind.get(field) for field in ("file", "topics", "fields")):
            raise _bad(name, "needs file, topics or fields.")
        if "file" in kind:
            _check_file(name, kind["file"])
        if "topics" in kind and not kind.get("file"):
            raise _bad(name, "topics needs file, which says where a topic is stored.")
        fields = kind.get("fields", {})
        if not isinstance(fields, dict):
            raise _bad(name, "fields must be an object.")
        for key, field in fields.items():
            if not isinstance(field, dict) or not field.get("var") or set(field) - _FIELD_FIELDS:
                raise _bad(name, f"fields.{key} needs var and may have {', '.join(sorted(_FIELD_FIELDS - {'var'}))}.")
    return value


def _check_file(name: str, file: Any) -> None:
    if not isinstance(file, dict) or set(file) - _FILE_FIELDS:
        raise _bad(name, f"file may have {', '.join(sorted(_FILE_FIELDS))}.")
    for field in ("store", "entry", "title"):
        if not isinstance(file.get(field), str) or not file[field]:
            raise _bad(name, f"file.{field} must be a text.")
    if "{{number}}" not in file["entry"]:
        raise _bad(name, "file.entry must contain {{number}}.")
    numbers = file.get("numbers")
    if (not isinstance(numbers, list) or len(numbers) != 2 or not all(type(item) is int for item in numbers)
            or not 0 < numbers[0] <= numbers[1]):
        raise _bad(name, "file.numbers must be the first and the last number for new results.")
    if not isinstance(file.get("examples"), list) or not file["examples"]:
        raise _bad(name, "file.examples must name at least one stored file.")
    if "sample" in file and (not isinstance(file["sample"], dict) or not value_at(file["sample"], file["title"])):
        raise _bad(name, "file.sample must be a complete file with a title.")
    texts = file.get("texts", {})
    if not isinstance(texts, dict) or not all(
            _TEXT_NAME.fullmatch(str(key)) and key not in _OWN_NAMES and isinstance(path, str) and path for key, path in texts.items()):
        raise _bad(name, "file.texts must give new names of small letters and _ a place in the file.")
    index = file.get("index")
    if index is not None and (not isinstance(index, dict) or not index.get("path") or set(index) - {"path", "set", "append"}):
        raise _bad(name, "file.index needs path and may have set and append.")


def save(store: PlatformStore, value: Any) -> dict[str, Any]:
    from app.services.platform_services import SettingsService, _redact

    if _redact(validate(value)) != value:
        raise PlatformValidationError("creations: a field has a name whose value is kept secret, so it would not be stored as given.")
    return SettingsService(store).set({"key": SETTING, "value": value})["value"]


def load(store: PlatformStore) -> list[dict[str, Any]]:
    from app.services.platform_services import SettingsService

    try:
        value = SettingsService(store).get(SETTING)["value"]
    except PlatformNotFoundError:
        return []
    return [kind for kind in validate(value)["kinds"] if not kind.get("off")]


# ---- small helpers


def value_at(value: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def _put(target: dict[str, Any], path: str, value: Any) -> None:
    *parents, last = path.split(".")
    for part in parents:
        if not isinstance(target.get(part), dict):
            target[part] = {}
        target = target[part]
    target[last] = value


def fill(template: Any, values: dict[str, Any]) -> Any:
    """``{{name}}`` replaced by a value. A text that is only one placeholder takes the value as it is."""
    if isinstance(template, dict):
        return {fill(key, values): fill(item, values) for key, item in template.items()}
    if isinstance(template, list):
        return [fill(item, values) for item in template]
    if not isinstance(template, str):
        return copy.deepcopy(template)
    whole = _PLACEHOLDER.fullmatch(template)
    if whole and whole.group(1) in values:
        return values[whole.group(1)]
    return _PLACEHOLDER.sub(lambda match: str(values.get(match.group(1), match.group(0))), template)


def _settled(value: Any) -> Any:
    """A rule's variables without what only the rule itself can fill in, such as its history."""
    if isinstance(value, dict):
        return {key: _settled(item) for key, item in value.items() if not _open(item)}
    if isinstance(value, list):
        return [_settled(item) for item in value if not _open(item)]
    return value


def _open(value: Any) -> bool:
    return isinstance(value, str) and "{{" in value


def plain(text: Any) -> str:
    """A title in one line."""
    return " ".join(str(text or "").split())


# ---- one kind


class Kind:
    """One kind of result together with the line version that makes it now."""

    def __init__(self, engine: Any, spec: dict[str, Any]) -> None:
        self.engine = engine
        self.spec = spec
        self.id, self.name, self.project_id = str(spec["id"]), str(spec["name"]), str(spec["project_id"])
        self.file = spec.get("file") or {}
        line_id, self.given = str(spec.get("line") or ""), {}
        if spec.get("rule"):
            from app.services.operator_automation import OperatorAutomationService

            try:
                rule = OperatorAutomationService(engine.store, tenant_id=engine.tenant_id).get(str(spec["rule"]))
            except PlatformNotFoundError as exc:
                raise PlatformConflictError(f"{self.name}: the rule it is made from was removed.") from exc
            action = rule.get("action") if isinstance(rule.get("action"), dict) else {}
            if str(rule.get("project_id") or "") != self.project_id or not action.get("line_id"):
                raise PlatformConflictError(f"{self.name}: its rule does not start a line of this project.")
            line_id, self.given = str(action["line_id"]), action.get("payload") or {}
        try:
            self.line = engine.db.get_line(line_id)
        except PlatformNotFoundError as exc:
            raise PlatformConflictError(f"{self.name}: its line was removed.") from exc
        if str(self.line["project_id"] or "") not in {"", self.project_id}:
            raise PlatformConflictError(f"{self.name}: its line belongs to another project.")
        self.block = self.line["definition"].get("corrections") or {}

    # what it does in the end

    def publishes(self) -> bool:
        from app.services.line_promotion import publication_stages

        return bool(publication_stages(self.line["definition"]))

    def asks_first(self) -> bool:
        """Whether a person decides before anything goes public."""
        from app.services.line_promotion import publication_stages

        public = publication_stages(self.line["definition"])
        ids = [str(stage["id"]) for stage in self.line["definition"]["stages"]]
        before = self.line["definition"]["stages"][:min((ids.index(item) for item in public), default=len(ids))]
        return not public or any(stage["kind"] == "gate:review" for stage in before)

    def previews(self) -> bool:
        return bool(self.file) and "preview_until" in self.block

    # the prepared files

    def stored(self) -> dict[str, bytes]:
        """The files of the store the rule uses now."""
        where = self.given.get(self.file["store"]) if self.file else None
        media_id = str(where.get("media_id") or "") if isinstance(where, dict) else ""
        body = self.engine.read_file(media_id, self.project_id, _MAX_STORE) if media_id else None
        if body is None:
            raise PlatformConflictError(f"{self.name}: its file store cannot be read.")
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as opened:
                if sum(item.file_size for item in opened.infolist()) > _MAX_STORE * 5:
                    raise PlatformConflictError(f"{self.name}: its file store is too large.")
                return {item.filename: opened.read(item) for item in opened.infolist() if not item.is_dir()}
        except zipfile.BadZipFile as exc:
            raise PlatformConflictError(f"{self.name}: its file store is damaged.") from exc

    def entry(self, number: str) -> str:
        return fill(self.file["entry"], {"number": number})

    def topics(self, files: dict[str, bytes]) -> dict[str, str]:
        """{number: title} of every prepared topic."""
        shape = re.compile(re.escape(self.file["entry"]).replace(re.escape("{{number}}"), r"(\d+)"))
        found: dict[str, str] = {}
        for name in sorted(files):
            match = shape.fullmatch(name)
            if match:
                found[match.group(1)] = plain(value_at(self._read(files[name]), self.file["title"])) or "no title"
        return found

    def example(self, files: dict[str, bytes], number: str = "") -> tuple[str, Any]:
        """A finished file: the one asked for, else the first example that is there."""
        for item in [number] if number else [str(item) for item in self.file["examples"]]:
            if self.entry(item) in files:
                return item, self._read(files[self.entry(item)])
        raise PlatformNotFoundError(f"{self.name}: there is no prepared file {number}." if number
                                    else f"{self.name}: none of its examples is in the store.")

    @staticmethod
    def _read(body: bytes) -> Any:
        try:
            return json.loads(body.decode("utf-8-sig"))
        except ValueError as exc:
            raise PlatformConflictError("A file of the store is not readable JSON.") from exc

    def _runs(self, where: str, values: list[Any], limit: int) -> list[dict[str, Any]]:
        """Runs of this line and of its other versions, newest first."""
        line_id = str(self.line["id"])
        family = line_id.rsplit("-", 1)[0] + "-" if re.fullmatch(r"preview-[0-9a-f]{32}-\d+", line_id) else line_id
        with self.engine.db._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,status,created_at,vars_json FROM line_runs WHERE tenant_id=? AND project_id=?"
                f" AND substr(line_id,1,?)=? AND {where} ORDER BY rowid DESC LIMIT ?",
                [self.engine.tenant_id, self.project_id, len(family), family, *values, limit])]

    def made(self, numbers: list[str]) -> set[str]:
        """The prepared topics that were already shown to a person or are named as made in the rule."""
        rule = self.spec.get("topics") or {}
        done = {item for item in re.findall(r"\d+", str(self.given.get(rule.get("done_var") or "") or ""))}
        found = {number for number in numbers if number in done or number.lstrip("0") in {item.lstrip("0") for item in done}}
        mark = rule.get("mark")
        if isinstance(mark, dict):
            marks = {hashlib.sha256(number.encode()).hexdigest(): number for number in numbers}
            for run in self._runs("instr(vars_json,?)>0", [f'"{mark["stage"]}"'], 1000):
                output = value_at(self.engine.db._object(run["vars_json"], {}), f"stages.{mark['stage']}.output.{mark['items']}")
                found |= {marks[item[mark["field"]]] for item in output or []
                          if isinstance(item, dict) and item.get(mark["field"]) in marks}
        return found

    # ---- a new one

    def _next_number(self) -> str:
        first, last = self.file["numbers"]
        width = max(len(str(item)) for item in self.file["examples"])
        found = [self.engine.db._object(run["vars_json"], {})["vars"] for run in self._runs("instr(vars_json,'\"creation\"')>0", [], 1000)]
        # A correction keeps the number of the result it corrects, so it says nothing about the newest one.
        used = [value_at(item, "creation.number") for item in found if not value_at(item, "correction.of_run")]
        newest = next((int(item) for item in used if str(item or "").isdigit() and first <= int(item) <= last), first - 1)
        return str(newest + 1 if newest < last else first).zfill(width)

    def _fields(self, wanted: Any) -> dict[str, Any]:
        """Chosen values, checked, as {variable: value}."""
        allowed = self.spec.get("fields") or {}
        if wanted is not None and not isinstance(wanted, dict):
            raise PlatformValidationError("fields must be an object.")
        wanted = {key: value for key, value in (wanted or {}).items() if value not in (None, "", [])}
        unknown = [key for key in wanted if key not in allowed]
        if unknown:
            raise PlatformValidationError(f"There is no field {unknown[0]}. " + (
                f"Fields: {', '.join(allowed)}." if allowed else "This kind has no fields."))
        result: dict[str, Any] = {}
        for key, rule in allowed.items():
            value = wanted.get(key, rule.get("default"))
            if value is None:
                if rule.get("required"):
                    raise PlatformValidationError(f"fields.{key} is needed: {rule.get('about') or key}")
                continue
            values = value if isinstance(value, list) else [value]
            if any(isinstance(item, (dict, list, bool)) for item in values) or (isinstance(value, list) and "join" not in rule):
                raise PlatformValidationError(f"fields.{key} must be {'a list of texts' if 'join' in rule else 'one value'}.")
            texts = [str(item).strip() for item in values]
            if "one_of" in rule:
                known = {str(item).casefold(): item for item in rule["one_of"]}
                wrong = next((item for item in texts if item.casefold() not in known), None)
                if wrong is not None:
                    raise PlatformValidationError(f"fields.{key}: “{wrong}” is not possible. {_nearest(wrong, rule['one_of'])}")
                texts = [str(known[item.casefold()]) for item in texts]
            if "count" in rule and len(texts) not in rule["count"]:
                raise PlatformValidationError(f"fields.{key} needs {' or '.join(map(str, rule['count']))} values, not {len(texts)}.")
            if len(set(texts)) != len(texts):
                raise PlatformValidationError(f"fields.{key} has the same value twice.")
            text = str(rule.get("join") or "").join(texts) if isinstance(value, list) else texts[0]
            if len(text) > int(rule.get("max") or 500):
                raise PlatformValidationError(f"fields.{key} is too long: at most {int(rule.get('max') or 500)} characters.")
            result[str(rule["var"])] = text
            if rule.get("count_var"):
                result[str(rule["count_var"])] = len(texts)
        return result

    def request(self, **asked: Any) -> str:
        return hashlib.sha256(json.dumps([self.id, asked], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]

    def asked_before(self, request: str) -> dict[str, Any] | None:
        found = self._runs("created_at>? AND instr(vars_json,?)>0", [time.time() - _SAME_REQUEST_SECONDS, request], 5)
        return next((run for run in found if value_at(
            self.engine.db._object(run["vars_json"], {}), "vars.creation.request") == request), None)

    def start(self, *, content: Any = None, topic: str = "", fields: Any = None, preview: bool = False,
              request: str = "", actor: Any = None) -> dict[str, Any]:
        """Start one more result. A written file is only checked and drawn when ``preview`` is true."""
        if not self.line["enabled"]:
            raise PlatformConflictError(f"{self.name}: its line is switched off.")
        now = datetime.now(UTC)
        variables = _settled(fill({key: value for key, value in self.given.items() if key not in set(self.spec.get("without") or [])},
                                  {"due_date": now.date().isoformat(), "due_at": now.isoformat(), "triggered_at": now.isoformat()}))
        chosen = self._fields(fields)
        number, title, correction = topic, "", None
        if content is not None:
            if not self.file:
                raise PlatformValidationError(f"{self.name} takes no file.")
            if not isinstance(content, dict):
                raise PlatformValidationError("file must be one JSON object, built like the example.")
            number = self._next_number()
            variables[self.file["store"]], file, title = self._new_store(number, content)
            correction = {"of_run": "", "created": True, "number": 1, "preview": preview, "request": request,
                          "summary": title, "file": file, "kept": {}}
        elif topic:
            title = self.topics(self.stored()).get(topic, "")
        values = {"number": number, "today": now.date().isoformat(), "key": uuid.uuid4().hex[:8], "title": title}
        for path, value in fill(self.spec.get("vars") or {}, values).items():
            _put(variables, path, value)
        for path, value in chosen.items():
            _put(variables, path, value)
        variables["creation"] = {"kind": self.id, "number": number, "title": title, "request": request}
        if correction:
            variables["correction"] = correction
        return self.engine.start(str(self.line["id"]), variables=variables, project_id=self.project_id, actor=actor)

    def _new_store(self, number: str, content: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
        """(the store with one more topic, the written file, its title).

        The place of the new topic in the store is filled with an example. The written file itself comes
        as the changed file, so the first stage reads it with the same strict eyes as a correction.
        """
        files = self.stored()
        values = {"number": number, "n": int(number)}
        content, stand_in = copy.deepcopy(content), copy.deepcopy(self.example(files)[1])
        for path, value in fill(self.file.get("set") or {}, values).items():
            _put(content, path, value)
            _put(stand_in, path, value)
        body = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()
        if len(body) > _MAX_ENTRY:
            raise PlatformValidationError("The file is too large.")
        title = plain(value_at(content, self.file["title"]))[:200]
        if not title:
            raise PlatformValidationError(f"The file has no title: {self.file['title']} is needed.")
        files[self.entry(number)] = json.dumps(stand_in, ensure_ascii=False).encode()
        index = self.file.get("index")
        if index:
            values |= {"title": title} | {name: value_at(content, path) for name, path in (self.file.get("texts") or {}).items()}
            listed = self._read(files.get(index["path"]) or b"")
            for path, value in fill(index.get("set") or {}, values).items():
                _put(listed, path, value)
            for path, value in fill(index.get("append") or {}, values).items():
                there = value_at(listed, path)
                if not isinstance(there, list):
                    raise PlatformConflictError(f"{self.name}: {path} is no list in {index['path']}.")
                if value not in there:
                    there.append(value)
            files[index["path"]] = json.dumps(listed, ensure_ascii=False).encode()
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as made:
            for name, data in files.items():
                made.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), data, zipfile.ZIP_DEFLATED)
        return (self._keep(out.getvalue(), f"store-{number}.zip", "application/zip"),
                self._keep(body, f"new-{number}.json", "application/json"), title)

    def _keep(self, body: bytes, name: str, content_type: str) -> dict[str, Any]:
        from app.services.integration_artifacts import materialize_artifact_bytes

        media = materialize_artifact_bytes(
            tenant_id=self.engine.tenant_id, project_id=self.project_id, origin_url=f"creation://{uuid.uuid4().hex}",
            body=body, name=name, content_type=content_type, store=self.engine.store)
        return {"media_id": str(media["id"]), "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}


def _nearest(wanted: str, names: list[Any]) -> str:
    import difflib

    names = [str(item) for item in names]
    if len(names) <= 30:
        return f"Possible: {', '.join(names)}."
    folded = {item.casefold(): item for item in names}
    near = [folded[item] for item in difflib.get_close_matches(wanted.casefold(), list(folded), n=6, cutoff=0.5)]
    near += [item for item in names if wanted.casefold() in item.casefold() and item not in near][:6]
    return f"Nearest: {', '.join(near)}." if near else f"There are {len(names)} names, none is close."


def _main(argv: list[str]) -> int:
    """``python -m app.services.line_creations FILE.json``: check the file and store it. ``show`` prints the setting."""
    store = PlatformStore()
    if argv == ["show"]:
        print(json.dumps({"kinds": load(store)}, ensure_ascii=False, indent=1))
        return 0
    with open(argv[0], encoding="utf-8") as opened:
        saved = save(store, json.load(opened))
    print("saved:", ", ".join(kind["id"] for kind in saved["kinds"]))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv[1:]))


__all__ = ["Kind", "SETTING", "fill", "load", "plain", "save", "validate", "value_at"]
