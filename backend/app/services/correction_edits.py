"""Show a JSON file as short lines that can be pointed at, and apply small changes to it.

An address is the way to a value: names and numbers joined by dots, numbers counted from 0
(``beats.7.text``). All addresses of one request mean the file as it was shown, also when the
request adds or removes elements.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any

from app.services.clear_messages import short
from app.services.platform_services import PlatformValidationError


_ACTIONS = ("set", "remove", "insert_after", "insert_before")
_ALLOWED = {"at", "find", "replace", "all", *_ACTIONS}
_LONG_VALUE = 400
_SETS, _WORDS, _REMOVES, _ADDS = "sets", "changes words of", "removes", "adds to"
_MISSING = object()

Path = tuple[Any, ...]


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _address(path: Path) -> str:
    return ".".join(str(part) for part in path)


# ---- showing


def clock(seconds: float) -> str:
    whole = max(0, int(float(seconds)))
    return f"{whole // 60}:{whole % 60:02d}"


def _span(times: dict[str, Any], address: str) -> str:
    span = times.get(address)
    if (not isinstance(span, (list, tuple)) or len(span) != 2
            or not all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in span)):
        return ""
    return f"[{clock(span[0])}-{clock(span[1])}]"


def _plain(value: Any) -> bool:
    """Text that is understood without quotes: one line that could not be taken for a number or a list."""
    if not isinstance(value, str) or not value or "\n" in value or value != value.strip():
        return False
    try:
        json.loads(value)
        return False
    except ValueError:
        return True


def _inner_lists(element: Any, path: Path = ()) -> list[Path]:
    """Where an element holds two or more objects in a list; they are shown below it, one line each."""
    found: list[Path] = []
    for key, item in element.items() if isinstance(element, dict) else ():
        if isinstance(item, list) and len(item) > 1 and all(isinstance(entry, dict) for entry in item):
            found.append((*path, key))
        elif isinstance(item, dict):
            found += _inner_lists(item, (*path, key))
    return found


def _counted(element: Any, lists: list[Path]) -> str:
    return ", ".join(f"{_address(path)} ({len(_find(element, path)[1])})" for path in lists)


def file_lines(value: Any, times: dict[str, Any] | None = None) -> list[str]:
    """The whole file, nothing left out: one line per element of a list, and one per other field."""
    times = times if isinstance(times, dict) else {}
    lines: list[str] = []

    def element(path: Path, item: Any) -> None:
        address, below = _address(path), _inner_lists(item)
        own = copy.deepcopy(item) if below else item
        for way in below:
            del _holder(own, way)[way[-1]]
        more = f"+ {_counted(item, below)} below" if below else ""
        lines.append(" ".join(part for part in (address, _span(times, address), _compact(own), more) if part))
        inner = [f"{key[len(address) + 1:]} {_span(times, key)}" for key in times
                 if key.startswith(address + ".") and _span(times, key)
                 and not key.startswith(tuple(f"{address}.{_address(way)}." for way in below))]
        if inner:
            lines.append(f"  times in {address}: " + ", ".join(inner))
        for way in below:
            for index, entry in enumerate(_find(item, way)[1]):
                element((*path, *way, index), entry)

    def field(path: Path, item: Any) -> None:
        if isinstance(item, list) and any(isinstance(entry, (dict, list)) for entry in item):
            for index, entry in enumerate(item):
                element((*path, index), entry)
        elif (isinstance(item, dict) and len(_compact(item)) > _LONG_VALUE
              and any(isinstance(entry, (dict, list)) for entry in item.values())):
            for key, entry in item.items():
                field((*path, key), entry)
        else:
            lines.append(f"{_address(path)}: {item if _plain(item) else _compact(item)}")

    if isinstance(value, dict):
        for key, item in value.items():
            field((key,), item)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            element((index,), item)
    else:
        lines.append(_compact(value))
    return lines


def in_parts(lines: list[str], limit: int) -> list[str]:
    """``lines`` as texts of at most ``limit`` characters; a longer line goes on in the next part."""
    limit = max(200, int(limit))
    parts: list[str] = []
    current = ""
    for line in lines:
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = "(goes on) " + line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    return [*parts, current] if current or not parts else parts


# ---- changing


def _path(address: Any) -> Path:
    text = str(address or "").strip()
    if text.startswith("/"):
        text = text.strip("/").replace("/", ".")
    text = re.sub(r"\[\s*['\"]?([^\]'\"]+)['\"]?\s*\]", r".\1", text).removeprefix("$").strip(".")
    return tuple(text.split(".")) if text else ()


def _what_is_there(value: Any, address: str) -> str:
    if isinstance(value, dict):
        return f"{address or 'the file'} has {short(', '.join(str(key) for key in value), 300) or 'no fields'}"
    if isinstance(value, list):
        return (f"{address or 'the file'} has {len(value)} elements, {_address((*_path(address), 0))} to "
                f"{_address((*_path(address), len(value) - 1))}") if value else f"{address} is an empty list"
    return f"{address} is {short(value, 80)}"


def _find(root: Any, path: Path) -> tuple[Path, Any, str]:
    """(path with real indexes, value, what is wrong). The value is missing when something is wrong."""
    value, real = root, []
    for part in path:
        if isinstance(value, dict) and part in value:
            real.append(part)
            value = value[part]
        elif isinstance(value, list) and re.fullmatch(r"\d+", str(part)) and int(part) < len(value):
            real.append(int(part))
            value = value[int(part)]
        else:
            missing = _address((*real, part))
            return tuple([*real, part]), _MISSING, f"{missing} does not exist; {_what_is_there(value, _address(tuple(real)))}"
    return tuple(real), value, ""


def _texts(value: Any, path: Path = ()) -> list[tuple[Path, str]]:
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in _texts(item, (*path, key))]
    if isinstance(value, list):
        return [found for index, item in enumerate(value) for found in _texts(item, (*path, index))]
    return [(path, value)] if isinstance(value, str) else []


def _covers(outer: Path, inner: Path) -> bool:
    return inner[:len(outer)] == outer


class _Request:
    """One list of changes, checked against the file as it was shown before anything is applied."""

    def __init__(self, source: Any) -> None:
        self.source = source
        self.mistakes: list[str] = []
        self.said: list[str] = []
        self.sets: dict[Path, tuple[Any, int]] = {}
        self.spans: dict[Path, list[tuple[int, int, str, int]]] = {}
        self.removed: dict[Path, int] = {}
        self.added: dict[tuple[Path, int, bool], list[Any]] = {}  # list, position, stands before it
        self.touched: list[tuple[Path, int, str]] = []

    def wrong(self, number: int, message: str) -> None:
        self.mistakes.append(f"Change {number}: {message.rstrip('.')}.")

    # reading the request

    def read(self, number: int, change: Any) -> None:
        if not isinstance(change, dict):
            return self.wrong(number, 'it must be an object such as {"at": "...", "set": "..."}')
        unknown = [str(key) for key in change if key not in _ALLOWED]
        if unknown:
            return self.wrong(number, f"{', '.join(unknown)} is not known; use at with set, remove, insert_after or "
                                      "insert_before, or use find with replace")
        actions = [key for key in _ACTIONS if key in change]
        if "find" in change or "replace" in change:
            if actions or "find" not in change or "replace" not in change:
                return self.wrong(number, "find needs replace, and nothing else beside it")
            return self.read_find(number, change)
        if len(actions) != 1 or "at" not in change:
            return self.wrong(number, "give at and exactly one of set, remove, insert_after, insert_before")
        path = _path(change["at"])
        if not path:
            return self.wrong(number, "at must name a place in the file, for example the address at the start of a line")
        action = actions[0]
        if action == "set":
            return self.read_set(number, path, change["set"])
        if action == "remove":
            if change["remove"] is not True:
                return self.wrong(number, 'write "remove": true')
            return self.read_remove(number, path)
        return self.read_insert(number, path, change[action], after=action == "insert_after")

    def read_set(self, number: int, path: Path, value: Any) -> None:
        real, old, problem = _find(self.source, path)
        if problem:
            holder_path, holder, _ = _find(self.source, path[:-1])
            if isinstance(holder, list) and str(path[-1]).isdigit():
                return self.wrong(number, problem + (
                    f'. To add an element use {{"at": "{_address(holder_path)}.{len(holder) - 1}", "insert_after": [...]}}'
                    if holder else ""))
            if not isinstance(holder, dict):
                return self.wrong(number, problem)
            real, old = (*holder_path, path[-1]), _MISSING
        if real in self.sets:
            return self.wrong(number, f"{_address(real)} is already set by change {self.sets[real][1]}")
        # The line of an element does not show its inner lists, so a copy of the line would lose them.
        inside = isinstance(value, dict) and any(isinstance(part, int) for part in real)
        lost = [way for way in _inner_lists(old) if _find(value, way)[2]] if inside else []
        if lost:
            return self.wrong(number, f"{_address(real)} also has {_counted(old, lost)}, shown on the lines below it, and the "
                                      f"new value leaves this out. Set single fields, or write "
                                      f"{' and '.join(map(_address, lost))} as well ([] drops it)")
        self.sets[real] = (value, number)
        self.touched.append((real, number, _SETS))
        address = _address(real)
        if old is _MISSING:
            self.said.append(f"{address}: new, {short(value, 60)}")
        elif old != value or type(old) is not type(value):
            simple = not isinstance(old, (dict, list)) and not isinstance(value, (dict, list))
            self.said.append(f"{address}: {_from_to(old, value)}" if simple else f"{address}: replaced")

    def read_remove(self, number: int, path: Path) -> None:
        real, _, problem = _find(self.source, path)
        if problem:
            return self.wrong(number, problem)
        if real in self.removed:
            return self.wrong(number, f"{_address(real)} is already removed by change {self.removed[real]}")
        self.removed[real] = number
        self.touched.append((real, number, _REMOVES))
        self.said.append(f"{_address(real)}: removed")

    def read_insert(self, number: int, path: Path, items: Any, *, after: bool) -> None:
        real, value, problem = _find(self.source, path)
        if problem:
            return self.wrong(number, problem)
        items = items if isinstance(items, list) else [items]
        if not items:
            return self.wrong(number, "there is nothing to add")
        holder = _find(self.source, real[:-1])[1]
        if isinstance(holder, list):
            place, position = real[:-1], int(real[-1]) + (1 if after else 0)
        elif isinstance(value, list):  # the list itself: its end or its start
            place, position = real, len(value) if after else 0
        else:
            return self.wrong(number, f"{_address(real)} is not an element of a list, so nothing can stand before or after it")
        self.added.setdefault((place, position, not after), []).extend(items)
        self.touched.append((place, number, _ADDS))
        self.said.append(f"{len(items)} new {'after' if after else 'before'} {_address(real)}")

    def read_find(self, number: int, change: dict[str, Any]) -> None:
        from app.services.review_edits import _MARKS_RE, _loose_pattern

        old, new = change["find"], change["replace"]
        if not isinstance(old, str) or not old.strip() or not isinstance(new, str):
            return self.wrong(number, "find and replace must be text")
        scope: Path = ()
        if change.get("at"):
            scope, _, problem = _find(self.source, _path(change["at"]))
            if problem:
                return self.wrong(number, problem)
        texts = [(path, text) for path, text in _texts(self.source) if _covers(scope, path)]
        hits: list[tuple[Path, int, int]] = []
        # Only when nothing fits exactly are vowel marks ignored.
        for pattern in (re.compile(re.escape(old)), *([_loose_pattern(old)] if _MARKS_RE.sub("", old).strip() else [])):
            hits = hits or [(path, found.start(), found.end()) for path, text in texts for found in pattern.finditer(text)]
        if not hits:
            near = _nearest(texts, old)
            return self.wrong(number, f"“{short(old, 80)}” is not in the file" + (
                f". The nearest text is {_address(near[0])}: {short(near[1], 160)}" if near else ""))
        if len(hits) > 1 and change.get("all") is not True:
            places = ", ".join(dict.fromkeys(_address(path) for path, _, _ in hits[:6]))
            return self.wrong(number, f"“{short(old, 80)}” is in {len(hits)} places ({places}). "
                                      'Add "all": true to change every one, or add "at" for one of them')
        for path, start, end in hits:
            self.spans.setdefault(path, []).append((start, end, new, number))
        for path in dict.fromkeys(path for path, _, _ in hits):
            self.touched.append((path, number, _WORDS))
        where = _address(hits[0][0]) if len(hits) == 1 else f"in {len(hits)} places"
        if old != new:
            self.said.append(f"{where}: {_from_to(old, new)}")

    # changes that do not fit together

    def check_together(self) -> None:
        for path, spans in self.spans.items():
            spans.sort()
            for first, second in zip(spans, spans[1:]):
                if second[0] < first[1]:
                    self.wrong(second[3], f"it changes the same words of {_address(path)} as change {first[3]}")
        for index, (path, number, does) in enumerate(self.touched):
            for other, other_number, other_does in self.touched[:index]:
                if number != other_number and _clash(path, does, other, other_does):
                    self.wrong(number, f"it {does} {_address(path)}, but change {other_number} already {other_does} "
                                       f"{_address(other)}. Send one change for this place")
                    break

    # applying

    def apply(self) -> Any:
        result = copy.deepcopy(self.source)
        for path, spans in self.spans.items():
            holder = _holder(result, path)
            text = holder[path[-1]]
            for start, end, new, _ in reversed(spans):
                text = text[:start] + new + text[end:]
            holder[path[-1]] = text
        for path, (value, _) in self.sets.items():
            _holder(result, path)[path[-1]] = copy.deepcopy(value)
        for path in self.removed:
            holder = _holder(result, path)
            if isinstance(holder, dict):
                del holder[path[-1]]
        lists = {place for place, _, _ in self.added} | {
            path[:-1] for path in self.removed if isinstance(_find(self.source, path[:-1])[1], list)}
        # The deepest lists first, so that the addresses of the outer ones still fit.
        for place in sorted(lists, key=len, reverse=True):
            target = _find(result, place)[1]
            rebuilt: list[Any] = []
            for position in range(len(target) + 1):
                for before in (False, True):
                    rebuilt += copy.deepcopy(self.added.get((place, position, before), []))
                if position < len(target) and (*place, position) not in self.removed:
                    rebuilt.append(target[position])
            target[:] = rebuilt
        return result


def _clash(path: Path, does: str, other: Path, other_does: str) -> bool:
    """Whether two changes of one request cannot both be done."""
    if does == other_does and does in {_ADDS, _WORDS}:
        return False
    if does == _ADDS:  # elements of a list may change while others are added to it
        return _covers(other, path)
    if other_does == _ADDS:
        return _covers(path, other)
    return _covers(path, other) or _covers(other, path)


def _holder(root: Any, path: Path) -> Any:
    return _find(root, path[:-1])[1] if len(path) > 1 else root


def _from_to(old: Any, new: Any) -> str:
    return f"{short(old, 60)} → {short(new, 60)}"


def _nearest(texts: list[tuple[Path, str]], wanted: str) -> tuple[Path, str] | None:
    """The text that shares the most words with ``wanted``; None when none shares any."""
    from app.services.review_edits import _MARKS_RE

    def words(text: str) -> set[str]:
        return {word for word in re.findall(r"\w+", _MARKS_RE.sub("", text).lower()) if len(word) > 1}

    looked_for = words(wanted)
    best = max(texts, key=lambda item: len(looked_for & words(item[1])), default=None)
    return best if best and looked_for & words(best[1]) else None


def apply_changes(source: Any, changes: Any) -> tuple[Any, list[str]]:
    """(changed copy, what was changed in short words). Every mistake is named; nothing is applied then."""
    if not isinstance(changes, list):
        raise PlatformValidationError('changes must be a list such as [{"at": "...", "set": "..."}].')
    request = _Request(source)
    for number, change in enumerate(changes, start=1):
        request.read(number, change)
    if not request.mistakes:
        request.check_together()
    if request.mistakes:
        raise PlatformValidationError("Nothing was changed. " + " ".join(request.mistakes))
    changed = request.apply()
    if changed == source and not request.said:
        raise PlatformValidationError("Nothing was changed: the file already says this.")
    return changed, request.said


__all__ = ["apply_changes", "clock", "file_lines", "in_parts"]
