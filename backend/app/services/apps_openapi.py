"""Makes the description that a program gives of itself (OpenAPI 3, or Swagger 2) usable as an integration.

The stored form is small and complete in itself: references are written out, texts are shortened, and
what an integration cannot call is left out and named. Uploads, result files and work that is asked
for first and looked up later are recognised from the description alone, never from the app's name.
"""
from __future__ import annotations

import json
import re
from typing import Any

import yaml

from app.services.platform_services import PlatformValidationError
from app.services.yaml_bounds import TooLarge, load_yaml, written_size

METHODS = ("get", "post", "put", "patch", "delete", "head")
MAX_STORED_BYTES = 56 * 1024
# Limits for what is read, far above what fits into the stored form: parts of schemas that are written out for one
# description, the characters of their values, and the written-out size of a document that repeats its parts (YAML).
MAX_PARTS, MAX_VALUE_CHARS, MAX_WRITTEN_CHARS = 60_000, 2_000_000, 12_000_000
MAX_OPERATIONS, MAX_LEFT_OUT = 500, 200
_LONGEST_PATH, _LONGEST_NAME, _LONGEST_REFERENCE = 1_000, 200, 500
_DEPTH = 12
_BODY_TYPES = ("multipart/form-data", "application/octet-stream", "application/json")
_NAME = re.compile(r"[^A-Za-z0-9_.-]+")
_KEEP_SCHEMA = {"type", "format", "enum", "default", "properties", "required", "items", "additionalProperties", "description", "nullable",
                "anyOf", "oneOf", "allOf", "minimum", "maximum", "minLength", "maxLength", "pattern", "minItems", "maxItems", "const",
                "contentMediaType", "title"}


def parse(body: bytes) -> dict[str, Any] | None:
    """A description when the answer is one, else None. An ordinary web page is not an error.

    The text comes from a stranger, so it is read in the second process of ``app_reading``.
    """
    if b"paths" not in body or (b"openapi" not in body and b"swagger" not in body):
        return None
    from app.services import app_reading

    return app_reading.read("description", body=body)


def parse_here(body: bytes) -> dict[str, Any] | None:
    try:
        text = body.decode("utf-8")
        # The quick reader is written in C. It only makes the parts; their size is checked before anything is built from them.
        value = json.loads(text) if text.lstrip().startswith("{") else load_yaml(text, most=MAX_WRITTEN_CHARS, loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except TooLarge as exc:
        raise PlatformValidationError(f"The description of the app cannot be used. {exc}") from exc
    except (UnicodeDecodeError, ValueError, yaml.YAMLError, RecursionError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("paths"), dict) or not value["paths"]:
        return None
    if not _text(value.get("openapi"), 20).startswith("3.") and _text(value.get("swagger"), 20) != "2.0":
        return None
    return json.loads(json.dumps(value, default=str, skipkeys=True))


def _text(value: Any, most: int) -> str:
    """The beginning of a text or number. Anything else is no text here."""
    return value[:most] if isinstance(value, str) else str(value) if isinstance(value, (int, float)) and value and not isinstance(value, bool) else ""


class _Writer:
    def __init__(self, document: dict[str, Any], *, texts: int, answers: bool) -> None:
        self.document, self.texts, self.answers = document, texts, answers
        self.left, self.chars = MAX_PARTS, MAX_VALUE_CHARS
        self.sizes: dict[int, int | None] = {}

    @property
    def full(self) -> bool:
        return self.left < 0

    def take(self, value: Any) -> bool:
        """Whether ``value`` may be copied as it is. Its size counts each time, also when many places share it."""
        return self.spend(written_size(value, self.sizes))

    def spend(self, chars: int) -> bool:
        self.chars -= chars
        if self.chars < 0:
            self.left = -1
        return not self.full

    def resolve(self, value: Any) -> Any:
        for _ in range(10):
            if not isinstance(value, dict) or not isinstance(value.get("$ref"), str):
                return value
            if len(value["$ref"]) > _LONGEST_REFERENCE:
                return {}
            current: Any = self.document
            for part in value["$ref"].removeprefix("#/").split("/"):
                current = current.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(current, dict) else None
            value = current
        return {}

    def schema(self, value: Any, depth: int = 0, inside: tuple[str, ...] = ()) -> dict[str, Any]:
        reference = value["$ref"] if isinstance(value, dict) and isinstance(value.get("$ref"), str) else ""
        self.left -= 1
        if (reference and reference in inside) or depth > _DEPTH or self.full:
            return {}      # A structure that contains itself is open from here on.
        inside = (*inside, reference) if reference else inside
        value = self.resolve(value)
        if not isinstance(value, dict):
            return {}
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key not in _KEEP_SCHEMA or (key == "description" and not self.texts) or key == "title" and "description" in value:
                continue
            if self.full:
                break
            if key == "properties" and isinstance(item, dict):
                if self.spend(sum(len(str(name)) + 2 for name in item)):
                    result[key] = {str(name): self.schema(nested, depth + 1, inside) for name, nested in item.items()}
            elif key == "items" or (key == "additionalProperties" and isinstance(item, dict)):
                result[key] = self.schema(item, depth + 1, inside)
            elif key in {"anyOf", "oneOf", "allOf"} and isinstance(item, list):
                if self.spend(2 * len(item)):
                    result[key] = [self.schema(nested, depth + 1, inside) for nested in item]
            elif key == "required" and not isinstance(item, list):
                continue
            elif key in {"description", "title"}:
                if self.texts:
                    result[key] = _text(item, self.texts)
            elif key == "required":
                if self.take(item):
                    result[key] = [name for name in item if isinstance(name, str)]
            elif self.take(item):
                result[key] = item
        merged = [part for part in result.get("allOf", []) if part.get("type") == "object" or "properties" in part]
        if merged and len(merged) == len(result.get("allOf", [])):
            result.pop("allOf")
            result["type"] = "object"
            for part in merged:
                result.setdefault("properties", {}).update(part.get("properties") or {})
                result["required"] = sorted({*result.get("required", []), *(part.get("required") or [])})
        if result.get("type") == "file":
            result["type"], result["format"] = "string", "binary"
        if result.get("type") == "string" and result.get("contentMediaType"):
            result["format"] = "binary"
        if "properties" in result:
            result.setdefault("type", "object")
        return result

    def parameters(self, *lists: Any) -> list[dict[str, Any]]:
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for values in lists:
            for raw in values if isinstance(values, list) else []:
                self.left -= 1
                if self.full:
                    break
                item = self.resolve(raw)
                if not isinstance(item, dict) or item.get("in") not in ("path", "query", "header"):
                    continue
                name = _text(item.get("name"), _LONGEST_NAME + 1)
                if not name or len(name) > _LONGEST_NAME:
                    continue
                schema = self.schema(item.get("schema") if isinstance(item.get("schema"), dict) else item)
                entry = {"name": name, "in": item["in"], "required": bool(item.get("required")) or item["in"] == "path", "schema": schema}
                if self.texts and (about := _text(item.get("description"), self.texts)):
                    entry["schema"].setdefault("description", about)
                found[(entry["name"], entry["in"])] = entry
        return list(found.values())

    def body(self, operation: dict[str, Any], *shared: Any) -> dict[str, Any] | None:
        if "swagger" in self.document:
            return self._swagger_body(operation, *shared)
        value = self.resolve(operation.get("requestBody"))
        content = value.get("content") if isinstance(value, dict) else None
        if not isinstance(content, dict) or not content:
            return None
        self.left -= len(content)
        types = {str(kind).split(";")[0].strip().lower(): media for kind, media in content.items() if isinstance(media, dict)}
        # Form fields without a file mean the same in both notations.
        if "application/x-www-form-urlencoded" in types:
            types.setdefault("multipart/form-data", types["application/x-www-form-urlencoded"])
        types.update({"application/json": media for kind, media in types.items() if kind.endswith("+json") and "application/json" not in types})
        kind = next((kind for kind in _BODY_TYPES if kind in types), "")
        if not kind and any(self.schema(media.get("schema")).get("format") == "binary" for media in types.values()):
            kind, types = "application/octet-stream", {"application/octet-stream": next(iter(types.values()))}
        if not kind:
            raise ValueError("it wants data in a form that is not supported")
        schema = self.schema(types[kind].get("schema")) or {"type": "object"}
        return {"required": bool(value.get("required")), "content": {kind: {"schema": schema}}}

    def _swagger_body(self, operation: dict[str, Any], *shared: Any) -> dict[str, Any] | None:
        lists = [values for values in (*shared, operation.get("parameters")) if isinstance(values, list)]
        self.left -= sum(map(len, lists))
        if self.full:
            return None
        items = [self.resolve(raw) for values in lists for raw in values]
        for item in items:
            if isinstance(item, dict) and item.get("in") == "body":
                return {"required": bool(item.get("required")), "content": {"application/json": {"schema": self.schema(item.get("schema"))}}}
        fields = [item for item in items if isinstance(item, dict) and item.get("in") == "formData" and _text(item.get("name"), 1)]
        if not fields:
            return None
        return {"required": any(item.get("required") for item in fields), "content": {"multipart/form-data": {"schema": {
            "type": "object", "properties": {_text(item["name"], _LONGEST_NAME): self.schema(item) for item in fields},
            "required": [_text(item["name"], _LONGEST_NAME) for item in fields if item.get("required")]}}}}

    def answer(self, operation: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """The first good answer: its status and its schema. Raises when it can only be a file or a page."""
        answers = operation.get("responses") if isinstance(operation.get("responses"), dict) else {}
        self.left -= len(answers)
        for status in sorted(str(key) for key in answers if str(key).startswith("2") or str(key) == "default"):
            value = self.resolve(answers.get(status, answers.get(int(status)) if status.isdigit() else None))
            if not isinstance(value, dict):
                continue
            if "schema" in value:
                return status, self.schema(value["schema"])
            content = value.get("content") if isinstance(value.get("content"), dict) else {}
            self.left -= len(content)
            kinds = {str(kind).split(";")[0].strip().lower(): media for kind, media in content.items()}
            readable = next((media for kind, media in kinds.items() if kind == "application/json" or kind.endswith("+json") or kind == "*/*"), None)
            if kinds and readable is None:
                raise ValueError("its answer is a page or a file and not data")
            return status, self.schema(readable.get("schema")) if isinstance(readable, dict) else {}
        return "200", {}


def _base_path(document: dict[str, Any]) -> str:
    """The part of the address that comes before every path, for example /api/v1."""
    if "swagger" in document:
        path = _text(document.get("basePath"), 2_000)
    else:
        servers = document.get("servers")
        address = _text(servers[0].get("url"), 2_000) if isinstance(servers, list) and servers and isinstance(servers[0], dict) else ""
        path = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*", "", address)
    path = "/" + path.strip("/")
    return path if path != "/" and re.fullmatch(r"/[A-Za-z0-9._~/-]{1,200}", path) and ".." not in path else ""


def _operation_name(raw: Any, method: str, path: str, taken: set[str]) -> str:
    name = _NAME.sub("_", _text(raw, 1_000)).strip("_.-")[:120]
    if not name:
        name = _NAME.sub("_", f"{method}_{path.replace('{', 'by_').replace('}', '')}").strip("_.-")[:120]
    unique, number = name, 2
    while unique in taken:
        unique, number = f"{name}_{number}", number + 1
    taken.add(unique)
    return unique


def _hints(operation: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    content = (operation.get("requestBody") or {}).get("content") or {}
    if "application/octet-stream" in content:
        result["input_hint"] = {"media": {"body": "lynewright-upload"}}
    elif "multipart/form-data" in content:
        properties = (content["multipart/form-data"]["schema"].get("properties") or {})
        media = {f"body.{name}": "lynewright-upload" for name, schema in properties.items()
                 if schema.get("format") == "binary" and re.fullmatch(r"[A-Za-z0-9_-]+", name)}
        if media:
            result["input_hint"] = {"media": media}
    artifacts = (answer.get("properties") or {}).get("artifacts") or {}
    if "url" in ((artifacts.get("items") or {}).get("properties") or {}):
        result["output_hint"] = {"media": {"artifacts.*.url": "lynewright-artifact"}}
    return result


def _long_work(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A POST that gives a number, and a GET below the same path that tells how far that work is."""
    best: tuple[int, dict[str, Any]] | None = None
    for status in entries:
        match = re.fullmatch(r"(/.*?)/\{([A-Za-z0-9_-]+)\}(?:/status)?", status["path"])
        if status["method"] != "get" or not match or not {"status", "state"} & set(status["answer"].get("properties") or {}):
            continue
        base, parameter = match.groups()
        starts: dict[str, list[str]] = {}
        for start in entries:
            path = start["path"].rstrip("/")
            if start["method"] != "post" or not (path == base or (path.startswith(f"{base}/") and path.count("/") == base.count("/") + 1)):
                continue
            fields = start["answer"].get("properties") or {}
            field = next((name for name in (parameter, "job_id", "task_id", "id") if name in fields), "")
            if field:
                starts.setdefault(field, []).append(start["operation_id"])
        if not starts:
            continue
        field, names = max(starts.items(), key=lambda item: len(item[1]))
        found = {"operation_id": names[0], "status_operation_id": status["operation_id"], "job_id_path": field, "status_argument_path": f"path.{parameter}"}
        if names[1:]:
            found["more_operation_ids"] = names[1:]
        if best is None or len(names) > best[0]:
            best = (len(names), found)
    return best[1] if best else None


def _write(document: dict[str, Any], *, title: str, texts: int, answers: bool, most: int) -> dict[str, Any]:
    writer, taken = _Writer(document, texts=texts, answers=answers), set()
    paths: dict[str, Any] = {}
    entries: list[dict[str, Any]] = []
    left_out: list[dict[str, str]] = []
    for path, raw_item in document["paths"].items():
        if len(left_out) >= MAX_LEFT_OUT:
            break           # the list is for a person
        item = writer.resolve(raw_item)
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(item, dict):
            continue
        if len(path) > _LONGEST_PATH:
            left_out.append({"operation": f"{path[:100]}...", "reason": "its address is too long"})
            continue
        for method in METHODS:
            raw = item.get(method)
            if not isinstance(raw, dict):
                continue
            shown = f"{method.upper()} {path}"
            if raw.get("x-lynewright-hidden") is True:
                continue
            if len(entries) >= most or writer.full:
                left_out.append({"operation": shown, "reason": "the app describes more than fits into one integration"})
                continue
            try:
                body = writer.body(raw, item.get("parameters"))
                status, answer = writer.answer(raw)
            except ValueError as exc:
                left_out.append({"operation": shown, "reason": str(exc)})
                continue
            parameters = writer.parameters(item.get("parameters"), raw.get("parameters"))
            if missing := set(re.findall(r"\{([^{}]+)\}", path)) - {one["name"] for one in parameters if one["in"] == "path"}:
                parameters.extend({"name": name, "in": "path", "required": True, "schema": {"type": "string"}} for name in sorted(missing))
            if writer.full:         # only a part of it was read
                left_out.append({"operation": shown, "reason": "the app describes more than fits into one integration"})
                continue
            name = _operation_name(raw.get("operationId"), method, path, taken)
            text = " ".join((_text(raw.get("summary"), 4_000) or _text(raw.get("description"), 4_000) or shown).split())[:max(texts, 80)]
            operation: dict[str, Any] = {"operationId": name, "summary": text, "responses": {status: {"description": "Answer"}}}
            if parameters:
                operation["parameters"] = parameters
            if body:
                operation["requestBody"] = body
            hints = _hints(operation, answer)
            entries.append({"operation_id": name, "description": text, "method": method, "path": path, "answer": answer, **hints})
            if answer and (answers or hints.get("output_hint")):
                operation["responses"][status]["content"] = {"application/json": {"schema": answer}}
            paths.setdefault(path, {})[method] = operation
    if not entries and writer.full:
        raise PlatformValidationError("The description of the app is too large.")
    if not entries:
        raise PlatformValidationError("The app describes nothing that can be called from here.")
    declared = [{key: item[key] for key in ("operation_id", "description", "input_hint", "output_hint") if key in item} for item in entries]
    return {
        "document": {"openapi": "3.0.3", "info": {"title": title, "version": "1.0.0"}, "paths": paths},
        "operations": declared, "async": _long_work(entries), "base_path": _base_path(document), "left_out": left_out,
    }


def prepare(document: dict[str, Any], *, title: str) -> dict[str, Any]:
    """``document``, ``operations``, ``async``, ``base_path`` and ``left_out``, small enough to be stored."""
    from app.services import app_reading

    return app_reading.read("prepared", document=document, title=title)


def prepare_here(source: dict[str, Any], *, title: str) -> dict[str, Any]:
    most = MAX_OPERATIONS
    result: dict[str, Any] = {}
    for texts, answers in ((400, True), (160, True), (160, False), (0, False)):
        result = _write(source, title=title, texts=texts, answers=answers, most=most)
        if _size(result) <= MAX_STORED_BYTES:
            return result
    rounds = 0
    while _size(result) > MAX_STORED_BYTES:
        fewer = max(0, len(result["operations"]) * MAX_STORED_BYTES // _size(result) - 1)
        if not fewer:
            raise PlatformValidationError("The description of the app is too large.")
        rounds += 1
        # Usually two rounds are enough. A document in which this never comes to an end loses half of its operations each time.
        result = _write(source, title=title, texts=0, answers=False, most=fewer if rounds < 8 else max(1, fewer // 2))
    return result


def _size(result: dict[str, Any]) -> int:
    # The registry stores letters outside ASCII as six bytes each, so the size is measured the same way.
    return len(json.dumps([result["document"], result["operations"]], sort_keys=True).encode())


def fingerprints(document: dict[str, Any]) -> dict[str, str]:
    """What each operation takes and gives. A changed text is no change; a changed input or address is."""
    def bare(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: bare(item) for key, item in value.items() if key not in {"description", "summary", "title"} or isinstance(item, dict)}
        return [bare(item) for item in value] if isinstance(value, list) else value

    return {operation["operationId"]: json.dumps([method, path, bare({key: operation.get(key) for key in ("parameters", "requestBody")})], sort_keys=True)
            for path, item in document.get("paths", {}).items() for method, operation in item.items() if isinstance(operation, dict)}
