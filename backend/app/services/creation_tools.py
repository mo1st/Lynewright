"""Two assistant tools that make a new result of any kind the project has: creations.open and creations.make.

Like the correction tools they are made for a small assistant with few calls: plain text, no id that
was not shown, and the next sensible call at the end. After ``creations.make`` the assistant goes on
with corrections.look and corrections.change, which already know previews, refusals and repairs.
"""
from __future__ import annotations

import difflib
import json
from typing import Any

from app.services import clear_messages
from app.services.correction_tools import (
    _Desk, _kind, _minute_text, _minutes, _plain_words, _sentence, _when)
from app.services.line_corrections import correction_of
from app.services.line_creations import Kind, load, plain
from app.services.platform_services import (
    PlatformConflictError,
    PlatformNotFoundError,
    PlatformValidationError,
)


_TOPIC_LINES = 40
_MAX_EXAMPLE = 25_000


def _kinds(desk: _Desk) -> list[dict[str, Any]]:
    return [kind for kind in load(desk.store) if kind["project_id"] in desk.projects]


def _find(desk: _Desk, wanted: Any) -> Kind:
    name = str(wanted or "").strip().casefold()
    kinds = _kinds(desk)
    spec = next((kind for kind in kinds if name and name in {kind["id"].casefold(), kind["name"].casefold()}), None)
    if spec is None:
        raise PlatformNotFoundError(f"There is no kind “{clear_messages.short(str(wanted or ''), 60)}”. Kinds: "
                                    f"{', '.join(kind['id'] for kind in kinds) or 'none'}.")
    return Kind(desk.engine, spec)


def _ways(kind: Kind) -> str:
    ways = [*(["write a new file"] if kind.file else []), *(["take a prepared topic"] if kind.spec.get("topics") else []),
            *(["choose values"] if kind.spec.get("fields") and not kind.file else [])]
    return " or ".join(ways)


# ---- creations.open


def _open_list(desk: _Desk) -> str:
    kinds = _kinds(desk)
    if not kinds:
        return "No kind of result is set up for this connection. An administrator describes them in the setting platform.creations."
    lines = ["Kinds of new results:"]
    for number, spec in enumerate(kinds, start=1):
        try:
            kind = Kind(desk.engine, spec)
            said = f"You can {_ways(kind)}. {clear_messages.publishing_fact(kind.line['definition'])}"
        except PlatformConflictError as exc:
            said = f"Not available now: {exc}"
        note = f" {spec['note']}" if spec.get("note") else ""
        lines.append(f"{number}. {spec['id']} | {spec['name']} | {_sentence(spec['about'])} {said}{note}")
    return "\n".join([*lines, "", "Next: creations.open with the kind the person means. Ask when it is not clear."])


def _open(desk: _Desk, kind: Kind, args: dict[str, Any]) -> str:
    files = kind.stored() if kind.file else {}
    if args.get("search") is not None:
        return _topics(kind, files, str(args["search"]))
    if args.get("example"):
        number, example = kind.example(files, str(args["example"]).strip())
        return f"FILE of topic {number}\n{_readable(example)}\n\nNext: creations.make with kind {kind.id} and your own file."
    lines = [f"{kind.name} ({kind.id}): {_sentence(kind.spec['about'])}", clear_messages.publishing_fact(kind.line["definition"])]
    if kind.spec.get("note"):
        lines.append(str(kind.spec["note"]))
    if kind.spec.get("guide"):
        lines += ["", "GUIDE", str(kind.spec["guide"])]
    fields = kind.spec.get("fields") or {}
    if fields:
        lines += ["", "FIELDS", *(_field(key, rule) for key, rule in fields.items())]
    below = []
    if kind.file:
        number, example = ("", kind.file["sample"]) if "sample" in kind.file else kind.example(files)
        others = [str(item) for item in kind.file["examples"] if str(item) != number and kind.entry(str(item)) in files]
        lines += ["", f"EXAMPLE FILE, a finished one{f' (topic {number})' if number else ''}. Write yours in the same form.", _readable(example)]
        if others:
            lines.append(f"More examples: call creations.open with example {' or '.join(others)}.")
        below.append(f"creations.make with kind {kind.id} and file, your JSON object"
                     + (". It is checked and drawn first; nothing is made or published by that" if kind.previews() else ""))
        if "words" in kind.block:
            below.append(f"corrections.words with kind {kind.id} finds the names that are allowed in the file")
    if kind.spec.get("topics"):
        found = kind.topics(files)
        below.append(f"or take one of {len(found)} prepared topics, {len(found) - len(kind.made(list(found)))} of them not made yet: "
                     f"creations.open with kind {kind.id} and search shows them")
    if not kind.file:
        below.append(f"creations.make with kind {kind.id}" + (" and fields" if fields else ""))
    return "\n".join([*lines, "", "Next: " + _sentence("; ".join(below))])


def _field(key: str, rule: dict[str, Any]) -> str:
    said = [str(rule.get("about") or "")]
    names = [str(item) for item in rule.get("one_of") or []]
    if names:
        said.append(f"One of: {', '.join(names)}" if len(names) <= 30 else f"{len(names)} names are possible, for example {', '.join(names[:5])}")
    if "count" in rule:
        said.append(f"A list of {' or '.join(map(str, rule['count']))}")
    said.append("Needed" if rule.get("required") else f"Without it: {rule['default']}" if "default" in rule else "Can be left out")
    return f"{key}: " + " ".join(_sentence(item) for item in said if item)


def _topics(kind: Kind, files: dict[str, bytes], search: str) -> str:
    if not kind.spec.get("topics"):
        return f"{kind.name} has no prepared topics."
    found = kind.topics(files)
    made = kind.made(list(found))
    wanted = _plain_words(search).split()
    hits = [number for number in found if all(word in f"{number} {_plain_words(found[number])}" for word in wanted)]
    if not hits:
        near = difflib.get_close_matches(plain(search), list(found.values()), n=5, cutoff=0.4)
        hits = [number for number in found if found[number] in near]
        if not hits:
            return f"No prepared topic fits “{clear_messages.short(search, 80)}”. An empty search shows the first ones."
    hits.sort(key=lambda number: number in made)
    lines = [f"{number} | {found[number]}" + (" | already made" if number in made else "") for number in hits[:_TOPIC_LINES]]
    if len(hits) > _TOPIC_LINES:
        lines.append(f"{len(hits)} fit, {_TOPIC_LINES} are shown. Add a word to see fewer.")
    return "\n".join([*lines, "", f"Next: creations.make with kind {kind.id} and topic, the number."])


def _readable(value: Any) -> str:
    """JSON with one line per part, which is far shorter than fully indented JSON and still easy to read."""
    def flat(item: Any) -> str:
        return json.dumps(item, ensure_ascii=False)

    def part(item: Any, indent: str) -> str:
        if not isinstance(item, (dict, list)) or len(flat(item)) <= 160 or not item:
            return flat(item)
        inner = indent + " "
        if isinstance(item, list):
            return "[\n" + ",\n".join(inner + part(entry, inner) for entry in item) + f"\n{indent}]"
        if len(indent) >= 3:
            return flat(item)
        return "{\n" + ",\n".join(f"{inner}{flat(key)}: {part(entry, inner)}" for key, entry in item.items()) + f"\n{indent}}}"

    text = part(value, "")
    return text if len(text) <= _MAX_EXAMPLE else flat(value)[:_MAX_EXAMPLE] + "…"


# ---- creations.make


def _make(desk: _Desk, kind: Kind, args: dict[str, Any], label: str) -> str:
    content, topic, fields = _object(args.get("file"), "file"), str(args.get("topic") or "").strip(), _object(args.get("fields"), "fields")
    again = args.get("again") is True
    if content is not None and topic:
        raise PlatformValidationError("Give file or topic, not both.")
    if content is None and not topic and kind.file:
        raise PlatformValidationError(f"{kind.name} needs {'file or topic' if kind.spec.get('topics') else 'file'}. "
                                      f"Call creations.open with kind {kind.id} to see the form.")
    if content is not None and not kind.file:
        raise PlatformValidationError(f"{kind.name} takes no file. Call creations.open with kind {kind.id}.")
    preview = content is not None and kind.previews() and args.get("preview") is not False
    said: list[str] = []
    if topic:
        topic = _topic(kind, topic, again)
    if kind.publishes() and not kind.asks_first() and args.get("publish_without_approval") is not True:
        raise PlatformConflictError(
            f"{kind.name} publishes by itself and asks nobody. Tell the person that. If they want it, send the same with "
            "publish_without_approval: true.")
    request = kind.request(file=content, topic=topic, fields=fields, preview=preview)
    before = None if again else kind.asked_before(request)
    if before:
        return (f"This was already asked: run_id {before['id']}, started {_when(before['created_at'])} UTC. Nothing new was started.\n"
                f"Next: corrections.look with run_id {before['id']}. To make it once more, send the same with again: true.")
    if content is not None:
        said += _similar(kind, content)
    run = kind.start(content=content, topic=topic, fields=fields, preview=preview, request=request,
                     actor={"user_id": label, "name": label, "client_id": desk.actor.client_id})
    correction = correction_of(run["context"])
    title = run["context"]["vars"]["creation"]["title"]
    answer = [f"Started {_kind(correction) if correction else 'a new result'}: {kind.name}{f', {title}' if title else ''}. run_id {run['id']}.", *said]
    minutes = _minutes(desk, {"id": ""}, kind.block, kind.line, preview)
    if run["held"]:
        answer.append(f"The line is on hold ({run['hold_reason']}), so it waits until the hold is released.")
    elif run["status"] == "failed":
        answer.append("It could not start.")
    elif preview:
        answer.append(f"Now the file is checked and pictures are made, about {_minute_text(minutes)}. The full version is not made yet "
                      "and nothing is published.")
    else:
        answer.append(f"It takes about {_minute_text(minutes)}. " + (
            "Then it asks for approval." if kind.asks_first() and kind.publishes() else
            "⚠️ Then it publishes by itself." if kind.publishes() else "Nothing is published."))
    if desk._rows("status IN ('queued','running') AND held_at IS NULL AND id<>?", [run["id"]], 1):
        answer.append("Other work is being done at the moment, so it may have to wait its turn.")
    answer.append(f"Next: tell the person. Call corrections.look with run_id {run['id']} "
                  + ("now." if run["status"] == "failed" else f"in about {_minute_text(minutes)}.") + " Do not send it again.")
    return "\n".join(answer)


def _object(value: Any, name: str) -> dict[str, Any] | None:
    if value in (None, "", {}):
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise PlatformValidationError(f"{name} is not valid JSON: {exc}.") from exc
    if not isinstance(value, dict):
        raise PlatformValidationError(f"{name} must be one JSON object.")
    return value


def _topic(kind: Kind, wanted: str, again: bool) -> str:
    if not kind.spec.get("topics"):
        raise PlatformValidationError(f"{kind.name} has no prepared topics.")
    found = kind.topics(kind.stored())
    number = next((item for item in found if item == wanted or (wanted.isdigit() and int(item) == int(wanted))), "")
    if not number:
        raise PlatformNotFoundError(f"There is no prepared topic {clear_messages.short(wanted, 40)}. "
                                    f"creations.open with kind {kind.id} and search shows them.")
    if not again and number in kind.made([number]):
        raise PlatformConflictError(f"Topic {number}, {found[number]}, was already made. To make it once more, send again: true.")
    return number


def _similar(kind: Kind, content: dict[str, Any]) -> list[str]:
    """A hint when a prepared topic has nearly the same title."""
    from app.services.line_creations import value_at

    title = plain(value_at(content, kind.file["title"]))
    found = kind.topics(kind.stored())
    near = difflib.get_close_matches(title, list(found.values()), n=1, cutoff=0.75) if title else []
    number = next((item for item in found if near and found[item] == near[0]), "")
    if not number:
        return []
    made = "already made" if number in kind.made([number]) else "prepared, not made yet"
    return [f"Note: topic {number} has nearly this title: {near[0]} ({made}). Tell the person."]


# ---- registration


def register_creation_tools(runtime: Any) -> None:
    from app.services.assistant_tools import _actor_label, _tool

    def opened(actor: Any, args: dict[str, Any]) -> str:
        desk = _Desk(runtime.store, actor)
        return _open(desk, _find(desk, args["kind"]), args) if args.get("kind") else _open_list(desk)

    def make(actor: Any, args: dict[str, Any]) -> str:
        desk = _Desk(runtime.store, actor)
        return _make(desk, _find(desk, args.get("kind")), args, _actor_label(actor))

    def schema(required: list[str], **properties: Any) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False, "required": required, "properties": properties}

    kind = {"type": "string"}
    _tool(runtime, "creations.open", "runs:read",
          "Start here when a person wants a new result of any kind (a document, picture, video, dataset or anything else). Without kind: every kind that can be made. With kind: "
          "how to write one, a finished example, the values to choose, and whether it asks before it publishes.",
          opened, schema([], kind=kind,
                         search={"type": "string", "maxLength": 200, "description": "Search the prepared topics of the kind; empty shows the first ones."},
                         example={"type": "string", "maxLength": 20, "description": "Number of a prepared topic whose file to show."}),
          read_only=True)
    _tool(runtime, "creations.make", "runs:start",
          "Make a new result of a kind: from a file you write, from a prepared topic, or from chosen values, as creations.open says. "
          "A written file is first checked and drawn; corrections.look shows that, corrections.change repairs it, and an empty list "
          "of changes makes the full version. Kinds that ask a person before they publish still do.",
          make, schema(
              ["kind"], kind=kind,
              file={"type": "object", "description": "The whole file, in the form of the example."},
              topic={"type": "string", "maxLength": 20, "description": "Number of a prepared topic."},
              fields={"type": "object", "description": "Chosen values, by the names creations.open shows."},
              preview={"type": "boolean", "description": "false: make the full version at once, without pictures first."},
              again={"type": "boolean", "description": "true: do it even if it was asked or made before."},
              publish_without_approval={"type": "boolean", "description":
                                        "true only when the person agreed to a kind that publishes by itself."}))


__all__ = ["register_creation_tools"]
