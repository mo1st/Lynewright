"""Change a reviewed run from Telegram instead of only approving or rejecting it.

Works for every production line, current and future, because nothing here is
line specific. Each ``gate:review`` item is traced back to the stage that
produced it:

  * explicitly, by ``source_stage`` (and ``editable``) on the item in
    ``items_template``, or by the gate's ``review_edit`` object
    (``{"source_stage": "...", "editable": true}``) as the default for all items;
  * otherwise inferred from the first ``{{stages.X...}}`` reference of that
    item (or of the whole template when it is one reference).

Two kinds of reply are understood:

  1. An exact edit -- ``replace OLD with NEW`` (also ``OLD => NEW``,
     ``استبدل OLD ب NEW``), optionally scoped: ``n-07: replace ...`` limits the
     edit to the JSON object whose id/key is ``n-07``; ``draft: replace ...``
     edits that stage's output. Without a stage scope the edit goes to the most
     downstream stage, among the item's producer and its ancestors, whose output
     contains OLD exactly (so an undiacritized word lands in the text and a
     diacritized one in a later stage that added the marks). Arabic diacritics are ignored
     as a fallback when nothing matches exactly. The output becomes a new
     version, only the stages that depend on it re-run, and the review is sent
     again with a short diff.
  2. Anything else is a change request: it is stored, given to the producing
     stage (``run.vars.review_feedback`` and, for AI-style operations, appended
     to ``instructions``/``prompt``/``intent``) and that stage plus its
     dependents re-run before the review is sent again.

Every change is recorded in ``review_edit_history`` and as a run event, so the
dashboard timeline shows who changed what.
"""

from __future__ import annotations

import copy
import json
import re
import secrets
from contextlib import closing
from typing import Any

from app.database import get_connection, init_db
from app.services.application_logging import log_event

CALLBACK_PREFIX = "e:"
REVIEW_SET_PREFIX = "production-line-review:"
_WAIT_MINUTES = 30
_MAX_FEEDBACK_CHARS = 2000
_MAX_DIFF_LINES = 8
_FEEDBACK_FIELDS = ("instructions", "prompt", "intent", "brief", "description")
_ARABIC_MARKS = "ؐ-ًؚ-ٰٟۖ-ۭ"
_MARKS_RE = re.compile(f"[{_ARABIC_MARKS}]")
_STAGE_REF = re.compile(r"^stages\.([A-Za-z0-9_-]+)")
_SKIP_KEYS = frozenset({"media_id", "url", "content_type", "id", "stored_as", "sha256", "ref", "output_ref"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS review_edit_history (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    gate_stage_id TEXT NOT NULL,
    target_stage_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    instruction TEXT NOT NULL DEFAULT '',
    diff_json TEXT NOT NULL DEFAULT '[]',
    before_json TEXT NOT NULL DEFAULT '',
    rerun_json TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1,
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_review_edit_history_run
    ON review_edit_history(tenant_id, run_id, created_at);
CREATE TABLE IF NOT EXISTS review_edit_waits (
    connection_id TEXT NOT NULL,
    chat_ref TEXT NOT NULL,
    choice_session_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (connection_id, chat_ref)
);
"""


class ReviewEditError(ValueError):
    """A reply that cannot be applied; the message is safe to show the reviewer."""


def _db():
    init_db()
    db = get_connection()
    db.executescript(_SCHEMA_SQL)
    return db


# ------------------------------------------------------------------ parsing

_EDIT_PATTERNS = (
    re.compile(r"^\s*(?:replace|change|swap)\s+(?P<all>all\s+)?(?P<old>.+?)\s+(?:with|to|by|->|=>)\s+(?P<new>.+?)\s*$",
               re.IGNORECASE | re.DOTALL),
    re.compile(r"^\s*(?:استبدل|غير|غيّر|بدل|بدّل)\s+(?P<all>كل\s+)?(?P<old>.+?)\s+(?:ب|بـ|إلى|الى|مكان)\s*(?P<new>.+?)\s*$",
               re.DOTALL),
    re.compile(r"^\s*(?P<all>)(?P<old>.+?)\s*(?:=>|->|→)\s*(?P<new>.+?)\s*$", re.DOTALL),
)
# Fallback: two quoted strings joined by a connector anywhere in the message, e.g.
# 'please fix: replace "X" with "Y"' or '"X" بـ "Y"'.
_Q_OPEN, _Q_CLOSE = "\"“«'`", "\"”»'`"
_QUOTED_PAIR = re.compile(
    rf"[{_Q_OPEN}](?P<old>[^\n{_Q_CLOSE}]+)[{_Q_CLOSE}]\s*"
    r"(?:with|to|by|->|=>|→|ب|بـ|إلى|الى|مكان)\s*"
    rf"[{_Q_OPEN}](?P<new>[^{_Q_CLOSE}]+)[{_Q_CLOSE}]",
    re.IGNORECASE,
)


def _unquote(text: str) -> str:
    text = text.strip()
    pairs = {'"': '"', "'": "'", "«": "»", "“": "”", "`": "`"}
    if len(text) >= 2 and text[0] in pairs and text[-1] == pairs[text[0]]:
        return text[1:-1]
    return text


def parse_reply(text: str, *, stage_ids: set[str] | frozenset[str] = frozenset()) -> dict[str, Any]:
    """Split a reviewer reply into item number, scope and either an edit or feedback.

    ``{"item": int|None, "stage": str|None, "part": str|None,
       "edit": {"old", "new", "all"}|None, "feedback": str}``
    """
    rest = str(text or "").strip()
    if not rest:
        raise ReviewEditError("Send the change as text.")
    parsed: dict[str, Any] = {"item": None, "stage": None, "part": None, "edit": None, "feedback": ""}
    item = re.match(r"^#?(\d{1,2})\s*[.:)]\s+", rest)
    if item:
        parsed["item"] = int(item.group(1))
        rest = rest[item.end():]
    for _ in range(2):  # "script: n-07: replace ..." is allowed
        scope = re.match(r"^([A-Za-z0-9_][A-Za-z0-9_.-]{0,63})\s*:\s*", rest)
        if not scope:
            break
        name = scope.group(1)
        if name in stage_ids and parsed["stage"] is None:
            parsed["stage"] = name
        elif parsed["part"] is None:
            parsed["part"] = name
        else:
            break
        rest = rest[scope.end():]
    for pattern in _EDIT_PATTERNS:
        found = pattern.match(rest)
        if found and found.group("old").strip() and "\n" not in found.group("old").strip():
            old, new = _unquote(found.group("old")), _unquote(found.group("new"))
            if old and old != new:
                parsed["edit"] = {"old": old, "new": new, "all": bool((found.group("all") or "").strip())}
                break
    if parsed["edit"] is None:
        found = _QUOTED_PAIR.search(rest)
        if found and found.group("old").strip() and found.group("old") != found.group("new"):
            parsed["edit"] = {"old": found.group("old").strip(), "new": found.group("new").strip(),
                              "all": bool(re.search(r"(?:replace|change)\s+all|استبدل\s+كل", rest[:found.start()], re.I))}
    if parsed["edit"] is None:
        if parsed["part"] is not None:  # "hook: make it funnier" -- a label, not a part id
            rest = f"{parsed['part']}: {rest}"
            parsed["part"] = None
        parsed["feedback"] = rest[:_MAX_FEEDBACK_CHARS]
    return parsed


# ------------------------------------------------------------- definitions

def stage_refs(value: Any) -> list[str]:
    """Stage ids referenced by ``{{stages.X...}}`` templates, in first-seen order."""
    from app.services.line_engine import _template_paths

    seen: list[str] = []
    for path in _template_paths(value):
        match = _STAGE_REF.match(path.removesuffix("?"))
        if match and match.group(1) not in seen:
            seen.append(match.group(1))
    return seen


def item_specs(gate: dict[str, Any], items: list[Any]) -> list[dict[str, Any]]:
    """Per review item: label, producing stage and whether exact edits are allowed."""
    template = gate.get("items_template")
    defaults = gate.get("review_edit") if isinstance(gate.get("review_edit"), dict) else {}
    whole = stage_refs(template)
    specs = []
    for index, raw in enumerate(items):
        item = raw if isinstance(raw, dict) else {}
        templ = template[index] if isinstance(template, list) and index < len(template) else None
        declared = (templ or {}).get("source_stage") if isinstance(templ, dict) else None
        refs = stage_refs(templ) if templ is not None else whole
        source = str(item.get("source_stage") or declared or defaults.get("source_stage") or (refs[0] if refs else ""))
        editable = item.get("editable", (templ or {}).get("editable") if isinstance(templ, dict) else None)
        if editable is None:
            editable = defaults.get("editable", True)
        label = str(item.get("label") or item.get("title") or item.get("name") or f"Item {index + 1}")
        specs.append({"index": index, "label": label, "source_stage": source, "editable": bool(editable)})
    return specs


def dependency_map(stages: list[dict[str, Any]]) -> dict[str, set[str]]:
    """stage id -> ids of the stages it references directly."""
    return {str(stage["id"]): set(stage_refs({k: v for k, v in stage.items() if k != "id"})) for stage in stages}


def ancestors(stages: list[dict[str, Any]], stage_id: str) -> list[str]:
    """The stage and everything it transitively reads, most downstream first."""
    deps = dependency_map(stages)
    order = [str(stage["id"]) for stage in stages]
    found, todo = {stage_id}, [stage_id]
    while todo:
        for dep in deps.get(todo.pop(), set()):
            if dep not in found:
                found.add(dep)
                todo.append(dep)
    return sorted((s for s in found if s in order), key=order.index, reverse=True)


def dependents(stages: list[dict[str, Any]], stage_id: str, *, until: str) -> list[str]:
    """Stages after ``stage_id`` and before ``until`` that transitively read it, in order."""
    deps = dependency_map(stages)
    order = [str(stage["id"]) for stage in stages]
    if stage_id not in order or until not in order:
        return []
    affected = {stage_id}
    result = []
    for sid in order[order.index(stage_id) + 1: order.index(until)]:
        if deps.get(sid, set()) & affected:
            affected.add(sid)
            result.append(sid)
    return result


# ------------------------------------------------------------------ editing

def _loose_pattern(old: str) -> re.Pattern[str]:
    """Match ``old`` while ignoring Arabic diacritics on either side."""
    bare = _MARKS_RE.sub("", old)
    marks = f"[{_ARABIC_MARKS}]*"
    return re.compile(marks.join(re.escape(ch) for ch in bare) + marks)


def _scoped_roots(value: Any, part: str | None) -> list[tuple[str, Any]]:
    if part is None:
        return [("", value)]
    hits: list[tuple[str, Any]] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                child_path = f"{path}.{key}" if path else str(key)
                if str(key) == part:
                    hits.append((child_path, child))
                elif isinstance(child, (str, int)) and str(child) == part and key in {"id", "key", "name", "slug", "beat_id", "node_id"}:
                    hits.append((path, node))
                walk(child, child_path)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, f"{path}.{index}" if path else str(index))

    walk(value, "")
    return hits


def apply_edit(value: Any, *, old: str, new: str, replace_all: bool = False,
               part: str | None = None, loose: bool = False) -> tuple[Any, list[dict[str, str]]]:
    """Return (edited copy, changes). Raises ReviewEditError on ambiguity."""
    edited = copy.deepcopy(value)
    roots = _scoped_roots(edited, part)
    if part is not None and not roots:
        raise ReviewEditError(f"No part named {part} was found.")
    pattern = _loose_pattern(old) if loose else re.compile(re.escape(old))
    hits: list[tuple[Any, Any, str]] = []  # (container, key, path)

    def walk(node: Any, path: str) -> None:
        items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
        for key, child in items:
            child_path = f"{path}.{key}" if path else str(key)
            if isinstance(node, dict) and str(key) in _SKIP_KEYS:
                continue
            if isinstance(child, str):
                count = len(pattern.findall(child))
                hits.extend([(node, key, child_path)] * count)
            else:
                walk(child, child_path)

    for root_path, root in roots:
        if isinstance(root, str):
            raise ReviewEditError("Scope the edit with the id of an object, not of a text field.")
        walk(root, root_path)
    if not hits:
        return edited, []
    if len(hits) > 1 and not replace_all:
        paths = sorted({path for _, _, path in hits})[:4]
        raise ReviewEditError(
            f"“{old}” appears {len(hits)} times ({', '.join(paths)}). Start the reply with the "
            "part id (e.g. n-07: replace ...) or write “replace all ... with ...”."
        )
    changes = []
    unique: dict[str, tuple[Any, Any]] = {}
    for container, key, path in hits:  # each string once
        unique.setdefault(path, (container, key))
    for path, (container, key) in unique.items():
        before = container[key]
        after = pattern.sub(lambda _m: new, before)
        container[key] = after
        changes.append({"path": path, "before": _snippet(before, old, loose), "after": _snippet(after, new, False)})
    return edited, changes


def _snippet(text: str, needle: str, loose: bool, width: int = 40) -> str:
    match = (_loose_pattern(needle) if loose else re.compile(re.escape(needle))).search(text)
    if not match:
        return text[: width * 2]
    start, end = max(0, match.start() - width), min(len(text), match.end() + width)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def diff_text(changes: list[dict[str, str]]) -> str:
    lines = []
    for change in changes[:_MAX_DIFF_LINES]:
        lines += [f"{change['path']}", f"- {change['before']}", f"+ {change['after']}"]
    if len(changes) > _MAX_DIFF_LINES:
        lines.append(f"… and {len(changes) - _MAX_DIFF_LINES} more")
    return "\n".join(lines)


def _editable_part(output: Any) -> tuple[str, Any]:
    """The JSON a stage produced: ``document`` when present, else the whole output."""
    if isinstance(output, dict) and isinstance(output.get("document"), (dict, list, str)):
        return "document", output["document"]
    return "", output


def _serializations(document: Any) -> list[bytes]:
    """The byte forms a stage may have written its document file in (writer: sorted keys, UTF-8)."""
    forms = []
    for kwargs in ({"ensure_ascii": False, "sort_keys": True}, {"ensure_ascii": False},
                   {"ensure_ascii": False, "sort_keys": True, "indent": 2}, {"ensure_ascii": False, "indent": 2},
                   {"sort_keys": True}, {}):
        body = json.dumps(document, **kwargs).encode("utf-8")
        if body not in forms:
            forms.append(body)
    return forms


def _replace_ids(value: Any, mapping: dict[str, dict[str, Any]]) -> Any:
    """Point every reference to an old file at its new version."""
    if isinstance(value, list):
        return [_replace_ids(item, mapping) for item in value]
    if not isinstance(value, dict):
        return value
    ref_id = str(value.get("artifact_id") or "")
    if ref_id in mapping and {"sha256", "bytes"} <= set(value):
        return {**value, "artifact_id": mapping[ref_id]["id"], "sha256": mapping[ref_id]["sha256"],
                "bytes": mapping[ref_id]["bytes"]}
    out = {}
    for key, item in value.items():
        if key in {"media_id", "artifact_id"} and str(item) in mapping:
            out[key] = mapping[str(item)]["id"]
        elif key == "url" and isinstance(item, str) and item.startswith("managed://") and item[10:] in mapping:
            out[key] = "managed://" + mapping[item[10:]]["id"]
        else:
            out[key] = _replace_ids(item, mapping)
    return out


def refresh_artifacts(engine: Any, run: dict[str, Any], stage_id: str, old_output: Any, new_output: Any) -> Any:
    """Make an edited output coherent: rewrite the file that holds its document and repoint references.

    Writers return ``document`` plus a file reference ``{artifact_id, sha256, bytes}`` of the same JSON
    (and ``items[].media_id``). Downstream stages may read either, so a file whose hash matches the old
    document is rewritten as a new managed artifact with the edited document, and every
    ``artifact_id``/``media_id`` pointing at it is updated. Files that are not the document are kept.
    """
    if not (isinstance(old_output, dict) and isinstance(new_output, dict) and "document" in old_output):
        return new_output
    refs = [ref for ref in (old_output.get("artifacts") or []) if isinstance(ref, dict)
            and ref.get("artifact_id") and ref.get("sha256")]
    if not refs:
        return new_output
    import hashlib

    old_forms = {hashlib.sha256(body).hexdigest(): index for index, body in enumerate(_serializations(old_output["document"]))}
    mapping: dict[str, dict[str, Any]] = {}
    for ref in refs:
        form = old_forms.get(str(ref["sha256"]))
        if form is None:
            continue
        body = _serializations(new_output["document"])[min(form, len(_serializations(new_output["document"])) - 1)]
        old_id = str(ref["artifact_id"])
        name, content_type = "generated-document.json", "application/json"
        try:
            from app.services.platform_services import MediaService

            media = MediaService(engine.store, tenant_id=engine.tenant_id).get(old_id)
            name = str(media.get("name") or name)
            content_type = str(media.get("content_type") or content_type)
        except Exception:
            pass
        from app.services.integration_artifacts import materialize_artifact_bytes

        record = materialize_artifact_bytes(
            tenant_id=engine.tenant_id, project_id=str(run.get("project_id") or "") or None,
            origin_url=f"review-edit:{run['id']}:{stage_id}:{old_id}:{secrets.token_hex(8)}",
            body=body, name=name, content_type=content_type, store=engine.store,
        )
        mapping[old_id] = {"id": str(record["id"]), "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    if not mapping:
        return new_output
    document = new_output["document"]
    refreshed = _replace_ids({k: v for k, v in new_output.items() if k != "document"}, mapping)
    return {"document": document, **refreshed} if list(new_output)[0] == "document" else {**refreshed, "document": document}


def find_and_edit(context: dict[str, Any], candidates: list[str], edit: dict[str, Any],
                  part: str | None) -> tuple[str, Any, list[dict[str, str]]]:
    """Edit the first candidate stage whose output contains the text. Exact first, then diacritic-insensitive."""
    stages = context.get("stages") or {}
    missing_part: ReviewEditError | None = None
    for loose in (False, True):
        for stage_id in candidates:
            output = (stages.get(stage_id) or {}).get("output")
            if output is None:
                continue
            key, body = _editable_part(output)
            try:
                if isinstance(body, str):
                    edited, changes = apply_edit({"text": body}, old=edit["old"], new=edit["new"],
                                                 replace_all=edit["all"], part=part, loose=loose)
                    edited = edited["text"]
                else:
                    edited, changes = apply_edit(body, old=edit["old"], new=edit["new"],
                                                 replace_all=edit["all"], part=part, loose=loose)
            except ReviewEditError as exc:
                # A stage without that part (e.g. the audio job) is skipped, not fatal; an
                # ambiguous match in a stage that has it still stops the search.
                if part and str(exc).startswith("No part named"):
                    missing_part = exc
                    continue
                raise
            if changes:
                new_output = copy.deepcopy(output)
                if key:
                    new_output[key] = edited
                else:
                    new_output = edited
                return stage_id, new_output, changes
    names = ", ".join(candidates) or "this item"
    if missing_part is not None and not any(
            _scoped_roots(_editable_part((stages.get(c) or {}).get("output"))[1], part)
            for c in candidates if (stages.get(c) or {}).get("output") is not None):
        raise missing_part
    raise ReviewEditError(f"“{edit['old']}” was not found in {names}. Copy the exact words from the review.")


# --------------------------------------------------------------- telegram glue

def parse_set_key(set_key: str) -> tuple[str, str] | None:
    if not str(set_key or "").startswith(REVIEW_SET_PREFIX):
        return None
    parts = set_key[len(REVIEW_SET_PREFIX):].rsplit(":", 1)
    return (parts[0], parts[1]) if len(parts) == 2 and all(parts) else None


def edit_button(choice_session_id: str) -> tuple[str, str]:
    return ("✏️ Edit / request changes", f"{CALLBACK_PREFIX}m:{choice_session_id}")


def decode(data: str) -> str | None:
    parts = data[len(CALLBACK_PREFIX):].split(":") if data.startswith(CALLBACK_PREFIX) else []
    if len(parts) == 2 and parts[0] == "m" and re.fullmatch(r"chc_[a-f0-9]{16}", parts[1]):
        return parts[1]
    return None


def choice_button(choice_session_id: str, item: int, option: int, label: str) -> tuple[str, str]:
    return (label[:64], f"{CALLBACK_PREFIX}c:{choice_session_id}:{int(item)}:{int(option)}")


def decode_choice(data: str) -> tuple[str, int, int] | None:
    parts = data[len(CALLBACK_PREFIX):].split(":") if data.startswith(CALLBACK_PREFIX) else []
    if (len(parts) == 4 and parts[0] == "c" and re.fullmatch(r"chc_[a-f0-9]{16}", parts[1])
            and parts[2].isdigit() and parts[3].isdigit()):
        return parts[1], int(parts[2]), int(parts[3])
    return None


# ------------------------------------------------------------------ choices
#
# A review item may offer alternatives the reviewer picks with one button:
#
#   "choices": {"stage": "script", "options": "alternatives", "value": "text",
#               "target": "sections.-1.text", "label": "Option {n}", "swap": true}
#
# ``options`` is a dotted path to a list inside that stage's output document;
# ``value`` the field of an option to apply (omit to use the option itself);
# ``target`` the dotted path it replaces (negative list indexes count from the
# end); ``swap`` puts the replaced value back into the option, so the old main
# version stays available as an alternative. ``label`` may use {n} and any
# option field, e.g. "Option {n} ({kind})".

_CHOICE_KEYS = frozenset({"stage", "options", "value", "target", "label", "swap"})
_INDEX = re.compile(r"-?\d+")


def _split(path: str) -> list[str]:
    return [part for part in str(path or "").split(".") if part != ""]


def get_path(value: Any, path: str) -> Any:
    for part in _split(path):
        if isinstance(value, list) and _INDEX.fullmatch(part) and -len(value) <= int(part) < len(value):
            value = value[int(part)]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            raise ReviewEditError(f"The path {path} does not exist in the artifact.")
    return value


def set_path(value: Any, path: str, replacement: Any) -> Any:
    parts = _split(path)
    if not parts:
        raise ReviewEditError("A choice needs a target path.")
    parent = get_path(value, ".".join(parts[:-1])) if len(parts) > 1 else value
    last = parts[-1]
    if isinstance(parent, list) and _INDEX.fullmatch(last) and -len(parent) <= int(last) < len(parent):
        old = parent[int(last)]
        parent[int(last)] = replacement
    elif isinstance(parent, dict) and last in parent:
        old = parent[last]
        parent[last] = replacement
    else:
        raise ReviewEditError(f"The path {path} does not exist in the artifact.")
    return old


def choice_spec(gate: dict[str, Any], item: int) -> dict[str, Any] | None:
    template = gate.get("items_template")
    raw = template[item] if isinstance(template, list) and 0 <= item < len(template) else None
    spec = raw.get("choices") if isinstance(raw, dict) else None
    if not isinstance(spec, dict) or not spec.get("stage") or not spec.get("options") or not spec.get("target"):
        return None
    return {key: spec[key] for key in _CHOICE_KEYS if key in spec}


def _label(spec: dict[str, Any], index: int, option: Any) -> str:
    fields = option if isinstance(option, dict) else {}
    template = str(spec.get("label") or "Option {n}")
    try:
        return template.format_map({**{k: v for k, v in fields.items() if isinstance(v, (str, int, float))},
                                    "n": index + 1})
    except (KeyError, ValueError, IndexError):
        return f"Option {index + 1}"


def choice_options(gate: dict[str, Any], context: dict[str, Any]) -> list[dict[str, Any]]:
    """Every pickable alternative of a review: [{"item", "option", "label", "text"}]."""
    out: list[dict[str, Any]] = []
    template = gate.get("items_template")
    for item in range(len(template) if isinstance(template, list) else 0):
        spec = choice_spec(gate, item)
        if spec is None:
            continue
        output = ((context.get("stages") or {}).get(str(spec["stage"])) or {}).get("output")
        try:
            _key, doc = _editable_part(output)
            options = get_path(doc, str(spec["options"]))
        except ReviewEditError:
            continue
        try:
            current = get_path(doc, str(spec["target"]))
        except ReviewEditError:
            current = None
        for index, option in enumerate(options if isinstance(options, list) else []):
            try:
                value = get_path(option, str(spec["value"])) if spec.get("value") else option
            except ReviewEditError:
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            out.append({"item": item, "option": index, "label": _label(spec, index, option), "text": text[:600],
                        "current": current is not None and value == current})
    return out


def _option_value(spec: dict[str, Any], option: Any) -> Any:
    try:
        return get_path(option, str(spec["value"])) if spec.get("value") else option
    except ReviewEditError:
        return None


def plan_choice(engine: Any, *, run_id: str, gate_id: str, item: int, option: int, actor_id: str,
                actor_name: str = "", choice_session_id: str = "") -> dict[str, Any]:
    """Apply alternative ``option`` of review item ``item`` as a new version and re-run what depends on it."""
    run = engine.get_run(run_id)
    if run.get("status") != "waiting" or run.get("current_stage") != gate_id:
        raise ReviewEditError("This review is no longer waiting; nothing was changed.")
    line = engine.db.get_line(str(run["line_id"]))
    stages = list(line["definition"]["stages"])
    gate = next(stage for stage in stages if stage["id"] == gate_id)
    spec = choice_spec(gate, item)
    if spec is None:
        raise ReviewEditError("This review item offers no choices.")
    target = str(spec["stage"])
    order = [str(stage["id"]) for stage in stages]
    if target not in order or order.index(target) >= order.index(gate_id):
        raise ReviewEditError(f"Choices must change a stage that runs before {gate_id}.")
    context = copy.deepcopy(run.get("context") or {"vars": {}, "stages": {}})
    output = (context.get("stages", {}).get(target) or {}).get("output")
    if output is None:
        raise ReviewEditError(f"{target} has no output to change.")
    key, doc = _editable_part(output)
    doc = copy.deepcopy(doc)
    options = get_path(doc, str(spec["options"]))
    if not isinstance(options, list) or not 0 <= option < len(options):
        raise ReviewEditError("That option no longer exists; the review may have changed.")
    chosen = options[option]
    label = _label(spec, option, chosen)
    value = copy.deepcopy(get_path(chosen, str(spec["value"])) if spec.get("value") else chosen)
    before = set_path(doc, str(spec["target"]), value)
    if before == value:
        raise ReviewEditError(f"{label} is already in use; nothing changed.")
    if spec.get("swap") and not any(_option_value(spec, o) == before for o in options):
        # Keep the replaced text pickable, but never move options around: button N must
        # always mean the same alternative, so a second tap is a no-op instead of a swap back
        # (a repeat tap used to restore the old text).
        if spec.get("value"):
            kept = copy.deepcopy(chosen)
            set_path(kept, str(spec["value"]), copy.deepcopy(before))
        else:
            kept = copy.deepcopy(before)
        options.append(kept)
    new_output = copy.deepcopy(output)
    if key:
        new_output[key] = doc
    else:
        new_output = doc
    new_output = refresh_artifacts(engine, run, target, output, new_output)
    context["stages"][target] = {"output": new_output}
    changes = [{"path": str(spec["target"]), "before": _short(before), "after": _short(value)}]
    summary = f"Picked {label}. It is now in use.\n" + diff_text(changes)
    rerun = dependents(stages, target, until=gate_id)
    version = int((context.get("review_versions") or {}).get(target, 1)) + 1
    context.setdefault("review_versions", {})[target] = version
    context.setdefault("review_last_change", {})[gate_id] = {
        "kind": "choice", "target": target, "version": version, "summary": summary[:1500], "by": actor_name,
    }
    record_id = _record(engine.tenant_id, run_id=run_id, gate=gate_id, target=target, kind="choice",
                        instruction=label, diff=changes, before=output, rerun=rerun, version=version,
                        actor=actor_name or actor_id)
    engine.rerun_from_review(
        run_id, gate_id, rerun=rerun, context=context, actor_id=actor_id,
        detail={"kind": "choice", "target": target, "version": version, "history_id": record_id,
                "summary": summary[:600],
                "message": f"choice for {target} (v{version}) by {actor_name or actor_id}: {summary}"[:900]},
        choice_session_id=choice_session_id, outputs={target: new_output},
    )
    steps = ", ".join(rerun) if rerun else "nothing (the review is sent again)"
    message = (f"{summary}\nSaved as version {version} of {target}. Re-running: {steps}. "
               "The review will come back.")
    return {"kind": "choice", "target_stage": target, "rerun": rerun, "version": version,
            "history_id": record_id, "message": message[:3500]}


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def apply_choice(*, choice_session_id: str, item: int, option: int, link: dict[str, Any],
                 engine: Any = None) -> dict[str, Any]:
    from app.services import choice_channel

    session = _authorize(choice_channel.get_session(choice_session_id), link)
    parsed_key = parse_set_key(str(session.get("set_key") or ""))
    if not parsed_key:
        raise ReviewEditError("This message is not a line review.")
    run_id, gate_id = parsed_key
    if engine is None:
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(tenant_id=str(session["tenant_id"]))
    actor_id, actor_name = _actor_name(link)
    result = plan_choice(engine, run_id=run_id, gate_id=gate_id, item=item, option=option,
                         actor_id=actor_id, actor_name=actor_name, choice_session_id=choice_session_id)
    log_event(level="info", category="interaction", source="review_edits",
              message="Review choice applied from Telegram.", tenant_id=str(session["tenant_id"]),
              details={"run_id": run_id, "gate": gate_id, "target": result["target_stage"]})
    return result


# --------------------------------------------------------- readable artifacts

_TEXT_TYPES = ("text/", "application/json", "application/x-ndjson", "application/markdown")
TELEGRAM_TEXT_LIMIT = 4000
_MAX_TEXT_MESSAGES = 12
_MAX_READ_BYTES = 200_000


def is_text_type(content_type: str) -> bool:
    return str(content_type or "").split(";", 1)[0].strip().lower().startswith(_TEXT_TYPES)


def split_message(text: str, limit: int = TELEGRAM_TEXT_LIMIT) -> list[str]:
    """Split at line breaks (else hard) so every piece fits one Telegram message (4096 max)."""
    parts: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            parts.append(current)
            current = ""
        current += line
    if current.strip():
        parts.append(current)
    return [part.rstrip("\n") for part in parts if part.strip()]


def _read_managed_text(media: dict[str, Any]) -> str | None:
    from pathlib import Path

    from app.services.integration_media_transfer import managed_media_root

    stored_as = str((media.get("metadata") or {}).get("stored_as") or "")
    if not stored_as or "/" in stored_as or "\\" in stored_as or stored_as.startswith("."):
        return None
    root = Path(managed_media_root()).resolve()
    path = (root / stored_as).resolve()
    if path.parent != root or not path.is_file():
        return None
    with path.open("rb") as handle:
        data = handle.read(_MAX_READ_BYTES + 1)
    text = data[:_MAX_READ_BYTES].decode("utf-8", errors="replace")
    return text + ("\n… (truncated; the full file is attached)" if len(data) > _MAX_READ_BYTES else "")


def readable_parts(items: list[Any], *, tenant_id: str, project_id: str, store: Any = None,
                   reader: Any = None) -> list[str]:
    """Telegram messages that show the text artifacts of a review inline.

    Markdown and plain-text files are shown by default; JSON only when the item
    says ``"show_text": true``; ``"show_text": false`` keeps an item file-only.
    The files stay attached as well.
    """
    from app.services.platform_services import MediaService, PlatformNotFoundError

    media_service = MediaService(store, tenant_id=tenant_id)
    reader = reader or _read_managed_text
    messages: list[str] = []
    for index, raw in enumerate(items, start=1):
        item = raw if isinstance(raw, dict) else {}
        wanted = item.get("show_text")
        if wanted is False:
            continue
        for preview in (item.get("media_previews") or [])[:2]:
            if not isinstance(preview, dict) or not preview.get("media_id"):
                continue
            content_type = str(preview.get("content_type") or "")
            is_json = "json" in content_type.lower()
            if not is_text_type(content_type) or (is_json and wanted is not True):
                continue
            try:
                media = media_service.get(str(preview["media_id"]))
            except PlatformNotFoundError:
                continue
            if str(media.get("project_id") or "") != str(project_id or ""):
                continue
            text = reader(media)
            if not text or not text.strip():
                continue
            if is_json:
                try:
                    text = json.dumps(json.loads(text), ensure_ascii=False, indent=1)
                except ValueError:
                    pass
            label = str(item.get("label") or item.get("title") or f"Item {index}")
            pieces = split_message(text, TELEGRAM_TEXT_LIMIT - 120)
            for number, piece in enumerate(pieces, start=1):
                header = f"{index}. {label[:100]}" + (f" ({number}/{len(pieces)})" if len(pieces) > 1 else "")
                messages.append(f"{header}\n\n{piece}")
            break
    if len(messages) > _MAX_TEXT_MESSAGES:
        extra = len(messages) - _MAX_TEXT_MESSAGES
        messages = messages[:_MAX_TEXT_MESSAGES] + [f"… {extra} more parts are in the attached files."]
    return messages


def start_wait(*, connection_id: str, chat_ref: str, choice_session_id: str) -> None:
    with closing(_db()) as db, db:
        db.execute(
            "INSERT INTO review_edit_waits (connection_id,chat_ref,choice_session_id) VALUES (?,?,?) "
            "ON CONFLICT(connection_id,chat_ref) DO UPDATE SET choice_session_id=excluded.choice_session_id, "
            "created_at=CURRENT_TIMESTAMP",
            (connection_id, chat_ref, choice_session_id),
        )


def take_wait(*, connection_id: str, chat_ref: str) -> str | None:
    with closing(_db()) as db, db:
        row = db.execute(
            "SELECT choice_session_id FROM review_edit_waits WHERE connection_id=? AND chat_ref=? "
            "AND created_at >= datetime('now', ?)",
            (connection_id, chat_ref, f"-{_WAIT_MINUTES} minutes"),
        ).fetchone()
        db.execute("DELETE FROM review_edit_waits WHERE connection_id=? AND chat_ref=?", (connection_id, chat_ref))
    return str(row["choice_session_id"]) if row else None


def usage_text(session: dict[str, Any], specs: list[dict[str, Any]] | None = None) -> str:
    lines = ["Send your change as the next message (or reply to the review message)."]
    if specs:
        lines.append("Items:")
        for spec in specs[:12]:
            mark = "" if spec["editable"] else " (change requests only)"
            lines.append(f"{spec['index'] + 1}. {spec['label'][:80]} ← {spec['source_stage'] or '?'}{mark}")
    lines += [
        "",
        "Exact edit: replace OLD with NEW",
        "  e.g. n-07: replace old wording with new wording",
        "  fix spelling: replace recieve with receive",
        "  target a stage: write: replace ... with ...",
        "Anything else is a change request for item 1's stage; start with 2: to target item 2, "
        "or with a stage name (e.g. render: make the title bigger).",
        "Send /cancel to stop.",
    ]
    return "\n".join(lines)


def describe_session(session: dict[str, Any]) -> dict[str, Any]:
    """Stage ids and item specs for a review choice session (for the help message)."""
    from app.services.line_engine import ProductionLineEngine

    parsed = parse_set_key(str(session.get("set_key") or ""))
    if not parsed:
        raise ReviewEditError("This message is not a line review.")
    run_id, gate_id = parsed
    engine = ProductionLineEngine(tenant_id=str(session["tenant_id"]))
    run = engine.get_run(run_id)
    gate = engine._stage(run_id, gate_id)
    entry = next((s for s in run["stages"] if s["stage_id"] == gate_id), {})
    items = (entry.get("output") or {}).get("items") or []
    return {"engine": engine, "run": run, "gate": gate, "items": items if isinstance(items, list) else [],
            "specs": item_specs(gate, items if isinstance(items, list) else [])}


def _authorize(session: dict[str, Any] | None, link: dict[str, Any]) -> dict[str, Any]:
    if session is None:
        raise ReviewEditError("This review no longer exists.")
    if str(session["tenant_id"]) != str(link.get("tenant_id")):
        raise PermissionError("This review does not belong to your workspace.")
    if (str(session["project_id"]) != str(link.get("project_id"))
            or str(session.get("connection_id") or "") != str(link.get("connection_id") or "")):
        raise PermissionError("This review is not assigned to your Telegram link.")
    if session["status"] != "open":
        raise ReviewEditError("That review was already decided; changes are only possible while it waits.")
    return session


def _actor_name(link: dict[str, Any]) -> tuple[str, str]:
    who = str(link.get("external_username") or link.get("external_user_id") or link.get("id") or "")
    return f"telegram:{link.get('id')}", f"Telegram reviewer {who}".strip()


def apply_reply(*, choice_session_id: str, text: str, link: dict[str, Any], engine: Any = None) -> dict[str, Any]:
    """Apply one reviewer message to the waiting review. Returns {"message", "kind", ...}."""
    from app.services import choice_channel

    session = _authorize(choice_channel.get_session(choice_session_id), link)
    parsed_key = parse_set_key(str(session.get("set_key") or ""))
    if not parsed_key:
        raise ReviewEditError("This message is not a line review.")
    run_id, gate_id = parsed_key
    if engine is None:
        from app.services.line_engine import ProductionLineEngine

        engine = ProductionLineEngine(tenant_id=str(session["tenant_id"]))
    actor_id, actor_name = _actor_name(link)
    result = plan_and_apply(engine, run_id=run_id, gate_id=gate_id, text=text,
                            actor_id=actor_id, actor_name=actor_name, choice_session_id=choice_session_id)
    log_event(level="info", category="interaction", source="review_edits",
              message=f"Review {result['kind']} applied from Telegram.", tenant_id=str(session["tenant_id"]),
              details={"run_id": run_id, "gate": gate_id, "target": result["target_stage"],
                       "rerun": result["rerun"]})
    return result


def plan_and_apply(engine: Any, *, run_id: str, gate_id: str, text: str, actor_id: str,
                   actor_name: str = "", choice_session_id: str = "") -> dict[str, Any]:
    """Channel-independent core: interpret ``text`` against the waiting gate and re-run."""
    run = engine.get_run(run_id)
    if run.get("status") != "waiting" or run.get("current_stage") != gate_id:
        raise ReviewEditError("This review is no longer waiting; nothing was changed.")
    line = engine.db.get_line(str(run["line_id"]))
    stages = list(line["definition"]["stages"])
    stage_ids = {str(stage["id"]) for stage in stages}
    gate = next(stage for stage in stages if stage["id"] == gate_id)
    entry = next((s for s in run["stages"] if s["stage_id"] == gate_id), {})
    items = (entry.get("output") or {}).get("items") or []
    specs = item_specs(gate, items if isinstance(items, list) else [])
    parsed = parse_reply(text, stage_ids=stage_ids)
    if parsed["item"] is not None and not 1 <= parsed["item"] <= max(1, len(specs)):
        raise ReviewEditError(f"There is no item {parsed['item']}; this review has {len(specs)}.")
    spec = specs[(parsed["item"] or 1) - 1] if specs else {"source_stage": "", "editable": True, "label": ""}
    context = copy.deepcopy(run.get("context") or {"vars": {}, "stages": {}})
    order = [str(stage["id"]) for stage in stages]
    if parsed["stage"] and order.index(parsed["stage"]) >= order.index(gate_id):
        raise ReviewEditError(f"{parsed['stage']} runs after this review; it cannot be changed here.")
    if parsed["edit"]:
        if not spec["editable"] and not parsed["stage"]:
            raise ReviewEditError(f"{spec['label']} only takes change requests, not exact edits.")
        source = parsed["stage"] or spec["source_stage"]
        if not source:
            raise ReviewEditError("Lynewright cannot tell which stage made this item; start with the stage name.")
        candidates = [parsed["stage"]] if parsed["stage"] else ancestors(stages, source)
        candidates = [c for c in candidates if order.index(c) < order.index(gate_id)
                      and not str(next(s for s in stages if s["id"] == c).get("kind", "")).startswith("gate:")]
        # A stage nothing re-reads (often a checker that echoes its input) is edited only as a last
        # resort: changing its JSON would not rebuild the file under review.
        # Nearest first; the exact pass runs before the diacritic-insensitive one, so undiacritized
        # words (e.g. "الاجتماع") land in the upstream text stage (script) that still has them
        # verbatim, and everything after it is re-run, rebuilding diacritized copies and audio.
        candidates.sort(key=lambda c: not dependents(stages, c, until=gate_id))
        target, new_output, changes = find_and_edit(context, candidates, parsed["edit"], parsed["part"])
        before = (context["stages"].get(target) or {}).get("output")
        new_output = refresh_artifacts(engine, run, target, before, new_output)
        context["stages"][target] = {"output": new_output}
        edited_outputs = {target: new_output}
        rerun = dependents(stages, target, until=gate_id)
        kind, instruction = "edit", text.strip()
        summary = diff_text(changes)
        diff = changes
    else:
        target = parsed["stage"] or spec["source_stage"]
        if not target:
            raise ReviewEditError("Lynewright cannot tell which stage made this item; start with the stage name.")
        if str(next(s for s in stages if s["id"] == target).get("kind", "")).startswith("gate:"):
            raise ReviewEditError(f"{target} is a review step; name the stage that makes the item.")
        asked = target
        target = feedback_target(stages, target, gate_id=gate_id, explicit=bool(parsed["stage"]))
        feedback = parsed["feedback"]
        bucket = context.setdefault("review_feedback", {})
        notes = list(bucket.get(target) or [])
        notes.append(feedback)
        bucket[target] = notes[-5:]
        context.setdefault("vars", {})["review_feedback"] = feedback
        before = None
        edited_outputs = {}
        rerun = [target] + dependents(stages, target, until=gate_id)
        kind, instruction, diff = "feedback", feedback, []
        summary = f"Change request for {target}: {feedback}"
        if target != asked:
            summary = (f"{asked} cannot take written change requests (it does not use instructions), "
                       f"so this went to {target}, the nearest stage before it that can.\n") + summary
    version = int((context.get("review_versions") or {}).get(target, 1)) + 1
    context.setdefault("review_versions", {})[target] = version
    context.setdefault("review_last_change", {})[gate_id] = {
        "kind": kind, "target": target, "version": version, "summary": summary[:1500], "by": actor_name,
    }
    record_id = _record(engine.tenant_id, run_id=run_id, gate=gate_id, target=target, kind=kind,
                        instruction=instruction, diff=diff, before=before, rerun=rerun, version=version,
                        actor=actor_name or actor_id)
    engine.rerun_from_review(run_id, gate_id, rerun=rerun, context=context, actor_id=actor_id,
                             detail={"kind": kind, "target": target, "version": version,
                                     "history_id": record_id, "summary": summary[:600],
                                     "message": f"{kind} of {target} (v{version}) by {actor_name or actor_id}: {summary}"[:900]},
                             choice_session_id=choice_session_id, outputs=edited_outputs)
    steps = ", ".join(rerun) if rerun else "nothing (the review is sent again)"
    if kind == "edit":
        message = f"Edited {target} (version {version}).\n{summary}\nRe-running: {steps}. The review will come back."
    else:
        message = (f"{summary}\nRe-running: {steps}. The review will come back when they finish.\n"
                   "Tip: to change exact words, reply: replace \"old words\" with \"new words\".")
    return {"kind": kind, "target_stage": target, "rerun": rerun, "version": version,
            "message": message[:3500], "history_id": record_id}


def _record(tenant_id: str, *, run_id: str, gate: str, target: str, kind: str, instruction: str,
            diff: list[dict[str, str]], before: Any, rerun: list[str], version: int, actor: str) -> str:
    record_id = "red_" + secrets.token_hex(8)
    before_json = json.dumps(before, ensure_ascii=False) if before is not None else ""
    with closing(_db()) as db, db:
        db.execute(
            "INSERT INTO review_edit_history (id,tenant_id,run_id,gate_stage_id,target_stage_id,kind,instruction,"
            "diff_json,before_json,rerun_json,version,actor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (record_id, tenant_id, run_id, gate, target, kind, instruction[:_MAX_FEEDBACK_CHARS],
             json.dumps(diff, ensure_ascii=False)[:20000], before_json[:200000], json.dumps(rerun), version, actor[:200]),
        )
    return record_id


def history(tenant_id: str, run_id: str) -> list[dict[str, Any]]:
    with closing(_db()) as db:
        rows = db.execute(
            "SELECT id,gate_stage_id,target_stage_id,kind,instruction,diff_json,rerun_json,version,actor,created_at "
            "FROM review_edit_history WHERE tenant_id=? AND run_id=? ORDER BY created_at, rowid",
            (tenant_id, run_id),
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["diff"] = json.loads(item.pop("diff_json") or "[]")
        item["rerun"] = json.loads(item.pop("rerun_json") or "[]")
        out.append(item)
    return out


def accepts_feedback(stage: dict[str, Any]) -> bool:
    """Whether a stage can act on a written change request.

    ``"accepts_feedback": true|false`` on the stage wins; otherwise a stage qualifies when its
    ``args_template`` has a ``review_feedback`` field or a top-level text field the engine appends
    requests to (instructions, prompt, ...). Executors with structured input do not.
    """
    declared = stage.get("accepts_feedback")
    if isinstance(declared, bool):
        return declared
    if str(stage.get("kind", "")).startswith(("gate:", "notify", "condition")):
        return False
    args = stage.get("args_template")
    if not isinstance(args, dict):
        return False
    return "review_feedback" in args or any(isinstance(args.get(f), str) for f in _FEEDBACK_FIELDS)


def feedback_target(stages: list[dict[str, Any]], stage_id: str, *, gate_id: str, explicit: bool = False) -> str:
    """The stage a change request aimed at ``stage_id`` should go to: itself, or its nearest upstream
    stage that can use it. Refuses rather than silently re-running a stage that would ignore it."""
    by_id = {str(s["id"]): s for s in stages}
    if accepts_feedback(by_id[stage_id]):
        return stage_id
    able = [s for s in ancestors(stages, stage_id)[1:] if accepts_feedback(by_id[s])]
    hint = ("To change exact words, reply: replace \"old words\" with \"new words\"."
            + (f" To send a written request upstream, start with the stage name, e.g. {able[-1]}: <request>."
               if able else ""))
    if explicit or not able:
        raise ReviewEditError(f"{stage_id} cannot use written change requests, so nothing was re-run. {hint}")
    return able[0]


def feedback_for(context: dict[str, Any], stage_id: str) -> list[str]:
    notes = (context.get("review_feedback") or {}).get(stage_id)
    return [str(note) for note in notes] if isinstance(notes, list) else []


def inject_feedback(args: dict[str, Any], notes: list[str], input_schema: Any = None) -> dict[str, Any]:
    """Hand reviewer change requests to an operation without the line having to wire them."""
    if not notes:
        return args
    text = "\n".join(f"- {note}" for note in notes)
    props = input_schema.get("properties") if isinstance(input_schema, dict) else None
    if isinstance(props, dict) and "review_feedback" in props:
        return {**args, "review_feedback": text}
    for field in _FEEDBACK_FIELDS:
        if isinstance(args.get(field), str):
            return {**args, field: args[field] + "\n\nREVIEWER CHANGE REQUESTS (apply all of them, they override "
                                               "earlier choices where they conflict):\n" + text}
    return args


__all__ = [
    "CALLBACK_PREFIX", "ReviewEditError", "apply_choice", "choice_button", "choice_options", "decode_choice", "plan_choice", "readable_parts", "split_message", "ancestors", "apply_edit", "apply_reply", "decode", "dependents",
    "describe_session", "diff_text", "edit_button", "feedback_for", "find_and_edit", "usage_text", "history",
    "accepts_feedback", "feedback_target", "inject_feedback", "item_specs", "parse_reply", "parse_set_key", "plan_and_apply", "stage_refs",
    "start_wait", "take_wait",
]
