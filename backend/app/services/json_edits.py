"""Small exact edits to a JSON document, and the difference between two documents.

Both speak of a place in the same way: a JSON pointer (``~1`` for ``/`` and ``~0`` for ``~`` inside a
name) in which an item of a list is named by its ``id`` when it has one, so
``/stages/story/args_template/context/rules`` stays right when a stage is added before it.

Text is never normalised, trimmed or re-encoded: whatever an edit does not name keeps its exact characters.
"""
from __future__ import annotations

import copy
import difflib
import json
import re
import unicodedata
from collections import Counter
from typing import Any

from app.services.platform_services import PlatformValidationError

MAX_EDITS = 100
_MAX_PATH_CHARS = 2_000
_MAX_VALUE_DEPTH = 64
_MAX_NEARLY = 400_000  # characters in which a slightly different text is looked for

EDITS_SCHEMA: dict[str, Any] = {
    "type": "array", "minItems": 1, "maxItems": MAX_EDITS,
    "description": "Only what changes, applied in order. Example: "
                   '[{"path": "/stages/story/args_template/context/rules", "old_text": "fast", "new_text": "calm"}]',
    "items": {
        "type": "object", "additionalProperties": False, "required": ["path"],
        "properties": {
            "path": {"type": "string", "minLength": 2, "maxLength": _MAX_PATH_CHARS,
                     "description": "Where, as a JSON pointer. A list item is named by its id, or by its position from 0 "
                                    "when it has none; /- at the end adds to the end of a list. Inside a name write ~1 for / and ~0 for ~."},
            "old_text": {"type": "string", "minLength": 1,
                         "description": "With new_text: exact text to replace at path. It must occur there exactly once."},
            "new_text": {"type": "string"},
            "value": {"description": "Instead of old_text: set the whole value at path, or add it."},
            "remove": {"type": "boolean", "description": "Instead of old_text: true removes what is at path."},
            "insert": {"type": "string", "enum": ["before", "after"],
                       "description": "With value: put it before or after the list item at path, not in its place."},
        },
    },
}


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def same(old: Any, new: Any) -> bool:
    """Equal as JSON. Python alone takes 1, 1.0 and true for the same value."""
    return canonical(old) == canonical(new)


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}… ({len(text):,} characters)"


# ---- paths


def split_path(path: Any) -> list[str]:
    if not isinstance(path, str) or not path.startswith("/") or not 2 <= len(path) <= _MAX_PATH_CHARS:
        raise PlatformValidationError("path must be a JSON pointer that starts with /, for example /stages/<stage id>/label.")
    if re.search(r"~(?![01])", path):
        raise PlatformValidationError(f"{_short(path, 200)} has a bare ~. Inside a name write ~0 for ~ and ~1 for /.")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def join_path(parts: Any) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


def _item_id(item: Any) -> str | None:
    value = item.get("id") if isinstance(item, dict) else None
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) and value != "" else None


def _kind(value: Any) -> str:
    return ("an object" if isinstance(value, dict) else "a list" if isinstance(value, list)
            else "text" if isinstance(value, str) else "null" if value is None else "a single value")


def _present(names: list[str], wanted: str) -> str:
    """What is there instead of the wanted name, the nearest ones first."""
    if not names:
        return "It is empty."
    near = difflib.get_close_matches(wanted, names, n=3, cutoff=0.6)
    listed = [*near, *(name for name in names if name not in near)]
    more = f" and {len(listed) - 12} more" if len(listed) > 12 else ""
    return f"It has: {', '.join(_short(name, 60) for name in listed[:12])}{more}."


def _position(items: list[Any], name: str, where: str) -> int:
    ids = [_item_id(item) for item in items]
    found = [index for index, item_id in enumerate(ids) if item_id == name]
    if len(found) > 1:
        raise PlatformValidationError(f"{where} has {len(found)} items with the id {name!r}, so the id does not name one of them.")
    if found:
        return found[0]
    if re.fullmatch(r"0|[1-9][0-9]{0,6}", name) and int(name) < len(items):
        return int(name)
    known = [item_id for item_id in ids if item_id is not None]
    there = _present(known, name) if known or not items else f"Its items have no id; use a position from 0 to {len(items) - 1}."
    raise PlatformValidationError(f"{where} has no item {_short(name, 80)!r}. {there}")


def _child(holder: Any, name: str, where: str) -> Any:
    if isinstance(holder, list):
        return holder[_position(holder, name, where)]
    if isinstance(holder, dict):
        if name not in holder:
            raise PlatformValidationError(f"{where} has no {_short(name, 80)!r}. {_present([str(key) for key in holder], name)}")
        return holder[name]
    raise PlatformValidationError(f"{where} holds {_kind(holder)}, so there is nothing inside it to name.")


def _walk_to(document: Any, parts: list[str]) -> Any:
    holder = document
    for index, part in enumerate(parts):
        holder = _child(holder, part, join_path(parts[:index]) or "The document")
    return holder


# ---- edits


_LOOKALIKE = str.maketrans({"“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "‘": "'", "’": "'", "–": "-", "—": "-"})


def _folded(text: str) -> tuple[str, list[int]]:
    """The text without spacing, letter case and accents, and where each kept character came from."""
    kept: list[str] = []
    origin: list[int] = []
    for index, character in enumerate(text):
        for part in unicodedata.normalize("NFKD", character.translate(_LOOKALIKE)).casefold():
            if not (part.isspace() or unicodedata.combining(part) or unicodedata.category(part) in {"Cf", "Mn"}):
                kept.append(part)
                origin.append(index)
    return "".join(kept), origin


def _nearly(text: str, wanted: str) -> str:
    """The exact passage that a slightly different ``wanted`` probably means."""
    if len(text) > _MAX_NEARLY:
        return ""
    plain, origin = _folded(text)
    looked_for = _folded(wanted)[0]
    at = plain.find(looked_for) if looked_for else -1
    if at < 0:
        return ""
    end = origin[at + len(looked_for) - 1] + 1
    while end < len(text) and unicodedata.combining(text[end]):
        end += 1
    return text[origin[at]:end]


def replace_once(text: str, old_text: Any, new_text: Any, where: str) -> str:
    """``text`` with its only occurrence of ``old_text`` replaced; refuses anything less certain."""
    if not isinstance(old_text, str) or not isinstance(new_text, str) or not old_text:
        raise PlatformValidationError("a text edit needs old_text (not empty) and new_text, both as text.")
    if old_text == new_text:
        raise PlatformValidationError("old_text and new_text are the same.")
    at = text.find(old_text)
    if at < 0:
        nearly = _nearly(text, old_text)
        hint = (f"Nearly the same text is there; copy it exactly as it is: {_short(nearly, 600)}" if nearly
                else f"The text there starts with: {_short(text, 200)}")
        raise PlatformValidationError(f"old_text was not found in {where}. {hint}")
    if text.find(old_text, at + 1) >= 0:
        count, position = 0, -1
        while (position := text.find(old_text, position + 1)) >= 0:
            count += 1
        raise PlatformValidationError(f"old_text occurs {count} times in {where}. Include more of the text around it, so that it matches once.")
    return text[:at] + new_text + text[at + len(old_text):]


def _checked_value(value: Any) -> Any:
    def depth(item: Any, level: int = 0) -> None:
        if level > _MAX_VALUE_DEPTH:
            raise PlatformValidationError("the value is nested too deeply.")
        for inner in item.values() if isinstance(item, dict) else item if isinstance(item, list) else ():
            depth(inner, level + 1)

    depth(value)
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PlatformValidationError("the new content must be finite JSON and complete UTF-8 text.") from exc
    return copy.deepcopy(value)


def _set(document: Any, parts: list[str], value: Any, insert: Any) -> None:
    holder, name = _walk_to(document, parts[:-1]), parts[-1]
    where = join_path(parts[:-1]) or "The document"
    if insert is not None:
        if insert not in {"before", "after"} or not isinstance(holder, list):
            raise PlatformValidationError("insert is before or after, and its path names an item of a list.")
        holder.insert(_position(holder, name, where) + (insert == "after"), value)
    elif isinstance(holder, list):
        if name == "-":
            holder.append(value)
        else:
            holder[_position(holder, name, where)] = value
    elif isinstance(holder, dict):
        holder[name] = value
    else:
        raise PlatformValidationError(f"{where} holds {_kind(holder)}, so nothing can be set inside it.")


def _apply(document: Any, edit: Any) -> None:
    allowed = EDITS_SCHEMA["items"]["properties"]
    if not isinstance(edit, dict) or "path" not in edit or set(edit) - set(allowed):
        raise PlatformValidationError(f"an edit is an object with path and one of old_text + new_text, value or remove. Known fields: {', '.join(allowed)}.")
    parts = split_path(edit["path"])
    # Some clients send every declared field, the unused ones as null. A null value counts only on its own.
    edit = {key: value for key, value in edit.items() if value is not None or key == "value"}
    if edit.get("value", 0) is None and len(edit) > 2:
        edit.pop("value")
    kinds = [bool({"old_text", "new_text"} & set(edit)), "value" in edit, edit.get("remove", False) is not False]
    if sum(kinds) != 1 or ("insert" in edit and not kinds[1]):
        raise PlatformValidationError("use exactly one of: old_text with new_text, value (optionally with insert), or remove: true.")
    if kinds[1]:
        _set(document, parts, _checked_value(edit["value"]), edit.get("insert"))
        return
    current = _walk_to(document, parts)
    holder, where = _walk_to(document, parts[:-1]), join_path(parts)
    name: Any = _position(holder, parts[-1], where) if isinstance(holder, list) else parts[-1]
    if kinds[2]:
        if edit["remove"] is not True:
            raise PlatformValidationError("remove must be true.")
        del holder[name]
        return
    if not isinstance(current, str):
        raise PlatformValidationError(f"{where} holds {_kind(current)}, not text. Name the text inside it, or set it with value.")
    holder[name] = replace_once(current, edit.get("old_text"), _checked_value(edit.get("new_text")), where)


def apply_edits(document: Any, edits: Any) -> Any:
    """A changed copy of ``document``. Every edit must fit exactly, or nothing is changed at all."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise PlatformValidationError(f"edits must be a list of 1 to {MAX_EDITS} edits.")
    result = copy.deepcopy(document)
    for number, edit in enumerate(edits, start=1):
        try:
            _apply(result, edit)
        except PlatformValidationError as exc:
            raise PlatformValidationError(f"Edit {number}: {exc}") from exc
    if same(document, result):
        raise PlatformValidationError("The edits change nothing: the result equals the version they start from.")
    return result


# ---- differences


_WORDS = re.compile(r"\s*\S+|\s+\Z")
_CONTEXT = 30
_SENTENCE_END = tuple(".!?؟؛:;,،")
_MAX_PAIRS = 400_000  # equal pairs one comparison may look at, to keep it well under a second


def _cut(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    head = max(1, width * 2 // 3)
    tail = max(1, width - head)
    return f"{text[:head]}… ({len(text) - head - tail:,} more characters) …{text[-tail:]}"


def _around(before: str, middle: str, after: str, width: int) -> str:
    """The changed passage with a little of what surrounds it; every cut is marked."""
    left, right = before[-_CONTEXT:], after[:_CONTEXT]
    while left and len(left) < len(before) and unicodedata.combining(left[0]):
        left = left[1:]
    return (("…" if len(left) < len(before) else "") + left + _cut(middle, width) + right
            + ("…" if len(right) < len(after) else ""))


def _matched(old: list[str], new: list[str]) -> list[tuple[int, int, int, int]] | None:
    """Where two lists differ, as (old start, old end, new start, new end); None when that takes too long."""
    counts = Counter(new)
    if sum(counts[item] for item in old) > _MAX_PAIRS:
        return None
    codes = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    return [code[1:] for code in codes if code[0] != "equal"]


def _sentences(words: list[str]) -> tuple[list[str], list[int]]:
    """The words joined into sentences and lines, and the word each of them starts at."""
    starts = [index for index, word in enumerate(words)
              if index == 0 or "\n" in word or words[index - 1].endswith(_SENTENCE_END)]
    ends = [*starts[1:], len(words)]
    return ["".join(words[start:end]) for start, end in zip(starts, ends)], [*starts, len(words)]


def _blocks(old: list[str], new: list[str]) -> list[tuple[int, int, int, int]]:
    """Where two word lists differ. Words that often repeat in a long text are compared by sentence first."""
    whole = [(0, len(old), 0, len(new))]
    if not old or not new:
        return whole
    found = _matched(old, new)
    if found is None:
        (one, at_old), (two, at_new) = _sentences(old), _sentences(new)
        found = []
        for i1, i2, j1, j2 in _matched(one, two) or [(0, len(one), 0, len(two))]:
            i1, i2, j1, j2 = at_old[i1], at_old[i2], at_new[j1], at_new[j2]
            found += [(i1 + a, i1 + b, j1 + c, j1 + d) for a, b, c, d in
                      _matched(old[i1:i2], new[j1:j2]) or [(0, i2 - i1, 0, j2 - j1)]]
    blocks: list[tuple[int, int, int, int]] = []
    for i1, i2, j1, j2 in found:
        if blocks and i1 - blocks[-1][1] <= 2:
            blocks[-1] = (blocks[-1][0], i2, blocks[-1][2], j2)
        else:
            blocks.append((i1, i2, j1, j2))
    # Mostly rewritten: one honest before and after instead of many fragments.
    kept = len(old) - sum(i2 - i1 for i1, i2, _, _ in blocks)
    return whole if len(blocks) > 3 and kept * 2 < max(len(old), len(new)) else blocks


def _shared_start(one: Any, two: Any) -> int:
    return next((index for index, (a, b) in enumerate(zip(one, two)) if a != b), min(len(one), len(two)))


def _text_changes(old: str, new: str, width: int) -> list[tuple[str, str]]:
    """Each changed passage of a text as (before, after)."""
    if len(old) <= width and len(new) <= width:
        return [(old, new)]
    one, two = _WORDS.findall(old), _WORDS.findall(new)
    start = _shared_start(one, two)
    end = _shared_start(one[start:][::-1], two[start:][::-1])
    result = []
    for i1, i2, j1, j2 in _blocks(one[start:len(one) - end], two[start:len(two) - end]):
        i1, i2, j1, j2 = i1 + start, i2 + start, j1 + start, j2 + start
        before, after = "".join(one[i1:i2]), "".join(two[j1:j2])
        left, right = "".join(one[max(0, i1 - 40):i1]), "".join(one[i2:i2 + 40])
        if max(len(before), len(after)) > width:  # very long words, or text without spaces
            head = _shared_start(before, after)
            tail = _shared_start(before[head:][::-1], after[head:][::-1])
            left, right = left + before[:head], before[len(before) - tail:] + right
            before, after = before[head:len(before) - tail], after[head:len(after) - tail]
        result.append((_around(left, before, right, width), _around(left, after, right, width)))
    return result


def _ids(items: list[Any]) -> list[str] | None:
    ids = [_item_id(item) for item in items]
    return ids if all(item is not None for item in ids) and len(set(ids)) == len(ids) else None


def _compare(old: Any, new: Any, path: tuple[str, ...], found: list[tuple[tuple[str, ...], str, Any, Any]]) -> None:
    if same(old, new):
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in [*new, *(key for key in old if key not in new)]:
            _compare_one(old, new, key, (*path, str(key)), found)
    elif isinstance(old, list) and isinstance(new, list):
        one, two = _ids(old), _ids(new)
        if one is not None and two is not None:
            before, after = dict(zip(one, old)), dict(zip(two, new))
            for key in [*two, *(key for key in one if key not in after)]:
                _compare_one(before, after, key, (*path, key), found)
            stayed = [key for key in one if key in after], [key for key in two if key in before]
            if stayed[0] != stayed[1]:
                found.append((path, "reordered", ", ".join(stayed[0]), ", ".join(stayed[1])))
        else:
            _compare_positions(old, new, path, found)
    else:
        found.append((path, "changed", old, new))


def _compare_one(old: dict[str, Any], new: dict[str, Any], key: str, path: tuple[str, ...],
                 found: list[tuple[tuple[str, ...], str, Any, Any]]) -> None:
    if key not in old:
        found.append((path, "added", None, new[key]))
    elif key not in new:
        found.append((path, "removed", old[key], None))
    else:
        _compare(old[key], new[key], path, found)


def _compare_positions(old: list[Any], new: list[Any], path: tuple[str, ...],
                       found: list[tuple[tuple[str, ...], str, Any, Any]]) -> None:
    """Lists whose items have no id. A removed item is named by its position in the old list."""
    one, two = [canonical(item) for item in old], [canonical(item) for item in new]
    for i1, i2, j1, j2 in _matched(one, two) or [(0, len(one), 0, len(two))]:
        paired = min(i2 - i1, j2 - j1)
        for step in range(paired):
            _compare(old[i1 + step], new[j1 + step], (*path, str(j1 + step)), found)
        found += [((*path, str(index)), "removed", old[index], None) for index in range(i1 + paired, i2)]
        found += [((*path, str(index)), "added", None, new[index]) for index in range(j1 + paired, j2)]


def changes(old: Any, new: Any, *, width: int = 160) -> list[dict[str, str]]:
    """Every difference: {path, change, before, after}. Long values are cut to about ``width`` with a visible mark.

    ``change`` is changed, added, removed or reordered. One long text gives one entry per changed passage.
    """
    found: list[tuple[tuple[str, ...], str, Any, Any]] = []
    _compare(old, new, (), found)
    result: list[dict[str, str]] = []
    for path, change, before, after in found:
        entry = {"path": join_path(path), "change": change}
        if change in {"changed", "reordered"} and isinstance(before, str) and isinstance(after, str):
            result += [entry | {"before": one, "after": two} for one, two in _text_changes(before, after, width)]
            continue
        shown = {"before": before, "after": after}
        for side in {"added": ("after",), "removed": ("before",)}.get(change, ("before", "after")):
            value = shown[side]
            entry[side] = _cut(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str), 2 * width)
        result.append(entry)
    return result


def change_page(found: list[dict[str, str]], *, offset: int = 0, limit: int = 40, max_chars: int = 12_000) -> dict[str, Any]:
    """A bounded part of a list of changes that always says how many there are."""
    page: list[dict[str, str]] = []
    used = 0
    for entry in found[offset:offset + limit]:
        used += sum(map(len, entry.values()))
        if page and used > max_chars:
            break
        page.append(entry)
    end = offset + len(page)
    return {"change_count": len(found), "changes": page,
            **({"next_offset": end, "changes_not_shown": len(found) - end} if end < len(found) else {})}


__all__ = ["EDITS_SCHEMA", "MAX_EDITS", "apply_edits", "canonical", "change_page", "changes", "join_path",
           "replace_once", "same", "split_path"]
